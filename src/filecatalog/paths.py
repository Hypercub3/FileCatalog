"""Windows path hygiene, extended-length paths, NTFS File ID, and symlink/junction guards."""

from __future__ import annotations

import ctypes
import os
import re
import stat
import sys
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF

GENERIC_READ = 0x80000000
FILE_READ_ATTRIBUTES = 0x0080
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_DELETE = 0x00000004
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class _FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", wintypes.DWORD),
        ("ftCreationTime", _FILETIME),
        ("ftLastAccessTime", _FILETIME),
        ("ftLastWriteTime", _FILETIME),
        ("dwVolumeSerialNumber", wintypes.DWORD),
        ("nFileSizeHigh", wintypes.DWORD),
        ("nFileSizeLow", wintypes.DWORD),
        ("nNumberOfLinks", wintypes.DWORD),
        ("nFileIndexHigh", wintypes.DWORD),
        ("nFileIndexLow", wintypes.DWORD),
    ]


if sys.platform == "win32":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _CreateFileW = _kernel32.CreateFileW
    _CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _CreateFileW.restype = wintypes.HANDLE

    _GetFileInformationByHandle = _kernel32.GetFileInformationByHandle
    _GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION),
    ]
    _GetFileInformationByHandle.restype = wintypes.BOOL

    _CloseHandle = _kernel32.CloseHandle
    _CloseHandle.argtypes = [wintypes.HANDLE]
    _CloseHandle.restype = wintypes.BOOL

    _GetFileAttributesW = _kernel32.GetFileAttributesW
    _GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    _GetFileAttributesW.restype = wintypes.DWORD
else:
    _kernel32 = None


@dataclass(frozen=True)
class NtfsFileId:
    volume_serial: Optional[int]
    file_id: Optional[int]


def strip_extended_prefix(path: str | Path) -> str:
    """Remove Windows \\\\?\\ or \\\\?\\UNC\\ prefix for clean UI/HTML display."""
    s = str(path)
    if s.startswith("\\\\?\\UNC\\"):
        return "\\\\" + s[8:]
    if s.startswith("\\\\?\\"):
        return s[4:]
    return s


def to_fs_path(path: str | Path) -> str:
    """Convert an absolute Windows path to extended-length \\\\?\\ form for FS ops."""
    s = str(path)
    if sys.platform != "win32":
        return s
    if s.startswith("\\\\?\\"):
        return s
    abs_s = os.path.abspath(s)
    if abs_s.startswith("\\\\?\\"):
        return abs_s
    if abs_s.startswith("\\\\"):
        # UNC path \\server\share\... -> \\?\UNC\server\share\...
        return "\\\\?\\UNC\\" + abs_s[2:]
    return "\\\\?\\" + abs_s


def normalize_abs_path(path: str | Path) -> Path:
    """Normalize an absolute path without following symlinks and without \\\\?\\ prefix."""
    cleaned = strip_extended_prefix(path)
    return Path(os.path.abspath(cleaned))


def norm_case_path(path: str | Path) -> str:
    """Canonical case-folded absolute path string for Windows comparisons."""
    s = strip_extended_prefix(os.path.abspath(strip_extended_prefix(path)))
    s = os.path.normpath(s)
    return s.casefold() if sys.platform == "win32" else s


def paths_equal(a: str | Path, b: str | Path) -> bool:
    return norm_case_path(a) == norm_case_path(b)


def is_descendant_or_equal(child: str | Path, parent: str | Path) -> bool:
    """Return True if child is equal to or strictly inside parent."""
    c = norm_case_path(child)
    p = norm_case_path(parent)
    if c == p:
        return True
    sep = os.sep
    p_prefix = p if p.endswith(sep) else p + sep
    return c.startswith(p_prefix)


def paths_overlap(a: str | Path, b: str | Path) -> bool:
    """Return True if either path is equal to or an ancestor/descendant of the other."""
    return is_descendant_or_equal(a, b) or is_descendant_or_equal(b, a)


def catalog_contains_or_equals_source(catalog_dir: str | Path, source_root: str | Path) -> bool:
    """Return True if catalog_dir equals or contains source_root (forbidden)."""
    return is_descendant_or_equal(source_root, catalog_dir)


def validate_rel_path(rel_path: str) -> str:
    """Validate and normalize a catalog-relative display path (forward slashes).

    Rejects absolute paths, drive-qualified paths, empty segments, '.'/'..' traversal,
    NUL bytes, and colons.
    """
    if not isinstance(rel_path, str) or not rel_path:
        raise ValueError("Relative path must be a non-empty string.")
    if "\x00" in rel_path:
        raise ValueError("Relative path must not contain NUL bytes.")
    if ":" in rel_path:
        raise ValueError(f"Relative path must not contain colons: {rel_path!r}")
    if rel_path.startswith(("/", "\\")):
        raise ValueError(f"Relative path must not be absolute: {rel_path!r}")

    normalized = rel_path.replace("\\", "/")
    parts = normalized.split("/")
    for part in parts:
        if part == "" or part == "." or part == "..":
            raise ValueError(f"Invalid segment {part!r} in relative path: {rel_path!r}")
    return "/".join(parts)


def fold_rel_path_key(rel_path_display: str) -> str:
    """Validate and case-fold a relative display path for NTFS-aware uniqueness."""
    validated = validate_rel_path(rel_path_display)
    return validated.casefold()


_NATURAL_SPLIT_RE = re.compile(r"([0-9]+)")


def natural_sort_key(text: str) -> tuple[tuple[int, int | str, int], ...]:
    """Return a case-insensitive natural sort key (e.g. 'Page 2' before 'Page 10')."""
    parts = _NATURAL_SPLIT_RE.split(text.casefold())
    key: list[tuple[int, int | str, int]] = []
    for idx, part in enumerate(parts):
        if not part:
            continue
        if idx % 2 == 1:
            # Digits sort before text; shorter token breaks ties (e.g. '1' before '01').
            key.append((0, int(part), len(part)))
        else:
            key.append((1, part, 0))
    return tuple(key)


def natural_path_sort_key(rel_path: str) -> tuple[tuple[tuple[int, int | str, int], ...], ...]:
    """Segment-aware natural sort key for forward-slash relative paths."""
    return tuple(natural_sort_key(seg) for seg in rel_path.replace("\\", "/").split("/"))


def extract_extension(filename_or_rel_path: str) -> str:
    """Return lowercase file extension with leading dot, or '<none>' if none."""
    base = filename_or_rel_path.replace("\\", "/").rsplit("/", 1)[-1]
    # Dotfiles like '.gitignore' have no extension if there's no other dot
    if base.startswith(".") and base.count(".") == 1:
        return "<none>"
    dot = base.rfind(".")
    if dot <= 0 or dot == len(base) - 1:
        return "<none>"
    return base[dot:].lower()


def is_reparse_or_symlink(path: str | Path) -> bool:
    """Return True if path is a symlink, Windows junction, or any reparse point."""
    fs_p = to_fs_path(path)
    if sys.platform == "win32" and _kernel32 is not None:
        attrs = _GetFileAttributesW(fs_p)
        if attrs != INVALID_FILE_ATTRIBUTES:
            if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
                return True
    try:
        st = os.lstat(fs_p)
        if stat.S_ISLNK(st.st_mode):
            return True
        file_attrs = getattr(st, "st_file_attributes", 0)
        if file_attrs & FILE_ATTRIBUTE_REPARSE_POINT:
            return True
    except OSError:
        return False
    return False


def has_reparse_ancestor(path: str | Path, stop_at: str | Path) -> bool:
    """Check whether path or any directory between path and stop_at (inclusive of path, exclusive of stop_at) is a symlink/junction."""
    cur = normalize_abs_path(path)
    root = normalize_abs_path(stop_at)
    root_norm = norm_case_path(root)

    while True:
        cur_norm = norm_case_path(cur)
        if is_reparse_or_symlink(cur):
            return True
        if cur_norm == root_norm:
            break
        parent = cur.parent
        if norm_case_path(parent) == cur_norm:
            break
        cur = parent
    return False


def is_safe_within_root(target: str | Path, root: str | Path) -> bool:
    """Verify target is not a symlink/junction, has no symlinked ancestor inside root,
    and resolves inside root."""
    root_abs = normalize_abs_path(root)
    target_abs = normalize_abs_path(target)
    if not is_descendant_or_equal(target_abs, root_abs):
        return False
    if has_reparse_ancestor(target_abs, root_abs):
        return False
    try:
        resolved_root = Path(os.path.realpath(to_fs_path(root_abs)))
        resolved_target = Path(os.path.realpath(to_fs_path(target_abs)))
        return is_descendant_or_equal(
            strip_extended_prefix(resolved_target),
            strip_extended_prefix(resolved_root),
        )
    except OSError:
        return False


def get_ntfs_file_id(path: str | Path) -> NtfsFileId:
    """Read Windows volume serial number and 64-bit NTFS file index via GetFileInformationByHandle."""
    if sys.platform != "win32" or _kernel32 is None:
        return NtfsFileId(None, None)

    fs_p = to_fs_path(path)
    handle = _CreateFileW(
        fs_p,
        FILE_READ_ATTRIBUTES,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        None,
        OPEN_EXISTING,
        FILE_FLAG_BACKUP_SEMANTICS,
        None,
    )
    if handle == INVALID_HANDLE_VALUE or handle == 0:
        return NtfsFileId(None, None)
    try:
        info = _BY_HANDLE_FILE_INFORMATION()
        ok = _GetFileInformationByHandle(handle, ctypes.byref(info))
        if not ok:
            return NtfsFileId(None, None)
        vol = int(info.dwVolumeSerialNumber)
        fid = (int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow)
        if vol == 0 and fid == 0:
            return NtfsFileId(None, None)
        return NtfsFileId(vol, fid)
    finally:
        _CloseHandle(handle)


def compute_relative_root(source_root: str | Path, catalog_dir: str | Path) -> Optional[str]:
    """Compute a forward-slash relative path from catalog_dir to source_root if on the same drive/volume."""
    src = normalize_abs_path(source_root)
    cat = normalize_abs_path(catalog_dir)
    try:
        rel = os.path.relpath(str(src), str(cat))
        return rel.replace("\\", "/")
    except ValueError:
        # Different drives on Windows
        return None


def atomic_replace(src: str | Path, dst: str | Path, *, attempts: int = 8) -> None:
    """Windows-safe os.replace retrying transient sharing violations (Dropbox/OneDrive/AV)."""
    import time

    last_exc: Optional[OSError] = None
    for i in range(max(1, attempts)):
        try:
            os.replace(str(src), str(dst))
            return
        except OSError as exc:
            winerr = getattr(exc, "winerror", None)
            if isinstance(exc, PermissionError) or winerr in (5, 32, 33):
                last_exc = exc
                time.sleep(0.05 * (i + 1))
                continue
            raise
    if last_exc is not None:
        raise last_exc
