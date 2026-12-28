"""Compatibility entry point for scripts.dev.chat_console."""

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.dev.chat_console import main as main, cli

if __name__ == "__main__":
    raise SystemExit(cli())
