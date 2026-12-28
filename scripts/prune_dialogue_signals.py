"""Compatibility entry point for scripts.maintenance.prune_dialogue_signals."""

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.maintenance.prune_dialogue_signals import prune as prune, main

if __name__ == "__main__":
    raise SystemExit(main())
