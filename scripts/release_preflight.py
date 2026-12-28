"""Compatibility entry point for scripts.deployment.release_preflight."""

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.deployment.release_preflight import Check as Check, run_preflight as run_preflight, main

if __name__ == "__main__":
    raise SystemExit(main())
