# Telegram Claude Code Bridge

**Experimental** This project is a work in progress and not production-ready. It has only been tested with [Claude Code](https://docs.anthropic.com/en/docs/claude-code) on macOS.

Chat with Claude Code from your phone via Telegram while it runs locally on your Mac.

Built with security and safety in mind unlike [OpenClaw](https://github.com/openclaw/openclaw), this bridge enforces single-user access, requires explicit permission approval for tool use, supports remote lock/unlock, rate limiting, and directory sandboxing.

## Features

- Send text, voice messages, photos, and documents to Claude Code from Telegram
- Interactive permission prompts forwarded as Telegram buttons (allow/deny)
- Claude's `AskUserQuestion` tool routed to Telegram as inline buttons
- Lock/unlock the bot remotely with a PIN
- Optional macOS menu bar status icon
- Persistent Claude Code session across messages

## Setup

### 1. Create a Telegram Bot

1. Open Telegram on your phone
2. Search for **@BotFather** and start a chat
3. Send `/newbot`
4. Pick a display name (e.g. "Claude Code Bridge")
5. Pick a username ending in `bot` (e.g. `my_claude_code_bot`)
6. BotFather replies with your **bot token** — copy it

### 2. Find Your Telegram User ID

1. Search for **@userinfobot** on Telegram
2. Send it any message
3. It replies with your numeric user ID (e.g. `123456789`)

### 3. Install

```bash
cd ~/telegram-claude-bridge
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Edit `.env` and fill in your bot token and user ID:
```
TELEGRAM_BOT_TOKEN=123456:ABC-DEF...
ALLOWED_USER_ID=123456789
```

### 4. Run

```bash
cd ~/telegram-claude-bridge
source .venv/bin/activate
python bot.py
```

To skip permission prompts (Claude auto-approves all tool use):

```bash
python bot.py --dangerously-skip-permissions
```

Open Telegram, find your bot, and send a message.

## Commands

| Command | Description |
|---------|-------------|
| `/start` | Show help and current config |
| `/clear` | Start a fresh conversation (kills Claude process) |
| `/cd <path>` | Change Claude's working directory |
| `/status` | Show working dir, session, lock state |
| `/lock` | Disable the bot (ignores all messages) |
| `/unlock <pin>` | Re-enable the bot with your PIN |

## Config (`.env`)

| Variable | Default | Description |
|----------|---------|-------------|
| `TELEGRAM_BOT_TOKEN` | *(required)* | Token from @BotFather |
| `ALLOWED_USER_ID` | *(required)* | Your Telegram user ID |
| `CLAUDE_WORKING_DIR` | `~` | Directory Claude operates in |
| `CLAUDE_CLI_PATH` | `claude` | Path to the `claude` binary |
| `UNLOCK_PIN` | *(auto-generated)* | PIN for `/unlock` (logged on startup if not set) |
| `ALLOWED_BASE_DIR` | `~` | Restricts `/cd` to paths under this directory |

## Run in Background

### Option A: tmux

```bash
tmux new-session -d -s claude-bridge \
  'cd ~/telegram-claude-bridge && source .venv/bin/activate && python bot.py'
```

Reattach: `tmux attach -t claude-bridge`

### Option B: launchd (auto-start on login)

Create `~/Library/LaunchAgents/com.user.telegram-claude-bridge.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.user.telegram-claude-bridge</string>
    <key>ProgramArguments</key>
    <array>
        <string>/path/to/telegram-claude-bridge/.venv/bin/python</string>
        <string>/path/to/telegram-claude-bridge/bot.py</string>
    </array>
    <key>WorkingDirectory</key>
    <string>/path/to/telegram-claude-bridge</string>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>/tmp/telegram-claude-bridge.log</string>
    <key>StandardErrorPath</key>
    <string>/tmp/telegram-claude-bridge.log</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    </dict>
</dict>
</plist>
```

Load it:
```bash
launchctl load ~/Library/LaunchAgents/com.user.telegram-claude-bridge.plist
```

## Requirements

- macOS (tested on macOS Sequoia)
- `claude` CLI installed and authenticated
- Python 3.10+

## License

Feel free to use this code for your own projects.

## Author

Brian Moser — [brian-moser.de](http://brian-moser.de) | [brian-moser.github.io](https://brian-moser.github.io)
