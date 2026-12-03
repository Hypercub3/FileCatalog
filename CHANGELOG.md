# Changelog

All notable changes to **FileCatalog** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.0.0] - 2026-12-02

Initial release of **FileCatalog**, a standalone Windows desktop application for maintaining incremental, searchable, AI-annotated file catalogs.

### Added

#### Core Engine & Storage
- **SQLite WAL & FTS5 Database (`catalog.db`):** Full-text search across paths, descriptions, notes, AI provenance, status, SHA-256 hashes, and revision history, with path-independent UUID (`entry_id`) tracking.
- **Configuration (`catalog.json`):** Validated schema with atomic saves, multi-source management, extension/directory/glob exclusion rules, move detection settings, and watcher interval configuration.
- **Windows Path & Filesystem Handling:** Support for `\\?\` long paths, NTFS case-folding, 64-bit NTFS File IDs (`GetFileInformationByHandle`), symlink/junction guards, and source overlap validation.
- **Three-Phase Non-Blocking Scanner:** *Inspect -> AI Enrichment -> Atomic Commit* pipeline with cancellation support, advisory `.scan.lock` concurrency protection, fast-path metadata checks, optional `--deep` SHA-256 hashing, and source relocation detection/reconnection.

#### Move Detection & Undo
- **Move & Rename Tracking:** Automatic and reviewable move detection using SHA-256 content hashes and same-volume NTFS File IDs (including cross-source matching).
- **Historical Revision Matching & Chained Undo:** On-demand historical hash matching and transactional `move_journal` undo/approve/keep-separate workflows.

#### AI Annotation & Content Extraction
- **Multi-Provider AI Support:** Direct `httpx` adapters for **OpenRouter** (default), **OpenAI**, **Anthropic**, and **Google Gemini** with proper-cased provider display names, async model discovery, and retry/backoff handling.
- **Bounded Content Extractors:** Text, source code, Jupyter notebooks (`.ipynb`), Office/OpenDocument files (`.docx`, `.pptx`, `.xlsx`, `.odt`, `.ods`, `.odp`), PDFs (`pypdf`), and images (`Pillow`).
- **Secure Credential Resolution:** Session -> environment variable -> Windows DPAPI encrypted per-user key store (`%LOCALAPPDATA%\FileCatalog\keys\`).
- **Prompt Library & Description Reuse:** Per-user prompt library, prompt-injection hardening, and settings-fingerprinted description reuse for identical content hashes.

#### Desktop GUI & Offline Export
- **PySide6 (Qt 6) Desktop Manager:** Three-pane interface (folder tree, virtualized sortable/filterable table, and inspector panel) with automatic Windows light/dark theme following.
- **Persistent Recent Catalogs Dropdown:** Toolbar and Catalog menu MRU list (up to 15 entries stored in `%LOCALAPPDATA%\FileCatalog\recent-catalogs.json`) with case-insensitive deduplication, title syncing, scan-active guards, and stale-path cleanup.
- **Rules & AI Settings Dialog:** Content-driven, screen-aware auto-sizing across DPI scales and resolutions, plus a unified `SearchableModelComboBox` supporting live case-insensitive, space-separated AND filtering and manual model ID entry.
- **Self-Contained Offline HTML Export (`catalog.html`):** XSS-hardened, standalone responsive HTML viewer with embedded CSS/JS for browsing, filtering, and inspecting revision history.

#### CLI, Background Watcher & Packaging
- **Unified CLI:** `FileCatalog.exe` supporting GUI launch, one-shot headless `scan` (`--deep`, `--no-ai`, `--json`), periodic `watch` (`--tray`), `export`, and `--version`.
- **Background Watcher & System Tray:** Windowed and `QSystemTrayIcon` watcher with Pause/Resume and Update Now controls, plus lightweight `watch-catalog.cmd` / `Watch FileCatalog.lnk` launcher generation.
- **Windowless GUI Executable & Crash Reporting:** Added `FileCatalogW.exe` (`console=False`) build target, `filecatalogw` entry point, `None` stdout/stderr guards, and startup crash logging/dialogs in `%LOCALAPPDATA%\FileCatalog\startup-error.log`.
- **Portable Launchers & Build Pipeline:** Added `Launch FileCatalog.bat`, `Launch FileCatalog.vbs`, PyInstaller `FileCatalog.spec` (`--onedir` and `-OneFile`), `build.ps1` with offline `sample_catalog/` generation and binary smoke tests, and a comprehensive `pytest` / `pytest-qt` / `respx` test suite.
- **Documentation:** Added project `README.md` and `CHANGELOG.md`.
