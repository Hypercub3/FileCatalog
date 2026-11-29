"""Advisory OS .scan.lock preventing concurrent scans without blocking UI reads."""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


class ScanLockError(RuntimeError):
    """Raised when .scan.lock cannot be acquired within timeout."""


class ScanLock:
    """Context manager acquiring an OS-level advisory lock on <catalog_dir>/.scan.lock."""

    def __init__(self, catalog_dir: str | Path, timeout_seconds: float = 0.0) -> None:
        self.catalog_dir = Path(catalog_dir)
        self.lock_path = self.catalog_dir / ".scan.lock"
        self.timeout_seconds = max(0.0, float(timeout_seconds))
        self._fh: Optional[object] = None

    def acquire(self) -> None:
        self.catalog_dir.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout_seconds

        # Open with r+b or create without truncating an existing locked file
        while True:
            fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, 0o600)
            fh = os.fdopen(fd, "r+b")
            try:
                self._try_lock_file(fh)
            except OSError:
                fh.close()
                if time.monotonic() >= deadline:
                    raise ScanLockError(
                        f"Another scan is already running for catalog: {self.catalog_dir}"
                    )
                time.sleep(0.1)
                continue

            # Write diagnostic metadata after byte 0 (keep lock anchored at byte 0)
            try:
                info = json.dumps(
                    {
                        "pid": os.getpid(),
                        "acquired_utc": datetime.now(timezone.utc).isoformat(),
                    }
                ).encode("utf-8")
                fh.seek(1)
                fh.truncate(1)
                fh.write(info)
                fh.flush()
            except OSError:
                pass
            self._fh = fh
            return

    def release(self) -> None:
        fh = self._fh
        self._fh = None
        if fh is None:
            return
        try:
            self._unlock_file(fh)
        except OSError:
            pass
        finally:
            try:
                fh.close()
            except OSError:
                pass

    def _try_lock_file(self, fh) -> None:
        if sys.platform == "win32":
            fh.seek(0)
            # Ensure at least 1 byte exists for msvcrt byte-range locking
            if os.fstat(fh.fileno()).st_size == 0:
                fh.write(b" ")
                fh.flush()
                fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock_file(self, fh) -> None:
        if sys.platform == "win32":
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def __enter__(self) -> "ScanLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
