"""Frozen-build entrypoint for PyInstaller (avoids relative-import errors on __main__.py)."""

from __future__ import annotations

import multiprocessing
import sys

from screenpeek.__main__ import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
