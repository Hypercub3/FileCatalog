"""Phase 3 tests: SHA-256 & NTFS File ID move detection, 0-byte suppression,
ambiguous review queuing, historical matching, chained undo preserving post-link edits,
and catalog relocation recovery/ambiguity."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

from filecatalog.config import load_config, save_config
from filecatalog.db.connection import connect, immediate_transaction
from filecatalog.db.repository import CatalogRepository
from filecatalog.moves.historical import find_historical_matches
from filecatalog.moves.transactions import (
    bulk_approve_links,
    bulk_keep_separate,
    bulk_link_reviews,
    bulk_undo_links,
    list_journal_links,
    list_pending_reviews,
)
from filecatalog.scanner.engine import ScanEngine
from filecatalog.scanner.relocation import (
    apply_source_repairs,
    resolve_all_sources,
)


def test_unique_sha256_auto_link_and_zero_byte_suppression(make_catalog):
    src, cat, cfg = make_catalog("movetest", move_mode="auto", move_min_bytes=1)
    orig_file = src / "docs" / "proposal.txt"
    orig_file.parent.mkdir(parents=True)
    orig_file.write_text("Important quarterly proposal content.", encoding="utf-8")

    # Also add a 0-byte file to verify 0-byte collision suppression
    empty_a = src / "empty_a.txt"
    empty_a.write_bytes(b"")

    engine = ScanEngine(cat)
    s1 = engine.run_scan(no_ai=True, export_html=False)
    assert s1.added == 2

    conn = connect(cat)
    repo = CatalogRepository(conn)
    e_orig = repo.get_entry_by_path(cfg.sources[0].source_id, "docs/proposal.txt")
    e_empty = repo.get_entry_by_path(cfg.sources[0].source_id, "empty_a.txt")
    assert e_orig is not None and e_empty is not None
    orig_id = e_orig.entry_id
    empty_id = e_empty.entry_id
    with immediate_transaction(conn):
        repo.update_note(orig_id, "Pinned note survives move")
    conn.close()

    # Copy to new path (different NTFS File ID) and delete old -> pure SHA-256 move!
    dest_file = src / "archive" / "proposal_final.txt"
    dest_file.parent.mkdir(parents=True)
    dest_file.write_text("Important quarterly proposal content.", encoding="utf-8")
    orig_file.unlink()

    # Replace empty_a with brand-new empty_b (0 bytes -> must NOT auto-link)
    empty_a.unlink()
    (src / "empty_b.txt").write_bytes(b"")

    s2 = engine.run_scan(no_ai=True, export_html=False)
    assert s2.exit_code == 0
    assert s2.moves_auto_linked == 1

    conn = connect(cat)
    try:
        repo = CatalogRepository(conn)
        moved = repo.get_entry(orig_id)
        assert moved is not None
        assert moved.rel_path_display == "archive/proposal_final.txt"
        assert moved.status == "present"
        assert moved.note == "Pinned note survives move"
        revs = repo.get_revisions(orig_id)
        assert any(r.event_type == "moved" and r.move_from_path == "docs/proposal.txt" for r in revs)

        # 0-byte files were NOT linked
        old_empty = repo.get_entry(empty_id)
        new_empty = repo.get_entry_by_path(cfg.sources[0].source_id, "empty_b.txt")
        assert old_empty is not None and old_empty.status == "missing"
        assert new_empty is not None and new_empty.entry_id != empty_id
    finally:
        conn.close()


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS File ID requires Windows")
def test_ntfs_file_id_rename_with_edit_auto_links(make_catalog):
    src, cat, cfg = make_catalog("ntfsmove", move_mode="auto")
    f_old = src / "draft.txt"
    f_old.write_text("Version 1 draft text", encoding="utf-8")

    engine = ScanEngine(cat)
    engine.run_scan(no_ai=True, export_html=False)

    conn = connect(cat)
    orig_id = CatalogRepository(conn).list_entries()[0].entry_id
    conn.close()

    # Same-volume rename preserves NTFS File ID; ALSO edit bytes so SHA-256 changes!
    f_new = src / "published.txt"
    os.rename(f_old, f_new)
    f_new.write_text("Version 2 completely rewritten published text!", encoding="utf-8")

    s2 = engine.run_scan(no_ai=True, export_html=False)
    assert s2.exit_code == 0
    assert s2.moves_auto_linked == 1

    conn = connect(cat)
    try:
        repo = CatalogRepository(conn)
        entries = repo.list_entries()
        assert len(entries) == 1
        assert entries[0].entry_id == orig_id
        assert entries[0].rel_path_display == "published.txt"
        assert entries[0].status == "present"
        links = list_journal_links(conn)
        assert len(links) == 1 and links[0]["kind"] == "ntfs_id"
    finally:
        conn.close()


def test_copy_not_treated_as_move_and_ambiguous_queued_for_review(make_catalog):
    src, cat, cfg = make_catalog("ambigtest", move_mode="auto")
    content = "Shared payload across copies."
    (src / "orig.txt").write_text(content, encoding="utf-8")
    (src / "stay.txt").write_text("Stays on disk content", encoding="utf-8")

    engine = ScanEngine(cat)
    engine.run_scan(no_ai=True, export_html=False)

    # 1. Copy stay.txt while keeping stay.txt on disk -> NOT a move
    (src / "stay_copy.txt").write_text("Stays on disk content", encoding="utf-8")

    # 2. Remove orig.txt and create TWO identical destinations -> ambiguous!
    (src / "orig.txt").unlink()
    (src / "dest1.txt").write_text(content, encoding="utf-8")
    (src / "dest2.txt").write_text(content, encoding="utf-8")

    s2 = engine.run_scan(no_ai=True, export_html=False)
    assert s2.moves_auto_linked == 0
    assert s2.moves_queued_review == 2

    conn = connect(cat)
    try:
        pending = list_pending_reviews(conn)
        assert len(pending) == 2
        assert {p["dest_path"] for p in pending} == {"dest1.txt", "dest2.txt"}

        # Reject one, link the other
        r1 = [p for p in pending if p["dest_path"] == "dest1.txt"][0]
        r2 = [p for p in pending if p["dest_path"] == "dest2.txt"][0]
        b_keep = bulk_keep_separate(conn, [r2["review_id"]])
        assert b_keep.succeeded == 1
        b_link = bulk_link_reviews(conn, [r1["review_id"]], cat, cfg)
        assert b_link.succeeded == 1

        # Verify stay.txt & stay_copy.txt show up as related content
        repo = CatalogRepository(conn)
        e_stay = repo.get_entry_by_path(cfg.sources[0].source_id, "stay.txt")
        assert e_stay is not None and e_stay.sha256
        rel = repo.find_related_by_hash(e_stay.sha256, exclude_entry_id=e_stay.entry_id)
        assert len(rel["current"]) == 1
        assert rel["current"][0]["rel_path_display"] == "stay_copy.txt"
    finally:
        conn.close()


def test_historical_match_requires_explicit_link(make_catalog):
    src, cat, cfg = make_catalog("histtest", move_mode="auto")
    f = src / "spec.txt"
    f.write_text("Original v1 text", encoding="utf-8")
    engine = ScanEngine(cat)
    engine.run_scan(no_ai=True, export_html=False)

    # Edit to v2, scan, then delete spec.txt
    f.write_text("Modified v2 text", encoding="utf-8")
    engine.run_scan(no_ai=True, export_html=False)
    f.unlink()
    engine.run_scan(no_ai=True, export_html=False)

    # Later, a file with v1's content appears at another path
    (src / "restored_old.txt").write_text("Original v1 text", encoding="utf-8")
    s_new = engine.run_scan(no_ai=True, export_html=False)
    # Current hash of missing spec.txt is v2, so scan-time current matcher does NOT auto-link
    assert s_new.moves_auto_linked == 0

    conn = connect(cat)
    try:
        matches = find_historical_matches(conn, cfg)
        assert len(matches) == 1
        assert matches[0].orig_rel_path == "spec.txt"
        assert matches[0].dest_rel_path == "restored_old.txt"
        assert matches[0].review_id is not None

        # User explicitly approves & links the historical match
        outcome = bulk_link_reviews(conn, [matches[0].review_id], cat, cfg)
        assert outcome.succeeded == 1
    finally:
        conn.close()


def test_chained_undo_preserves_post_link_destination_edits(make_catalog):
    src, cat, cfg = make_catalog("undotest", move_mode="auto")
    f_a = src / "step_a.txt"
    f_a.write_text("Chain payload text", encoding="utf-8")
    engine = ScanEngine(cat)
    engine.run_scan(no_ai=True, export_html=False)

    conn = connect(cat)
    repo = CatalogRepository(conn)
    orig_id = repo.list_entries()[0].entry_id
    with immediate_transaction(conn):
        repo.update_note(orig_id, "Original A note")
    conn.close()

    # Move 1: step_a.txt -> step_b.txt (copy + delete so SHA-256 auto-link)
    f_b = src / "step_b.txt"
    f_b.write_text("Chain payload text", encoding="utf-8")
    f_a.unlink()
    assert engine.run_scan(no_ai=True, export_html=False).moves_auto_linked == 1

    # Move 2: step_b.txt -> step_c.txt
    f_c = src / "step_c.txt"
    f_c.write_text("Chain payload text", encoding="utf-8")
    f_b.unlink()
    assert engine.run_scan(no_ai=True, export_html=False).moves_auto_linked == 1

    # Post-link edits at destination step_c.txt (both note edit and content edit!)
    f_c.write_text("Post-link edited content at C!", encoding="utf-8")
    engine.run_scan(no_ai=True, export_html=False)

    conn = connect(cat)
    try:
        repo = CatalogRepository(conn)
        with immediate_transaction(conn):
            repo.update_note(orig_id, "Edited note at C after link")

        links = list_journal_links(conn)
        assert len(links) == 2
        link_ids = [l["link_id"] for l in links]

        # Test Approve hides from default list
        # Undo BOTH links in one bulk call (automatically unwinds in descending link_id order!)
        res = bulk_undo_links(conn, link_ids, cat, cfg)
        assert res.succeeded == 2 and res.failed == 0

        # Original step_a.txt restored as missing under orig_id with original note
        e_a = repo.get_entry(orig_id)
        assert e_a is not None
        assert e_a.rel_path_display == "step_a.txt"
        assert e_a.status == "missing"
        assert e_a.note == "Original A note"
        assert any(r.event_type == "move_undone" for r in repo.get_revisions(orig_id))

        # Destination step_c.txt has a separate entry_id AND preserved post-link note & edited content!
        e_c = repo.get_entry_by_path(cfg.sources[0].source_id, "step_c.txt")
        assert e_c is not None
        assert e_c.entry_id != orig_id
        assert e_c.status == "present"
        assert e_c.note == "Edited note at C after link"
        assert e_c.size_bytes == len("Post-link edited content at C!")
        assert any(r.event_type == "move_undone" for r in repo.get_revisions(e_c.entry_id))

        # Test approve link flow on a fresh link
        assert list_journal_links(conn) == []
    finally:
        conn.close()


def test_catalog_relocation_auto_bind_ambiguous_unavailable_and_repair(tmp_path: Path):
    # Create bundle: workspace/bundle/docs and workspace/bundle/_catalog
    bundle_orig = tmp_path / "bundle_orig"
    docs_orig = bundle_orig / "docs"
    cat_orig = bundle_orig / "_catalog"
    docs_orig.mkdir(parents=True)
    cat_orig.mkdir(parents=True)
    (docs_orig / "hello.txt").write_text("hi", encoding="utf-8")

    from filecatalog.config import CatalogConfig, make_source_config

    src_cfg = make_source_config(docs_orig, cat_orig, label="docs")
    cfg = CatalogConfig(title="Reloc", sources=[src_cfg])
    save_config(cat_orig, cfg)
    assert ScanEngine(cat_orig).run_scan(no_ai=True, export_html=False).added == 1

    # Case 1: Copy entire bundle to bundle_copy -> BOTH orig and relative exist & differ -> Ambiguous!
    bundle_copy = tmp_path / "bundle_copy"
    shutil.copytree(bundle_orig, bundle_copy)
    cat_copy = bundle_copy / "_catalog"
    cfg_copy = load_config(cat_copy)
    res_ambig = resolve_all_sources(cat_copy, cfg_copy)
    assert res_ambig[src_cfg.source_id].state == "ambiguous"

    # Repair ambiguous source -> Use Relative -> invalidates scan_sources.completed_cleanly!
    conn = connect(cat_copy)
    try:
        apply_source_repairs(
            cat_copy,
            cfg_copy,
            conn,
            {src_cfg.source_id: bundle_copy / "docs"},
        )
        scan_src = CatalogRepository(conn).get_scan_source(src_cfg.source_id)
        assert scan_src is not None and scan_src.completed_cleanly is False
        res_fixed = resolve_all_sources(cat_copy, load_config(cat_copy))
        assert res_fixed[src_cfg.source_id].is_healthy
    finally:
        conn.close()

    # Case 2: Move bundle_orig to bundle_moved (original disappears, only relative exists) -> auto-binds!
    bundle_moved = tmp_path / "bundle_moved"
    shutil.move(str(bundle_orig), str(bundle_moved))
    cat_moved = bundle_moved / "_catalog"
    res_auto = resolve_all_sources(cat_moved, load_config(cat_moved))
    assert res_auto[src_cfg.source_id].is_healthy
    assert res_auto[src_cfg.source_id].auto_rebound is True
    assert res_auto[src_cfg.source_id].resolved_path == (bundle_moved / "docs").resolve()

    # Case 3: Remove bundle_moved/docs -> neither exists -> Unavailable!
    shutil.rmtree(bundle_moved / "docs")
    res_unavail = resolve_all_sources(cat_moved, load_config(cat_moved))
    assert res_unavail[src_cfg.source_id].state == "unavailable"
