#!/usr/bin/env python3
"""Entry point used by action.yml and direct invocations."""

import os
import sys

if sys.version_info < (3, 11):
    sys.stderr.write(
        f"goldbach-harvest needs Python 3.11+ (tomllib); found {sys.version.split()[0]}. "
        "Use python3.11+ or the GitHub Actions workflow.\n"
    )
    raise SystemExit(1)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from goldbach_harvest.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
