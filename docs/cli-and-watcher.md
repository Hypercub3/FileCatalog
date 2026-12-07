# CLI & Background Watcher

FileCatalog provides a single unified entry point (`FileCatalog.exe`, `python main.py`, or installed `filecatalog`) supporting the Desktop Manager GUI, headless one-shot scanning, offline HTML export, and a periodic background watcher with Windows system-tray support.

---

## Command Reference

| Command | Purpose |
| --- | --- |
| `FileCatalog.exe [catalog_dir]` | Launches the PySide6 Desktop Manager, optionally opening `catalog_dir`. |
| `FileCatalog.exe scan --catalog <dir> [--deep] [--no-ai] [--json]` | Runs a headless scan, commits changes, updates `catalog.html`, writes `last-run.json`, and exits with a structured exit code. |
| `FileCatalog.exe watch --catalog <dir> [--tray]` | Runs periodic background scans in a compact watcher window or minimized to the Windows system tray. |
| `FileCatalog.exe export --catalog <dir>` | Rebuilds `<dir>/catalog.html` from `catalog.db` and `catalog.json` without scanning disk. |
| `FileCatalog.exe --version` | Prints `FileCatalog <version>` and exits `0` immediately (without initializing Qt). |

---

## `scan` Subcommand

```powershell
FileCatalog.exe scan --catalog <dir> [--deep] [--no-ai] [--json]
```

### Flags

| Flag | Description |
| --- | --- |
| `--catalog <dir>` *(required)* | Path to the catalog directory containing `catalog.json`. |
| `--deep` | Re-hashes every included file with streaming SHA-256 instead of using fast-path `(size, mtime_ns, NTFS File ID)` checks. |
| `--no-ai` | Skips AI enrichment and description reuse; indexes files using metadata placeholders (or preserves existing AI descriptions on unchanged files). |
| `--json` | Emits the full `ScanSummary` JSON object to `stdout` instead of human-readable summary lines. |

### Exit Codes

| Exit Code | Meaning |
| --- | --- |
| `0` | Scan completed cleanly with zero warnings. |
| `1` | Fatal error (invalid/missing `catalog.json`, `.scan.lock` held by another scan, or unexpected error). |
| `2` | Scan completed with one or more warnings (for example: missing API key, AI budget reached, locked/unstable file skipped, or unresolved source). |
| `130` | Cancelled by user (`Ctrl+C` / `KeyboardInterrupt`). |

### JSON Output & `last-run.json`

Every `scan` run atomically writes its summary to `<catalog_dir>/last-run.json` (and prints the same object to `stdout` when `--json` is passed):

```json
{
  "catalog_dir": "D:\\MyCatalog",
  "mode": "scan",
  "started_utc": "2026-12-07T12:00:00.000000Z",
  "finished_utc": "2026-12-07T12:00:04.125000Z",
  "deep": false,
  "no_ai": false,
  "cancelled": false,
  "fatal_error": null,
  "added": 3,
  "edited": 1,
  "restored": 0,
  "renamed_case": 0,
  "missing": 0,
  "excluded": 0,
  "unchanged": 42,
  "locked_skipped": 0,
  "unstable_skipped": 0,
  "moves_auto_linked": 1,
  "moves_queued_review": 0,
  "ai_updated": 4,
  "ai_reused": 0,
  "ai_errors": 0,
  "warnings": [],
  "exit_code": 0
}
```

### CLI Examples

```powershell
# Incremental scan with AI (uses environment variable or saved DPAPI key)
FileCatalog.exe scan --catalog "D:\Archives\_catalog"

# Offline deep hash verification with JSON output for scripting
FileCatalog.exe scan --catalog "D:\Archives\_catalog" --deep --no-ai --json

# Rebuild catalog.html after manual inspection or template update
FileCatalog.exe export --catalog "D:\Archives\_catalog"
```

### Concurrency Safety (`.scan.lock`)

Headless scans, desktop scans, and watcher scans all coordinate through an OS-level advisory lock on `<catalog_dir>/.scan.lock` (using Win32 `msvcrt.locking` on byte 0, with PID and UTC timestamp diagnostics stored after byte 0).

- Only one scan can run against a catalog at a time; a concurrent scan exits immediately with code `1` (`Another scan is already running`).
- Read-only browsing and note editing in the Desktop Manager remain non-blocking while a scan runs (SQLite WAL mode).

---

## `watch` Subcommand & System Tray

```powershell
FileCatalog.exe watch --catalog <dir> [--tray]
```

Launches `WatcherWindow`, a compact Qt monitor window paired with a Windows system tray icon (`QSystemTrayIcon`):

- **Polling Interval:** Reads `watch_seconds` from `catalog.json` (default `60` seconds; range `10–86400` seconds) and automatically picks up changes to `watch_seconds` before each scan cycle without needing a restart.
- **Initial Scan:** Unless paused, triggers an initial scan 250 ms after startup.
- **Pause Persistence:** Clicking **Pause Automatic Updates** persists `{"paused": true}` to `<catalog_dir>/watcher-state.json` so pause state survives restarts. Any in-flight scan completes normally, and **Update Now** stays enabled while paused.
- **Tray Behavior:**
  - Starting with `--tray` hides the window in the system tray immediately.
  - Closing the watcher window while the tray icon is visible minimizes it to the tray instead of quitting.
  - Double-clicking the tray icon restores the window.
  - Tray right-click menu provides: **Open Window**, **Update Now**, **Pause/Resume Automatic Updates**, **Open HTML**, and **Quit**.

### Watcher Launchers

You can generate a lightweight launcher inside any catalog folder via **Catalog → Create Watcher Launcher (.cmd)** (or **Manage Sources → Create Watcher Launcher**):

- Creates `<catalog_dir>/watch-catalog.cmd`, which launches the windowless executable (`FileCatalogW.exe` when frozen, or `pythonw.exe main.py` from source) with `watch --catalog "%~dp0." --tray`.
- Because `watch-catalog.cmd` uses `%~dp0.`, moving the catalog folder keeps the relative catalog path working automatically as long as the FileCatalog executable remains at the same path.
- Programmatically, `filecatalog.cli.create_watcher_launcher(catalog_dir, create_lnk=True)` can also create a Windows shortcut (`Watch FileCatalog.lnk`).

---

## Windows Task Scheduler Automation

For unattended scheduled scans without keeping the tray watcher open:

1. Open **Task Scheduler** and create a new task.
2. **Program/script:** Full path to `FileCatalog.exe` (for example, `C:\Tools\FileCatalog\FileCatalog.exe`).
3. **Add arguments:**
   ```text
   scan --catalog "D:\Projects\_catalog"
   ```
   (Add `--no-ai` for offline-only schedules or `--deep` for weekly integrity checks.)
4. **User account:** Run under the same Windows user account that saved your DPAPI API key (or provide the provider's environment variable to the task).
5. Check `<catalog_dir>\last-run.json` or the task's exit code (`0` = clean, `2` = warnings, `1` = error).
