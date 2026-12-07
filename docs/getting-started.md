# Getting Started

This guide covers installing or launching FileCatalog on Windows, creating your first catalog, running a scan, and opening the standalone offline HTML viewer.

---

## System Requirements

- **Operating System:** Windows (uses Windows DPAPI for encrypted API key storage and Win32 `kernel32` calls for NTFS File IDs and `\\?\` extended-length paths).
- **Standalone Executable:** No Python installation required.
- **Running from Source:** Python 3.12+ with dependencies from `pyproject.toml`:
  - Runtime: `PySide6>=6.7`, `httpx>=0.27`, `pypdf>=4.0`, `Pillow>=10.0`
  - Dev / Build: `pytest>=8.0`, `pytest-qt>=4.4`, `respx>=0.21`, `pyinstaller>=6.6`

---

## Launching FileCatalog

### Option 1: Standalone Executables

When built via `build.ps1` (see [Architecture & Development](architecture-and-development.md#building-standalone-executables)), two executables are produced:

| Executable | Mode | Best For |
| --- | --- | --- |
| `FileCatalogW.exe` | Windowless GUI (`console=False`) | Double-clicking, desktop/Start Menu shortcuts, and silent watcher launchers. |
| `FileCatalog.exe` | Unified CLI + GUI (`console=True`) | Running CLI subcommands (`scan`, `watch`, `export`, `--version`) from PowerShell, Command Prompt, or Task Scheduler. Automatically hides its auto-spawned console if double-clicked from Explorer. |

> **Startup Error Logging:** If a windowless launch (`FileCatalogW.exe` or `pythonw.exe`) fails before the UI opens, FileCatalog writes the traceback to `%LOCALAPPDATA%\FileCatalog\startup-error.log` and displays a Windows error dialog.

### Option 2: Running from Source

Create a virtual environment and install FileCatalog in editable mode:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

Launch the desktop manager:

```powershell
.\.venv\Scripts\python.exe main.py
```

You can also pass an existing catalog folder to open it immediately:

```powershell
.\.venv\Scripts\python.exe main.py "D:\Archives\MyCatalog"
```

Repository-root launchers are included for convenience:
- **`Launch FileCatalog.vbs`** — Launches the GUI silently without flashing a console window.
- **`Launch FileCatalog.bat`** — Launches the GUI via `pythonw.exe` (preferring `.venv\Scripts\pythonw.exe` when present).

---

## Creating Your First Catalog

1. Launch FileCatalog and choose **Catalog → New Catalog…** (or click **New Catalog…** on the toolbar).
2. **Select Source Folder to Catalog:** Pick the root folder containing the files you want to index.
3. **Select or Create Catalog Folder:** Choose where FileCatalog should store `catalog.json`, `catalog.db`, and `catalog.html`.
   - If you cancel or pick the source folder itself, FileCatalog defaults to `<source_folder>\_catalog`.
   - **Rule:** A catalog folder may live *inside* a source folder (FileCatalog automatically skips its own catalog directory during scans), but the catalog folder cannot *equal* or *contain* a source root.
4. **Catalog Title:** Accept the proposed title (`<FolderName> — File catalog`) or enter a custom title.

FileCatalog initializes the catalog folder, opens it immediately, and adds it to your **Recent Catalogs** list.

---

## Running Your First Scan

### Metadata-Only (Offline) Scan

Before configuring an AI provider, you can scan immediately to index files, compute SHA-256 hashes, and generate metadata placeholders:

- **Desktop Manager:** Click **Scan Now** (if no AI model or API key is configured, FileCatalog logs a warning and still indexes all files cleanly with metadata descriptions).
- **CLI:**
  ```powershell
  FileCatalog.exe scan --catalog "D:\MyCatalog" --no-ai
  ```

### Scan with AI Descriptions

1. Open **Scan & AI → Rules & AI Settings…**.
2. Choose a **Provider** (**OpenRouter** is the default; **OpenAI**, **Anthropic**, and **Google** are also supported).
3. Enter your API key and click **Save Encrypted (DPAPI)** (or leave it unsaved for the current session only, or set the provider's environment variable).
4. Select a **Model ID** from the live-filtered dropdown (click **Refresh Models** to fetch available models) or type a model ID directly.
5. Click **Save**, then click **Scan Now**.

As the scan runs, newly discovered files appear in the table immediately after Phase 2 commits, and AI descriptions stream in incrementally during Phase 3. See [AI Enrichment & Providers](ai-enrichment.md) for full details.

---

## Opening the Offline HTML Catalog

Every completed scan automatically builds `<catalog_dir>/catalog.html`.

- From the Desktop Manager, click **Open HTML Catalog** (toolbar or **Catalog → Open HTML Catalog**).
- Or double-click `catalog.html` directly in File Explorer.

`catalog.html` is completely self-contained (embedded CSS, JavaScript, and XSS-escaped JSON data) and requires no server, internet connection, or FileCatalog installation to browse, filter, search, or inspect revision history.

---

## Next Steps

- Learn every pane, menu, and context action in the [Desktop Manager Guide](desktop-guide.md).
- Tune what gets indexed in the [File Filters Guide](filters.md).
- Automate periodic updates with the [CLI & Background Watcher](cli-and-watcher.md).
