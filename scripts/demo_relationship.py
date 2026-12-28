"""Compatibility entry point for scripts.dev.demo_relationship."""

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.dev.demo_relationship import demo_stages as demo_stages, demo_events as demo_events, cli

if __name__ == "__main__":
    raise SystemExit(cli())
