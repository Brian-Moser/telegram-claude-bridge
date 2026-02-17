#!/usr/bin/env python3
"""Standalone macOS menu bar icon.

Monitors the bot.py process and shows status in the menu bar.
Run this separately: python menubar.py
"""

import os
import subprocess
import signal
import sys

import rumps


BOT_SCRIPT = os.path.join(os.path.dirname(__file__), "bot.py")
VENV_PYTHON = os.path.join(os.path.dirname(__file__), ".venv", "bin", "python")


class ClaudeBridgeMenuBar(rumps.App):
    def __init__(self):
        super().__init__(
            "Claude Bridge",
            quit_button=None,
        )
        self.bot_process = None
        self._start_bot()
        self.menu = [
            rumps.MenuItem("Bot: checking..."),
            None,
            rumps.MenuItem("Restart Bot", callback=self.restart_bot),
            rumps.MenuItem("Stop Bot", callback=self.stop_bot),
            None,
            rumps.MenuItem("Quit", callback=self.quit_app),
        ]
        # Timer to check bot health every 5 seconds
        self.timer = rumps.Timer(self._check_bot, 5)
        self.timer.start()

    def _start_bot(self):
        """Start the bot as a subprocess."""
        env = os.environ.copy()
        env["NO_MENUBAR"] = "1"
        self.bot_process = subprocess.Popen(
            [VENV_PYTHON, BOT_SCRIPT],
            cwd=os.path.dirname(__file__),
            env=env,
            stdout=open(os.path.join(os.path.dirname(__file__), "bot.log"), "a"),
            stderr=subprocess.STDOUT,
        )
        self.title = "Running"

    def _check_bot(self, _):
        """Periodically check if the bot process is alive."""
        if self.bot_process and self.bot_process.poll() is None:
            self.title = "Running"
            self.menu["Bot: checking..."].title = f"Bot: running (PID {self.bot_process.pid})"
        else:
            self.title = "Stopped"
            self.menu["Bot: checking..."].title = "Bot: stopped"

    def restart_bot(self, _):
        """Restart the bot."""
        self._stop_bot_process()
        self._start_bot()
        rumps.notification("Claude Bridge", "", "Bot restarted")

    def stop_bot(self, _):
        """Stop the bot."""
        self._stop_bot_process()
        self.title = "Stopped"
        rumps.notification("Claude Bridge", "", "Bot stopped")

    def _stop_bot_process(self):
        if self.bot_process and self.bot_process.poll() is None:
            self.bot_process.terminate()
            try:
                self.bot_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.bot_process.kill()
            self.bot_process = None

    def quit_app(self, _):
        self._stop_bot_process()
        rumps.quit_application()


if __name__ == "__main__":
    app = ClaudeBridgeMenuBar()
    app.run()
