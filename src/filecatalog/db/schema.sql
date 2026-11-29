PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS entries (
    entry_id              TEXT PRIMARY KEY,          -- Stable UUIDv4 hex
    source_id             TEXT NOT NULL,             -- Source UUIDv4 hex
    rel_path_key          TEXT NOT NULL,             -- Case-folded, forward-slash relative path
    rel_path_display      TEXT NOT NULL,             -- Exact filesystem-cased relative path
    extension             TEXT NOT NULL,             -- Lowercase ext or '<none>'
    status                TEXT NOT NULL CHECK (status IN ('present', 'missing', 'excluded', 'source_removed')),
    sha256                TEXT,                      -- Current observed SHA-256 hex
    size_bytes            INTEGER,
    mtime_ns              INTEGER,
    ntfs_volume_serial    INTEGER,
    ntfs_file_id          INTEGER,                   -- Combined 64-bit NTFS file index
    first_seen_utc        TEXT NOT NULL,             -- ISO 8601 UTC
    last_seen_utc         TEXT NOT NULL,             -- ISO 8601 UTC
    note                  TEXT NOT NULL DEFAULT '',
    description           TEXT NOT NULL DEFAULT '',
    description_source    TEXT NOT NULL DEFAULT 'metadata' CHECK (description_source IN ('metadata', 'ai', 'reused')),
    ai_provider           TEXT,
    ai_model              TEXT,
    ai_described_sha256   TEXT,
    ai_settings_fp        TEXT,
    ai_last_error         TEXT,
    reused_from_entry_id  TEXT,
    reused_from_rev_id    INTEGER,
    reused_from_path      TEXT,
    current_sample        TEXT,                      -- Bounded extracted text (excluded from FTS & HTML)
    prior_sample          TEXT,                      -- Previous bounded text for change comparison
    last_warning          TEXT,
    UNIQUE (source_id, rel_path_key)
);

CREATE INDEX IF NOT EXISTS idx_entries_sha256 ON entries(sha256);
CREATE INDEX IF NOT EXISTS idx_entries_source_status ON entries(source_id, status);
CREATE INDEX IF NOT EXISTS idx_entries_ntfs_id ON entries(ntfs_volume_serial, ntfs_file_id);

CREATE TABLE IF NOT EXISTS revisions (
    rev_id                INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id              TEXT NOT NULL REFERENCES entries(entry_id) ON DELETE CASCADE,
    observed_utc          TEXT NOT NULL,
    event_type            TEXT NOT NULL,             -- added, edited, restored, renamed_case, moved, move_undone,
                                                     -- missing, excluded, source_removed, note_edited, ai_updated, metadata_changed
    observed_source_id    TEXT NOT NULL,
    observed_rel_path     TEXT NOT NULL,
    status                TEXT NOT NULL,
    sha256                TEXT,
    size_bytes            INTEGER,
    mtime_ns              INTEGER,
    note                  TEXT NOT NULL DEFAULT '',
    description           TEXT NOT NULL DEFAULT '',
    description_source    TEXT NOT NULL DEFAULT 'metadata',
    ai_provider           TEXT,
    ai_model              TEXT,
    ai_settings_fp        TEXT,
    move_from_path        TEXT,
    move_to_path          TEXT,
    returned_to_utc       TEXT,                      -- Populated if hash matched an earlier revision of this entry
    reused_from_path      TEXT,
    reused_from_utc       TEXT,
    ai_changes_excerpt    TEXT
);

CREATE INDEX IF NOT EXISTS idx_revisions_entry_time ON revisions(entry_id, observed_utc DESC, rev_id DESC);
CREATE INDEX IF NOT EXISTS idx_revisions_sha256 ON revisions(sha256);

CREATE TABLE IF NOT EXISTS scan_sources (
    source_id             TEXT PRIMARY KEY,
    last_full_scan_utc    TEXT,
    completed_cleanly     INTEGER NOT NULL DEFAULT 0, -- 1 only if traversal finished without fatal dir errors or cancel
    root_fingerprint      TEXT NOT NULL               -- Hash of confirmed root path; invalidated on root change
);

CREATE TABLE IF NOT EXISTS move_reviews (
    review_id             INTEGER PRIMARY KEY AUTOINCREMENT,
    kind                  TEXT NOT NULL CHECK (kind IN ('current', 'historical', 'ntfs_id')),
    state                 TEXT NOT NULL CHECK (state IN ('pending', 'linked', 'keep_separate')),
    orig_entry_id         TEXT NOT NULL REFERENCES entries(entry_id) ON DELETE CASCADE,
    dest_entry_id         TEXT NOT NULL REFERENCES entries(entry_id) ON DELETE CASCADE,
    matched_sha256        TEXT,
    matched_rev_id        INTEGER,
    created_utc           TEXT NOT NULL,
    updated_utc           TEXT NOT NULL,
    UNIQUE (orig_entry_id, dest_entry_id, kind)
);

CREATE TABLE IF NOT EXISTS move_journal (
    link_id               INTEGER PRIMARY KEY AUTOINCREMENT,
    linked_utc            TEXT NOT NULL,
    kind                  TEXT NOT NULL CHECK (kind IN ('auto', 'review_current', 'review_historical', 'ntfs_id')),
    approved              INTEGER NOT NULL DEFAULT 0,
    orig_entry_id         TEXT NOT NULL,
    dest_entry_id         TEXT,                      -- NULL if auto-linked to a brand-new uncataloged path
    orig_snapshot_json    TEXT NOT NULL,             -- Full pre-link entry record + bounded samples
    dest_snapshot_json    TEXT,                      -- Full pre-link destination record if one existed
    transferred_rev_ids   TEXT NOT NULL              -- JSON array of rev_ids owned by orig before link
);

CREATE INDEX IF NOT EXISTS idx_move_journal_orig ON move_journal(orig_entry_id, link_id DESC);

-- Full-Text Search (FTS5) over curated fields (excludes raw samples)
CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
    entry_id UNINDEXED,
    rel_path_display,
    description,
    note,
    ai_provenance,
    status,
    sha256,
    history_text,
    tokenize = 'unicode61 remove_diacritics 2'
);
