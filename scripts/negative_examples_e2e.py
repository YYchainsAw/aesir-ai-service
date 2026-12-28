"""Compatibility entry point for scripts.verification.negative_examples_e2e."""

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.verification.negative_examples_e2e import main

if __name__ == "__main__":
    raise SystemExit(main())
