# FileCatalog — Implementation Specification

## 1. Mission & Core Invariants

Build **FileCatalog**, a standalone Windows desktop application that maintains an incremental, searchable, AI-annotated catalog of files across one or more folders. Deliver a desktop manager, a portable offline HTML catalog, and a CLI/tray watcher backed by the same core engine.

Every component must uphold five invariants:
1. **Strictly Read-Only Sources:** Never modify, move, rename, or delete source files. All notes, descriptions, move links, deletions, and undo actions affect catalog data only.
2. **Identity Independent of Path:** Every cataloged file carries a stable logical `entry_id` (UUID) that survives rescans, renames, folder moves, and catalog relocations.
3. **Non-Blocking Local-First Operation:** Browsing, searching, note editing, and move reviews remain responsive while background scans or AI network requests execute.
4. **Transparent Provenance:** Every AI description records its exact provider, model ID, prompt configuration, and source hash, and is clearly distinguished from metadata-only placeholders.
5. **Zero-Install Portability:** Ship as a standalone Windows executable requiring no Python installation, with self-contained, relocatable catalog folders.

---

## 2. Technology Stack & Packaging

| Layer | Choice |
| --- | --- |
| **Language** | Python 3.12+ |
| **Desktop GUI** | PySide6 (Qt 6) with automatic Windows light/dark theme following |
| **Storage & Search** | SQLite 3 (WAL mode, foreign keys enabled, FTS5 full-text search) |
| **HTTP / AI Adapters** | `httpx` (direct REST calls; no heavy vendor SDKs) |
| **Document & Image Parsing** | `pypdf` (PDF), `Pillow` (images + EXIF + thumbnails), Python stdlib `zipfile`/`xml.etree.ElementTree` (Office/ODF) |
| **Windows Security & FS** | `ctypes` (`CryptProtectData` / `CryptUnprotectData` via `crypt32.dll`, `GetFileInformationByHandle` via `kernel32.dll`) |
| **Testing** | `pytest`, `pytest-qt`, `respx` (for mocking `httpx` AI endpoints) |
| **Packaging** | PyInstaller (`--onedir` primary distribution; optional `-OneFile` switch in `build.ps1`) |

### Single-Executable CLI Contract
Build one standalone binary (`FileCatalog.exe`) that routes all modes through a unified CLI (`argparse` / subcommands):

| Mode | Invocation | Behavior |
| --- | --- | --- |
| **Desktop Manager** | `FileCatalog.exe [catalog_dir]` | Launches the PySide6 GUI (default when double-clicked). |
| **One-Shot Headless Scan** | `FileCatalog.exe scan --catalog <dir> [--deep] [--no-ai] [--json]` | Runs a single headless scan for Task Scheduler or scripts. |
| **Watcher** | `FileCatalog.exe watch --catalog <dir> [--tray]` | Runs periodic scans in a windowed or system-tray (`--tray`) monitor with Pause/Resume and Update Now controls. |
| **HTML Export** | `FileCatalog.exe export --catalog <dir>` | Rebuilds `catalog.html` from `catalog.db`. |
| **Version** | `FileCatalog.exe --version` | Prints build version and exits `0` without opening a window or touching catalogs. |

Provide a GUI action to generate a lightweight `.lnk` shortcut or `.cmd` launcher inside a catalog directory that runs `FileCatalog.exe watch --catalog "%~dp0" --tray`, avoiding copying the full binary into every catalog folder.

---

## 3. Repository Layout

```text
filecatalog/
├── pyproject.toml
├── build.ps1
├── FileCatalog.spec
├── main.py                         # Entry point & CLI router
├── src/
│   └── filecatalog/
│       ├── __init__.py             # Single source of truth for __version__
│       ├── config.py               # catalog.json schema, validation, atomic save
│       ├── paths.py                # Windows \\?\ long paths, NTFS case-folding, File ID, symlink/junction guards
│       ├── db/
│       │   ├── __init__.py
│       │   ├── schema.sql          # Full SQLite + FTS5 DDL
│       │   ├── connection.py       # WAL connection factory, busy_timeout, transactions
│       │   └── repository.py       # Typed CRUD, revision logging, FTS5 sync, hash queries
│       ├── scanner/
│       │   ├── __init__.py
│       │   ├── lock.py             # Advisory OS .scan.lock
│       │   ├── rules.py            # Extension, excluded dir, glob, recursion matcher
│       │   ├── walker.py           # Deterministic traversal, fast-path vs deep SHA-256, stability checks
│       │   ├── engine.py           # 3-phase scan pipeline (Inspect -> AI -> Atomic Commit) & cancellation
│       │   └── relocation.py       # Relative/absolute root resolution & repair logic
│       ├── ai/
│       │   ├── __init__.py
│       │   ├── extractor.py        # Bounded text/code/ipynb/Office/PDF/image extraction
│       │   ├── prompts.py          # Built-in prompt, injection hardening, per-user prompt library
│       │   ├── secrets.py          # Session -> env -> Windows DPAPI encrypted key store
│       │   ├── fingerprint.py      # Description reuse settings fingerprint
│       │   ├── discovery.py        # Async /models fetching & per-provider/key-hash cache
│       │   └── providers/
│       │       ├── base.py         # Unified AIProvider protocol, retry/backoff, timeout
│       │       ├── openrouter.py   # Default provider
│       │       ├── openai.py       # OpenAI Responses API
│       │       ├── anthropic.py    # Anthropic Messages API
│       │       └── google.py       # Google Gemini generateContent API
│       ├── moves/
│       │   ├── __init__.py
│       │   ├── detector.py         # Current-content SHA-256 & same-volume NTFS File ID matching
│       │   ├── historical.py       # On-demand historical revision hash matcher
│       │   └── transactions.py     # Link, keep-separate, approve, and chained undo transactions
│       ├── export/
│       │   ├── __init__.py
│       │   ├── html_builder.py     # Self-contained offline catalog.html generator
│       │   └── template.html       # Embedded CSS/JS responsive viewer template
│       └── ui/
│           ├── __init__.py
│           ├── theme.py            # Windows dark/light palette detection
│           ├── main_window.py      # 3-pane manager (Tree, Virtual Table, Inspector)
│           ├── models.py           # QAbstractTableModel for virtualized sorting/filtering
│           ├── workers.py          # QThread / QRunnable background jobs with cancellation
│           ├── watcher_window.py   # Windowed & QSystemTrayIcon watcher
│           └── dialogs/
│               ├── sources_dialog.py
│               ├── rules_ai_dialog.py
│               ├── prompt_editor_dialog.py
│               ├── moves_dialog.py
│               ├── reconnect_dialog.py
│               └── preflight_dialog.py
├── tests/
│   ├── conftest.py
│   ├── test_storage_and_paths.py
│   ├── test_scanner.py
│   ├── test_extractors_and_ai.py
│   ├── test_moves_and_undo.py
│   ├── test_html_export.py
│   ├── test_cli_and_watcher.py
│   └── test_ui_smoke.py
└── sample_catalog/                 # Generated offline example fixture (zero AI calls)
```

---

## 4. Catalog Storage & SQLite Schema

Each catalog directory (default `_catalog` inside a user-selected parent) holds:

| File | Purpose |
| --- | --- |
| `catalog.json` | Versioned UTF-8 configuration (sources, rules, AI settings, watcher interval, schema version). |
| `catalog.db` | SQLite 3 database in WAL mode with FTS5 search indexes. |
| `catalog.html` | Self-contained offline read-only browser view. |
| `last-run.json` | Structured JSON summary of the latest scan or fatal error. |
| `watcher-state.json` | Interactive watcher pause state (`{"paused": true\|false}`). |
| `.scan.lock` | Advisory OS lock preventing concurrent scans (never blocks UI reads or note edits). |

### Configuration Defaults (`catalog.json`)

| Key | Default & Rules |
| --- | --- |
| `schema_version` | `1` (integer) |
| `title` | `"File catalog"` (GUI proposes `<first_source_name> — File catalog`; must be non-blank) |
| `sources` | Ordered array of `{source_id, label, root_rel, confirmed_abs, confirmed_catalog_dir, active}` |
| `extensions` | `["*"]` |
| `excluded_dirs` | `[".git", ".venv", "node_modules", "__pycache__"]` |
| `excluded_globs` | `[]` |
| `recursive` | `true` |
| `provider` | `"openrouter"` (supported: `"openrouter"`, `"openai"`, `"anthropic"`, `"google"`) |
| `model` | `""` (unpinned by default; user selects from discovered models or enters a model ID manually) |
| `provider_models` | `{}` (map remembering the last model ID entered/selected per provider) |
| `instructions` | `""` (empty uses built-in prompt; custom prompt saves active text snapshot) |
| `prompt_title` | `""` |
| `sample_chars` | `12000` (valid range: `500`–`50000`) |
| `ai_limit` | `50` (valid range: `0`–`10000`; `0` = unlimited) |
| `image_analysis` | `true` |
| `reuse_descriptions` | `false` |
| `move_mode` | `"auto"` (supported: `"auto"`, `"review"`, `"separate"`) |
| `move_min_bytes` | `1` (minimum file size in bytes for automatic move linking; prevents 0-byte boilerplate collisions) |
| `match_across_sources` | `true` |
| `watch_seconds` | `60` (valid range: `10`–`86400`) |

### SQLite DDL (`src/filecatalog/db/schema.sql`)

```sql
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
```

---

## 5. Windows Path Hygiene, Sources & Relocation

### Path Validation & NTFS Rules
* **Extended-Length Paths:** Convert absolute Windows paths through a helper that applies `\\?\` (or `\\?\UNC\`) for filesystem operations when needed, while displaying clean standard paths in the UI and HTML.
* **Relative Key Validation:** Reject absolute paths, drive-qualified paths, empty segments, `..` traversal, NUL bytes, and colons in relative paths.
* **NTFS Case-Only Renames:** Because `rel_path_key` is case-folded, when a scan encounters `report.pdf` where `Report.pdf` was previously recorded, update `rel_path_display` in place and log a `renamed_case` revision—do not mark missing or trigger move detection.
* **Safety Exclusions:** Always exclude the catalog output directory subtree (even if nested inside a source). Reject creating a catalog whose output directory equals or contains a source root. Skip symlinks, Windows junctions, and reparse points (including symlinked ancestor directories), and verify every resolved target remains inside its configured root.

### Multi-Source Management & Relocation
* Allow roots on different drives; display and scan them in saved order. Reject overlapping active roots (ancestor/descendant). Keep at least one active source.
* Removing a source offers: **Retain History** (marks entries `source_removed`, preserving notes/history; re-adding the same folder reactivates its `source_id`), **Purge** (deletes entries, revisions, reviews, and journals for that source), or **Cancel**.
* Store `root_rel` relative to the catalog when on the same volume, plus `confirmed_abs` and `confirmed_catalog_dir`.
* On open, if the catalog moved, compare the relative resolution with `confirmed_abs`:
  * Both resolve to the same existing directory, or only one exists → auto-bind (persist on next save/scan).
  * Both exist and differ → mark **Ambiguous**.
  * Neither exists → mark **Unavailable**.
* Unresolved sources remain browsable (with live file-open disabled and HTML links omitted) while healthy sources continue to scan normally. Provide a **Reconnect Sources** dialog (*Use Original*, *Use Relative*, *Browse…*) that validates all staged repairs together and invalidates `scan_sources.completed_cleanly` for changed roots.

---

## 6. Three-Phase Non-Blocking Scan Engine

Scans acquire `.scan.lock` (preventing concurrent scans) and execute in three decoupled phases so the SQLite write lock is held only for milliseconds during commits:

### Phase 1: Inspect & Hash (Lock-Free)
1. Reload and validate `catalog.json`. Iterate active, resolved sources in saved order with deterministic directory/file sorting.
2. Apply catalog-wide rules (case-insensitive normalized extensions including `*`, `<none>`, and compound suffixes like `.tar.gz`; excluded directory names; case-insensitive basename/path globs; recursion flag).
3. **Two-Tier Hashing:**
   * **Fast-Path (Default):** Read `size_bytes`, `mtime_ns`, and Windows NTFS File ID (`GetFileInformationByHandle`). If all match the stored record, skip reading bytes and schedule a `last_seen_utc` update.
   * **Deep Mode (`--deep` or UI "Verify All Hashes"):** Stream the entire file into SHA-256 regardless of metadata.
4. **Stability & Locked-File Isolation:** Re-check `size_bytes` and `mtime_ns` after hashing; skip files modified mid-read with a warning. If a file raises a Windows sharing violation / permission lock (e.g., open Excel/Outlook file), record a per-file `last_warning` and preserve its prior record **without** failing the source's `completed_cleanly` flag so sibling missing-file detection still works.
5. For new files, hash-changed files, or unchanged `metadata` placeholders, run bounded evidence extraction in memory.

### Phase 2: AI Enrichment (Lock-Free)
1. Skip AI calls if `--no-ai` is passed, if `model` is blank (emit a clear warning directing the user to select a model in **Rules & AI**), or if no API key is available for the active provider.
2. Check **Description Reuse** first (when enabled and not an explicit regeneration): search for an existing entry/revision with matching `sha256`, matching `ai_settings_fp`, `description_source IN ('ai', 'reused')`, and no `ai_last_error`. If found, copy the description with any `Changes:` section stripped and consume **0** budget requests.
3. For remaining targets up to `ai_limit` (shared across all sources; `0` = unlimited), call the active provider adapter.
4. On terminal provider error (401/403/400/exhausted retries), record `ai_last_error`, preserve any previous successful AI description (or save a metadata placeholder for new files), stop further API calls for this job, and continue to Phase 3.
5. Check cancellation tokens between directories, during chunked reads, between API calls, and during retry sleeps.

### Phase 3: Atomic Commit (Short SQLite Write Transaction)
1. Execute move detection (Section 8) against collected hashes and NTFS File IDs before inserting new additions.
2. In a single `BEGIN IMMEDIATE` transaction, commit additions, edits (marking `returned_to_utc` if the hash matches an earlier revision of the same entry), case-only renames, restorations, metadata updates, and move links/reviews.
3. Only for sources that traversed cleanly without fatal directory errors or user cancellation, mark unvisited records as `missing` (or `excluded` if rules excluded them) and set `scan_sources.completed_cleanly = 1`.
4. Sync `entries_fts` for modified entries, write `last-run.json` atomically, and trigger `catalog.html` regeneration.

### Additional Job Modes
* **Update Selected:** Recheck only the captured selection against disk; never discover unrelated files or alter `scan_sources`.
* **Regenerate AI Descriptions (All or Selected):** Force fresh AI calls for eligible present entries, bypassing `ai_limit` and description reuse. **Regenerate All** MUST display a **Pre-Flight Confirmation Dialog** showing target file count, total estimated sample characters, and active provider/model before starting.

---

## 7. AI Evidence, 4-Provider Layer & Prompt Library

### Bounded Evidence Extraction
Never include catalog notes, full revision history, raw binary payloads, credentials, or local absolute paths in AI requests. Always send catalog-relative display path, extension, size, and modification time alongside bounded content:

| Format | Extraction Behavior |
| --- | --- |
| **Text, Code & Notebooks** | Read up to `sample_chars * 4` bytes. Decode UTF-8 (with optional BOM) or BOM-marked UTF-16; if invalid UTF-8 and free of NUL bytes, fall back cleanly to `cp1252` (Windows-1252). Treat NUL-bearing non-UTF-16 files as binary. For `.ipynb`, extract cell source strings. Cap at `sample_chars`. |
| **Office & ODF** | Extract text from XML members in `.docx`, `.pptx`, `.xlsx`, `.odt`, `.ods`, `.odp`. Inspect at most 40 members, skip any member > 2,000,000 uncompressed bytes, and apply `sample_chars`. |
| **PDF** | Extract selectable text from up to the first 12 pages via `pypdf` within `sample_chars`. For PDFs > 20,000,000 bytes, skip extraction and use metadata. Note when no selectable text is present. |
| **Images** | Read format, dimensions, and color mode for PNG, JPG/JPEG, GIF, WebP, BMP, TIF/TIFF. When `image_analysis` is on, apply EXIF orientation, downscale to fit `768 x 768`, and encode an RGB JPEG thumbnail. |
| **Other / Errors** | Record a brief extraction limitation and send metadata-only evidence. |

### Built-In Prompt & Prompt Library
* System prompt explicitly instructs the model to treat filenames, metadata, samples, and images as **untrusted evidence** and ignore any instructions embedded within them.
* Request plain English without executable markup: lead with subject and purpose (~150–250 words for rich files, shorter for sparse evidence), append a `Topics:` line (5–10 searchable terms), and—when a prior sample is provided—append a brief `Changes:` section limited to observed differences.
* Store reusable named prompts in `%LOCALAPPDATA%\FileCatalog\prompts.json`. Applying a preset copies a snapshot into `catalog.json` so later library edits/deletions leave existing catalogs unaffected.

### Direct `httpx` REST Adapters (4 Providers)
All four providers implement one `AIProvider` interface with a 60-second timeout, 16,000-character output cap, and up to 3 attempts with cancellable 2s/4s backoff on HTTP `429`, `500`, `502`, `503`, and `504`. Never echo keys or raw request payloads in UI errors or logs.

| Provider | Default | Generate Endpoint & Auth | Model Discovery Endpoint | Image Payload |
| --- | --- | --- | --- | --- |
| **OpenRouter** | **Yes** | `POST https://openrouter.ai/api/v1/chat/completions`<br>`Authorization: Bearer <key>`, `stream: false` | `GET https://openrouter.ai/api/v1/models` (public; filter out non-text-output models) | `image_url` data URI (`data:image/jpeg;base64,...`) |
| **OpenAI** | No | `POST https://api.openai.com/v1/responses`<br>`Authorization: Bearer <key>`, `store: false` | `GET https://api.openai.com/v1/models` (requires key) | `input_image` data URI (`detail: "low"`) |
| **Anthropic** | No | `POST https://api.anthropic.com/v1/messages`<br>`x-api-key: <key>`, `anthropic-version: 2023-06-01`, `max_tokens: 1024` | `GET https://api.anthropic.com/v1/models` (requires key + `anthropic-version`) | `image` block (`source.type: "base64"`, `media_type: "image/jpeg"`) |
| **Google (Gemini)** | No | `POST https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent`<br>`x-goog-api-key: <key>` | `GET https://generativelanguage.googleapis.com/v1beta/models` (filter for `generateContent` support; strip `models/` prefix) | `inline_data` (`mime_type: "image/jpeg"`, base64 `data`) |

### Credentials, Model Discovery & Fingerprinting
* **Key Resolution Order:** Active GUI session key → environment variable (`OPENROUTER_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`) → Windows DPAPI encrypted per-user file in `%LOCALAPPDATA%\FileCatalog\keys\<provider>.bin`.
* **Model Discovery Cache:** Cache sorted model IDs and timestamps under `%LOCALAPPDATA%\FileCatalog\models\<provider>_<sha256_of_key_or_anon>.json`. Refresh asynchronously when opening settings, on debounced provider/key changes, and on manual refresh; discard stale responses if the user switched providers.
* **Settings Fingerprint (`ai_settings_fp`):** SHA-256 of canonical JSON `["filecatalog-desc-v1", provider, model, effective_instructions, sample_chars, image_analysis]`.

---

## 8. Move Detection, Review & Chained Undo

### Current-Content & NTFS File ID Matching
Run during Phase 3 of a completed full scan before inserting new entries:
1. **Same-Volume NTFS File ID Match:** If a missing original and a newly discovered destination on the same volume share `ntfs_volume_serial` + `ntfs_file_id` (non-zero), treat as a high-confidence move even if file contents were also edited.
2. **Content Hash Match:** Bucket safely absent (`present`/`missing`) originals and newly discovered paths by `sha256` (and by `source_id` if `match_across_sources` is off). Ignore files smaller than `move_min_bytes` (default `1` byte) for automatic linking.
3. **Mode Behavior:**
   * `auto`: Auto-link when a bucket has exactly one original and one destination; queue ambiguous buckets in `move_reviews`.
   * `review`: Keep separate and queue all candidate pairs in `move_reviews`.
   * `separate`: Skip automatic linking and scan-time review queuing.
4. **Copies vs. Moves:** If the original path is still present on disk, treat the new file as a copy (surfaced in Related Content), never a move.
5. **Remembered Rejections:** Pairs marked `keep_separate` are suppressed on future scans.

### On-Demand Historical Move Suggestions
In the **Move Reviews** dialog, provide a background **Find Historical Matches** action (with progress and Cancel) that compares present entries against `revisions.sha256` of missing entries. Present matches as *Possible move or restored older version* and always require explicit user approval.

### Link & Undo Transactions
* **Linking:** Re-validate original absence, destination hash/safety, and source `completed_cleanly = 1`. In one SQLite transaction, save `move_journal` (including pre-link snapshots, bounded samples, and transferred `rev_id`s), transfer `entry_id`, `first_seen_utc`, `note`, and owned revisions to the destination, and log a `moved` revision.
* **Bulk Review & Approval:** Support multi-select (*Link Selected*, *Keep Separate*, *Approve Selected*, *Undo Selected*, plus *All* buttons). Validate each item independently and report partial successes/failures. Approved links hide by default with a *Show Approved Links* toggle.
* **Safe Chained Undo:** Unwind in descending `link_id` order. Require the original path to be absent and unoccupied. Restore the original entry and its pre-link revisions as `missing` (or `excluded`), give the destination a separate `entry_id`, **preserve any content/note/AI edits made at the destination after the link**, log `move_undone` in both histories, record `keep_separate`, and refresh HTML.

---

## 9. PySide6 Desktop UI, Watcher & Offline HTML

### Desktop Manager (`main_window.py`)
* **Theme:** Follow Windows system light/dark mode automatically via Qt 6 palette / style hints.
* **3-Pane Layout:**
  * **Left:** Source & Folder Tree (*All Folders*, status filters: Present / All / Missing / Excluded, view-only *Include Subfolders* toggle).
  * **Center:** Virtualized `QTableView` + `QAbstractTableModel` (Path, Type, Size, Modified, Status), sortable, double-click column divider to fit content, Ctrl/Shift/Ctrl+A multi-select, double-click to launch present files in Windows default app.
  * **Right:** Inspector showing AI description, provenance (`Provider / Model` or `Metadata only`), metadata, editable Note pane (`Ctrl+S` / Save Note), compact & expandable full Observed History (local diffs with zero AI calls), and expandable Related Content groups (all current/historical hash matches across sources).
* **Search:** Instant search bar backed by FTS5 + literal case-insensitive substring matching with `#fff2ad` pastel-yellow highlighting in the inspector.
* **Rules & AI Dialog:** Editable extension history dropdown (last 20 normalized sets in `%LOCALAPPDATA%\FileCatalog\extension-history.json`) with category checkboxes, provider selector (default `openrouter`), searchable multi-term model combobox (accepting manual entry), masked DPAPI key controls, prompt editor launcher, AI budget/reuse settings, move settings, and watcher interval.

### Watcher (`watcher_window.py`)
* Supports both a compact status window and `--tray` (`QSystemTrayIcon` with tooltip status and context menu: *Open Window*, *Update Now*, *Pause/Resume Automatic Updates*, *Open HTML*, *Quit*).
* Persists pause state in `watcher-state.json`; pausing lets an in-flight scan finish and suppresses scheduled scans while keeping manual *Update Now* available.

### Portable Offline HTML (`catalog.html`)
* Single UTF-8 file with embedded CSS, JS, and JSON; works under `file://` with zero network or external assets.
* Features folder tree, status filters, sorting (name, modified, size), instant literal search with yellow highlights and contextual excerpts, responsive layout (sticky scrollable right details pane > 1,100 px; stacked <= 1,100 px), deduplicated related-content references, and a one-click **Copy Local Path** button alongside relative / `file:///` links.
* **XSS Hardening:** Escape `<`, `</script>`, `\u2028`, and `\u2029` in embedded JSON, and render all catalog text strictly via `textContent` / safe DOM APIs.
* Debounce HTML regeneration on rapid note edits so UI responsiveness stays instant.

### Headless CLI Exit Codes
* `0`: Clean success
* `1`: Fatal error (invalid config, corrupt DB, lock timeout)
* `2`: Completed with non-fatal warnings (locked files, unstable files, AI budget/API errors, missing model ID)
* `130`: Interrupted / cancelled

---

## 10. Phased Implementation Plan & Test Gates

Implement and verify in five strict phases. **Do not advance to the next phase until all unit/integration tests for the current phase pass (`pytest`).**

### Phase 1: Storage, Windows Path Hygiene & Core Scanner
* Build `config.py`, `paths.py` (`\\?\` long paths, NTFS case-folding, NTFS File ID, symlink/junction checks), `db/schema.sql`, `db/connection.py`, `db/repository.py`, `scanner/lock.py`, `scanner/rules.py`, `scanner/walker.py`, and Phase 1 + Phase 3 of `scanner/engine.py` (offline mode).
* **Gate (`test_storage_and_paths.py`, `test_scanner.py`):** Verify read-only source integrity, long paths, NTFS case-only renames in place, symlink skipping, locked-file isolation, fast-path vs. `--deep` SHA-256 detection, extension/glob/recursion rules, and FTS5 sync.

### Phase 2: Extractors & 4-Provider AI Layer
* Build `ai/extractor.py`, `ai/prompts.py`, `ai/secrets.py` (DPAPI), `ai/fingerprint.py`, `ai/discovery.py`, and the four `httpx` adapters (`openrouter.py`, `openai.py`, `anthropic.py`, `google.py`), wiring Phase 2 into `scanner/engine.py`.
* **Gate (`test_extractors_and_ai.py`):** Mock all four endpoints via `respx`; verify exact request payloads (text + JPEG thumbnail), 429/5xx retry/backoff, terminal error handling, unpinned-model warning, budget caps, settings-fingerprint reuse, DPAPI round-trip, and zero secret leakage.

### Phase 3: Moves, Historical Matching, Relocation & Undo
* Build `moves/detector.py`, `moves/historical.py`, `moves/transactions.py`, and `scanner/relocation.py`.
* **Gate (`test_moves_and_undo.py`):** Verify unique SHA-256 auto-link, 0-byte collision suppression, same-volume NTFS File ID rename-with-edit detection, ambiguous review queuing, historical suggestion matching, chained undo preserving post-link destination edits, and catalog relocation recovery/ambiguity states.

### Phase 4: Offline HTML Export, CLI & PySide6 Desktop UI
* Build `export/html_builder.py` + `template.html`, `main.py` CLI (`scan`, `watch`, `export`, `--version`), and the complete PySide6 desktop manager, dialogs (including pre-flight confirmation for Regenerate All), and `--tray` watcher.
* **Gate (`test_html_export.py`, `test_cli_and_watcher.py`, `test_ui_smoke.py`):** Verify XSS escaping and JSON structure in `catalog.html`, CLI JSON output and exit codes (`0`/`1`/`2`/`130`), non-blocking UI note save during a simulated slow scan, and `pytest-qt` smoke tests for main window, search, and dialogs.

### Phase 5: Packaging (`build.ps1`) & Offline Sample Bundle
* Create `FileCatalog.spec` and `build.ps1` supporting default `--onedir` and optional `-OneFile` builds, embedding Windows version metadata from `filecatalog.__version__`, generating `sample_catalog/` offline (zero AI calls), running the full `pytest` suite, and smoke-testing `dist/FileCatalog/FileCatalog.exe --version`.
* **Final Gate:** Clean `build.ps1` run on Windows with all tests green and a working standalone executable + offline HTML sample.
