# FileCatalog Documentation

Welcome to the **FileCatalog** documentation. FileCatalog is a standalone Windows desktop application, CLI tool, and background watcher for maintaining incremental, searchable, AI-annotated catalogs of files across one or more folders—without ever modifying your source files.

---

## User Guides

- **[Getting Started](getting-started.md)** — Running from source or standalone executables, creating your first catalog, and exploring the offline HTML viewer.
- **[Desktop Manager Guide](desktop-guide.md)** — Navigating the three-pane UI, menus, toolbar, context menus, batch notes, multi-source management, and source reconnection.
- **[File Filters Guide](filters.md)** — Scan-time rules (`extensions`, `excluded_dirs`, `excluded_globs`, `recursive`), quick sets, and browse-time filtering and search.
- **[AI Enrichment & Providers](ai-enrichment.md)** — Configuring OpenRouter, OpenAI, Anthropic, and Google Gemini; Windows DPAPI key storage; bounded content extraction; custom prompts; and description reuse.
- **[Move Tracking, Revisions & Undo](moves-and-history.md)** — Entry lifecycle states, revision history, NTFS File ID and SHA-256 move detection, historical matching, and transactional chained undo.
- **[CLI & Background Watcher](cli-and-watcher.md)** — Headless scanning (`scan`), periodic watching (`watch --tray`), HTML export (`export`), exit codes, and Task Scheduler automation.

## Reference & Architecture

- **[Configuration, Storage & Exports](configuration-and-storage.md)** — Complete `catalog.json` schema, catalog directory files, `%LOCALAPPDATA%\FileCatalog` user data, SQLite (`catalog.db`) tables, and export formats.
- **[Architecture & Development](architecture-and-development.md)** — Codebase layout, three-phase scan pipeline, Windows path/NTFS safety, XSS hardening, running tests, and building standalone executables with PyInstaller.

---

## Core Guarantees

1. **Strictly Read-Only Sources:** FileCatalog never modifies, renames, moves, or deletes source files on disk. Notes, AI descriptions, move links, exclusions, database purges, and undo actions affect catalog data only.
2. **Path-Independent Identity:** Every cataloged file is tracked by a stable UUID (`entry_id`) that survives rescans, renames, folder moves, and catalog relocations.
3. **Local-First & Portable:** Catalog directories are self-contained (`catalog.json`, `catalog.db`, `catalog.html`) and can be browsed offline in any browser without running FileCatalog.
4. **Transparent Provenance:** Every AI description records its provider, model ID, settings fingerprint, and source SHA-256 hash—clearly distinguished from metadata-only entries and reused descriptions.
