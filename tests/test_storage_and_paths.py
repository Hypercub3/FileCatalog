"""Phase 1 tests: config validation, Windows path hygiene, SQLite schema, and FTS5 sync."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from filecatalog.config import (
    CatalogConfig,
    ConfigError,
    load_config,
    make_source_config,
    save_config,
)
from filecatalog.db.connection import connect, immediate_transaction
from filecatalog.db.repository import CatalogRepository, EntryRecord, RevisionRecord, utc_now_iso
from filecatalog.paths import (
    catalog_contains_or_equals_source,
    extract_extension,
    fold_rel_path_key,
    get_ntfs_file_id,
    strip_extended_prefix,
    to_fs_path,
    validate_rel_path,
)


def test_validate_rel_path_accepts_and_rejects():
    assert validate_rel_path("docs\\Report.PDF") == "docs/Report.PDF"
    assert fold_rel_path_key("docs\\Report.PDF") == "docs/report.pdf"

    for bad in [
        "",
        "/abs/file.txt",
        "\\abs\\file.txt",
        "C:/drive/file.txt",
        "a/../b.txt",
        "../escape.txt",
        "a/./b.txt",
        "a//b.txt",
        "bad\x00name.txt",
        "stream:alt.txt",
    ]:
        with pytest.raises(ValueError):
            validate_rel_path(bad)


def test_extract_extension():
    assert extract_extension("README") == "<none>"
    assert extract_extension(".gitignore") == "<none>"
    assert extract_extension("archive.TAR.GZ") == ".gz"
    assert extract_extension("notes.TXT") == ".txt"
    assert extract_extension("dir/sub/file.PDF") == ".pdf"


def test_extended_length_path_helpers(tmp_path: Path):
    p = tmp_path / "normal.txt"
    fs_p = to_fs_path(p)
    if sys.platform == "win32":
        assert fs_p.startswith("\\\\?\\")
        assert strip_extended_prefix(fs_p) == str(p.resolve())

    # Test real >260 char nested directory/file creation & read via to_fs_path
    deep_dir = tmp_path
    for i in range(12):
        deep_dir = deep_dir / (f"segment_{i:02d}_" + ("x" * 20))
    deep_file = deep_dir / "long_path_test.txt"
    assert len(str(deep_file)) > 260
    os.makedirs(to_fs_path(deep_dir), exist_ok=True)
    with open(to_fs_path(deep_file), "w", encoding="utf-8") as fh:
        fh.write("long path ok")
    with open(to_fs_path(deep_file), "r", encoding="utf-8") as fh:
        assert fh.read() == "long path ok"


def test_ntfs_file_id_on_windows(tmp_path: Path):
    f = tmp_path / "sample.txt"
    f.write_text("hello", encoding="utf-8")
    fid = get_ntfs_file_id(f)
    if sys.platform == "win32":
        assert fid.volume_serial is not None
        assert fid.file_id is not None and fid.file_id > 0


def test_config_validation_rejects_overlap_and_bad_catalog_dir(tmp_path: Path):
    root_a = tmp_path / "a"
    root_b = root_a / "nested"
    cat_dir = tmp_path / "cat"
    root_b.mkdir(parents=True)
    cat_dir.mkdir(parents=True)

    # Reject catalog equal to or containing source
    assert catalog_contains_or_equals_source(tmp_path, root_a)
    with pytest.raises(ConfigError):
        make_source_config(root_a, tmp_path)

    # Reject overlapping active sources
    sa = make_source_config(root_a, cat_dir)
    sb = make_source_config(root_b, cat_dir)
    cfg = CatalogConfig(title="Test", sources=[sa, sb])
    with pytest.raises(ConfigError, match="overlap"):
        cfg.validate(catalog_dir=cat_dir)

    # Valid round-trip
    cfg_ok = CatalogConfig(title="Valid Catalog", sources=[sa])
    save_config(cat_dir, cfg_ok)
    loaded = load_config(cat_dir)
    assert loaded.title == "Valid Catalog"
    assert loaded.provider == "openrouter"
    assert loaded.model == ""


def test_sqlite_wal_foreign_keys_and_fts5_excludes_raw_sample(tmp_path: Path):
    cat_dir = tmp_path / "cat"
    conn = connect(cat_dir)
    try:
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1

        repo = CatalogRepository(conn)
        now = utc_now_iso()
        entry = EntryRecord(
            entry_id="entry1",
            source_id="src1",
            rel_path_key="docs/alpha.txt",
            rel_path_display="docs/Alpha.txt",
            extension=".txt",
            status="present",
            sha256="abc123",
            size_bytes=42,
            mtime_ns=1000,
            ntfs_volume_serial=1,
            ntfs_file_id=2,
            first_seen_utc=now,
            last_seen_utc=now,
            note="quarterly budget review",
            description="Financial summary spreadsheet.",
            description_source="ai",
            ai_provider="openrouter",
            ai_model="openai/gpt-4o-mini",
            current_sample="SECRET_RAW_SAMPLE_ONLY_TOKEN_XYZ",
        )
        with immediate_transaction(conn):
            repo.upsert_entry(entry)
            repo.add_revision(
                RevisionRecord(
                    rev_id=None,
                    entry_id="entry1",
                    observed_utc=now,
                    event_type="added",
                    observed_source_id="src1",
                    observed_rel_path="docs/Alpha.txt",
                    status="present",
                    sha256="abc123",
                    description=entry.description,
                )
            )
            repo.sync_fts_entry("entry1")

        # FTS matches curated fields
        assert "entry1" in repo.search_entry_ids("budget")
        assert "entry1" in repo.search_entry_ids("Financial")
        assert "entry1" in repo.search_entry_ids("gpt-4o-mini")
        assert "entry1" in repo.search_entry_ids("Alpha.txt")

        # Raw sample MUST NOT be indexed in FTS5
        assert "entry1" not in repo.search_entry_ids("SECRET_RAW_SAMPLE_ONLY_TOKEN_XYZ")
    finally:
        conn.close()
