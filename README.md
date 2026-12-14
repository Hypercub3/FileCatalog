# FileCatalog

A standalone Windows desktop application for maintaining incremental, searchable, AI-annotated catalogs of files across one or more folders.

FileCatalog combines a **PySide6 (Qt 6) desktop manager**, a **portable offline HTML catalog**, and a **CLI / system-tray watcher** backed by a single SQLite (WAL + FTS5) engine.

---

## Core Design Principles

1. **Strictly Read-Only Sources** — Source files are never modified, moved, renamed, or deleted. All notes, AI descriptions, move links, deletions, and undo actions affect catalog data only.
2. **Identity Independent of Path** — Every cataloged file receives a stable UUID (`entry_id`) that survives rescans, renames, folder moves, and catalog relocations.
3. **Non-Blocking, Local-First Operation** — Browsing, searching, note editing, and move reviews stay responsive while scans and AI requests run in the background.
4. **Transparent Provenance** — Every AI-generated description records its provider, model ID, prompt settings fingerprint, and source SHA-256 hash, clearly separated from metadata-only entries.
5. **Zero-Install Portability** — Packages as a standalone Windows executable requiring no Python installation, with self-contained, relocatable catalog folders.

---

## Key Features

- **Multi-Source Incremental Scanning**
  - Three-phase pipeline (*Inspect & Hash -> Up-Front SQLite Commit -> Incremental AI Enrichment*) with cancellation support and advisory `.scan.lock` protection—newly discovered files appear immediately and completed AI descriptions survive cancellation.
  - Fast-path metadata checks (size, mtime, NTFS File ID) with optional `--deep` full SHA-256 hashing.
  - Configurable inclusion/exclusion rules (extensions, compound suffixes, `<none>` extensionless files, excluded directories, glob patterns, recursion depth) and Windows `\\?\` long-path support.
  - Automatic relocation detection and guided source reconnection when folders or catalogs move.
- **Move & Rename Tracking with Undo**
  - Detects moved or renamed files via SHA-256 content hashes and same-volume NTFS File IDs (including across sources).
  - Supports `auto`, `review`, and `separate` move modes, on-demand historical revision matching, and full transactional undo via `move_journal`.
- **Multi-Provider AI Annotation**
  - Built-in direct `httpx` adapters for **OpenRouter** (default), **OpenAI**, **Anthropic**, and **Google Gemini**—no heavy vendor SDKs.
  - Bounded content extraction for:
    - Plain text, source code, and Jupyter notebooks (`.ipynb`)
    - Office & OpenDocument files (`.docx`, `.pptx`, `.xlsx`, `.odt`, `.ods`, `.odp`)
    - PDF documents (`.pdf`, via `pypdf`)
    - Images (`.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.bmp`, `.tif`, `.tiff`, via `Pillow`)
  - Optional description reuse for identical content hashes matching the same settings fingerprint.
  - Per-user prompt library and prompt-injection hardening.
- **Unified Search & Desktop UI**
  - SQLite WAL database with FTS5 full-text search plus a shared boolean/field-qualified query engine (`"..."` phrases, `OR` / `|`, `-` / `NOT`, `( ... )` grouping, and `path:`, `name:`, `ext:`, `desc:`, `note:`, `hash:`, `status:`, `prov:`, `history:`, `source:` prefixes) with case- and diacritic-insensitive matching, `status:` filter override, dynamic **Relevance** column with per-field scoring tooltips, and field-aware yellow highlighting.
  - Three-pane Qt 6 interface (folder tree, virtualized natural-sorted table, and inspector panel) with automatic Windows light/dark theme following, persistent **Recent Catalogs** dropdown, and scope-aware file-table and folder-tree context menus (batch notes, quick exclusions, Markdown/TSV copy, CSV/JSON/HTML selection export, and database purge of non-present entries).
- **Self-Contained Offline HTML Export**
  - Generates a single, XSS-hardened `catalog.html` with embedded CSS/JS and 100% search parity with the Desktop Manager—supporting the same boolean/field-qualified query parser, dynamic **Relevance** column, clickable column sorting, field-aware highlighting with contextual excerpts, and revision history inspection in any browser without running FileCatalog.
- **Background Watcher & System Tray**
  - Periodic scanning in a dedicated watcher window or minimized to the Windows system tray (`--tray`), with Pause/Resume and Update Now controls.
  - Can generate lightweight `watch-catalog.cmd` or `Watch FileCatalog.lnk` launchers inside any catalog folder.

---

## Documentation

Full user and developer guides live in [`docs/`](docs/README.md):

- **[Getting Started](docs/getting-started.md)** — Installation, standalone executables, first catalog, and offline HTML viewer
- **[Desktop Manager Guide](docs/desktop-guide.md)** — Three-pane layout, menus, context menus, batch notes, and source reconnection
- **[File Filters & Search Guide](docs/filters.md)** — Scan-time rules, browse-time filters, search query syntax, and relevance scoring
- **[AI Enrichment & Providers](docs/ai-enrichment.md)** — OpenRouter, OpenAI, Anthropic, Google Gemini, DPAPI keys, extractors, prompts, and reuse
- **[Move Tracking, Revisions & Undo](docs/moves-and-history.md)** — Lifecycle states, NTFS File ID & SHA-256 moves, historical matching, and chained undo
- **[CLI & Background Watcher](docs/cli-and-watcher.md)** — `scan`, `watch --tray`, `export`, exit codes, and Task Scheduler automation
- **[Configuration, Storage & Exports](docs/configuration-and-storage.md)** — `catalog.json`, `%LOCALAPPDATA%\FileCatalog`, SQLite schema, and export formats
- **[Architecture & Development](docs/architecture-and-development.md)** — Module layout, three-phase scan pipeline, Windows safety invariants, tests, and PyInstaller builds

---

## Requirements

- **OS:** Windows (uses Windows DPAPI for encrypted key storage and `kernel32` NTFS File IDs)
- **Python:** 3.12+ (for running from source or building)
- **Runtime Dependencies:** `PySide6>=6.7`, `httpx>=0.27`, `pypdf>=4.0`, `Pillow>=10.0`
- **Dev/Build Dependencies:** `pytest>=8.0`, `pytest-qt>=4.4`, `respx>=0.21`, `pyinstaller>=6.6`

---

## Getting Started

### 1. Run from Source

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

Launch the desktop GUI:

```powershell
.\.venv\Scripts\python.exe main.py
```

Or use the included launchers in the repository root:
- **`Launch FileCatalog.vbs`** — Launches the GUI silently without a console window.
- **`Launch FileCatalog.bat`** — Launches the GUI via `pythonw.exe` (using `.venv` if present).

### 2. Run the Standalone Executable

After building (see [Building Standalone Executables](#building-standalone-executables)):
- **`dist\FileCatalog\FileCatalogW.exe`** — Windowless GUI executable (best for shortcuts and double-clicking).
- **`dist\FileCatalog\FileCatalog.exe`** — Unified CLI + GUI executable.

---

## CLI Usage

Both `python main.py` (or installed `filecatalog`) and `FileCatalog.exe` share the same unified CLI:

| Mode | Command | Description |
| --- | --- | --- |
| **Desktop Manager** | `FileCatalog.exe [catalog_dir]` | Opens the PySide6 GUI, optionally loading `catalog_dir`. |
| **Headless Scan** | `FileCatalog.exe scan --catalog <dir> [--deep] [--no-ai] [--json]` | Runs a one-shot scan and updates `catalog.html` (ideal for Task Scheduler or scripts). |
| **Watcher** | `FileCatalog.exe watch --catalog <dir> [--tray]` | Runs periodic background scans in a window or minimized to the system tray. |
| **HTML Export** | `FileCatalog.exe export --catalog <dir>` | Rebuilds `catalog.html` from `catalog.db` and `catalog.json`. |
| **Version** | `FileCatalog.exe --version` | Prints the application version and exits `0`. |

### Scan Exit Codes

| Exit Code | Meaning |
| --- | --- |
| `0` | Scan completed cleanly |
| `1` | Fatal error |
| `2` | Scan completed with warnings |
| `130` | Cancelled by user (`Ctrl+C`) |

### Examples

```powershell
# Run an offline (no-AI) deep scan and emit JSON output
FileCatalog.exe scan --catalog "D:\MyCatalog" --deep --no-ai --json

# Rebuild the offline HTML viewer without rescanning
FileCatalog.exe export --catalog "D:\MyCatalog"

# Start the background watcher minimized to the system tray
FileCatalog.exe watch --catalog "D:\MyCatalog" --tray
```

---

## AI Providers & API Keys

FileCatalog supports four AI providers:

| Provider | Config ID | Environment Variable |
| --- | --- | --- |
| **OpenRouter** *(default)* | `openrouter` | `OPENROUTER_API_KEY` |
| **OpenAI** | `openai` | `OPENAI_API_KEY` |
| **Anthropic** | `anthropic` | `ANTHROPIC_API_KEY` |
| **Google Gemini** | `google` | `GEMINI_API_KEY` |

API keys are resolved in the following order:
1. **Session key** (in-memory only, entered in the GUI for the current session)
2. **Environment variable** (listed above)
3. **Windows DPAPI encrypted key store** (`%LOCALAPPDATA%\FileCatalog\keys\<provider>.bin`, encrypted for the current Windows user via `CryptProtectData`)

API keys are never written to `catalog.json`, `catalog.db`, or `catalog.html`.

---

## Catalog Directory Layout

A catalog folder is self-contained and relocatable:

```text
<catalog_dir>/
├── catalog.json          # Sources, scan rules, AI provider/model settings, move & watcher config
├── catalog.db            # SQLite database (WAL mode, FTS5 index, revisions, move reviews & journal)
├── catalog.html          # Self-contained offline HTML viewer
├── .scan.lock            # Advisory lock file preventing concurrent scans
└── watch-catalog.cmd     # Optional generated launcher for tray watcher
```

---

## Building Standalone Executables

Use `build.ps1` to run the full test suite, generate the offline `sample_catalog/` demo fixture, package with PyInstaller, and smoke-test the resulting binaries:

```powershell
# Default --onedir build (dist\FileCatalog\FileCatalog.exe + FileCatalogW.exe)
.\build.ps1

# Single-file executables (dist\FileCatalog.exe + FileCatalogW.exe)
.\build.ps1 -OneFile

# Skip pytest before packaging (not recommended for release builds)
.\build.ps1 -SkipTests
```

---

## Running Tests

```powershell
.\.venv\Scripts\pytest.exe -v
```

The test suite covers storage/path handling, scanning, unified search and relevance scoring, move detection and undo, extractors and mocked AI providers (`respx`), HTML and selection exports, CLI/watcher behavior, and PySide6 UI/context-menu tests (`pytest-qt`).

---

## Repository Structure

```text
FileCatalog/
├── main.py                         # Top-level entry point (PyInstaller & CLI)
├── pyproject.toml                  # Project metadata, dependencies, and entry points
├── build.ps1                       # Test, sample catalog, PyInstaller build, and smoke-test script
├── FileCatalog.spec                # PyInstaller specification (FileCatalog.exe & FileCatalogW.exe)
├── FILECATALOG_BUILD_SPEC.md       # Detailed architectural & implementation specification
├── CHANGELOG.md                    # Release changelog
├── SYNC.md                         # Maintenance and release sync workflow
├── Launch FileCatalog.vbs          # Silent Windows GUI launcher
├── Launch FileCatalog.bat          # Batch GUI launcher
├── docs/                           # User and developer documentation guides
├── sample_catalog/                 # Offline sample catalog generated during builds
├── src/filecatalog/
│   ├── cli.py                      # Unified CLI router & watcher launcher helper
│   ├── config.py                   # catalog.json schema, validation, and atomic save
│   ├── paths.py                    # Windows \\?\ long paths, NTFS File IDs, overlap, symlink & natural sort
│   ├── search.py                   # Unified boolean/field-qualified search parser, relevance scorer & highlighter
│   ├── db/                         # SQLite WAL connection, schema.sql (FTS5), and repository
│   ├── scanner/                    # 3-phase scan engine, walker, rules, lock, relocation
│   ├── ai/                         # Extractors, prompts, DPAPI secrets, fingerprinting, provider adapters
│   ├── moves/                      # Move detection, historical matching, and undo transactions
│   ├── export/                     # Offline HTML builder, selection exporters (CSV/JSON/MD/TSV/HTML) & template
│   └── ui/                         # PySide6 main window, models, workers, watcher, dialogs, theme, icon assets
└── tests/                          # Automated pytest suite
```
