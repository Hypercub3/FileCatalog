"""Top-level entry point for FileCatalog (PyInstaller & CLI)."""

from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path

# Allow running `python main.py` / `pythonw main.py` directly from repo root
_SRC_DIR = Path(__file__).resolve().parent / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

_WINDOWLESS = sys.stdout is None or sys.stderr is None
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _report_windowless_crash(exc_text: str) -> None:
    log_dir = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "FileCatalog"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / "startup-error.log").open("a", encoding="utf-8") as fh:
            fh.write(exc_text + "\n")
    except OSError:
        pass
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(
                None, exc_text, "FileCatalog failed to start", 0x10
            )
        except Exception:
            pass


from filecatalog.cli import main

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        if _WINDOWLESS:
            _report_windowless_crash(traceback.format_exc())
            raise SystemExit(1)
        raise
