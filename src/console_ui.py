"""Serve the local-only Slack-style AI Salon console HTML."""

from pathlib import Path

CONSOLE_PATH = Path(__file__).with_name("console.html")


def load_console_html():
    return CONSOLE_PATH.read_text(encoding="utf-8")


CONSOLE_HTML = load_console_html()
