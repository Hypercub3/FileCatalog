"""Phase 1 tests: core 3-phase scanner, read-only source invariant, NTFS case renames,
symlinks/junctions, locked-file isolation, fast-path vs --deep, and rules."""

from __future__ import annotations

import ctypes
import hashlib
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from filecatalog.config import load_config, save_config
from filecatalog.db.connection import connect
from filecatalog.db.repository import CatalogRepository
from filecatalog.paths import to_fs_path
from filecatalog.scanner.engine import ScanEngine
from filecatalog.scanner.lock import ScanLock, ScanLockError


def _snapshot_tree(root: Path, exclude_dir: Path | None = None) -> dict[str, tuple[int, int, str]]:
    snap: dict[str, tuple[int, int, str]] = {}
    for p in sorted(root.rglob("*")):
        if exclude_dir is not None and (p == exclude_dir or exclude_dir in p.parents):
            continue
        if p.is_file():
            st = p.stat()
            h = hashlib.sha256(p.read_bytes()).hexdigest()
            snap[str(p.relative_to(root))] = (st.st_size, st.st_mtime_ns, h)
    return snap


def test_read_only_source_and_catalog_subtree_excluded(make_catalog):
    src, cat, _ = make_catalog("proj", catalog_inside_source=True)
    (src / "readme.md").write_text("# Hello\n", encoding="utf-8")
    (src / "sub").mkdir()
    (src / "sub" / "data.txt").write_text("12345", encoding="utf-8")

    before = _snapshot_tree(src, exclude_dir=cat)

    engine = ScanEngine(cat)
    summary = engine.run_scan(no_ai=True, export_html=False)

    assert summary.exit_code == 0
    assert summary.added == 2
    assert before == _snapshot_tree(src, exclude_dir=cat)

    conn = connect(cat)
    try:
        repo = CatalogRepository(conn)
        entries = repo.list_entries()
        paths = {e.rel_path_display for e in entries}
        assert paths == {"readme.md", "sub/data.txt"}
        # Catalog files inside _catalog must never be indexed
        assert all("_catalog" not in p for p in paths)
    finally:
        conn.close()


def test_long_path_scanning(make_catalog):
    src, cat, _ = make_catalog("longsrc")
    deep_dir = src
    for i in range(11):
        deep_dir = deep_dir / (f"folder_{i:02d}_" + ("a" * 20))
    os.makedirs(to_fs_path(deep_dir), exist_ok=True)
    deep_file = deep_dir / "deep_document.txt"
    assert len(str(deep_file)) > 260
    with open(to_fs_path(deep_file), "w", encoding="utf-8") as fh:
        fh.write("deep content")

    summary = ScanEngine(cat).run_scan(no_ai=True, export_html=False)
    assert summary.exit_code == 0
    assert summary.added == 1

    conn = connect(cat)
    try:
        entries = CatalogRepository(conn).list_entries()
        assert len(entries) == 1
        assert entries[0].rel_path_display.endswith("/deep_document.txt")
    finally:
        conn.close()


def test_ntfs_case_only_rename_updates_in_place(make_catalog):
    src, cat, _ = make_catalog("casetest")
    f = src / "Report.pdf"
    f.write_bytes(b"%PDF-1.4 sample")

    engine = ScanEngine(cat)
    s1 = engine.run_scan(no_ai=True, export_html=False)
    assert s1.added == 1

    conn = connect(cat)
    orig_id = CatalogRepository(conn).list_entries()[0].entry_id
    conn.close()

    # Case-only rename on Windows NTFS
    os.rename(src / "Report.pdf", src / "report.pdf")

    s2 = engine.run_scan(no_ai=True, export_html=False)
    assert s2.exit_code == 0
    assert s2.renamed_case == 1
    assert s2.added == 0
    assert s2.missing == 0

    conn = connect(cat)
    try:
        repo = CatalogRepository(conn)
        entries = repo.list_entries()
        assert len(entries) == 1
        assert entries[0].entry_id == orig_id
        assert entries[0].rel_path_display == "report.pdf"
        assert entries[0].status == "present"
        revs = repo.get_revisions(orig_id)
        assert any(r.event_type == "renamed_case" for r in revs)
    finally:
        conn.close()


def test_symlinks_and_junctions_are_skipped(make_catalog, tmp_path: Path):
    src, cat, _ = make_catalog("symtest")
    (src / "real.txt").write_text("real file", encoding="utf-8")

    outside = tmp_path / "outside_secret"
    outside.mkdir()
    (outside / "secret.txt").write_text("do not scan", encoding="utf-8")

    # Create a Windows directory junction (works without admin privileges)
    junction = src / "linked_dir"
    if sys.platform == "win32":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
    else:
        os.symlink(outside, junction)

    summary = ScanEngine(cat).run_scan(no_ai=True, export_html=False)
    assert summary.exit_code == 0
    assert summary.added == 1

    conn = connect(cat)
    try:
        paths = [e.rel_path_display for e in CatalogRepository(conn).list_entries()]
        assert paths == ["real.txt"]
    finally:
        conn.close()


def test_locked_file_isolation_preserves_completed_cleanly(make_catalog):
    src, cat, cfg = make_catalog("locktest")
    locked_file = src / "open_in_excel.xlsx"
    sibling_file = src / "sibling.txt"
    locked_file.write_bytes(b"v1-locked")
    sibling_file.write_text("sibling content", encoding="utf-8")

    engine = ScanEngine(cat)
    s1 = engine.run_scan(no_ai=True, export_html=False)
    assert s1.added == 2

    # Remove sibling_file and exclusively lock locked_file (Windows CreateFileW dwShareMode=0)
    sibling_file.unlink()

    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.CreateFileW(
            str(locked_file),
            0x80000000 | 0x40000000,  # GENERIC_READ | GENERIC_WRITE
            0,  # No sharing -> sharing violation for other readers
            None,
            3,  # OPEN_EXISTING
            0x80,
            None,
        )
        assert handle != ctypes.c_void_p(-1).value
        try:
            # Force deep=True so scanner attempts to open the locked file bytes
            s2 = engine.run_scan(deep=True, no_ai=True, export_html=False)
        finally:
            kernel32.CloseHandle(handle)
    else:
        with mock.patch("filecatalog.scanner.walker.hash_file_streaming", side_effect=PermissionError("locked")):
            s2 = engine.run_scan(deep=True, no_ai=True, export_html=False)

    # Locked file is warned/skipped, sibling is STILL marked missing, completed_cleanly stays True!
    assert s2.exit_code == 2
    assert s2.locked_skipped == 1
    assert s2.missing == 1

    conn = connect(cat)
    try:
        repo = CatalogRepository(conn)
        e_locked = repo.get_entry_by_path(cfg.sources[0].source_id, "open_in_excel.xlsx")
        e_sib = repo.get_entry_by_path(cfg.sources[0].source_id, "sibling.txt")
        assert e_locked is not None and e_locked.status == "present"
        assert e_locked.last_warning is not None
        assert e_sib is not None and e_sib.status == "missing"
        scan_src = repo.get_scan_source(cfg.sources[0].source_id)
        assert scan_src is not None and scan_src.completed_cleanly is True
    finally:
        conn.close()


def test_fast_path_vs_deep_sha256_detection(make_catalog):
    src, cat, _ = make_catalog("deeptest")
    target = src / "stealth.txt"
    target.write_bytes(b"AAAA")

    engine = ScanEngine(cat)
    s1 = engine.run_scan(no_ai=True, export_html=False)
    assert s1.added == 1

    st_orig = target.stat()
    # Overwrite with same byte length and restore exact mtime_ns
    target.write_bytes(b"BBBB")
    os.utime(target, ns=(st_orig.st_atime_ns, st_orig.st_mtime_ns))

    # Fast-path scan trusts matching size + mtime_ns + NTFS File ID
    s_fast = engine.run_scan(deep=False, no_ai=True, export_html=False)
    assert s_fast.edited == 0
    assert s_fast.unchanged == 1

    # Deep scan streams bytes and detects the silent modification!
    s_deep = engine.run_scan(deep=True, no_ai=True, export_html=False)
    assert s_deep.edited == 1
    assert s_deep.exit_code == 0

    conn = connect(cat)
    try:
        e = CatalogRepository(conn).list_entries()[0]
        assert e.sha256 == hashlib.sha256(b"BBBB").hexdigest()
    finally:
        conn.close()


def test_rules_extensions_compound_globs_and_recursion(make_catalog):
    src, cat, cfg = make_catalog(
        "rulestest",
        extensions=[".txt", ".tar.gz", "<none>"],
        excluded_dirs=["build"],
        excluded_globs=["*.tmp.txt", "secret/*"],
        recursive=True,
    )
    (src / "keep.txt").write_text("ok", encoding="utf-8")
    (src / "archive.tar.gz").write_bytes(b"gz")
    (src / "Makefile").write_text("all:", encoding="utf-8")
    (src / "ignore.py").write_text("print(1)", encoding="utf-8")
    (src / "draft.tmp.txt").write_text("temp", encoding="utf-8")
    (src / "build").mkdir()
    (src / "build" / "out.txt").write_text("built", encoding="utf-8")
    (src / "secret").mkdir()
    (src / "secret" / "keys.txt").write_text("nope", encoding="utf-8")
    (src / "nested").mkdir()
    (src / "nested" / "deep.txt").write_text("nested ok", encoding="utf-8")

    engine = ScanEngine(cat)
    s1 = engine.run_scan(no_ai=True, export_html=False)
    assert s1.exit_code == 0

    conn = connect(cat)
    try:
        paths = {e.rel_path_display for e in CatalogRepository(conn).list_entries()}
        assert paths == {"keep.txt", "archive.tar.gz", "Makefile", "nested/deep.txt"}
    finally:
        conn.close()

    # Turn off recursion -> nested/deep.txt becomes 'excluded' (not 'missing')
    cfg = load_config(cat)
    cfg.recursive = False
    save_config(cat, cfg)
    s2 = engine.run_scan(no_ai=True, export_html=False)
    assert s2.excluded == 1
    assert s2.missing == 0

    conn = connect(cat)
    try:
        e = CatalogRepository(conn).get_entry_by_path(cfg.sources[0].source_id, "nested/deep.txt")
        assert e is not None and e.status == "excluded"
    finally:
        conn.close()


def test_scan_lock_prevents_concurrent_scans(tmp_path: Path):
    cat = tmp_path / "lockcat"
    cat.mkdir()
    lock1 = ScanLock(cat)
    lock1.acquire()
    try:
        lock2 = ScanLock(cat, timeout_seconds=0.05)
        with pytest.raises(ScanLockError):
            lock2.acquire()
    finally:
        lock1.release()

    # Re-acquiring succeeds after release
    with ScanLock(cat):
        pass
