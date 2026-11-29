"""Top-level entry point for FileCatalog (PyInstaller & CLI)."""

from __future__ import annotations

import sys
from pathlib import Path

# Allow running `python main.py` directly from repo root without editable install
_SRC_DIR = Path(__file__).resolve().parent / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from filecatalog.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
