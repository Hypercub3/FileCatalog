"""Deterministic filesystem walker with fast-path vs deep SHA-256, stability checks, and lock isolation."""

from __future__ import annotations

import hashlib
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from filecatalog.db.repository import EntryRecord
from filecatalog.paths import (
    extract_extension,
    fold_rel_path_key,
    get_ntfs_file_id,
    is_descendant_or_equal,
    is_reparse_or_symlink,
    is_safe_within_root,
    normalize_abs_path,
    to_fs_path,
    validate_rel_path,
)
from filecatalog.scanner.rules import ScanRules

HASH_CHUNK_BYTES = 256 * 1024
LOCK_WINERRORS = {5, 32, 33}  # ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION


class ScanCancelled(Exception):
    """Raised when a scan is cancelled via cancellation token."""


@dataclass
class ObservedFile:
    source_id: str
    abs_path: Path
    rel_path_display: str
    rel_path_key: str
    extension: str
    size_bytes: int
    mtime_ns: int
    ntfs_volume_serial: Optional[int]
    ntfs_file_id: Optional[int]
    sha256: Optional[str] = None
    fast_path_hit: bool = False
    locked: bool = False
    unstable: bool = False
    warning: Optional[str] = None


@dataclass
class WalkResult:
    source_id: str
    root_path: Path
    observed: dict[str, ObservedFile] = field(default_factory=dict)  # rel_path_key -> ObservedFile
    visited_keys: set[str] = field(default_factory=set)
    warnings: list[str] = field(default_factory=list)
    fatal_errors: list[str] = field(default_factory=list)
    completed_cleanly: bool = True
    cancelled: bool = False


def _is_lock_error(exc: OSError) -> bool:
    if isinstance(exc, PermissionError):
        return True
    winerr = getattr(exc, "winerror", None)
    if winerr in LOCK_WINERRORS:
        return True
    return False


def hash_file_streaming(
    abs_path: Path,
    *,
    cancel_event: Optional[threading.Event] = None,
) -> tuple[str, int, int]:
    """Stream file into SHA-256 while checking cancellation and stability.

    Returns (sha256_hex, size_bytes, mtime_ns).
    Raises ValueError('unstable') if size_bytes or mtime_ns changed during hashing.
    Raises PermissionError / OSError on locked or unreadable files.
    """
    fs_p = to_fs_path(abs_path)
    st_before = os.stat(fs_p)
    hasher = hashlib.sha256()

    with open(fs_p, "rb") as fh:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise ScanCancelled("Scan cancelled while hashing.")
            chunk = fh.read(HASH_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)

    st_after = os.stat(fs_p)
    if st_before.st_size != st_after.st_size or st_before.st_mtime_ns != st_after.st_mtime_ns:
        raise ValueError("unstable")

    return hasher.hexdigest(), int(st_after.st_size), int(st_after.st_mtime_ns)


def inspect_single_file(
    source_id: str,
    root_path: Path,
    abs_path: Path,
    rel_path_display: str,
    *,
    existing: Optional[EntryRecord] = None,
    deep: bool = False,
    cancel_event: Optional[threading.Event] = None,
) -> ObservedFile:
    """Inspect one file using fast-path metadata check or deep SHA-256 streaming."""
    if cancel_event is not None and cancel_event.is_set():
        raise ScanCancelled("Scan cancelled.")

    rel_display = validate_rel_path(rel_path_display)
    rel_key = fold_rel_path_key(rel_display)
    ext = extract_extension(rel_display)
    fs_p = to_fs_path(abs_path)

    try:
        st = os.lstat(fs_p)
    except OSError as exc:
        if _is_lock_error(exc):
            return ObservedFile(
                source_id=source_id,
                abs_path=abs_path,
                rel_path_display=rel_display,
                rel_path_key=rel_key,
                extension=ext,
                size_bytes=existing.size_bytes if existing and existing.size_bytes is not None else 0,
                mtime_ns=existing.mtime_ns if existing and existing.mtime_ns is not None else 0,
                ntfs_volume_serial=existing.ntfs_volume_serial if existing else None,
                ntfs_file_id=existing.ntfs_file_id if existing else None,
                sha256=existing.sha256 if existing else None,
                locked=True,
                warning=f"File locked or inaccessible: {exc}",
            )
        raise

    size_bytes = int(st.st_size)
    mtime_ns = int(st.st_mtime_ns)
    ntfs = get_ntfs_file_id(abs_path)

    can_fast_path = (
        not deep
        and existing is not None
        and existing.status == "present"
        and bool(existing.sha256)
        and existing.size_bytes == size_bytes
        and existing.mtime_ns == mtime_ns
        and (
            ntfs.file_id is None
            or existing.ntfs_file_id is None
            or (
                existing.ntfs_volume_serial == ntfs.volume_serial
                and existing.ntfs_file_id == ntfs.file_id
            )
        )
    )

    if can_fast_path and existing is not None:
        return ObservedFile(
            source_id=source_id,
            abs_path=abs_path,
            rel_path_display=rel_display,
            rel_path_key=rel_key,
            extension=ext,
            size_bytes=size_bytes,
            mtime_ns=mtime_ns,
            ntfs_volume_serial=ntfs.volume_serial if ntfs.volume_serial is not None else existing.ntfs_volume_serial,
            ntfs_file_id=ntfs.file_id if ntfs.file_id is not None else existing.ntfs_file_id,
            sha256=existing.sha256,
            fast_path_hit=True,
        )

    try:
        sha256_hex, stable_size, stable_mtime = hash_file_streaming(
            abs_path, cancel_event=cancel_event
        )
    except ValueError as exc:
        if str(exc) == "unstable":
            return ObservedFile(
                source_id=source_id,
                abs_path=abs_path,
                rel_path_display=rel_display,
                rel_path_key=rel_key,
                extension=ext,
                size_bytes=size_bytes,
                mtime_ns=mtime_ns,
                ntfs_volume_serial=ntfs.volume_serial,
                ntfs_file_id=ntfs.file_id,
                sha256=existing.sha256 if existing else None,
                unstable=True,
                warning="File modified during scan; skipped until stable.",
            )
        raise
    except OSError as exc:
        if _is_lock_error(exc):
            return ObservedFile(
                source_id=source_id,
                abs_path=abs_path,
                rel_path_display=rel_display,
                rel_path_key=rel_key,
                extension=ext,
                size_bytes=size_bytes,
                mtime_ns=mtime_ns,
                ntfs_volume_serial=ntfs.volume_serial,
                ntfs_file_id=ntfs.file_id,
                sha256=existing.sha256 if existing else None,
                locked=True,
                warning=f"File locked by another process: {exc}",
            )
        raise

    return ObservedFile(
        source_id=source_id,
        abs_path=abs_path,
        rel_path_display=rel_display,
        rel_path_key=rel_key,
        extension=ext,
        size_bytes=stable_size,
        mtime_ns=stable_mtime,
        ntfs_volume_serial=ntfs.volume_serial,
        ntfs_file_id=ntfs.file_id,
        sha256=sha256_hex,
        fast_path_hit=False,
    )


def walk_source(
    source_id: str,
    root_path: Path,
    catalog_dir: Path,
    rules: ScanRules,
    existing_by_key: dict[str, EntryRecord],
    *,
    deep: bool = False,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[str, int], None]] = None,
) -> WalkResult:
    """Deterministically traverse one source root, honoring rules and Windows path safety."""
    root_abs = normalize_abs_path(root_path)
    cat_abs = normalize_abs_path(catalog_dir)
    result = WalkResult(source_id=source_id, root_path=root_abs)

    if not os.path.isdir(to_fs_path(root_abs)):
        result.completed_cleanly = False
        result.fatal_errors.append(f"Source root is unavailable: {root_abs}")
        return result

    if is_reparse_or_symlink(root_abs):
        result.completed_cleanly = False
        result.fatal_errors.append(f"Source root is a symlink/junction and cannot be scanned: {root_abs}")
        return result

    # Stack of (abs_dir_path, rel_dir_prefix)
    stack: list[tuple[Path, str]] = [(root_abs, "")]
    scanned_count = 0

    try:
        while stack:
            if cancel_event is not None and cancel_event.is_set():
                raise ScanCancelled("Scan cancelled between directories.")

            cur_dir, rel_prefix = stack.pop()

            try:
                with os.scandir(to_fs_path(cur_dir)) as it:
                    entries = list(it)
            except OSError as exc:
                result.completed_cleanly = False
                msg = f"Failed to list directory {cur_dir}: {exc}"
                result.fatal_errors.append(msg)
                result.warnings.append(msg)
                continue

            # Deterministic sort: case-folded name, then exact name
            entries.sort(key=lambda de: (de.name.casefold(), de.name))

            subdirs: list[tuple[Path, str]] = []
            files: list[os.DirEntry] = []

            for de in entries:
                child_abs = cur_dir / de.name
                rel_child = f"{rel_prefix}/{de.name}" if rel_prefix else de.name

                # Always exclude the catalog output directory subtree
                if is_descendant_or_equal(child_abs, cat_abs):
                    continue

                # Skip symlinks, Windows junctions, and reparse points
                if is_reparse_or_symlink(child_abs):
                    continue

                try:
                    is_dir = de.is_dir(follow_symlinks=False)
                    is_file = de.is_file(follow_symlinks=False)
                except OSError as exc:
                    result.warnings.append(f"Could not inspect {rel_child}: {exc}")
                    continue

                if is_dir:
                    if not rules.recursive:
                        continue
                    if rules.is_dir_excluded(de.name, rel_child):
                        continue
                    if not is_safe_within_root(child_abs, root_abs):
                        continue
                    subdirs.append((child_abs, rel_child))
                elif is_file:
                    files.append(de)

            # Process files in sorted order
            for de in files:
                if cancel_event is not None and cancel_event.is_set():
                    raise ScanCancelled("Scan cancelled during directory scan.")

                child_abs = cur_dir / de.name
                rel_child = f"{rel_prefix}/{de.name}" if rel_prefix else de.name

                try:
                    rel_display = validate_rel_path(rel_child)
                except ValueError as exc:
                    result.warnings.append(f"Skipped invalid path {rel_child!r}: {exc}")
                    continue

                if not rules.is_file_included(rel_display):
                    continue

                if not is_safe_within_root(child_abs, root_abs):
                    result.warnings.append(f"Skipped path outside root: {rel_display}")
                    continue

                rel_key = fold_rel_path_key(rel_display)
                existing = existing_by_key.get(rel_key)
                result.visited_keys.add(rel_key)

                try:
                    obs = inspect_single_file(
                        source_id=source_id,
                        root_path=root_abs,
                        abs_path=child_abs,
                        rel_path_display=rel_display,
                        existing=existing,
                        deep=deep,
                        cancel_event=cancel_event,
                    )
                except ScanCancelled:
                    raise
                except OSError as exc:
                    result.warnings.append(f"Error reading {rel_display}: {exc}")
                    continue

                if obs.warning:
                    result.warnings.append(f"{rel_display}: {obs.warning}")

                result.observed[rel_key] = obs
                scanned_count += 1
                if progress_cb is not None:
                    progress_cb(rel_display, scanned_count)

            # Push subdirs in reverse so DFS pops them in deterministic sorted order
            for subdir in reversed(subdirs):
                stack.append(subdir)

    except ScanCancelled:
        result.cancelled = True
        result.completed_cleanly = False

    return result
