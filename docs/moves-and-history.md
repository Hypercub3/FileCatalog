# Move Tracking, Revisions & Undo

Because FileCatalog identifies every file by a stable UUID (`entry_id`) rather than by its path, your notes, AI descriptions, and observed history stay attached to a file even when it is renamed, moved between folders, or moved across different catalog sources—and every move link can be safely undone.

---

## Entry Lifecycle States

Every record in `catalog.db` (`entries.status`) is in one of four lifecycle states:

| Status | Meaning |
| --- | --- |
| `present` | Matched scan rules and observed on disk during the last scan. |
| `missing` | Still matches scan rules, but was absent on disk during a cleanly completed traversal of its source. |
| `excluded` | Previously cataloged, but now filtered out by scan rules (`extensions`, `excluded_dirs`, `excluded_globs`, or `recursive`). |
| `source_removed` | Belongs to a source folder removed with **Retain History** (`active: false`). |

> **Safety Against Partial Scans:** Unvisited entries are transitioned to `missing` or `excluded` **only** when a source traversal finishes cleanly (`scan_sources.completed_cleanly == 1`). If a scan is cancelled or encounters an unreadable directory error, unvisited entries are not falsely marked missing.

---

## Revision History Events

Every meaningful change appends an immutable row to the `revisions` table, visible in the Inspector's **Observed History** panel and in `catalog.html`:

| `event_type` | Trigger |
| --- | --- |
| `added` | File first observed in the catalog. |
| `edited` | File content (`sha256`) changed. If the new hash matches an earlier revision of the same entry, `returned_to_utc` records the earliest matching timestamp. |
| `restored` | Previously `missing`, `excluded`, or `source_removed` entry observed on disk again. |
| `renamed_case` | Filename casing changed on Windows (same case-folded `rel_path_key`, different `rel_path_display`). |
| `moved` | Absent entry linked to a new location (auto-linked or approved via Move Reviews); records `move_from_path` and `move_to_path`. |
| `move_undone` | Recorded on **both** the restored original entry and the separated destination entry when a move link is undone. |
| `missing` | Entry absent on disk during a clean scan or **Update Selected**. |
| `excluded` | Entry filtered out after scan rules were tightened or excluded via context menu. |
| `source_removed` | Source deactivated via **Manage Sources → Remove Source → Retain History**. |
| `note_edited` | User saved a single note or applied a batch note operation. |
| `ai_updated` | AI description generated or reused and committed to the entry. |
| `metadata_changed` | Entry reset back to metadata-only placeholder via **Reset to Metadata Only**. |

---

## Move & Rename Detection

Move detection runs during Phase 2 commit before brand-new additions are inserted, comparing **safely absent originals** (entries in cleanly traversed sources that are `present` or `missing`, were not visited, and still match scan rules) against **newly discovered additions**.

### Configuration Options

Configure in **Scan & AI → Rules & AI Settings…** (under **Move Detection & Watcher**) or in `catalog.json`:

| Setting | `catalog.json` Key | Default | Description |
| --- | --- | --- | --- |
| **Move mode** | `move_mode` | `"auto"` | `"auto"` links unambiguous 1-to-1 matches automatically and queues ambiguous matches for review; `"review"` queues all matches for manual review; `"separate"` disables automatic move detection. |
| **Min bytes for auto-move** | `move_min_bytes` | `1` | Minimum file size in bytes required for SHA-256 hash matching (prevents 0-byte boilerplate files from being linked). |
| **Match moves across different sources** | `match_across_sources` | `true` | Allows matching an absent file from Source A to a new file in Source B. |

### Matching Pipeline

1. **Step 1 — Same-Volume NTFS File ID Match (`ntfs_id`)**
   - Uses the Windows `(ntfs_volume_serial, ntfs_file_id)` pair retrieved via `GetFileInformationByHandle`.
   - **Works even when a file is both moved/renamed and edited** on the same NTFS volume.
   - In `auto` mode, a unique 1-to-1 match is auto-linked immediately (`move_journal.kind = 'ntfs_id'`). Ambiguous matches or `review` mode queue `move_reviews` rows (`kind = 'ntfs_id'`).
2. **Step 2 — Current-Content SHA-256 Match (`auto` / `current`)**
   - Runs on remaining unmatched originals and additions whose size meets `move_min_bytes`.
   - In `auto` mode, a unique 1-to-1 SHA-256 match is auto-linked immediately (`move_journal.kind = 'auto'`), preserving the original `entry_id`, `first_seen_utc`, catalog note, AI description (unless content changed or original was metadata-only), and full revision history.
   - Ambiguous matches (e.g., 1 original matching 2 identical copies, or 2 absent copies matching 1 new file) and all matches in `review` mode are inserted into `move_reviews` (`kind = 'current'`, `state = 'pending'`).

Pairs previously marked `keep_separate` are never re-queued.

---

## Move Reviews & History Dialog

Open **Scan & AI → Move Reviews & Undo…** (or right-click missing entries and choose **Check for Historical Moves…**) to manage move candidates and linked moves.

### Tab 1: Pending Reviews

Displays queued `current`, `ntfs_id`, and `historical` candidates with original (absent) path, destination (present) path, SHA-256 prefix, and review ID.

- **Find Historical Matches:** Runs a background, cancellable search (`HistoricalMatchWorker`) comparing every `present` entry's current `sha256` against `revisions.sha256` of `missing` entries (respecting `move_min_bytes`, `match_across_sources`, and prior `keep_separate`/`linked` pairs). Matches are queued as `kind = 'historical'` and labeled *"Possible move or restored older version (historical)"*.
- **Link Selected / Link All:** Re-validates each candidate before committing:
  1. Original is `missing` or `excluded` and does **not** exist on disk.
  2. Destination is `present` and (for hash-based reviews) its `sha256` has not changed since suggestion.
  3. Original's source has `completed_cleanly == 1`.
  
  When valid, FileCatalog journals full pre-link snapshots of both entries in `move_journal`, merges notes (keeping the original's non-empty note or falling back to destination's note), preserves the original `entry_id` and `first_seen_utc`, removes the temporary destination entry, appends a `moved` revision, and updates FTS5.
- **Keep Separate Selected / Keep Separate All:** Marks reviews `keep_separate`, permanently suppressing those `(orig_entry_id, dest_entry_id)` pairs on future scans and historical searches.

### Tab 2: Linked Moves / Undo

Lists records from `move_journal` (unapproved links by default, or all links when **Show Approved Links** is checked):

- **Approve Selected / Approve All:** Marks `move_journal.approved = 1` to acknowledge links and clear them from the default unapproved list (approved links can still be viewed and undone later).
- **Undo Selected / Undo All:** Safely unwinds move links in **strictly descending `link_id` order** (chained undo).

---

## How Safe Chained Undo Works

Undoing a move link (`undo_single_link`) never touches source files on disk and preserves all work done after the move:

1. **Chain Order Check:** If the same `entry_id` was moved multiple times (`A → B → C`), you must undo the newest link (`B → C`) before an older link (`A → B`). **Undo Selected / Undo All** automatically sorts selected link IDs descending.
2. **Path Safety Check:** Verifies the original catalog path is not currently occupied by another catalog entry and does not currently exist on disk.
3. **Preserves Post-Link Edits:** Snapshots the live destination record (including any content edits, notes, or AI descriptions added after the move) and creates a separate destination entry under its prior `dest_entry_id` (if free) or a fresh UUID.
4. **Restores Original Entry:** Restores the original record from `orig_snapshot_json` under `orig_entry_id` with status `missing` (or `excluded` if it was excluded before linking).
5. **Splits Revision History:** Revisions recorded *before* the link (`transferred_rev_ids`) remain on the restored original; post-link revisions (other than the `moved` event) are reassigned to the separated destination entry.
6. **Audit & Suppression:** Logs a `move_undone` revision on **both** entries, records a `keep_separate` row in `move_reviews` so future scans won't re-link the pair, deletes the unwound `move_journal` row, and resyncs FTS5 for both entries.
