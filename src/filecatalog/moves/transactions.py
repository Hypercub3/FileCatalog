"""Link, keep-separate, approve, and safe chained-undo move transactions."""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

from filecatalog.config import CatalogConfig
from filecatalog.db.connection import immediate_transaction
from filecatalog.db.repository import CatalogRepository, EntryRecord, RevisionRecord, utc_now_iso
from filecatalog.paths import to_fs_path
from filecatalog.scanner.relocation import resolve_all_sources


@dataclass
class ItemOutcome:
    item_id: int
    ok: bool
    message: str


@dataclass
class BatchOutcome:
    results: list[ItemOutcome] = field(default_factory=list)

    @property
    def succeeded(self) -> int:
        return sum(1 for r in self.results if r.ok)

    @property
    def failed(self) -> int:
        return sum(1 for r in self.results if not r.ok)


def list_pending_reviews(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT mr.review_id, mr.kind, mr.state, mr.orig_entry_id, mr.dest_entry_id,
               mr.matched_sha256, mr.matched_rev_id, mr.created_utc, mr.updated_utc,
               o.source_id AS orig_source_id, o.rel_path_display AS orig_path, o.status AS orig_status,
               o.size_bytes AS orig_size, o.note AS orig_note,
               d.source_id AS dest_source_id, d.rel_path_display AS dest_path, d.status AS dest_status,
               d.size_bytes AS dest_size, d.note AS dest_note
        FROM move_reviews mr
        JOIN entries o ON o.entry_id = mr.orig_entry_id
        JOIN entries d ON d.entry_id = mr.dest_entry_id
        WHERE mr.state = 'pending'
        ORDER BY mr.review_id DESC
        """
    ).fetchall()
    return [dict(r) for r in rows]


def list_journal_links(
    conn: sqlite3.Connection, *, include_approved: bool = False
) -> list[dict[str, Any]]:
    where = "" if include_approved else "WHERE mj.approved = 0"
    rows = conn.execute(
        f"""
        SELECT mj.link_id, mj.linked_utc, mj.kind, mj.approved,
               mj.orig_entry_id, mj.dest_entry_id,
               mj.orig_snapshot_json, mj.dest_snapshot_json, mj.transferred_rev_ids,
               e.rel_path_display AS current_path, e.status AS current_status
        FROM move_journal mj
        LEFT JOIN entries e ON e.entry_id = mj.orig_entry_id
        {where}
        ORDER BY mj.link_id DESC
        """
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        try:
            orig_snap = json.loads(item["orig_snapshot_json"])
            item["orig_path"] = orig_snap.get("rel_path_display", "")
        except Exception:
            item["orig_path"] = ""
        out.append(item)
    return out


def _path_exists_on_disk(
    catalog_dir: Path, cfg: CatalogConfig, source_id: str, rel_path_display: str
) -> bool:
    resolved = resolve_all_sources(catalog_dir, cfg)
    res = resolved.get(source_id)
    if res is None or not res.is_healthy or res.resolved_path is None:
        return False
    target = res.resolved_path / Path(*rel_path_display.split("/"))
    return os.path.exists(to_fs_path(target))


def link_review(
    conn: sqlite3.Connection,
    review_id: int,
    catalog_dir: str | Path,
    cfg: CatalogConfig,
) -> ItemOutcome:
    """Validate and execute one move_review link in a single SQLite transaction."""
    cat_path = Path(catalog_dir)
    repo = CatalogRepository(conn)

    row = conn.execute(
        "SELECT * FROM move_reviews WHERE review_id = ?", (review_id,)
    ).fetchone()
    if row is None:
        return ItemOutcome(review_id, False, "Move review no longer exists.")
    if row["state"] != "pending":
        return ItemOutcome(review_id, False, f"Move review is already '{row['state']}'.")

    orig = repo.get_entry(row["orig_entry_id"])
    dest = repo.get_entry(row["dest_entry_id"])
    if orig is None or dest is None:
        return ItemOutcome(review_id, False, "Original or destination entry no longer exists.")

    # 1. Re-validate original absence
    if orig.status not in ("missing", "excluded"):
        return ItemOutcome(
            review_id,
            False,
            f"Original '{orig.rel_path_display}' is not absent (status={orig.status}).",
        )
    if _path_exists_on_disk(cat_path, cfg, orig.source_id, orig.rel_path_display):
        return ItemOutcome(
            review_id,
            False,
            f"Original path '{orig.rel_path_display}' currently exists on disk.",
        )

    # 2. Re-validate destination presence & hash safety
    if dest.status != "present":
        return ItemOutcome(
            review_id,
            False,
            f"Destination '{dest.rel_path_display}' is not present (status={dest.status}).",
        )
    if row["kind"] in ("current", "historical") and row["matched_sha256"]:
        if dest.sha256 != row["matched_sha256"]:
            return ItemOutcome(
                review_id,
                False,
                f"Destination hash changed since suggestion for '{dest.rel_path_display}'.",
            )

    # 3. Re-validate source completed_cleanly == 1
    scan_src = repo.get_scan_source(orig.source_id)
    if scan_src is None or not scan_src.completed_cleanly:
        return ItemOutcome(
            review_id,
            False,
            "Original source has not completed a clean scan; run a scan before linking.",
        )

    journal_kind_map = {
        "current": "review_current",
        "historical": "review_historical",
        "ntfs_id": "ntfs_id",
    }
    journal_kind = journal_kind_map.get(row["kind"], "review_current")
    now = utc_now_iso()

    with immediate_transaction(conn):
        orig_snap_json = json.dumps(orig.to_dict(), ensure_ascii=False)
        dest_snap_json = json.dumps(dest.to_dict(), ensure_ascii=False)

        rev_rows = conn.execute(
            "SELECT rev_id FROM revisions WHERE entry_id = ? ORDER BY rev_id ASC",
            (orig.entry_id,),
        ).fetchall()
        transferred_rev_ids = [int(r["rev_id"]) for r in rev_rows]

        conn.execute(
            """
            INSERT INTO move_journal (
                linked_utc, kind, approved, orig_entry_id, dest_entry_id,
                orig_snapshot_json, dest_snapshot_json, transferred_rev_ids
            ) VALUES (?, ?, 0, ?, ?, ?, ?, ?)
            """,
            (
                now,
                journal_kind,
                orig.entry_id,
                dest.entry_id,
                orig_snap_json,
                dest_snap_json,
                json.dumps(transferred_rev_ids),
            ),
        )

        # Remove destination entry (and its FTS row) so orig can assume its path cleanly
        conn.execute("DELETE FROM entries_fts WHERE entry_id = ?", (dest.entry_id,))
        conn.execute("DELETE FROM entries WHERE entry_id = ?", (dest.entry_id,))

        old_path = orig.rel_path_display
        merged_note = orig.note if orig.note.strip() else dest.note

        # Transfer orig identity, first_seen_utc, note, and owned revisions to destination path
        orig.source_id = dest.source_id
        orig.rel_path_key = dest.rel_path_key
        orig.rel_path_display = dest.rel_path_display
        orig.extension = dest.extension
        orig.status = "present"
        orig.sha256 = dest.sha256
        orig.size_bytes = dest.size_bytes
        orig.mtime_ns = dest.mtime_ns
        orig.ntfs_volume_serial = dest.ntfs_volume_serial
        orig.ntfs_file_id = dest.ntfs_file_id
        orig.last_seen_utc = dest.last_seen_utc
        orig.note = merged_note
        orig.last_warning = dest.last_warning

        if dest.current_sample is not None:
            if dest.sha256 != json.loads(orig_snap_json).get("sha256"):
                orig.prior_sample = orig.current_sample
            orig.current_sample = dest.current_sample

        if dest.description_source in ("ai", "reused") and (
            orig.description_source == "metadata" or dest.sha256 != orig.ai_described_sha256
        ):
            orig.description = dest.description
            orig.description_source = dest.description_source
            orig.ai_provider = dest.ai_provider
            orig.ai_model = dest.ai_model
            orig.ai_described_sha256 = dest.ai_described_sha256
            orig.ai_settings_fp = dest.ai_settings_fp
            orig.ai_last_error = dest.ai_last_error

        repo.upsert_entry(orig)
        repo.add_revision(
            RevisionRecord(
                rev_id=None,
                entry_id=orig.entry_id,
                observed_utc=now,
                event_type="moved",
                observed_source_id=orig.source_id,
                observed_rel_path=orig.rel_path_display,
                status="present",
                sha256=orig.sha256,
                size_bytes=orig.size_bytes,
                mtime_ns=orig.mtime_ns,
                note=orig.note,
                description=orig.description,
                description_source=orig.description_source,
                ai_provider=orig.ai_provider,
                ai_model=orig.ai_model,
                ai_settings_fp=orig.ai_settings_fp,
                move_from_path=old_path,
                move_to_path=orig.rel_path_display,
            )
        )
        repo.sync_fts_entry(orig.entry_id)

    return ItemOutcome(
        review_id, True, f"Linked '{old_path}' -> '{orig.rel_path_display}'."
    )


def bulk_link_reviews(
    conn: sqlite3.Connection,
    review_ids: Sequence[int],
    catalog_dir: str | Path,
    cfg: CatalogConfig,
) -> BatchOutcome:
    batch = BatchOutcome()
    for rid in review_ids:
        batch.results.append(link_review(conn, int(rid), catalog_dir, cfg))
    return batch


def bulk_keep_separate(conn: sqlite3.Connection, review_ids: Sequence[int]) -> BatchOutcome:
    batch = BatchOutcome()
    now = utc_now_iso()
    for rid in review_ids:
        rid_i = int(rid)
        with immediate_transaction(conn):
            cur = conn.execute(
                "UPDATE move_reviews SET state = 'keep_separate', updated_utc = ? WHERE review_id = ? AND state = 'pending'",
                (now, rid_i),
            )
        if cur.rowcount > 0:
            batch.results.append(ItemOutcome(rid_i, True, "Marked keep separate."))
        else:
            batch.results.append(ItemOutcome(rid_i, False, "Review not pending or not found."))
    return batch


def bulk_approve_links(conn: sqlite3.Connection, link_ids: Sequence[int]) -> BatchOutcome:
    batch = BatchOutcome()
    for lid in link_ids:
        lid_i = int(lid)
        with immediate_transaction(conn):
            cur = conn.execute(
                "UPDATE move_journal SET approved = 1 WHERE link_id = ?",
                (lid_i,),
            )
        if cur.rowcount > 0:
            batch.results.append(ItemOutcome(lid_i, True, "Approved link."))
        else:
            batch.results.append(ItemOutcome(lid_i, False, "Link not found."))
    return batch


def undo_single_link(
    conn: sqlite3.Connection,
    link_id: int,
    catalog_dir: str | Path,
    cfg: CatalogConfig,
) -> ItemOutcome:
    """Safely unwind one move_journal link while preserving any post-link edits at the destination."""
    cat_path = Path(catalog_dir)
    repo = CatalogRepository(conn)

    jrow = conn.execute(
        "SELECT * FROM move_journal WHERE link_id = ?", (link_id,)
    ).fetchone()
    if jrow is None:
        return ItemOutcome(link_id, False, "Move journal record no longer exists.")

    orig_entry_id = str(jrow["orig_entry_id"])
    orig_snap = json.loads(jrow["orig_snapshot_json"])
    dest_snap = json.loads(jrow["dest_snapshot_json"]) if jrow["dest_snapshot_json"] else None
    transferred_rev_ids = set(int(x) for x in json.loads(jrow["transferred_rev_ids"]))
    journal_kind = str(jrow["kind"])

    # Enforce descending chain order for this entry_id: cannot undo an older link before a newer one on the same entry
    newer = conn.execute(
        "SELECT link_id FROM move_journal WHERE orig_entry_id = ? AND link_id > ? LIMIT 1",
        (orig_entry_id, link_id),
    ).fetchone()
    if newer is not None:
        return ItemOutcome(
            link_id,
            False,
            f"Must undo newer chained move (link #{newer['link_id']}) first.",
        )

    live_dest = repo.get_entry(orig_entry_id)
    if live_dest is None:
        return ItemOutcome(link_id, False, "Linked entry no longer exists in catalog.")

    orig_source_id = orig_snap["source_id"]
    orig_rel_key = orig_snap["rel_path_key"]
    orig_rel_display = orig_snap["rel_path_display"]

    # Require original path to be absent on disk and unoccupied in catalog
    occupant = repo.get_entry_by_path(orig_source_id, orig_rel_key)
    if occupant is not None and occupant.entry_id != orig_entry_id:
        return ItemOutcome(
            link_id,
            False,
            f"Original catalog path '{orig_rel_display}' is already occupied by another entry.",
        )
    if _path_exists_on_disk(cat_path, cfg, orig_source_id, orig_rel_display):
        return ItemOutcome(
            link_id,
            False,
            f"Original path '{orig_rel_display}' currently exists on disk.",
        )

    # Choose a separate entry_id for the destination
    preferred_dest_id = jrow["dest_entry_id"]
    if preferred_dest_id and repo.get_entry(preferred_dest_id) is None and preferred_dest_id != orig_entry_id:
        new_dest_id = str(preferred_dest_id)
    else:
        new_dest_id = uuid.uuid4().hex

    now = utc_now_iso()
    dest_path_display = live_dest.rel_path_display

    with immediate_transaction(conn):
        # 1. Snapshot live destination state BEFORE restoring orig (preserves ALL post-link edits!)
        dest_record = EntryRecord(**live_dest.to_dict())
        dest_record.entry_id = new_dest_id
        dest_record.first_seen_utc = (
            dest_snap["first_seen_utc"] if dest_snap and dest_snap.get("first_seen_utc") else str(jrow["linked_utc"])
        )

        # 2. Restore original entry in place under orig_entry_id as 'missing' (or 'excluded')
        restored_orig = EntryRecord(**orig_snap)
        restored_orig.status = "excluded" if orig_snap.get("status") == "excluded" else "missing"

        # Update orig row first so (dest.source_id, dest.rel_path_key) is freed up for dest_record
        repo.upsert_entry(restored_orig)

        # 3. Insert separate destination entry preserving all post-link content/note/AI edits
        repo.upsert_entry(dest_record)

        # 4. Reassign post-link revisions (revisions NOT in transferred_rev_ids) to new_dest_id
        all_revs = conn.execute(
            "SELECT rev_id, event_type FROM revisions WHERE entry_id = ? ORDER BY rev_id ASC",
            (orig_entry_id,),
        ).fetchall()
        for r in all_revs:
            rid = int(r["rev_id"])
            if rid not in transferred_rev_ids and r["event_type"] != "moved":
                conn.execute(
                    "UPDATE revisions SET entry_id = ? WHERE rev_id = ?",
                    (new_dest_id, rid),
                )

        # 5. Log move_undone in BOTH histories
        repo.add_revision(
            RevisionRecord(
                rev_id=None,
                entry_id=restored_orig.entry_id,
                observed_utc=now,
                event_type="move_undone",
                observed_source_id=restored_orig.source_id,
                observed_rel_path=restored_orig.rel_path_display,
                status=restored_orig.status,
                sha256=restored_orig.sha256,
                size_bytes=restored_orig.size_bytes,
                mtime_ns=restored_orig.mtime_ns,
                note=restored_orig.note,
                description=restored_orig.description,
                description_source=restored_orig.description_source,
                ai_provider=restored_orig.ai_provider,
                ai_model=restored_orig.ai_model,
                ai_settings_fp=restored_orig.ai_settings_fp,
                move_from_path=dest_path_display,
                move_to_path=restored_orig.rel_path_display,
            )
        )
        repo.add_revision(
            RevisionRecord(
                rev_id=None,
                entry_id=dest_record.entry_id,
                observed_utc=now,
                event_type="move_undone",
                observed_source_id=dest_record.source_id,
                observed_rel_path=dest_record.rel_path_display,
                status=dest_record.status,
                sha256=dest_record.sha256,
                size_bytes=dest_record.size_bytes,
                mtime_ns=dest_record.mtime_ns,
                note=dest_record.note,
                description=dest_record.description,
                description_source=dest_record.description_source,
                ai_provider=dest_record.ai_provider,
                ai_model=dest_record.ai_model,
                ai_settings_fp=dest_record.ai_settings_fp,
                move_from_path=restored_orig.rel_path_display,
                move_to_path=dest_record.rel_path_display,
            )
        )

        # 6. Record keep_separate so future scans won't re-link the undone pair
        review_kind = (
            "ntfs_id"
            if journal_kind == "ntfs_id"
            else ("historical" if journal_kind == "review_historical" else "current")
        )
        conn.execute(
            """
            INSERT INTO move_reviews (
                kind, state, orig_entry_id, dest_entry_id,
                matched_sha256, matched_rev_id, created_utc, updated_utc
            ) VALUES (?, 'keep_separate', ?, ?, ?, NULL, ?, ?)
            ON CONFLICT(orig_entry_id, dest_entry_id, kind) DO UPDATE SET
                state = 'keep_separate',
                updated_utc = excluded.updated_utc
            """,
            (
                review_kind,
                restored_orig.entry_id,
                dest_record.entry_id,
                dest_record.sha256,
                now,
                now,
            ),
        )

        # 7. Delete the unwound journal row & sync FTS for both entries
        conn.execute("DELETE FROM move_journal WHERE link_id = ?", (link_id,))
        repo.sync_fts_entry(restored_orig.entry_id)
        repo.sync_fts_entry(dest_record.entry_id)

    return ItemOutcome(
        link_id,
        True,
        f"Undid move: restored '{orig_rel_display}' and separated '{dest_path_display}'.",
    )


def bulk_undo_links(
    conn: sqlite3.Connection,
    link_ids: Sequence[int],
    catalog_dir: str | Path,
    cfg: CatalogConfig,
) -> BatchOutcome:
    """Unwind links in strictly descending link_id order (safe chained undo)."""
    batch = BatchOutcome()
    for lid in sorted({int(x) for x in link_ids}, reverse=True):
        batch.results.append(undo_single_link(conn, lid, catalog_dir, cfg))
    return batch
