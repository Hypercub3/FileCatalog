# Desktop Manager Guide

The FileCatalog Desktop Manager is a PySide6 (Qt 6) application that lets you browse, search, annotate, curate, and scan multi-source catalogs while keeping the interface responsive during long scans and AI calls. It uses the Qt Fusion style and automatically follows Windows light and dark system themes in real time.

---

## Main Window Layout

The workspace is divided into a menu/toolbar header, an interactive search and filter strip, and a resizable three-pane splitter:

```text
+-------------------------------------------------------------------------+
| Menu Bar (Catalog, Scan & AI)  |  Main Toolbar                          |
+-------------------------------------------------------------------------+
| [Unresolved Sources Banner — shown only when a source needs reconnect]  |
+-------------------------------------------------------------------------+
| [Search Bar]  [Status v]  [x Include Subfolders]  [Ext Filter Chip]     |
+--------------------+---------------------------+------------------------+
| Sources & Folders  | Catalog Table (virtual)   | Inspector              |
| (Left Pane)        | (Center Pane)             | (Right Pane)           |
|                    |                           |                        |
| • All Folders      | Path | Type | Size |      | • File Title & Status  |
| • Source A         | Modified | Status         | • AI Provenance        |
|   └─ subfolder     |                           | • Description          |
| • Source B         |                           | • Catalog Note (Ctrl+S)|
|                    |                           | • Metadata             |
|                    |                           | • Observed History     |
|                    |                           | • Related Content      |
+--------------------+---------------------------+------------------------+
| Status Bar (catalog path, counts, live scan progress)                   |
+-------------------------------------------------------------------------+
```

### Left Pane: Sources & Folders Tree

Displays **All Folders**, each configured source root (in the order set in **Manage Sources…**), and the cataloged subfolder hierarchy beneath each source.

- Selecting a node scopes the center table to that source/folder.
- Unchecked **Include Subfolders** shows only direct child files of the selected folder.
- Right-clicking **All Folders**, a **Source** node, or a **Subfolder** node opens a scope-aware context menu (see [Folder Tree Context Menu](#folder-tree-context-menu)).

### Center Pane: Virtualized File Table

Backed by `CatalogTableModel` (`QAbstractTableModel`), the table displays five default sortable columns (plus a dynamic sixth **Relevance** column whenever a search query is active):

| Column | Details |
| --- | --- |
| **Path** | Source-relative forward-slash path. When **All Folders** is selected in a multi-source catalog, rows are prefixed with `[Source Label]`. Uses segment-aware **natural sorting** (e.g., `Page 2` sorts before `Page 10`). |
| **Type** | Lowercase file extension (e.g., `.pdf`) or `<none>` for extensionless files and single-dot dotfiles. |
| **Size** | Human-readable file size (`B`, `KB`, `MB`, `GB`), right-aligned. |
| **Modified** | File modification time formatted in UTC (`YYYY-MM-DD HH:MM UTC`). |
| **Status** | Current lifecycle state: `present`, `missing`, `excluded`, or `source_removed`. |
| **Relevance** *(while searching)* | Dynamic column shown whenever a search query is active, displaying raw weighted relevance points (hover for per-field breakdown) and sortable by clicking its header. |

- **Multi-select:** Supports `Ctrl+Click` and `Shift+Click` extended row selection.
- **Double-click:** Opens a `present` file using the default Windows application.
- **Column auto-fit:** Double-click any column header divider to resize that column to its contents.
- **Tooltips:** Hovering over a row shows its full relative path and any `last_warning` recorded during scanning (and hovering over the **Relevance** cell shows the per-field score breakdown).
- **Search & Filter Strip:** Supports case- and diacritic-insensitive multi-term queries (`"phrase"`, `OR`/`|`, `-`/`NOT`, `(group)`, and field prefixes like `ext:pdf`, `path:`, `name:`, `note:`, `status:`). Including a `status:` qualifier automatically overrides the **Status** dropdown while keeping folder, subfolder, and extension filters active. See [File Filters Guide — Search Bar](filters.md#search-bar) for the full syntax and relevance scoring weights.

### Right Pane: Inspector

Displays full details for the currently selected file, with field-aware matches of the active search query (all positive terms and phrases, excluding negated terms) highlighted in yellow:

- **Header & Provenance:** Relative path, status, and description provenance (`Metadata only`, `Provider / model`, or `Provider / model (reused)`), plus any recorded AI error (`ai_last_error`).
- **Description:** Read-only view of the AI description or metadata placeholder.
- **Catalog Note (`Ctrl+S`):** Editable plain-text note stored exclusively in `catalog.db` (source files are never modified). Saving a note records a `note_edited` revision, updates the FTS5 search index immediately, and triggers a debounced rebuild of `catalog.html`.
- **Metadata:** File size, modified time, first/last seen timestamps, SHA-256 hash, resolved local path, and entry/source IDs.
- **Observed History:** Chronological revision timeline with an **Expand Full History & Diffs** toggle showing move paths, `returned_to_utc` content reverts, AI `Changes:` excerpts, and local metadata/note diffs.
- **Related Content:** Lists other catalog entries (current or historical) sharing the same SHA-256 content hash, with a **Show All** toggle.

---

## Menus & Toolbar

### `Catalog` Menu

| Action | Description |
| --- | --- |
| **New Catalog…** | Creates a new catalog directory, `catalog.json`, and `catalog.db` for a chosen source folder. |
| **Open Catalog…** | Opens an existing catalog folder containing `catalog.json`. |
| **Recent Catalogs** | Quick-switch MRU list (up to 15 catalogs stored in `%LOCALAPPDATA%\FileCatalog\recent-catalogs.json`, also available as a toolbar dropdown). Automatically deduplicates paths case-insensitively, keeps titles in sync, blocks switching while a scan is active, and cleans up stale paths. |
| **Manage Sources…** | Opens the [Manage Catalog Sources](#managing-sources) dialog to add, reorder, or remove sources, or generate a watcher launcher. |
| **Reconnect Sources…** | Opens the [Reconnect Sources](#reconnecting-moved-or-unavailable-sources) dialog to repair relocated, ambiguous, or unavailable source roots. |
| **Export HTML Now** | Rebuilds `<catalog_dir>/catalog.html` immediately from `catalog.db` and `catalog.json`. |
| **Open HTML Catalog** | Opens `catalog.html` in the default web browser. |
| **Create Watcher Launcher (.cmd)** | Writes a lightweight `watch-catalog.cmd` inside the catalog directory that starts the system-tray watcher. |

### `Scan & AI` Menu

| Action | Description |
| --- | --- |
| **Scan Now** | Runs an incremental fast-path scan across all healthy active sources, commits structural changes up front, enriches eligible files with AI, and rebuilds `catalog.html`. |
| **Verify All Hashes (Deep Scan)** | Forces streaming SHA-256 hashing of every included file regardless of unchanged size/mtime/NTFS File ID. |
| **Update Selected** | Rechecks only the currently selected table entries against disk (without modifying `scan_sources` completion state). |
| **Regenerate AI (Selected)** | Forces fresh AI calls for the selected `present` entries, bypassing `ai_limit` and description reuse (shows a pre-flight confirmation for multi-file batches). |
| **Regenerate AI (All)…** | Opens the **Pre-Flight Confirmation Dialog** displaying target file count, estimated sample size in characters, and active provider/model before forcing fresh AI descriptions for all `present` entries. |
| **Cancel Running Job** | Cancels an active scan or AI enrichment job cleanly at the next file/chunk/HTTP boundary. Any already-committed updates are preserved and `catalog.html` is updated. |
| **Rules & AI Settings…** | Opens the auto-sizing settings dialog for catalog title, scan rules, AI provider/model/keys, prompt editor, move detection, and watcher interval. |
| **Move Reviews & Undo…** | Opens the Move Reviews & History dialog for reviewing pending move candidates, searching historical matches, approving links, and running chained undo. |

---

## Context Menus

All context menu actions respect FileCatalog's **strictly read-only source** guarantee. Destructive-sounding actions (such as removing entries or adding exclusions) only modify `catalog.db` or `catalog.json`.

### File Table Context Menu

Right-clicking one or more selected rows in the center table provides (with a bold summary header showing file count, total size, and status breakdown when multiple rows are selected):

1. **Scan & AI**
   - **Update Entry / Update Selected (N files)** — Rechecks disk state and runs AI if needed.
   - **Verify Hash / Verify Hashes for Selected (N files)** — Deep SHA-256 verification without AI (`deep=True, no_ai=True`).
   - **Regenerate AI Description(s)** — Forces fresh AI calls for `present` entries in the selection.
   - **Clear AI Error(s)** — Clears `ai_last_error` flags on entries with recorded AI errors.
   - **Reset to Metadata Only…** — Resets descriptions back to metadata placeholders and clears AI provenance (prior descriptions remain in Observed History).
2. **Catalog Notes & Curation**
   - **Edit Catalog Note… / Edit Notes for Selected (N files)…** — Opens the **Batch Notes Dialog** supporting **Append**, **Prepend**, **Replace**, and **Clear** operations. Records a `note_edited` revision per modified entry.
3. **Open & Reveal (Read-Only Shell Actions)**
   - **Open File / Open Selected Files** — Opens `present` files with their default Windows handler.
   - **Show in File Explorer / Open N Containing Folders in Explorer** — Selects a single file in Explorer or opens up to the configured maximum containing folders.
4. **Copy & Export**
   - **Copy →** Full Path(s), Relative Path(s), File Name(s), SHA-256 Hash / Checksums, **Markdown Summary** (GFM table), or **TSV Summary** (tab-separated for Excel/Sheets).
   - **Export Entry… / Export Selected (N files)…** — Saves selected entries as **CSV** (UTF-8 with BOM), **JSON**, or a standalone **Offline HTML Report**.
5. **Exclusion Rules & Catalog Maintenance (Catalog-Only)**
   - **Exclude from Catalog →**
     - **Add Path(s) to Excluded Globs…** (wildcard characters in paths are automatically escaped)
     - **Exclude Extension(s)…** (adds `*.ext` patterns)
     - **Exclude Containing Folder(s)…**
     Patterns are written to `catalog.json` and matching `present` entries are immediately marked `excluded`.
   - **Check for Historical Moves…** — Launches Move Reviews & History pre-targeted to selected `missing` entries.
   - **Remove from Catalog Database…** — Permanently purges `missing`, `excluded`, or `source_removed` entries and their history from `catalog.db`. `present` entries are never eligible.
6. **Selection & View Helpers**
   - **Select Identical Content (N visible)** — Selects all visible rows sharing a SHA-256 hash with the current selection.
   - **Filter to Selected Extension(s)** / **Clear Extension Filter** — Activates or clears a quick browse-time extension filter chip in the top filter bar.
   - **Filter to Containing Folder** — Jumps the folder tree to the selected file's parent folder.

### Folder Tree Context Menu

Right-clicking a node in the left **Sources & Folders** pane adapts to the node type:

- **All Folders:** Scan Catalog Now, Verify All Hashes (Deep Scan), Regenerate AI (All)…, Manage Sources…, Reconnect Sources…, Rules & AI Settings…, Move Reviews & Undo…, Export/Open HTML Catalog, Expand All, Collapse All, and Reset All Filters.
- **Source Root Node:** Open Source Folder in File Explorer, Copy (Source Root Path, Source Label, File List, Markdown Summary), Update/Verify/Regenerate/Clear AI Errors/Reset to Metadata for files in that source, Edit Notes for Source Files…, Export Source Entries…, Reconnect Source…, Rename Source Label…, Manage Sources…, Check for Historical Moves…, Remove Non-Present Entries from Catalog Database…, Expand/Collapse All Subfolders, and Include Subfolders toggle.
- **Subfolder Node:** Open in File Explorer, Copy (Full Folder Path, Relative Folder Path, Folder Name, File List, Markdown Summary), Update/Verify/Regenerate/Clear AI Errors/Reset to Metadata for files in that folder scope, Edit Notes for Files in Folder…, Export Folder Entries…, **Exclude Folder from Catalog (`rel/path`)…**, **Exclude Folder Name Globally (`name`)…**, Check for Historical Moves…, Remove Non-Present Entries from Catalog Database…, Expand/Collapse Subfolders, Include Subfolders toggle, and Show Only Direct Files.

---

## Managing Sources

Open **Catalog → Manage Sources…** to configure the folders indexed by a catalog:

- **Add Source…:** Select a folder to add. Overlapping active roots (where one root equals or is inside another) and roots equal to or inside the catalog directory are rejected. If you re-add a previously removed source whose history was retained, FileCatalog automatically **reactivates** its original `source_id` so its history stays intact.
- **Move Up / Move Down:** Reorders sources; sources are scanned and displayed in this exact order.
- **Remove Source:** Requires at least one active source to remain. Offers two choices:
  - **Retain History:** Marks the source `active: false` in `catalog.json` and transitions its catalog entries to `source_removed` (recording a `source_removed` revision).
  - **Purge:** Removes the source from `catalog.json` and deletes its entries, revisions, FTS rows, and move journal references from `catalog.db`. Source files on disk are never touched.
- **Create Watcher Launcher:** Generates `watch-catalog.cmd` in the catalog directory.

---

## Reconnecting Moved or Unavailable Sources

When you move a catalog folder, move a source folder, or open a catalog on another machine/drive letter, FileCatalog checks each active source using both its saved absolute path (`confirmed_abs`) and its catalog-relative path (`root_rel`):

- **Healthy (Auto-Rebound):** If the catalog moved and only one candidate (original or relative) exists—or both point to the same directory—FileCatalog automatically updates `catalog.json` and invalidates `scan_sources` if the root path changed.
- **Ambiguous:** If the catalog moved and *both* the original directory and the relative directory exist as different folders, FileCatalog shows the **Unresolved Sources Banner** and skips that source during scans until you choose which one to bind.
- **Unavailable:** Neither path exists on disk.

Click **Reconnect Sources…** on the banner (or **Catalog → Reconnect Sources…**) to repair sources:

- Each active source shows its status (`HEALTHY`, `AMBIGUOUS`, `UNAVAILABLE`) and reason.
- Use **Use Original**, **Use Relative**, or **Browse…** to stage the desired path for each source.
- Clicking **Save** validates *all* staged paths together (existence, non-overlap, and catalog containment), updates `catalog.json`, and invalidates `scan_sources.completed_cleanly` for any source whose root changed so the next scan starts safely.
