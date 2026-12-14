# Architecture & Development

This guide documents FileCatalog's internal architecture, key invariants, testing workflow, and PyInstaller build pipeline for contributors and maintainers.

---

## Module Structure

```text
src/filecatalog/
├── __init__.py                 # __version__ (single source of truth) and __app_name__
├── cli.py                      # Unified CLI router, stdio guards, console hiding, watcher launcher
├── config.py                   # catalog.json dataclasses, validation, atomic JSON writer
├── paths.py                    # \\?\ long paths, NTFS File IDs, symlink/junction guards, natural sort
├── search.py                   # Unified boolean/field-qualified query parser, relevance scorer & highlighter
├── db/
│   ├── schema.sql              # SQLite WAL + FTS5 schema
│   ├── connection.py           # Connection factory and BEGIN IMMEDIATE transaction manager
│   └── repository.py           # Typed CatalogRepository (entries, revisions, scan_sources, FTS5)
├── scanner/
│   ├── lock.py                 # Advisory .scan.lock (msvcrt on Windows, fcntl on POSIX)
│   ├── rules.py                # ScanRules (extensions, compound suffixes, excluded dirs/globs, recursion)
│   ├── relocation.py           # Multi-source relocation resolution, auto-rebind, and staged repair
│   ├── walker.py               # Deterministic DFS walker, fast-path vs deep SHA-256, stability/lock handling
│   └── engine.py               # ScanEngine: run_scan, update_selected, regenerate_ai
├── ai/
│   ├── secrets.py              # Session -> env -> Windows DPAPI key store & secret redaction
│   ├── extractor.py            # Bounded extractors (text/code, ipynb, Office/ODF, PDF, Pillow images)
│   ├── prompts.py              # Hardened system preamble, built-in prompt, Changes: parser, prompt library
│   ├── fingerprint.py          # Canonical settings fingerprint (SHA-256) for description reuse
│   ├── discovery.py            # Per-provider/key-hash model discovery cache
│   └── providers/
│       ├── base.py             # AIProvider ABC, 60s timeout, 16k output cap, cancellable retry/backoff
│       ├── openrouter.py       # OpenRouter Chat Completions adapter (default)
│       ├── openai.py           # OpenAI Responses API adapter
│       ├── anthropic.py        # Anthropic Messages API adapter
│       └── google.py           # Google Gemini generateContent adapter
├── moves/
│   ├── detector.py             # Phase 2 NTFS File ID & current-content SHA-256 move detection
│   ├── historical.py           # On-demand historical revisions.sha256 matcher
│   └── transactions.py         # Link, keep-separate, approve, and safe chained undo transactions
├── export/
│   ├── html_builder.py         # Atomic XSS-hardened catalog.html generator
│   ├── selection_export.py     # Markdown, TSV, CSV, JSON, and filtered HTML selection exporters
│   └── template.html           # Embedded offline HTML/CSS/JS viewer with search.py parity & column sorting
└── ui/
    ├── theme.py                # Fusion style + Windows light/dark palette auto-following + app icon loader
    ├── models.py               # Virtualized CatalogTableModel (filtering, natural sort, dynamic Relevance column)
    ├── workers.py              # QThread workers (ScanWorker, HistoricalMatchWorker, ModelDiscoveryWorker)
    ├── main_window.py          # 3-pane Desktop Manager, menus, context menus, inspector, MRU
    ├── watcher_window.py       # Compact watcher window + QSystemTrayIcon + watcher-state.json
    ├── assets/                 # filecatalog.ico and filecatalog.png
    └── dialogs/                # RulesAIDialog, PromptEditorDialog, SourcesDialog, ReconnectSourcesDialog,
                                # MovesDialog, BatchNotesDialog, PreflightRegenerateDialog
```

---

## Three-Phase Non-Blocking Scan Pipeline

`ScanEngine.run_scan()` executes in three distinct phases so that disk I/O and slow AI HTTP calls **never** hold SQLite write locks:

```text
Phase 1: Inspect & Hash (Lock-Free)
  • Acquire advisory .scan.lock and resolve active sources (auto-rebinding unambiguous moves).
  • Deterministically walk each healthy source (case-folded sorted DFS).
  • Fast-path skip hashing when size_bytes, mtime_ns, and NTFS File ID match an existing present entry
    (unless --deep is set).
  • Stream-hash changed/new files in 256 KB chunks; detect mid-hash modifications ('unstable')
    and Windows sharing/access locks (winerror 5, 32, 33 -> 'locked').
  • Extract bounded evidence (text/image) for files needing AI or added/edited.
          │
          ▼
Phase 2: Up-Front Commit (Short BEGIN IMMEDIATE SQLite Transaction)
  • Run move detection (NTFS File ID, then SHA-256) against safely absent originals.
  • Commit added, edited, restored, renamed_case, unchanged, locked, and unstable updates,
    refreshing live rows to preserve any concurrent note edits made during Phase 1.
  • Mark unvisited entries 'missing' or 'excluded' ONLY for cleanly traversed sources.
  • Insert deferred move_reviews and sync entries_fts for touched entries.
  • Notify UI callback so newly discovered files appear immediately in the table.
          │
          ▼
Phase 3: Incremental AI Enrichment (Lock-Free HTTP + Per-Item Commit)
  • For each item with needs_ai: check description reuse (sha256 + ai_settings_fp) first,
    then call the configured AIProvider adapter over httpx (60s timeout, 3 attempts, 2s/4s backoff).
  • After EACH item completes (or errors), commit it in its own short BEGIN IMMEDIATE transaction,
    append an 'ai_updated' revision, sync FTS5, and notify the UI to refresh live.
  • Rebuild catalog.html atomically and write last-run.json.
```

Cancellation (`threading.Event`) is checked between directories, between 256 KB hash chunks, before each AI call, and during retry backoff sleeps. If cancelled after Phase 2 or mid-Phase 3, all already-committed changes are retained and `catalog.html` is still rebuilt to stay consistent with `catalog.db`.

---

## Windows Safety & Security Engineering

### Path Hygiene & NTFS Safety (`paths.py`)

- **Extended-Length Paths:** `to_fs_path()` prepends `\\?\` (or `\\?\UNC\` for network shares) for Win32 filesystem operations, supporting paths longer than 260 characters, while `strip_extended_prefix()` removes it before storing or displaying paths.
- **Relative Path Validation:** `validate_rel_path()` normalizes separators to `/`, and rejects empty strings, NUL bytes, colons, leading slashes, and `.` / `..` traversal segments. Case-folded keys (`rel_path_key`) match NTFS case-insensitivity while preserving exact casing in `rel_path_display`.
- **Symlink & Junction Guards:** `is_reparse_or_symlink()` checks Win32 `FILE_ATTRIBUTE_REPARSE_POINT` (`0x0400`) and `os.lstat`; `is_safe_within_root()` verifies no reparse ancestor exists inside the root and that `os.path.realpath` stays within the source root.
- **NTFS File IDs:** `get_ntfs_file_id()` opens files with `FILE_READ_ATTRIBUTES` and full sharing (`FILE_SHARE_READ | WRITE | DELETE`) via `CreateFileW` + `GetFileInformationByHandle` to extract `(dwVolumeSerialNumber, 64-bit FileIndex)` without locking source files.
- **Transient Lock Retries:** `atomic_replace()` retries `os.replace()` up to 8 times with linear backoff when Windows reports sharing/permission errors (`winerror` `5`, `32`, `33`) caused by Dropbox, OneDrive, or antivirus scanners.

### Offline HTML XSS Hardening & Search Parity (`search.py`, `export/html_builder.py`, `template.html`)

- **Desktop / HTML Search Parity:** `src/filecatalog/search.py` implements the forgiving boolean/field-qualified parser, diacritic-insensitive matcher, raw-point relevance scorer, and field-aware highlighter used by `CatalogRepository` and `MainWindow`. The client-side JavaScript engine embedded in `template.html` mirrors the exact same tokenizer, AST precedence (`NOT` > `AND` > `OR`), field aliases, `status:` override, relevance weights, and `build_history_search_text()` compact history indexing.
- **XSS Hardening:** Page titles are escaped with `html.escape(page_title, quote=True)`. Embedded catalog JSON is serialized via `safe_embed_json()`, escaping `&` (`\u0026`), `<` (`\u003c`), `>` (`\u003e`), U+2028, and U+2029 so untrusted filenames, notes, or AI outputs cannot break out of `<script type="application/json">`. Client-side rendering in `template.html` constructs DOM nodes with `textContent` rather than raw HTML interpolation.

---

## Running Tests

Install development dependencies and run the full `pytest` suite:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\pytest.exe -v
```

### Test Suite Coverage (`tests/`)

| Test File | Scope |
| --- | --- |
| `test_storage_and_paths.py` | `catalog.json` validation, atomic writes, `\\?\` paths, symlink guards, SQLite schema, FTS5 search. |
| `test_search.py` | Unified search parser, boolean/field-qualified evaluation, diacritic normalization, relevance scoring, Desktop/HTML parity, dynamic Relevance column, and `status:` override. |
| `test_scanner.py` | Rules, compound suffixes, fast-path vs deep hashing, relocation, `.scan.lock`, `update_selected`. |
| `test_moves_and_undo.py` | NTFS File ID & SHA-256 move detection, review linking, historical search, chained undo, `keep_separate`. |
| `test_extractors_and_ai.py` | Bounded extractors, DPAPI secrets, settings fingerprint, prompt library, mocked HTTP provider adapters (`respx`), upfront commit + incremental AI persistence. |
| `test_html_export.py` | `catalog.html` generation, XSS escaping, selection exports (CSV/JSON/Markdown/TSV/HTML). |
| `test_cli_and_watcher.py` | CLI argument parsing, exit codes, JSON output, watcher state & launcher generation. |
| `test_ui_smoke.py` | PySide6 main window, dialogs, recent catalogs MRU, natural numeric sorting, model combobox filtering (`pytest-qt`). |
| `test_context_menu.py` | Table multi-select context menu actions, batch notes, exclusions, database purge. |
| `test_folder_context_menu.py` | Folder tree context menu actions across All Folders, Source, and Subfolder scopes. |

> **Tip:** Tests isolate per-user state using the `FILECATALOG_DATA_DIR` environment variable so they never overwrite your real DPAPI keys, prompt library, or recent catalogs. On Windows, if `%TEMP%\pytest-of-<user>` has permission issues, pass `--basetemp="$env:TEMP\filecatalog_pytest"` (as `build.ps1` does).

---

## Building Standalone Executables

Use `build.ps1` in the repository root to execute the end-to-end release pipeline:

```powershell
# Default --onedir build -> dist\FileCatalog\FileCatalog.exe & FileCatalogW.exe
.\build.ps1

# Single-file build -> dist\FileCatalog.exe & FileCatalogW.exe
.\build.ps1 -OneFile

# Skip pytest before packaging (development iteration only)
.\build.ps1 -SkipTests
```

### What `build.ps1` Does

1. Reads `filecatalog.__version__` from `src/filecatalog/__init__.py` as the single version source of truth (also embedded into Win32 `VSVersionInfo` by `FileCatalog.spec`).
2. Runs the full `pytest` suite (unless `-SkipTests` is passed).
3. Regenerates the offline `sample_catalog/` demo fixture (zero AI calls, includes duplicate files, media, code, a catalog note, and `sample_catalog/_catalog/catalog.html`).
4. Runs PyInstaller using `FileCatalog.spec`, bundling `schema.sql`, `template.html`, `filecatalog.ico`, and `filecatalog.png`, and excluding unused Qt/test modules (`QtWebEngine`, `QtQml`, `QtMultimedia`, `pytest`, etc.) to keep binaries lean.
5. Smoke-tests `FileCatalog.exe --version` and `FileCatalog.exe export --catalog sample_catalog\_catalog`, verifying both `FileCatalog.exe` and `FileCatalogW.exe` exist.
