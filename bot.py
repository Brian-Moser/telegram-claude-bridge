#!/usr/bin/env python3
"""Telegram <-> Claude Code bridge with interactive support."""

import asyncio
import atexit
import json
import logging
import os
import secrets
import signal
import sys
import subprocess
import tempfile
import threading
import time
import traceback
import urllib.request
from collections import deque
from functools import wraps
from pathlib import Path

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

try:
    import rumps
except ImportError:
    rumps = None

load_dotenv()

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ALLOWED_USER_ID = int(os.environ["ALLOWED_USER_ID"])
CLAUDE_WORKING_DIR = str(Path(os.environ.get("CLAUDE_WORKING_DIR", "~")).expanduser().resolve())
CLAUDE_CLI_PATH = os.environ.get("CLAUDE_CLI_PATH", "claude")
MAX_MSG_LEN = 4096
PID_FILE = Path.home() / ".claude" / "claude_bridge.pid"
UNLOCK_PIN = os.environ.get("UNLOCK_PIN") or secrets.token_hex(4)
ALLOWED_BASE_DIR = Path(os.environ.get("ALLOWED_BASE_DIR", "~")).expanduser().resolve()
_RATE_LIMIT_MAX = 20
_RATE_LIMIT_WINDOW = 60
_SKIP_PERMISSIONS = "--dangerously-skip-permissions" in sys.argv

logging.basicConfig(format="%(asctime)s [%(levelname)s] %(message)s", level=logging.INFO)
log = logging.getLogger(__name__)

_working_dir = CLAUDE_WORKING_DIR
_active_requests = 0
_active_requests_lock = threading.Lock()
_locked = False
_menu_bar_app = None
_pending_responses: dict[str, asyncio.Future] = {}
_pending_response_aliases: dict[str, str] = {}
_request_timestamps: deque = deque()

# Persistent Claude process per user
_claude_proc = None
_claude_proc_lock = asyncio.Lock()
_claude_session_id = None


def restricted(func):
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if user is None or user.id != ALLOWED_USER_ID:
            if update.message:
                await update.message.reply_text("Access denied.")
            return
        if _locked and func.__name__ != "cmd_unlock":
            return
        return await func(update, context)
    return wrapper


def _build_env() -> dict:
    env = os.environ.copy()
    for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT",
              "CLAUDE_CODE_EMIT_TOOL_USE_SUMMARIES", "CLAUDE_AGENT_SDK_VERSION"):
        env.pop(k, None)
    for k in ("TELEGRAM_BOT_TOKEN", "UNLOCK_PIN", "ALLOWED_USER_ID"):
        env.pop(k, None)
    env["CLAUDE_CODE_ENABLE_ASK_USER_QUESTION_TOOL"] = "true"
    return env


async def _send_control_allow(proc, request_id: str, tool_input: dict) -> None:
    msg = {"type": "control_response", "response": {
        "subtype": "success", "request_id": request_id,
        "response": {"behavior": "allow", "updatedInput": tool_input}}}
    proc.stdin.write((json.dumps(msg) + "\n").encode())
    await proc.stdin.drain()


async def _send_control_deny(proc, request_id: str, message: str) -> None:
    msg = {"type": "control_response", "response": {
        "subtype": "success", "request_id": request_id,
        "response": {"behavior": "deny", "message": message}}}
    proc.stdin.write((json.dumps(msg) + "\n").encode())
    await proc.stdin.drain()


async def _handle_control_request(msg: dict, proc, chat_id: int, bot) -> None:
    request_id = msg.get("request_id", f"req_{secrets.token_hex(6)}")
    request = msg.get("request", {})
    subtype = request.get("subtype")
    if subtype == "can_use_tool":
        tool_name = request.get("tool_name", "unknown")
        tool_input = request.get("input", {})
        if tool_name == "AskUserQuestion":
            await _handle_ask_user_question(request_id, tool_input, proc, chat_id, bot)
        else:
            await _handle_permission_prompt(request_id, tool_name, tool_input, proc, chat_id, bot)
    else:
        log.info("Control request subtype=%s, auto-allowing", subtype)
        await _send_control_allow(proc, request_id, request.get("input", {}))


async def _wait_for_button(request_id: str) -> str:
    """Wait for a button press. Waits indefinitely."""
    loop = asyncio.get_running_loop()
    future = loop.create_future()
    _pending_responses[request_id] = future
    try:
        return await future
    finally:
        _pending_responses.pop(request_id, None)
        stale = [k for k, v in _pending_response_aliases.items() if v == request_id]
        for k in stale:
            _pending_response_aliases.pop(k, None)


def _make_callback_data(prefix: str, request_id: str, label: str) -> tuple[str, str]:
    """Build callback_data fitting Telegram's 64-byte limit."""
    full = f"{prefix}:{request_id}:{label}"
    if len(full.encode()) <= 64:
        return full, request_id
    short_id = request_id[:8] + secrets.token_hex(2)
    overhead = len(f"{prefix}:{short_id}:".encode())
    max_label = 64 - overhead
    label_short = label.encode()[:max_label].decode(errors="ignore")
    shortened = f"{prefix}:{short_id}:{label_short}"
    _pending_response_aliases[short_id] = request_id
    return shortened, short_id


def _resolve_request_id(raw_id: str) -> str:
    return _pending_response_aliases.pop(raw_id, raw_id)


async def _handle_ask_user_question(request_id, tool_input, proc, chat_id, bot):
    questions = tool_input.get("questions", [])
    if not questions:
        await _send_control_allow(proc, request_id, tool_input)
        return
    q = questions[0]
    question_text = q.get("question", "Claude has a question:")
    options = q.get("options", [])
    buttons = []
    for opt in options:
        label = opt.get("label", "?")
        cb_data, _ = _make_callback_data("ask", request_id, label)
        buttons.append([InlineKeyboardButton(label, callback_data=cb_data)])
    await bot.send_message(chat_id=chat_id, text=f"🤖 Claude asks:\n\n{question_text}",
                           reply_markup=InlineKeyboardMarkup(buttons))
    answer = await _wait_for_button(request_id)
    tool_input_with_answers = dict(tool_input)
    tool_input_with_answers["answers"] = {question_text: answer}
    await _send_control_allow(proc, request_id, tool_input_with_answers)


async def _handle_permission_prompt(request_id, tool_name, tool_input, proc, chat_id, bot):
    desc = f"Tool: {tool_name}"
    if tool_name == "Bash":
        desc = f"Run command:\n{tool_input.get('command', '')}"
    elif tool_name in ("Edit", "Write", "Read"):
        desc = f"{tool_name} file: {tool_input.get('file_path', '')}"
    full_text = f"Claude wants permission:\n\n{desc}"
    chunks = split_message(full_text)
    for chunk in chunks[:-1]:
        await bot.send_message(chat_id=chat_id, text=chunk)
    cb_allow, _ = _make_callback_data("perm", request_id, "allow")
    cb_deny, _ = _make_callback_data("perm", request_id, "deny")
    buttons = [[
        InlineKeyboardButton("Allow", callback_data=cb_allow),
        InlineKeyboardButton("Deny", callback_data=cb_deny),
    ]]
    await bot.send_message(chat_id=chat_id, text=chunks[-1],
                           reply_markup=InlineKeyboardMarkup(buttons))
    decision = await _wait_for_button(request_id)
    if decision == "allow":
        await _send_control_allow(proc, request_id, tool_input)
    else:
        await _send_control_deny(proc, request_id, "User denied via Telegram")


def _proc_alive(proc) -> bool:
    """Check if an async subprocess is still running."""
    return proc is not None and proc.returncode is None


async def _get_or_start_claude() -> asyncio.subprocess.Process:
    """Get the persistent Claude process, starting one if needed."""
    global _claude_proc, _claude_session_id
    if _proc_alive(_claude_proc):
        return _claude_proc

    # Kill old process if it's stuck
    if _claude_proc is not None:
        try:
            _claude_proc.kill()
            await _claude_proc.wait()
        except Exception:
            pass

    cmd = [CLAUDE_CLI_PATH, "-p", "--output-format", "stream-json",
           "--input-format", "stream-json", "--verbose"]
    if _SKIP_PERMISSIONS:
        cmd.append("--dangerously-skip-permissions")
    else:
        cmd.extend(["--permission-prompt-tool", "stdio"])
    log.info("Starting persistent Claude process (cwd=%s)", _working_dir)
    _claude_proc = await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, cwd=_working_dir, env=_build_env(),
        limit=10 * 1024 * 1024)
    _claude_session_id = None
    return _claude_proc


async def _kill_claude():
    """Kill the persistent Claude process."""
    global _claude_proc, _claude_session_id
    if _claude_proc is not None:
        try:
            _claude_proc.terminate()
            await asyncio.wait_for(_claude_proc.wait(), timeout=5)
        except (TimeoutError, asyncio.TimeoutError):
            _claude_proc.kill()
            await _claude_proc.wait()
        except Exception:
            pass
        _claude_proc = None
    _claude_session_id = None


async def _drain_stdout(proc):
    """Discard any stale buffered output before sending a new message."""
    drained = 0
    while True:
        try:
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=0.1)
            if not line:
                break
            drained += 1
            log.info("Drained stale output: %s", line.decode().strip()[:200])
        except (TimeoutError, asyncio.TimeoutError):
            break
    if drained:
        log.info("Drained %d stale lines from Claude stdout", drained)


async def run_claude_interactive(prompt, chat_id, bot):
    """Send a message to the persistent Claude process and read the response."""
    global _claude_session_id
    async with _claude_proc_lock:
        proc = await _get_or_start_claude()

        await _drain_stdout(proc)

        user_msg = {"type": "user", "message": {"role": "user", "content": prompt}}
        raw_input = json.dumps(user_msg) + "\n"
        log.info("Sending to Claude (%d bytes): %s", len(raw_input), raw_input[:200])

        try:
            proc.stdin.write(raw_input.encode())
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            log.warning("Claude process stdin broken (%s), restarting", exc)
            await _kill_claude()
            proc = await _get_or_start_claude()
            proc.stdin.write(raw_input.encode())
            await proc.stdin.drain()

        result_text = ""
        last_assistant_text = ""
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    log.warning("Claude process stdout EOF — process died")
                    await _kill_claude()
                    break
                line = line.decode().strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                msg_type = msg.get("type")
                if msg_type == "result":
                    log.info("Stream msg type=%s RAW: %s", msg_type, line[:500])
                else:
                    log.info("Stream msg type=%s", msg_type)

                if msg_type == "system":
                    _claude_session_id = msg.get("session_id")
                    log.info("Session: %s", _claude_session_id)
                elif msg_type == "assistant":
                    content = msg.get("message", {}).get("content", [])
                    texts = [b["text"] for b in content if b.get("type") == "text"]
                    if texts:
                        last_assistant_text = "\n".join(texts)
                elif msg_type == "result":
                    result_text = msg.get("result") or last_assistant_text
                    is_error = msg.get("is_error", False)
                    subtype = msg.get("subtype", "")
                    errors = msg.get("errors", [])
                    log.info("Result (is_error=%s, subtype=%s)", is_error, subtype)
                    log.info("Response preview: %s", (result_text or "")[:300])
                    if is_error:
                        err_detail = "; ".join(errors) if errors else subtype
                        result_text = result_text or f"Claude error: {err_detail}"
                        log.warning("Claude returned error: %s", err_detail)
                        # Kill process on error so next message gets a fresh one
                        await _kill_claude()
                    break
                elif msg_type == "control_request":
                    await _handle_control_request(msg, proc, chat_id, bot)
        except Exception:
            await _kill_claude()
            raise

        return result_text


async def typing_loop(chat_id, bot):
    try:
        while True:
            await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
            await asyncio.sleep(4)
    except asyncio.CancelledError:
        pass


def split_message(text):
    if len(text) <= MAX_MSG_LEN:
        return [text]
    chunks, current = [], ""
    for para in text.split("\n\n"):
        candidate = f"{current}\n\n{para}".strip() if current else para
        if len(candidate) <= MAX_MSG_LEN:
            current = candidate
        else:
            if current:
                chunks.append(current)
            while len(para) > MAX_MSG_LEN:
                cut = para.rfind("\n", 0, MAX_MSG_LEN)
                if cut == -1:
                    cut = MAX_MSG_LEN
                chunks.append(para[:cut])
                para = para[cut:].lstrip()
            current = para
    if current:
        chunks.append(current)
    return chunks


async def _send_response(chat_id, bot, response):
    if not response or not response.strip():
        response = "(Claude returned an empty response.)"
    chunks = split_message(response)
    for i, chunk in enumerate(chunks):
        if len(chunks) > 1:
            chunk = f"[{i + 1}/{len(chunks)}]\n{chunk}"
            if len(chunk) > MAX_MSG_LEN:
                chunk = chunk[:MAX_MSG_LEN]
        await bot.send_message(chat_id=chat_id, text=chunk)


async def _run_claude_handler(update, context, prompt):
    global _active_requests
    chat_id = update.message.chat_id
    typing_task = asyncio.create_task(typing_loop(chat_id, context.bot))
    with _active_requests_lock:
        _active_requests += 1
    try:
        response = await run_claude_interactive(prompt, chat_id, context.bot)
        await _send_response(chat_id, context.bot, response)
    except RuntimeError as exc:
        await update.message.reply_text(f"Claude error:\n{exc}")
    except Exception as exc:
        log.exception("Unexpected error")
        await update.message.reply_text("An unexpected error occurred. Check bot.log for details.")
    finally:
        with _active_requests_lock:
            _active_requests -= 1
        typing_task.cancel()
        try:
            await typing_task
        except asyncio.CancelledError:
            pass


def _check_rate_limit() -> bool:
    """Return True if rate limit exceeded."""
    now = time.monotonic()
    while _request_timestamps and now - _request_timestamps[0] > _RATE_LIMIT_WINDOW:
        _request_timestamps.popleft()
    if len(_request_timestamps) >= _RATE_LIMIT_MAX:
        return True
    _request_timestamps.append(now)
    return False


def _transcribe_audio(wav_path: str, timeout: float = 30.0) -> str:
    """Transcribe a WAV file using macOS SFSpeechRecognizer via PyObjC."""
    import objc
    from Foundation import NSURL, NSRunLoop, NSDate

    objc.loadBundle(
        "Speech", globals(),
        bundle_path="/System/Library/Frameworks/Speech.framework",
    )
    objc.registerMetaDataForSelector(
        b"SFSpeechRecognizer",
        b"recognitionTaskWithRequest:resultHandler:",
        {"arguments": {3: {"callable": {
            "retval": {"type": b"v"},
            "arguments": {0: {"type": b"^v"}, 1: {"type": b"@"}, 2: {"type": b"@"}},
        }}}},
    )

    recognizer = SFSpeechRecognizer.alloc().init()  # noqa: F821
    if not recognizer or not recognizer.isAvailable():
        raise RuntimeError("macOS Speech Recognition is not available")

    url = NSURL.fileURLWithPath_(wav_path)
    request = SFSpeechURLRecognitionRequest.alloc().initWithURL_(url)  # noqa: F821

    result_text = [None]
    done_flag = [False]
    error_msg = [None]

    def handler(result, error):
        if error:
            error_msg[0] = str(error)
            done_flag[0] = True
            return
        if result is not None and result.isFinal():
            result_text[0] = result.bestTranscription().formattedString()
            done_flag[0] = True

    recognizer.recognitionTaskWithRequest_resultHandler_(request, handler)

    import time as _time
    deadline = _time.time() + timeout
    while not done_flag[0] and _time.time() < deadline:
        NSRunLoop.currentRunLoop().runUntilDate_(
            NSDate.dateWithTimeIntervalSinceNow_(0.1)
        )

    if result_text[0]:
        return result_text[0]
    if error_msg[0]:
        raise RuntimeError(f"Speech recognition error: {error_msg[0]}")
    raise RuntimeError("Speech recognition timed out")


async def _transcribe_voice_file(ogg_path: str) -> str:
    """Convert OGG/Opus voice message to WAV and transcribe it."""
    wav_path = ogg_path.rsplit(".", 1)[0] + ".wav"
    try:
        proc = await asyncio.create_subprocess_exec(
            "afconvert", "-f", "WAVE", "-d", "LEI16@16000",
            ogg_path, wav_path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"afconvert failed: {stderr.decode().strip()}")

        loop = asyncio.get_running_loop()
        text = await loop.run_in_executor(None, _transcribe_audio, wav_path)
        return text
    finally:
        try:
            os.unlink(wav_path)
        except OSError:
            pass


@restricted
async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if _check_rate_limit():
        await update.message.reply_text("Rate limit exceeded. Try again shortly.")
        return
    voice = update.message.voice
    file = await context.bot.get_file(voice.file_id)
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".oga", dir=tempfile.gettempdir())
    tmp_path = tmp.name
    tmp.close()
    await file.download_to_drive(tmp_path)
    log.info("Voice message saved to %s (%d bytes, duration=%ss)",
             tmp_path, os.path.getsize(tmp_path), voice.duration)
    try:
        text = await _transcribe_voice_file(tmp_path)
        log.info("Transcribed voice: %s", text[:200])
        await update.message.reply_text(f"[Voice transcribed]: {text}")
        await _run_claude_handler(update, context, text)
    except RuntimeError as exc:
        log.error("Voice transcription failed: %s", exc)
        await update.message.reply_text(f"Could not transcribe voice message: {exc}")
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


@restricted
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if _check_rate_limit():
        await update.message.reply_text("Rate limit exceeded. Try again shortly.")
        return
    await _run_claude_handler(update, context, update.message.text)


@restricted
async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if _check_rate_limit():
        await update.message.reply_text("Rate limit exceeded. Try again shortly.")
        return
    caption = update.message.caption or "Describe and analyze this image."
    photo = update.message.photo[-1]
    file = await context.bot.get_file(photo.file_id)
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".jpg", dir=tempfile.gettempdir())
    tmp_path = tmp.name
    tmp.close()
    await file.download_to_drive(tmp_path)
    log.info("Photo saved to %s (%d bytes)", tmp_path, os.path.getsize(tmp_path))
    try:
        await _run_claude_handler(update, context,
                                  f"Read and analyze the image at {tmp_path}. User says: {caption}")
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


@restricted
async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if _check_rate_limit():
        await update.message.reply_text("Rate limit exceeded. Try again shortly.")
        return
    doc = update.message.document
    file_name = doc.file_name or "file"
    suffix = Path(file_name).suffix or ""
    caption = update.message.caption or f"Read and analyze this file ({file_name})."
    file = await context.bot.get_file(doc.file_id)
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix, dir=tempfile.gettempdir())
    tmp_path = tmp.name
    tmp.close()
    await file.download_to_drive(tmp_path)
    log.info("Document saved to %s (%d bytes, name=%s)", tmp_path, os.path.getsize(tmp_path), file_name)
    try:
        await _run_claude_handler(update, context,
                                  f"Read and analyze the file at {tmp_path} (original name: {file_name}). User says: {caption}")
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data:
        return
    if query.from_user.id != ALLOWED_USER_ID:
        await query.answer("Access denied.")
        return
    data = query.data
    log.info("Callback received: %s", data)
    parts = data.split(":", 2)
    if len(parts) != 3:
        await query.answer()
        return
    prefix, raw_id, value = parts
    request_id = _resolve_request_id(raw_id)
    future = _pending_responses.get(request_id)
    if future and not future.done():
        future.get_loop().call_soon_threadsafe(future.set_result, value)
        await query.answer()
        if prefix == "ask":
            await query.edit_message_text(f"✅ You chose: {value}")
        elif prefix == "perm":
            await query.edit_message_text("✅ Allowed" if value == "allow" else "❌ Denied")
    else:
        await query.answer("Request timed out", show_alert=True)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass


@restricted
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"Claude Code Bridge\nWorking dir: {_working_dir}\n\n"
        "/clear - new session\n/cd <path> - change dir\n"
        "/status - config\n/lock - disable\n/unlock <pin> - enable")


@restricted
async def cmd_clear(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _claude_proc, _claude_session_id
    # Force-kill without waiting for the lock, so /clear works even when stuck
    proc = _claude_proc
    if proc is not None:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        _claude_proc = None
        _claude_session_id = None
    await update.message.reply_text("Session cleared (Claude process killed).")


@restricted
async def cmd_cd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _working_dir
    if not context.args:
        await update.message.reply_text(f"Current dir: {_working_dir}")
        return
    new = Path(" ".join(context.args)).expanduser().resolve()
    if not new.is_dir():
        await update.message.reply_text(f"Not a directory: {new}")
        return
    try:
        new.relative_to(ALLOWED_BASE_DIR)
    except ValueError:
        await update.message.reply_text(f"Denied: path must be under {ALLOWED_BASE_DIR}")
        return
    _working_dir = str(new)
    async with _claude_proc_lock:
        await _kill_claude()
    await update.message.reply_text(f"Working dir: {_working_dir}\n(session cleared)")


@restricted
async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    proc_status = "running" if _proc_alive(_claude_proc) else "stopped"
    sid = _claude_session_id or "none"
    await update.message.reply_text(
        f"Working dir: {_working_dir}\nClaude process: {proc_status}\n"
        f"Session: {sid}\n"
        f"Locked: {_locked}\nPending: {len(_pending_responses)}")


@restricted
async def cmd_lock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _locked
    _locked = True
    await update.message.reply_text("Bot locked.\n/unlock <pin> to re-enable.")


@restricted
async def cmd_unlock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _locked
    if context.args and context.args[0] == UNLOCK_PIN:
        _locked = False
        await update.message.reply_text("Bot unlocked.")
    else:
        await update.message.reply_text("Wrong PIN.")


async def _notify_startup(bot) -> None:
    try:
        await bot.send_message(chat_id=ALLOWED_USER_ID, text="Sorry, I just woke up again...")
    except Exception as exc:
        log.warning("Failed to send wake-up message: %s", exc)


def _notify_shutdown_sync() -> None:
    """Send shutdown message synchronously — works even during signal handling."""
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        data = json.dumps({"chat_id": ALLOWED_USER_ID, "text": "I feel tired..."}).encode()
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=5)
    except Exception:
        pass


def _build_telegram_app():
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).concurrent_updates(True).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("clear", cmd_clear))
    app.add_handler(CommandHandler("cd", cmd_cd))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("lock", cmd_lock))
    app.add_handler(CommandHandler("unlock", cmd_unlock))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(MessageHandler(filters.VOICE, handle_voice))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.add_handler(CallbackQueryHandler(handle_callback))
    return app


def _run_bot_in_thread(app):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    async def _poll():
        async with app:
            await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
            await app.start()
            await _notify_startup(app.bot)
            stop_event = asyncio.Event()
            try:
                loop.add_signal_handler(signal.SIGTERM, stop_event.set)
                loop.add_signal_handler(signal.SIGINT, stop_event.set)
            except (RuntimeError, NotImplementedError):
                pass
            app._stop_event = stop_event
            app._stop_loop = loop
            await stop_event.wait()
            await app.updater.stop()
            await app.stop()
            await app.shutdown()

    loop.run_until_complete(_poll())


def _manage_pid_file():
    """Kill previous instance via PID file, then write our own PID."""
    PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    if PID_FILE.exists():
        try:
            old_pid = int(PID_FILE.read_text())
            if old_pid != os.getpid():
                os.kill(old_pid, signal.SIGTERM)
                log.warning("Killed previous instance (PID %d)", old_pid)
        except (ProcessLookupError, ValueError, OSError):
            pass
    PID_FILE.write_text(str(os.getpid()))


def _handle_sigterm(signum, frame):
    _notify_shutdown_sync()
    PID_FILE.unlink(missing_ok=True)
    os._exit(0)


def main():
    _manage_pid_file()
    atexit.register(_notify_shutdown_sync)
    signal.signal(signal.SIGTERM, _handle_sigterm)
    app = _build_telegram_app()
    log.info("Bot starting (polling) - working dir: %s", _working_dir)
    if not os.environ.get("UNLOCK_PIN"):
        log.info("Generated unlock PIN: %s", UNLOCK_PIN)
    use_menubar = rumps is not None and os.environ.get("NO_MENUBAR") != "1"

    if not use_menubar:
        async def _run_headless():
            async with app:
                await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
                await app.start()
                await _notify_startup(app.bot)
                stop_event = asyncio.Event()
                loop = asyncio.get_running_loop()
                for sig in (signal.SIGTERM, signal.SIGINT):
                    loop.add_signal_handler(sig, stop_event.set)
                await stop_event.wait()
                await _notify_shutdown(app.bot)
                await app.updater.stop()
                await app.stop()
                await app.shutdown()
        asyncio.run(_run_headless())
        return

    global _menu_bar_app
    _bot_app = [app]

    class ClaudeBridgeMenuBar(rumps.App):
        def __init__(self):
            super().__init__("✅ Idle", quit_button=None)
            self._status_item = rumps.MenuItem("Bot: starting...")
            self.menu = [
                self._status_item,
                rumps.MenuItem("Restart Bot", callback=self._restart),
                rumps.MenuItem("Stop Bot", callback=self._stop),
                rumps.MenuItem("Quit", callback=self._quit),
            ]
            self._thread = None
            self.timer = rumps.Timer(self._check_status, 2)
            self.timer.start()

        def _check_status(self, _):
            with _active_requests_lock:
                active = _active_requests
            if active > 0:
                self.title = f"🔄 ({active})"
                self._status_item.title = "Bot: processing..."
            elif self._thread and self._thread.is_alive():
                self.title = "✅ Idle"
                self._status_item.title = f"Bot: running (PID {os.getpid()})"
            else:
                self.title = "⏹ Stopped"
                self._status_item.title = "Bot: stopped"

        def _stop(self, _):
            if self._thread and self._thread.is_alive():
                cur_app = _bot_app[0]
                stop_ev = getattr(cur_app, "_stop_event", None)
                stop_loop = getattr(cur_app, "_stop_loop", None)
                if stop_ev and stop_loop:
                    stop_loop.call_soon_threadsafe(stop_ev.set)
                self._thread.join(timeout=5)
                self.title = "⏹ Stopped"
                rumps.notification("Claude Bridge", "", "Bot stopped")

        def _restart(self, _):
            self._stop(None)
            _bot_app[0] = _build_telegram_app()
            self._thread = threading.Thread(target=_run_bot_in_thread, args=(_bot_app[0],), daemon=True)
            self._thread.start()
            self.title = "✅ Idle"
            rumps.notification("Claude Bridge", "", "Bot restarted")

        def _quit(self, _):
            self._stop(None)
            PID_FILE.unlink(missing_ok=True)
            rumps.quit_application()
            os.kill(os.getpid(), signal.SIGTERM)

    bot_thread = threading.Thread(target=_run_bot_in_thread, args=(app,), daemon=True)
    bot_thread.start()
    try:
        mb = ClaudeBridgeMenuBar()
        mb._thread = bot_thread
        _menu_bar_app = mb
        mb.run()
    except Exception as exc:
        log.warning("Menu bar crashed: %s — falling back to headless", exc)
        bot_thread.join()


if __name__ == "__main__":
    main()
