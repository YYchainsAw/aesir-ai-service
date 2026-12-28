"""Compatibility entry point for scripts.evaluation.evaluate_memory_relevance."""

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.evaluation.evaluate_memory_relevance import (
    answer_correct as answer_correct,
    rescore as rescore,
    compare as compare,
    main,
)

if __name__ == "__main__":
    raise SystemExit(main())
