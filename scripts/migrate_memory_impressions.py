"""Compatibility entry point for scripts.migration.migrate_memory_impressions."""

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.migration.migrate_memory_impressions import main as main, cli

if __name__ == "__main__":
    raise SystemExit(cli())
