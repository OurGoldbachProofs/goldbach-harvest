#!/usr/bin/env python3
"""Entry point used by action.yml and direct invocations."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from goldbach_harvest.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
