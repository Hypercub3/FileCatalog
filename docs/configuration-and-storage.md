# Configuration, Storage & Exports

FileCatalog keeps catalog data self-contained inside each catalog directory while storing per-user secrets, caches, and UI history under `%LOCALAPPDATA%\FileCatalog`.

---

## Catalog Directory Layout

```text
<catalog_dir>/
├── catalog.json          # Validated configuration (sources, rules, AI, move & watcher settings)
├── catalog.db            # SQLite database (WAL mode, FTS5 full-text index)
├── catalog.db-wal        # SQLite WAL journal (present while open/active)
├── catalog.db-shm        # SQLite shared-memory index (present while open/active)
├── catalog.html          # Self-contained offline HTML viewer
├── .scan.lock            # Advisory OS lock file preventing concurrent scans
├── last-run.json         # Summary JSON from the most recent scan
├── watcher-state.json    # Created by watcher when pause state is toggled
└── watch-catalog.cmd     # Optional generated launcher for the tray watcher
```

All JSON files and `catalog.html` are written atomically (temp file in the same directory + `fsync` + Windows retry-safe `os.replace` to handle Dropbox/OneDrive/antivirus transient locks).

---

## `catalog.json` Schema Reference

Validated by `filecatalog.config.CatalogConfig` on every load and save.

### Top-Level Keys

| Key | Type | Default | Constraints / Notes |
| --- | --- | --- | --- |
| `schema_version` | `int` | `1` | Must be `1`. |
| `title` | `str` | `"File catalog"` | Must be non-blank. |
| `sources` | `list[object]` | `[]` | Ordered list of source definitions (see below). At least one source must have `active: true`, and active roots cannot overlap or be equal to/inside `<catalog_dir>`. |
| `extensions` | `list[str]` | `["*"]` | Normalized lowercase allowlist (e.g., `[".pdf", ".tar.gz", "<none>"]`). Including `"*"` normalizes to `["*"]`. |
| `excluded_dirs` | `list[str]` | `[".git", ".venv", "node_modules", "__pycache__"]` | Case-insensitive directory basenames skipped at any depth. |
| `excluded_globs` | `list[str]` | `[]` | Case-insensitive `fnmatch` patterns matched against both basenames and forward-slash relative paths. |
| `recursive` | `bool` | `true` | Descend into subdirectories (`true`) or top-level files only (`false`). |
| `provider` | `str` | `"openrouter"` | One of `"openrouter"`, `"openai"`, `"anthropic"`, `"google"`. |
| `model` | `str` | `""` | Active model ID for `provider`. |
| `provider_models` | `dict[str, str]` | `{}` | Remembered last-used model ID per supported provider. |
| `instructions` | `str` | `""` | Custom AI cataloging prompt snapshot; blank uses the built-in hardened prompt. |
| `prompt_title` | `str` | `""` | Optional display title for the active prompt snapshot. |
| `sample_chars` | `int` | `12000` | Integer `500–50000`. Maximum extracted characters per file. |
| `ai_limit` | `int` | `50` | Integer `0–10000`. Max API calls per scan (`0` = unlimited). |
| `image_analysis` | `bool` | `true` | Send downscaled JPEG previews (`768×768`) for supported image formats. |
| `reuse_descriptions` | `bool` | `false` | Reuse prior clean AI descriptions when `sha256` and `ai_settings_fp` match. |
| `move_mode` | `str` | `"auto"` | One of `"auto"`, `"review"`, `"separate"`. |
| `move_min_bytes` | `int` | `1` | Non-negative integer. Minimum file size for SHA-256 move matching. |
| `match_across_sources` | `bool` | `true` | Allow move detection across different sources in the same catalog. |
| `watch_seconds` | `int` | `60` | Integer `10–86400`. Polling interval in seconds for `watch`. |

### Source Entry Object (`sources[]`)

| Key | Type | Description |
| --- | --- | --- |
| `source_id` | `str` | Unique UUIDv4 hex identifier for this source. |
| `label` | `str` | Human-readable display label (defaults to folder name). |
| `root_rel` | `str \| null` | Forward-slash relative path from `<catalog_dir>` to the source root (`null` if on a different Windows drive). |
| `confirmed_abs` | `str` | Last confirmed normalized absolute path to the source root. |
| `confirmed_catalog_dir` | `str` | Absolute path of `<catalog_dir>` when this binding was confirmed (used to detect catalog relocation). |
| `active` | `bool` | `true` for active sources; `false` for removed sources whose history is retained. |

---

## Per-User Application Data (`%LOCALAPPDATA%\FileCatalog`)

User-scoped state is stored outside individual catalogs (can be overridden for testing or portable setups via the `FILECATALOG_DATA_DIR` environment variable):

| Path | Purpose |
| --- | --- |
| `keys\<provider>.bin` | Windows DPAPI-encrypted API keys (`openrouter.bin`, `openai.bin`, `anthropic.bin`, `google.bin`). |
| `models\<provider>_<key_tag>.json` | Cached model discovery lists keyed by provider and 16-char SHA-256 prefix of the API key (or `anon`). |
| `prompts.json` | Per-user reusable AI prompt presets (`[{"title": "...", "instructions": "..."}]`). |
| `recent-catalogs.json` | Most-recently-used catalog list (up to 15 entries with path and cached title). |
| `extension-history.json` | Previously saved extension filter strings (up to 20 entries). |
| `startup-error.log` | Crash tracebacks recorded when windowless launches (`FileCatalogW.exe` / `pythonw.exe`) fail at startup. |

---

## SQLite Database Schema (`catalog.db`)

Opened with `PRAGMA journal_mode = WAL`, `PRAGMA foreign_keys = ON`, and `PRAGMA busy_timeout = 5000` (schema defined in `src/filecatalog/db/schema.sql`).

### Tables & Indexes

| Table | Purpose & Key Columns |
| --- | --- |
| `entries` | Current state of every cataloged file. Primary key `entry_id` (UUIDv4 hex); unique constraint `(source_id, rel_path_key)`. Stores `rel_path_display`, `extension`, `status`, `sha256`, `size_bytes`, `mtime_ns`, `ntfs_volume_serial`, `ntfs_file_id`, `first_seen_utc`, `last_seen_utc`, `note`, `description`, `description_source` (`metadata`/`ai`/`reused`), AI provenance (`ai_provider`, `ai_model`, `ai_described_sha256`, `ai_settings_fp`, `ai_last_error`), reuse links, `current_sample`, `prior_sample`, and `last_warning`. Indexed on `sha256`, `(source_id, status)`, and `(ntfs_volume_serial, ntfs_file_id)`. |
| `revisions` | Append-only event history (`rev_id` autoincrement, `entry_id` cascading FK). Records `observed_utc`, `event_type`, `observed_source_id`, `observed_rel_path`, `status`, file stats, `note`, `description`, AI provenance, `move_from_path`, `move_to_path`, `returned_to_utc`, `reused_from_path`, `reused_from_utc`, and `ai_changes_excerpt`. Indexed on `(entry_id, observed_utc DESC, rev_id DESC)` and `sha256`. |
| `scan_sources` | Tracks `last_full_scan_utc`, `completed_cleanly` (`0` or `1`), and `root_fingerprint` (SHA-256 of case-folded root path) per `source_id`. |
| `move_reviews` | Pending, linked, or suppressed (`keep_separate`) move candidates (`kind`: `current`, `historical`, `ntfs_id`; unique on `(orig_entry_id, dest_entry_id, kind)`). |
| `move_journal` | Transactional undo log storing `linked_utc`, `kind` (`auto`, `review_current`, `review_historical`, `ntfs_id`), `approved`, `orig_entry_id`, `dest_entry_id`, full `orig_snapshot_json`, optional `dest_snapshot_json`, and `transferred_rev_ids`. |
| `entries_fts` | FTS5 virtual table (`tokenize = 'unicode61 remove_diacritics 2'`) indexing `rel_path_display`, `description`, `note`, `ai_provenance`, `status`, `sha256`, and compact `history_text` (built by `build_history_search_text()` from event types, observed/moved paths, and AI change excerpts—excluding superseded notes/descriptions, with `entry_id UNINDEXED`). Raw `current_sample`/`prior_sample` are deliberately excluded. |

---

## Export Formats

FileCatalog exports curated catalog data in multiple formats—raw extracted text samples (`current_sample` / `prior_sample`) and API keys are **never** exported.

| Format | Trigger | Details |
| --- | --- | --- |
| **Offline HTML (`catalog.html`)** | Automatic after scans, **Catalog → Export HTML Now**, `FileCatalog.exe export`, or **Export Selected → Offline HTML Report** | Single self-contained HTML file with embedded CSS/JS, XSS-escaped JSON payload (`schema_version`, `title`, `generated_utc`, `sources`, `entries`, deduplicated `related` hash map), and full Desktop search parity (boolean/field-qualified parser, dynamic **Relevance** column, clickable column sorting, and field-aware highlighting/excerpts). Links to present files use relative URLs when on the same volume, falling back to `file:///` URIs. |
| **CSV (`.csv`)** | Context menu **Export Selected / Export Folder / Export Source** | UTF-8 with BOM (`utf-8-sig`) for clean Excel opening. Columns: `entry_id`, `source_label`, `rel_path_display`, `full_path`, `extension`, `status`, `size_bytes`, `mtime_utc`, `first_seen_utc`, `last_seen_utc`, `sha256`, `provenance`, `description`, `note`. |
| **JSON (`.json`)** | Context menu **Export Selected / Export Folder / Export Source** | Structured UTF-8 JSON with `schema_version: 1`, `catalog_title`, `exported_utc`, `entry_count`, and `entries[]` using the same curated fields as CSV. |
| **Markdown Summary** | Context menu **Copy → Markdown Summary** | GitHub-Flavored Markdown table (`Path`, `Type`, `Size`, `Status`, `Description`, `Note`, plus `Source` in multi-source catalogs) with pipes and newlines escaped. |
| **TSV Summary** | Context menu **Copy → TSV Summary** | Tab-separated rows (`Path`, `Type`, `Size`, `Modified`, `Status`, `SHA-256`, `Description`, `Note`, plus `Source` in multi-source catalogs) ready to paste into spreadsheets. |
