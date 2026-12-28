"""Compatibility entry point for scripts.verification.verify_sql_recovery."""

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.verification.verify_sql_recovery import (
    port as port,
    local_process as local_process,
    ready as ready,
    databases as databases,
    restore_to_empty as restore_to_empty,
    http as http,
    service as service,
    exercise as exercise,
    validate_bridge as validate_bridge,
    exercise_bridge as exercise_bridge,
    main,
)

if __name__ == "__main__":
    raise SystemExit(main())
