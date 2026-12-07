"""On-demand historical revision hash matcher for Move Reviews dialog."""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from typing import Callable, Collection, Optional

from filecatalog.config import CatalogConfig
from filecatalog.db.connection import immediate_transaction
from filecatalog.db.repository import utc_now_iso
from filecatalog.scanner.walker import ScanCancelled


@dataclass
class HistoricalMatch:
    orig_entry_id: str
    orig_rel_path: str
    dest_entry_id: str
    dest_rel_path: str
    matched_sha256: str
    matched_rev_id: int
    matched_rev_utc: str
    review_id: Optional[int] = None


def find_historical_matches(
    conn: sqlite3.Connection,
    cfg: CatalogConfig,
    *,
    orig_entry_ids: Optional[Collection[str]] = None,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[int, int], None]] = None,
) -> list[HistoricalMatch]:
    """Compare present entries against revisions.sha256 of missing entries and queue pending reviews.

    When orig_entry_ids is provided, only consider missing original entries in that set.
    """
    orig_filter: Optional[set[str]] = set(orig_entry_ids) if orig_entry_ids is not None else None
    if orig_filter is not None and not orig_filter:
        return []

    present_rows = conn.execute(
        """
        SELECT entry_id, source_id, rel_path_display, sha256, size_bytes
        FROM entries
        WHERE status = 'present' AND sha256 IS NOT NULL AND sha256 != ''
        ORDER BY source_id, rel_path_key
        """
    ).fetchall()

    total = len(present_rows)
    candidates: list[HistoricalMatch] = []

    for idx, prow in enumerate(present_rows, start=1):
        if cancel_event is not None and cancel_event.is_set():
            raise ScanCancelled("Historical search cancelled.")
        if progress_cb is not None:
            progress_cb(idx, total)

        size_bytes = prow["size_bytes"] if prow["size_bytes"] is not None else 0
        if size_bytes < cfg.move_min_bytes:
            continue

        dest_id = prow["entry_id"]
        dest_src = prow["source_id"]
        dest_sha = prow["sha256"]

        # Find missing entries whose historical revisions match dest_sha
        rev_rows = conn.execute(
            """
            SELECT r.rev_id, r.entry_id, r.observed_utc, e.source_id, e.rel_path_display
            FROM revisions r
            JOIN entries e ON e.entry_id = r.entry_id
            WHERE r.sha256 = ?
              AND e.status = 'missing'
              AND e.entry_id != ?
            ORDER BY r.observed_utc DESC, r.rev_id DESC
            """,
            (dest_sha, dest_id),
        ).fetchall()

        seen_origs: set[str] = set()
        for rrow in rev_rows:
            orig_id = rrow["entry_id"]
            if orig_filter is not None and orig_id not in orig_filter:
                continue
            if orig_id in seen_origs:
                continue
            if not cfg.match_across_sources and rrow["source_id"] != dest_src:
                continue
            seen_origs.add(orig_id)

            # Skip pairs already rejected or linked
            blocked = conn.execute(
                """
                SELECT 1 FROM move_reviews
                WHERE orig_entry_id = ? AND dest_entry_id = ?
                  AND state IN ('keep_separate', 'linked')
                LIMIT 1
                """,
                (orig_id, dest_id),
            ).fetchone()
            if blocked:
                continue

            candidates.append(
                HistoricalMatch(
                    orig_entry_id=orig_id,
                    orig_rel_path=rrow["rel_path_display"],
                    dest_entry_id=dest_id,
                    dest_rel_path=prow["rel_path_display"],
                    matched_sha256=dest_sha,
                    matched_rev_id=int(rrow["rev_id"]),
                    matched_rev_utc=str(rrow["observed_utc"]),
                )
            )

    if candidates:
        now = utc_now_iso()
        with immediate_transaction(conn):
            for match in candidates:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO move_reviews (
                        kind, state, orig_entry_id, dest_entry_id,
                        matched_sha256, matched_rev_id, created_utc, updated_utc
                    ) VALUES ('historical', 'pending', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        match.orig_entry_id,
                        match.dest_entry_id,
                        match.matched_sha256,
                        match.matched_rev_id,
                        now,
                        now,
                    ),
                )
                row = conn.execute(
                    """
                    SELECT review_id FROM move_reviews
                    WHERE orig_entry_id = ? AND dest_entry_id = ? AND kind = 'historical'
                    """,
                    (match.orig_entry_id, match.dest_entry_id),
                ).fetchone()
                if row:
                    match.review_id = int(row["review_id"])

    return candidates
