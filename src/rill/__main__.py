"""Allow running `python -m rill ...` directly."""
from __future__ import annotations

import sys

from rill.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
