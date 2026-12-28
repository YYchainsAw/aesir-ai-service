"""Compatibility entry point for scripts.evaluation.evaluate_memory_retrieval_live."""

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.evaluation.evaluate_memory_retrieval_live import (
    Store as Store,
    select_entries as select_entries,
    evaluate as evaluate,
    main,
)

if __name__ == "__main__":
    raise SystemExit(main())
