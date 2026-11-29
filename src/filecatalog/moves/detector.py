"""Current-content SHA-256 and same-volume NTFS File ID move detection during Phase 3 commit."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Optional

from filecatalog.config import CatalogConfig
from filecatalog.db.repository import CatalogRepository, EntryRecord, RevisionRecord
from filecatalog.scanner.engine import PreparedChange, format_metadata_placeholder
from filecatalog.scanner.rules import ScanRules
from filecatalog.scanner.walker import WalkResult


@dataclass
class MoveDetectionOutcome:
    auto_linked_new_keys: set[tuple[str, str]] = field(default_factory=set)
    auto_linked_orig_ids: set[str] = field(default_factory=set)
    touched_entry_ids: set[str] = field(default_factory=set)
    deferred_review_pairs: list[dict[str, Any]] = field(default_factory=list)
    auto_linked_count: int = 0
    queued_review_count: int = 0


def _collect_safely_absent_originals(
    repo: CatalogRepository,
    walk_results: dict[str, WalkResult],
    existing_snapshots: dict[str, dict[str, EntryRecord]],
    rules: ScanRules,
) -> list[EntryRecord]:
    """Return entries that are confirmed absent (present->unvisited or missing->unvisited) in cleanly traversed sources."""
    absent: list[EntryRecord] = []
    for src_id, wres in walk_results.items():
        if not wres.completed_cleanly:
            continue
        existing_map = existing_snapshots.get(src_id, {})
        for rel_key, old_entry in existing_map.items():
            if rel_key in wres.visited_keys:
                continue
            if old_entry.status not in ("present", "missing"):
                continue
            # If rules now exclude this path, it's excluded rather than missing/moved
            if not rules.is_file_included(old_entry.rel_path_display):
                continue
            live = repo.get_entry(old_entry.entry_id)
            if live is not None and live.status in ("present", "missing"):
                absent.append(live)
    return absent


def _apply_auto_link(
    conn: sqlite3.Connection,
    repo: CatalogRepository,
    orig: EntryRecord,
    dest_pc: PreparedChange,
    *,
    kind: str,  # 'auto' or 'ntfs_id'
    commit_utc: str,
) -> None:
    """Auto-link an absent original entry directly to a newly discovered uncataloged path."""
    obs = dest_pc.observed
    orig_snapshot_json = json.dumps(orig.to_dict(), ensure_ascii=False)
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
        ) VALUES (?, ?, 0, ?, NULL, ?, NULL, ?)
        """,
        (
            commit_utc,
            kind,
            orig.entry_id,
            orig_snapshot_json,
            json.dumps(transferred_rev_ids),
        ),
    )

    old_path = orig.rel_path_display
    content_changed = bool(obs.sha256 and orig.sha256 and obs.sha256 != orig.sha256)

    orig.source_id = dest_pc.source_id
    orig.rel_path_key = obs.rel_path_key
    orig.rel_path_display = obs.rel_path_display
    orig.extension = obs.extension
    orig.status = "present"
    orig.sha256 = obs.sha256
    orig.size_bytes = obs.size_bytes
    orig.mtime_ns = obs.mtime_ns
    orig.ntfs_volume_serial = obs.ntfs_volume_serial
    orig.ntfs_file_id = obs.ntfs_file_id
    orig.last_seen_utc = commit_utc
    orig.last_warning = None

    if content_changed:
        orig.prior_sample = orig.current_sample
        if dest_pc.extracted_sample is not None:
            orig.current_sample = dest_pc.extracted_sample
        # Apply newly generated AI description if available
        if dest_pc.ai_result and dest_pc.ai_result.description and not dest_pc.ai_result.ai_last_error:
            orig.description = dest_pc.ai_result.description
            orig.description_source = dest_pc.ai_result.description_source
            orig.ai_provider = dest_pc.ai_result.ai_provider
            orig.ai_model = dest_pc.ai_result.ai_model
            orig.ai_described_sha256 = dest_pc.ai_result.ai_described_sha256
            orig.ai_settings_fp = dest_pc.ai_result.ai_settings_fp
            orig.ai_last_error = None
        elif orig.description_source == "metadata":
            orig.description = format_metadata_placeholder(
                obs.rel_path_display, obs.extension, obs.size_bytes, obs.mtime_ns, dest_pc.extraction_note
            )
    else:
        # Unchanged content: keep orig's AI description; upgrade if orig only had metadata and dest got AI
        if (
            orig.description_source == "metadata"
            and dest_pc.ai_result
            and dest_pc.ai_result.description
            and not dest_pc.ai_result.ai_last_error
        ):
            orig.description = dest_pc.ai_result.description
            orig.description_source = dest_pc.ai_result.description_source
            orig.ai_provider = dest_pc.ai_result.ai_provider
            orig.ai_model = dest_pc.ai_result.ai_model
            orig.ai_described_sha256 = dest_pc.ai_result.ai_described_sha256
            orig.ai_settings_fp = dest_pc.ai_result.ai_settings_fp
            orig.ai_last_error = None

    repo.upsert_entry(orig)
    repo.add_revision(
        RevisionRecord(
            rev_id=None,
            entry_id=orig.entry_id,
            observed_utc=commit_utc,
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


def detect_moves_for_commit(
    *,
    conn: sqlite3.Connection,
    repo: CatalogRepository,
    cfg: CatalogConfig,
    walk_results: dict[str, WalkResult],
    prepared_by_source: dict[str, list[PreparedChange]],
    existing_snapshots: dict[str, dict[str, EntryRecord]],
    rules: ScanRules,
    commit_utc: str,
) -> MoveDetectionOutcome:
    """Detect NTFS File ID moves and current-content SHA-256 moves before inserting additions."""
    outcome = MoveDetectionOutcome()
    if cfg.move_mode == "separate":
        return outcome

    absent_originals = _collect_safely_absent_originals(repo, walk_results, existing_snapshots, rules)
    if not absent_originals:
        return outcome

    new_additions: list[PreparedChange] = [
        pc
        for items in prepared_by_source.values()
        for pc in items
        if pc.change_kind == "added" and pc.observed.sha256 is not None
    ]
    if not new_additions:
        return outcome

    used_orig_ids: set[str] = set()
    used_new_keys: set[tuple[str, str]] = set()

    # ---- Step 1: Same-Volume NTFS File ID Match (works even if edited!) ----
    ntfs_orig_buckets: dict[tuple, list[EntryRecord]] = defaultdict(list)
    for orig in absent_originals:
        if orig.ntfs_volume_serial is not None and orig.ntfs_file_id:
            key = (
                (orig.ntfs_volume_serial, orig.ntfs_file_id)
                if cfg.match_across_sources
                else (orig.source_id, orig.ntfs_volume_serial, orig.ntfs_file_id)
            )
            ntfs_orig_buckets[key].append(orig)

    ntfs_dest_buckets: dict[tuple, list[PreparedChange]] = defaultdict(list)
    for pc in new_additions:
        obs = pc.observed
        if obs.ntfs_volume_serial is not None and obs.ntfs_file_id:
            key = (
                (obs.ntfs_volume_serial, obs.ntfs_file_id)
                if cfg.match_across_sources
                else (pc.source_id, obs.ntfs_volume_serial, obs.ntfs_file_id)
            )
            ntfs_dest_buckets[key].append(pc)

    for bucket_key, dest_list in ntfs_dest_buckets.items():
        orig_list = ntfs_orig_buckets.get(bucket_key)
        if not orig_list:
            continue
        if cfg.move_mode == "auto" and len(orig_list) == 1 and len(dest_list) == 1:
            orig = orig_list[0]
            dest_pc = dest_list[0]
            _apply_auto_link(conn, repo, orig, dest_pc, kind="ntfs_id", commit_utc=commit_utc)
            used_orig_ids.add(orig.entry_id)
            used_new_keys.add((dest_pc.source_id, dest_pc.observed.rel_path_key))
            outcome.auto_linked_orig_ids.add(orig.entry_id)
            outcome.auto_linked_new_keys.add((dest_pc.source_id, dest_pc.observed.rel_path_key))
            outcome.touched_entry_ids.add(orig.entry_id)
            outcome.auto_linked_count += 1
        else:
            for orig in orig_list:
                for dest_pc in dest_list:
                    outcome.deferred_review_pairs.append(
                        {
                            "kind": "ntfs_id",
                            "orig_entry_id": orig.entry_id,
                            "dest_key": (dest_pc.source_id, dest_pc.observed.rel_path_key),
                            "matched_sha256": dest_pc.observed.sha256,
                            "matched_rev_id": None,
                        }
                    )
                    used_orig_ids.add(orig.entry_id)
                    used_new_keys.add((dest_pc.source_id, dest_pc.observed.rel_path_key))

    # ---- Step 2: Current-Content SHA-256 Hash Match ----
    hash_orig_buckets: dict[tuple, list[EntryRecord]] = defaultdict(list)
    for orig in absent_originals:
        if orig.entry_id in used_orig_ids or not orig.sha256:
            continue
        key = (
            (orig.sha256,)
            if cfg.match_across_sources
            else (orig.source_id, orig.sha256)
        )
        hash_orig_buckets[key].append(orig)

    hash_dest_buckets: dict[tuple, list[PreparedChange]] = defaultdict(list)
    for pc in new_additions:
        nk = (pc.source_id, pc.observed.rel_path_key)
        if nk in used_new_keys or not pc.observed.sha256:
            continue
        key = (
            (pc.observed.sha256,)
            if cfg.match_across_sources
            else (pc.source_id, pc.observed.sha256)
        )
        hash_dest_buckets[key].append(pc)

    for bucket_key, dest_list in hash_dest_buckets.items():
        orig_list = hash_orig_buckets.get(bucket_key)
        if not orig_list:
            continue

        # Check move_min_bytes (prevents 0-byte boilerplate collisions)
        min_ok = all((pc.observed.size_bytes or 0) >= cfg.move_min_bytes for pc in dest_list) and all(
            (o.size_bytes or 0) >= cfg.move_min_bytes for o in orig_list
        )
        if not min_ok:
            continue

        if cfg.move_mode == "auto" and len(orig_list) == 1 and len(dest_list) == 1:
            orig = orig_list[0]
            dest_pc = dest_list[0]
            _apply_auto_link(conn, repo, orig, dest_pc, kind="auto", commit_utc=commit_utc)
            outcome.auto_linked_orig_ids.add(orig.entry_id)
            outcome.auto_linked_new_keys.add((dest_pc.source_id, dest_pc.observed.rel_path_key))
            outcome.touched_entry_ids.add(orig.entry_id)
            outcome.auto_linked_count += 1
        else:
            # Ambiguous in 'auto' mode, OR all matches in 'review' mode -> queue for review
            for orig in orig_list:
                for dest_pc in dest_list:
                    outcome.deferred_review_pairs.append(
                        {
                            "kind": "current",
                            "orig_entry_id": orig.entry_id,
                            "dest_key": (dest_pc.source_id, dest_pc.observed.rel_path_key),
                            "matched_sha256": dest_pc.observed.sha256,
                            "matched_rev_id": None,
                        }
                    )

    return outcome


def insert_deferred_reviews(
    *,
    conn: sqlite3.Connection,
    deferred_pairs: list[dict[str, Any]],
    newly_created_entry_ids: dict[tuple[str, str], str],
    commit_utc: str,
) -> int:
    """Insert pending move_reviews rows after newly added entries exist in DB, respecting keep_separate."""
    inserted = 0
    for item in deferred_pairs:
        orig_id = item["orig_entry_id"]
        dest_id = newly_created_entry_ids.get(item["dest_key"])
        if not dest_id or orig_id == dest_id:
            continue
        kind = item["kind"]

        # Suppress pairs previously rejected as keep_separate (under any kind)
        rejected = conn.execute(
            """
            SELECT 1 FROM move_reviews
            WHERE orig_entry_id = ? AND dest_entry_id = ? AND state = 'keep_separate'
            LIMIT 1
            """,
            (orig_id, dest_id),
        ).fetchone()
        if rejected:
            continue

        cur = conn.execute(
            """
            INSERT OR IGNORE INTO move_reviews (
                kind, state, orig_entry_id, dest_entry_id,
                matched_sha256, matched_rev_id, created_utc, updated_utc
            ) VALUES (?, 'pending', ?, ?, ?, ?, ?, ?)
            """,
            (
                kind,
                orig_id,
                dest_id,
                item.get("matched_sha256"),
                item.get("matched_rev_id"),
                commit_utc,
                commit_utc,
            ),
        )
        if cur.rowcount > 0:
            inserted += 1
    return inserted
