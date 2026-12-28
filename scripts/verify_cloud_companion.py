"""Compatibility entry point for scripts.verification.verify_cloud_companion."""

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.verification.verify_cloud_companion import (
    free_port as free_port,
    http as http,
    sample as sample,
    summary as summary,
    remote as remote,
    main,
)

if __name__ == "__main__":
    raise SystemExit(main())
