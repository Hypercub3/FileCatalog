"""Typed SQLite repository for FileCatalog entries, revisions, scan_sources, moves, and FTS5."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Sequence

from filecatalog.paths import norm_case_path
from filecatalog.search import (
    ParsedQuery,
    RelevanceResult,
    SearchDocument,
    build_history_search_text,
    evaluate_documents,
    format_search_provenance,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def root_fingerprint(abs_root: str) -> str:
    return hashlib.sha256(norm_case_path(abs_root).encode("utf-8")).hexdigest()


@dataclass
class EntryRecord:
    entry_id: str
    source_id: str
    rel_path_key: str
    rel_path_display: str
    extension: str
    status: str
    sha256: Optional[str]
    size_bytes: Optional[int]
    mtime_ns: Optional[int]
    ntfs_volume_serial: Optional[int]
    ntfs_file_id: Optional[int]
    first_seen_utc: str
    last_seen_utc: str
    note: str = ""
    description: str = ""
    description_source: str = "metadata"
    ai_provider: Optional[str] = None
    ai_model: Optional[str] = None
    ai_described_sha256: Optional[str] = None
    ai_settings_fp: Optional[str] = None
    ai_last_error: Optional[str] = None
    reused_from_entry_id: Optional[str] = None
    reused_from_rev_id: Optional[int] = None
    reused_from_path: Optional[str] = None
    current_sample: Optional[str] = None
    prior_sample: Optional[str] = None
    last_warning: Optional[str] = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "EntryRecord":
        return cls(**{k: row[k] for k in row.keys()})

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "source_id": self.source_id,
            "rel_path_key": self.rel_path_key,
            "rel_path_display": self.rel_path_display,
            "extension": self.extension,
            "status": self.status,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "mtime_ns": self.mtime_ns,
            "ntfs_volume_serial": self.ntfs_volume_serial,
            "ntfs_file_id": self.ntfs_file_id,
            "first_seen_utc": self.first_seen_utc,
            "last_seen_utc": self.last_seen_utc,
            "note": self.note,
            "description": self.description,
            "description_source": self.description_source,
            "ai_provider": self.ai_provider,
            "ai_model": self.ai_model,
            "ai_described_sha256": self.ai_described_sha256,
            "ai_settings_fp": self.ai_settings_fp,
            "ai_last_error": self.ai_last_error,
            "reused_from_entry_id": self.reused_from_entry_id,
            "reused_from_rev_id": self.reused_from_rev_id,
            "reused_from_path": self.reused_from_path,
            "current_sample": self.current_sample,
            "prior_sample": self.prior_sample,
            "last_warning": self.last_warning,
        }


@dataclass
class RevisionRecord:
    rev_id: Optional[int]
    entry_id: str
    observed_utc: str
    event_type: str
    observed_source_id: str
    observed_rel_path: str
    status: str
    sha256: Optional[str] = None
    size_bytes: Optional[int] = None
    mtime_ns: Optional[int] = None
    note: str = ""
    description: str = ""
    description_source: str = "metadata"
    ai_provider: Optional[str] = None
    ai_model: Optional[str] = None
    ai_settings_fp: Optional[str] = None
    move_from_path: Optional[str] = None
    move_to_path: Optional[str] = None
    returned_to_utc: Optional[str] = None
    reused_from_path: Optional[str] = None
    reused_from_utc: Optional[str] = None
    ai_changes_excerpt: Optional[str] = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "RevisionRecord":
        return cls(**{k: row[k] for k in row.keys()})

    def to_dict(self) -> dict[str, Any]:
        return {
            "rev_id": self.rev_id,
            "entry_id": self.entry_id,
            "observed_utc": self.observed_utc,
            "event_type": self.event_type,
            "observed_source_id": self.observed_source_id,
            "observed_rel_path": self.observed_rel_path,
            "status": self.status,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "mtime_ns": self.mtime_ns,
            "note": self.note,
            "description": self.description,
            "description_source": self.description_source,
            "ai_provider": self.ai_provider,
            "ai_model": self.ai_model,
            "ai_settings_fp": self.ai_settings_fp,
            "move_from_path": self.move_from_path,
            "move_to_path": self.move_to_path,
            "returned_to_utc": self.returned_to_utc,
            "reused_from_path": self.reused_from_path,
            "reused_from_utc": self.reused_from_utc,
            "ai_changes_excerpt": self.ai_changes_excerpt,
        }


@dataclass
class ScanSourceRecord:
    source_id: str
    last_full_scan_utc: Optional[str]
    completed_cleanly: bool
    root_fingerprint: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "ScanSourceRecord":
        return cls(
            source_id=row["source_id"],
            last_full_scan_utc=row["last_full_scan_utc"],
            completed_cleanly=bool(row["completed_cleanly"]),
            root_fingerprint=row["root_fingerprint"],
        )


def _format_provenance(entry: EntryRecord) -> str:
    return format_search_provenance(
        entry.description_source,
        entry.ai_provider,
        entry.ai_model,
    )


class CatalogRepository:
    """Data access layer wrapping a SQLite connection."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    # --- Entries ---

    def get_entry(self, entry_id: str) -> Optional[EntryRecord]:
        row = self.conn.execute(
            "SELECT * FROM entries WHERE entry_id = ?", (entry_id,)
        ).fetchone()
        return EntryRecord.from_row(row) if row else None

    def get_entry_by_path(self, source_id: str, rel_path_key: str) -> Optional[EntryRecord]:
        row = self.conn.execute(
            "SELECT * FROM entries WHERE source_id = ? AND rel_path_key = ?",
            (source_id, rel_path_key),
        ).fetchone()
        return EntryRecord.from_row(row) if row else None

    def list_entries(
        self,
        *,
        source_id: Optional[str] = None,
        status: Optional[str] = None,
        statuses: Optional[Sequence[str]] = None,
    ) -> list[EntryRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if source_id is not None:
            clauses.append("source_id = ?")
            params.append(source_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM entries {where} ORDER BY source_id, rel_path_key",
            params,
        ).fetchall()
        return [EntryRecord.from_row(r) for r in rows]

    def list_entries_by_source(self, source_id: str) -> dict[str, EntryRecord]:
        rows = self.conn.execute(
            "SELECT * FROM entries WHERE source_id = ?", (source_id,)
        ).fetchall()
        return {r["rel_path_key"]: EntryRecord.from_row(r) for r in rows}

    def upsert_entry(self, entry: EntryRecord) -> None:
        self.conn.execute(
            """
            INSERT INTO entries (
                entry_id, source_id, rel_path_key, rel_path_display, extension, status,
                sha256, size_bytes, mtime_ns, ntfs_volume_serial, ntfs_file_id,
                first_seen_utc, last_seen_utc, note, description, description_source,
                ai_provider, ai_model, ai_described_sha256, ai_settings_fp, ai_last_error,
                reused_from_entry_id, reused_from_rev_id, reused_from_path,
                current_sample, prior_sample, last_warning
            ) VALUES (
                :entry_id, :source_id, :rel_path_key, :rel_path_display, :extension, :status,
                :sha256, :size_bytes, :mtime_ns, :ntfs_volume_serial, :ntfs_file_id,
                :first_seen_utc, :last_seen_utc, :note, :description, :description_source,
                :ai_provider, :ai_model, :ai_described_sha256, :ai_settings_fp, :ai_last_error,
                :reused_from_entry_id, :reused_from_rev_id, :reused_from_path,
                :current_sample, :prior_sample, :last_warning
            )
            ON CONFLICT(entry_id) DO UPDATE SET
                source_id = excluded.source_id,
                rel_path_key = excluded.rel_path_key,
                rel_path_display = excluded.rel_path_display,
                extension = excluded.extension,
                status = excluded.status,
                sha256 = excluded.sha256,
                size_bytes = excluded.size_bytes,
                mtime_ns = excluded.mtime_ns,
                ntfs_volume_serial = excluded.ntfs_volume_serial,
                ntfs_file_id = excluded.ntfs_file_id,
                first_seen_utc = excluded.first_seen_utc,
                last_seen_utc = excluded.last_seen_utc,
                note = excluded.note,
                description = excluded.description,
                description_source = excluded.description_source,
                ai_provider = excluded.ai_provider,
                ai_model = excluded.ai_model,
                ai_described_sha256 = excluded.ai_described_sha256,
                ai_settings_fp = excluded.ai_settings_fp,
                ai_last_error = excluded.ai_last_error,
                reused_from_entry_id = excluded.reused_from_entry_id,
                reused_from_rev_id = excluded.reused_from_rev_id,
                reused_from_path = excluded.reused_from_path,
                current_sample = excluded.current_sample,
                prior_sample = excluded.prior_sample,
                last_warning = excluded.last_warning
            """,
            entry.to_dict(),
        )

    def delete_entry(self, entry_id: str) -> None:
        self.conn.execute("DELETE FROM entries_fts WHERE entry_id = ?", (entry_id,))
        self.conn.execute("DELETE FROM entries WHERE entry_id = ?", (entry_id,))

    def purge_non_present_entries(self, entry_ids: Sequence[str]) -> int:
        """Delete catalog entries (and move journal refs) for non-present entries only.

        Never touches source files on disk. Present entries are defensively skipped.
        """
        deleted = 0
        for eid in entry_ids:
            entry = self.get_entry(eid)
            if entry is None or entry.status == "present":
                continue
            self.conn.execute("DELETE FROM entries_fts WHERE entry_id = ?", (eid,))
            self.conn.execute(
                "DELETE FROM move_journal WHERE orig_entry_id = ? OR dest_entry_id = ?",
                (eid, eid),
            )
            self.conn.execute("DELETE FROM entries WHERE entry_id = ?", (eid,))
            deleted += 1
        return deleted

    def update_note(self, entry_id: str, new_note: str, observed_utc: Optional[str] = None) -> EntryRecord:
        entry = self.get_entry(entry_id)
        if entry is None:
            raise KeyError(f"Entry not found: {entry_id}")
        ts = observed_utc or utc_now_iso()
        entry.note = new_note
        self.conn.execute("UPDATE entries SET note = ? WHERE entry_id = ?", (new_note, entry_id))
        self.add_revision(
            RevisionRecord(
                rev_id=None,
                entry_id=entry.entry_id,
                observed_utc=ts,
                event_type="note_edited",
                observed_source_id=entry.source_id,
                observed_rel_path=entry.rel_path_display,
                status=entry.status,
                sha256=entry.sha256,
                size_bytes=entry.size_bytes,
                mtime_ns=entry.mtime_ns,
                note=new_note,
                description=entry.description,
                description_source=entry.description_source,
                ai_provider=entry.ai_provider,
                ai_model=entry.ai_model,
                ai_settings_fp=entry.ai_settings_fp,
            )
        )
        self.sync_fts_entry(entry_id)
        return entry

    def bulk_update_notes(
        self,
        entry_ids: Sequence[str],
        mode: str,
        text: str = "",
        observed_utc: Optional[str] = None,
    ) -> int:
        """Update catalog notes across multiple entries, recording a note_edited revision per change.

        Supported modes: 'append', 'prepend', 'replace', 'clear'.
        """
        if mode not in ("append", "prepend", "replace", "clear"):
            raise ValueError(f"Unsupported note edit mode: {mode!r}")
        ts = observed_utc or utc_now_iso()
        updated = 0
        for eid in entry_ids:
            entry = self.get_entry(eid)
            if entry is None:
                continue
            existing = entry.note or ""
            if mode == "clear":
                new_note = ""
            elif mode == "replace":
                new_note = text
            elif mode == "append":
                if not text:
                    continue
                new_note = f"{existing}\n{text}" if existing else text
            else:  # prepend
                if not text:
                    continue
                new_note = f"{text}\n{existing}" if existing else text
            if new_note == existing:
                continue
            self.update_note(eid, new_note, observed_utc=ts)
            updated += 1
        return updated

    def clear_ai_errors(self, entry_ids: Sequence[str]) -> int:
        """Clear ai_last_error on selected entries that currently have an AI error."""
        cleared = 0
        for eid in entry_ids:
            entry = self.get_entry(eid)
            if entry is None or not entry.ai_last_error:
                continue
            self.conn.execute(
                "UPDATE entries SET ai_last_error = NULL WHERE entry_id = ?", (eid,)
            )
            cleared += 1
        return cleared

    def reset_to_metadata(
        self,
        entry_ids: Sequence[str],
        placeholder_fn,
        observed_utc: Optional[str] = None,
    ) -> int:
        """Reset selected entries' descriptions back to metadata-only placeholders."""
        ts = observed_utc or utc_now_iso()
        reset_count = 0
        for eid in entry_ids:
            entry = self.get_entry(eid)
            if entry is None:
                continue
            if entry.description_source == "metadata" and not entry.ai_last_error:
                continue
            entry.description = placeholder_fn(
                entry.rel_path_display,
                entry.extension,
                entry.size_bytes,
                entry.mtime_ns,
            )
            entry.description_source = "metadata"
            entry.ai_provider = None
            entry.ai_model = None
            entry.ai_described_sha256 = None
            entry.ai_settings_fp = None
            entry.ai_last_error = None
            entry.reused_from_entry_id = None
            entry.reused_from_rev_id = None
            entry.reused_from_path = None
            self.upsert_entry(entry)
            self.add_revision(
                RevisionRecord(
                    rev_id=None,
                    entry_id=entry.entry_id,
                    observed_utc=ts,
                    event_type="metadata_changed",
                    observed_source_id=entry.source_id,
                    observed_rel_path=entry.rel_path_display,
                    status=entry.status,
                    sha256=entry.sha256,
                    size_bytes=entry.size_bytes,
                    mtime_ns=entry.mtime_ns,
                    note=entry.note,
                    description=entry.description,
                    description_source="metadata",
                )
            )
            self.sync_fts_entry(entry.entry_id)
            reset_count += 1
        return reset_count

    def mark_entries_excluded_by_rules(
        self,
        rules,
        observed_utc: Optional[str] = None,
    ) -> int:
        """Mark any currently present entries that no longer match scan rules as excluded."""
        ts = observed_utc or utc_now_iso()
        present = self.list_entries(status="present")
        count = 0
        for entry in present:
            if not rules.is_file_included(entry.rel_path_display):
                entry.status = "excluded"
                self.conn.execute(
                    "UPDATE entries SET status = 'excluded' WHERE entry_id = ?",
                    (entry.entry_id,),
                )
                self.add_revision(
                    RevisionRecord(
                        rev_id=None,
                        entry_id=entry.entry_id,
                        observed_utc=ts,
                        event_type="excluded",
                        observed_source_id=entry.source_id,
                        observed_rel_path=entry.rel_path_display,
                        status="excluded",
                        sha256=entry.sha256,
                        size_bytes=entry.size_bytes,
                        mtime_ns=entry.mtime_ns,
                        note=entry.note,
                        description=entry.description,
                        description_source=entry.description_source,
                        ai_provider=entry.ai_provider,
                        ai_model=entry.ai_model,
                        ai_settings_fp=entry.ai_settings_fp,
                    )
                )
                self.sync_fts_entry(entry.entry_id)
                count += 1
        return count

    # --- Revisions ---

    def add_revision(self, rev: RevisionRecord) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO revisions (
                entry_id, observed_utc, event_type, observed_source_id, observed_rel_path,
                status, sha256, size_bytes, mtime_ns, note, description, description_source,
                ai_provider, ai_model, ai_settings_fp, move_from_path, move_to_path,
                returned_to_utc, reused_from_path, reused_from_utc, ai_changes_excerpt
            ) VALUES (
                :entry_id, :observed_utc, :event_type, :observed_source_id, :observed_rel_path,
                :status, :sha256, :size_bytes, :mtime_ns, :note, :description, :description_source,
                :ai_provider, :ai_model, :ai_settings_fp, :move_from_path, :move_to_path,
                :returned_to_utc, :reused_from_path, :reused_from_utc, :ai_changes_excerpt
            )
            """,
            rev.to_dict(),
        )
        return int(cur.lastrowid)

    def get_revisions(self, entry_id: str) -> list[RevisionRecord]:
        rows = self.conn.execute(
            "SELECT * FROM revisions WHERE entry_id = ? ORDER BY observed_utc DESC, rev_id DESC",
            (entry_id,),
        ).fetchall()
        return [RevisionRecord.from_row(r) for r in rows]

    def find_earliest_matching_revision_utc(self, entry_id: str, sha256: str) -> Optional[str]:
        row = self.conn.execute(
            """
            SELECT observed_utc FROM revisions
            WHERE entry_id = ? AND sha256 = ?
            ORDER BY observed_utc ASC, rev_id ASC
            LIMIT 1
            """,
            (entry_id, sha256),
        ).fetchone()
        return str(row["observed_utc"]) if row else None

    def find_reusable_description(
        self, sha256: str, ai_settings_fp: str, exclude_entry_id: Optional[str] = None
    ) -> Optional[dict[str, Any]]:
        """Find an existing entry or revision with matching sha256 and ai_settings_fp."""
        # Prefer current entries with clean AI or reused descriptions
        if exclude_entry_id:
            row = self.conn.execute(
                """
                SELECT entry_id, rel_path_display, last_seen_utc, description,
                       ai_provider, ai_model, ai_settings_fp
                FROM entries
                WHERE ai_described_sha256 = ? AND ai_settings_fp = ?
                  AND description_source IN ('ai', 'reused')
                  AND (ai_last_error IS NULL OR ai_last_error = '')
                  AND description != ''
                  AND entry_id != ?
                ORDER BY last_seen_utc DESC
                LIMIT 1
                """,
                (sha256, ai_settings_fp, exclude_entry_id),
            ).fetchone()
        else:
            row = self.conn.execute(
                """
                SELECT entry_id, rel_path_display, last_seen_utc, description,
                       ai_provider, ai_model, ai_settings_fp
                FROM entries
                WHERE ai_described_sha256 = ? AND ai_settings_fp = ?
                  AND description_source IN ('ai', 'reused')
                  AND (ai_last_error IS NULL OR ai_last_error = '')
                  AND description != ''
                ORDER BY last_seen_utc DESC
                LIMIT 1
                """,
                (sha256, ai_settings_fp),
            ).fetchone()
        if row:
            return {
                "entry_id": row["entry_id"],
                "rev_id": None,
                "path": row["rel_path_display"],
                "observed_utc": row["last_seen_utc"],
                "description": row["description"],
                "ai_provider": row["ai_provider"],
                "ai_model": row["ai_model"],
            }

        # Fallback to historical revisions
        row = self.conn.execute(
            """
            SELECT rev_id, entry_id, observed_rel_path, observed_utc, description,
                   ai_provider, ai_model, ai_settings_fp
            FROM revisions
            WHERE sha256 = ? AND ai_settings_fp = ?
              AND description_source IN ('ai', 'reused')
              AND description != ''
            ORDER BY observed_utc DESC, rev_id DESC
            LIMIT 1
            """,
            (sha256, ai_settings_fp),
        ).fetchone()
        if row:
            return {
                "entry_id": row["entry_id"],
                "rev_id": int(row["rev_id"]),
                "path": row["observed_rel_path"],
                "observed_utc": row["observed_utc"],
                "description": row["description"],
                "ai_provider": row["ai_provider"],
                "ai_model": row["ai_model"],
            }
        return None

    def find_related_by_hash(self, sha256: str, exclude_entry_id: Optional[str] = None) -> dict[str, list[dict[str, Any]]]:
        """Return current and historical entries matching sha256."""
        cur_rows = self.conn.execute(
            """
            SELECT entry_id, source_id, rel_path_display, status, last_seen_utc, size_bytes
            FROM entries
            WHERE sha256 = ?
            ORDER BY source_id, rel_path_key
            """,
            (sha256,),
        ).fetchall()
        current = [
            dict(r)
            for r in cur_rows
            if exclude_entry_id is None or r["entry_id"] != exclude_entry_id
        ]
        current_ids = {r["entry_id"] for r in cur_rows}

        hist_rows = self.conn.execute(
            """
            SELECT DISTINCT r.entry_id, e.source_id, r.observed_rel_path, e.rel_path_display,
                   e.status, MAX(r.observed_utc) AS observed_utc
            FROM revisions r
            JOIN entries e ON e.entry_id = r.entry_id
            WHERE r.sha256 = ?
            GROUP BY r.entry_id, r.observed_rel_path
            ORDER BY observed_utc DESC
            """,
            (sha256,),
        ).fetchall()
        historical = [
            dict(r)
            for r in hist_rows
            if r["entry_id"] != exclude_entry_id and r["entry_id"] not in current_ids
        ]
        return {"current": current, "historical": historical}

    # --- Scan Sources ---

    def get_scan_source(self, source_id: str) -> Optional[ScanSourceRecord]:
        row = self.conn.execute(
            "SELECT * FROM scan_sources WHERE source_id = ?", (source_id,)
        ).fetchone()
        return ScanSourceRecord.from_row(row) if row else None

    def upsert_scan_source(
        self,
        source_id: str,
        *,
        last_full_scan_utc: Optional[str],
        completed_cleanly: bool,
        root_fp: str,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO scan_sources (source_id, last_full_scan_utc, completed_cleanly, root_fingerprint)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(source_id) DO UPDATE SET
                last_full_scan_utc = excluded.last_full_scan_utc,
                completed_cleanly = excluded.completed_cleanly,
                root_fingerprint = excluded.root_fingerprint
            """,
            (source_id, last_full_scan_utc, 1 if completed_cleanly else 0, root_fp),
        )

    def invalidate_scan_source(self, source_id: str, new_root_fp: str) -> None:
        self.conn.execute(
            """
            INSERT INTO scan_sources (source_id, last_full_scan_utc, completed_cleanly, root_fingerprint)
            VALUES (?, NULL, 0, ?)
            ON CONFLICT(source_id) DO UPDATE SET
                completed_cleanly = 0,
                root_fingerprint = excluded.root_fingerprint
            """,
            (source_id, new_root_fp),
        )

    def mark_source_removed(self, source_id: str, observed_utc: Optional[str] = None) -> int:
        ts = observed_utc or utc_now_iso()
        entries = self.list_entries(source_id=source_id)
        count = 0
        for entry in entries:
            if entry.status != "source_removed":
                entry.status = "source_removed"
                self.conn.execute(
                    "UPDATE entries SET status = 'source_removed' WHERE entry_id = ?",
                    (entry.entry_id,),
                )
                self.add_revision(
                    RevisionRecord(
                        rev_id=None,
                        entry_id=entry.entry_id,
                        observed_utc=ts,
                        event_type="source_removed",
                        observed_source_id=entry.source_id,
                        observed_rel_path=entry.rel_path_display,
                        status="source_removed",
                        sha256=entry.sha256,
                        size_bytes=entry.size_bytes,
                        mtime_ns=entry.mtime_ns,
                        note=entry.note,
                        description=entry.description,
                        description_source=entry.description_source,
                        ai_provider=entry.ai_provider,
                        ai_model=entry.ai_model,
                        ai_settings_fp=entry.ai_settings_fp,
                    )
                )
                self.sync_fts_entry(entry.entry_id)
                count += 1
        return count

    def purge_source(self, source_id: str) -> int:
        rows = self.conn.execute(
            "SELECT entry_id FROM entries WHERE source_id = ?", (source_id,)
        ).fetchall()
        entry_ids = [r["entry_id"] for r in rows]
        for eid in entry_ids:
            self.conn.execute("DELETE FROM entries_fts WHERE entry_id = ?", (eid,))
            self.conn.execute(
                "DELETE FROM move_journal WHERE orig_entry_id = ? OR dest_entry_id = ?",
                (eid, eid),
            )
        self.conn.execute("DELETE FROM entries WHERE source_id = ?", (source_id,))
        self.conn.execute("DELETE FROM scan_sources WHERE source_id = ?", (source_id,))
        return len(entry_ids)

    # --- FTS5 Sync & Search ---

    def sync_fts_entry(self, entry_id: str) -> None:
        self.conn.execute("DELETE FROM entries_fts WHERE entry_id = ?", (entry_id,))
        entry = self.get_entry(entry_id)
        if entry is None:
            return
        revs = self.get_revisions(entry_id)
        history_text = build_history_search_text(revs)

        self.conn.execute(
            """
            INSERT INTO entries_fts (
                entry_id, rel_path_display, description, note,
                ai_provenance, status, sha256, history_text
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry.entry_id,
                entry.rel_path_display,
                entry.description,
                entry.note,
                _format_provenance(entry),
                entry.status,
                entry.sha256 or "",
                history_text,
            ),
        )

    def rebuild_fts(self) -> None:
        self.conn.execute("DELETE FROM entries_fts;")
        rows = self.conn.execute("SELECT entry_id FROM entries").fetchall()
        for r in rows:
            self.sync_fts_entry(r["entry_id"])

    def list_history_search_map(self) -> dict[str, str]:
        """Build parity-aligned history search strings for all entries in one query."""
        rows = self.conn.execute(
            """
            SELECT entry_id, event_type, observed_rel_path,
                   move_from_path, move_to_path, ai_changes_excerpt
            FROM revisions
            ORDER BY observed_utc DESC, rev_id DESC
            """
        ).fetchall()
        parts_by_entry: dict[str, list[str]] = defaultdict(list)
        seen_by_entry: dict[str, set[str]] = defaultdict(set)
        for r in rows:
            eid = r["entry_id"]
            seen = seen_by_entry[eid]
            parts = parts_by_entry[eid]
            for col in (
                "event_type",
                "observed_rel_path",
                "move_from_path",
                "move_to_path",
                "ai_changes_excerpt",
            ):
                val = r[col]
                if val and val not in seen:
                    seen.add(val)
                    parts.append(str(val))
        return {eid: " ".join(parts) for eid, parts in parts_by_entry.items()}

    def build_search_documents(
        self,
        *,
        entries: Optional[Sequence[EntryRecord]] = None,
        source_labels: Optional[Mapping[str, str]] = None,
    ) -> list[SearchDocument]:
        """Build SearchDocument instances aligned identically with HTML export."""
        entry_list = list(entries) if entries is not None else self.list_entries()
        history_map = self.list_history_search_map()
        labels = source_labels or {}
        docs: list[SearchDocument] = []
        for e in entry_list:
            docs.append(
                SearchDocument.from_fields(
                    entry_id=e.entry_id,
                    rel_path_display=e.rel_path_display,
                    extension=e.extension,
                    description=e.description,
                    note=e.note,
                    provenance=_format_provenance(e),
                    status=e.status,
                    sha256=e.sha256,
                    history_search=history_map.get(e.entry_id, ""),
                    source_label=labels.get(e.source_id, ""),
                )
            )
        return docs

    def search_entries(
        self,
        query: str,
        *,
        source_labels: Optional[Mapping[str, str]] = None,
    ) -> tuple[ParsedQuery, dict[str, RelevanceResult]]:
        """Evaluate unified search query and return (ParsedQuery, {entry_id: RelevanceResult})."""
        docs = self.build_search_documents(source_labels=source_labels)
        return evaluate_documents(docs, query)

    def search_entry_ids(
        self,
        query: str,
        *,
        source_labels: Optional[Mapping[str, str]] = None,
    ) -> set[str]:
        """Evaluate unified search query and return matching entry IDs."""
        _parsed, results = self.search_entries(query, source_labels=source_labels)
        return set(results.keys())
