# File Filters Guide

FileCatalog applies file filtering at two distinct stages:

1. **Scan-Time Rules** — Control which folders and files on disk are indexed into the catalog during a scan.
2. **Browse-Time View & Search Filters** — Control which cataloged entries are displayed when browsing in the desktop app or the exported `catalog.html` viewer.

---

## 1. Scan-Time Filter Settings

Scan rules are stored per catalog in `<catalog_dir>/catalog.json` and can be edited in the desktop manager via **Scan & AI → Rules & AI Settings…** (under **Catalog & Scan Rules**).

### Settings Summary

| GUI Control | `catalog.json` Key | Type | Default | Purpose |
| --- | --- | --- | --- | --- |
| **Extensions** | `extensions` | `list[str]` | `["*"]` | Allowlist of file extensions (or `*` for all files). |
| **Excluded dirs** | `excluded_dirs` | `list[str]` | `[".git", ".venv", "node_modules", "__pycache__"]` | Directory names skipped anywhere in a source tree. |
| **Excluded globs** | `excluded_globs` | `list[str]` | `[]` | Wildcard patterns matched against file/folder names and relative paths. |
| **Scan subdirectories recursively** | `recursive` | `bool` | `true` | Whether scans descend into subfolders or inspect only top-level files. |

---

### Allowed Extensions (`extensions`)

Defines which file types are eligible to be cataloged after directory and glob exclusions are applied.

- **Input format (GUI):** Separate tokens with commas, semicolons, or spaces (for example: `.pdf, .docx, py, .tar.gz`). Leading dots are optional and all tokens are normalized to lowercase.
- **Wildcard (`*`):** Matches all files regardless of extension. Including `*` anywhere in the list normalizes the setting to `["*"]` (the default when left blank).
- **Standard extensions:** Single-dot extensions such as `.pdf`, `.txt`, or `.py` match the file's final suffix.
- **Compound suffixes:** Any token with multiple dots (such as `.tar.gz` or `.tmp.txt`) matches filenames ending with that full suffix, provided there is a non-empty filename stem before it (e.g., `backup.tar.gz` matches `.tar.gz`, while a dotfile literally named `.tar.gz` does not).
- **Extensionless files (`<none>`):** Use the special token `<none>` to include files that have no extension, including:
  - Plain names without dots (e.g., `Makefile`, `LICENSE`, `Dockerfile`)
  - Single-dot dotfiles (e.g., `.gitignore`, `.editorconfig`)
  - Filenames ending with a trailing dot

#### Quick Sets & Extension History (Desktop UI)

In **Rules & AI Settings…**, toggling **Quick sets** populates the **Extensions** box with common presets:

| Quick Set | Extensions Included |
| --- | --- |
| **All (`*`)** | `*` |
| **Documents** | `.pdf, .docx, .doc, .odt, .rtf, .txt, .md` |
| **Code** | `.py, .js, .ts, .jsx, .tsx, .c, .cpp, .h, .cs, .java, .go, .rs, .ps1, .sh, .ipynb` |
| **Data** | `.json, .yaml, .yml, .toml, .xml, .csv, .xlsx, .ods, .sql` |
| **Images** | `.png, .jpg, .jpeg, .gif, .webp, .bmp, .tif, .tiff` |
| **Presentations** | `.pptx, .odp` |

Previously saved extension lists (up to 20 entries) are remembered across catalogs in `%LOCALAPPDATA%\FileCatalog\extension-history.json` and available from the **Extensions** dropdown.

---

### Excluded Directories (`excluded_dirs`)

Skips matching folder names at any depth inside a source root.

- **Input format (GUI):** Comma-separated folder names (e.g., `.git, .venv, node_modules, __pycache__, build`).
- **Matching:** Case-insensitive exact match (`casefold()`) against individual directory names—not multi-segment paths.
- **Traversal pruning:** When the scanner encounters an excluded directory, it skips the entire subtree immediately without listing or hashing its contents.

> **Tip:** To exclude a specific nested folder path (such as `docs/drafts`) without excluding every folder named `drafts` elsewhere, add `docs/drafts` or `docs/drafts/*` to **Excluded globs** instead.

---

### Excluded Globs (`excluded_globs`)

Excludes files or directories matching shell-style wildcard patterns (`fnmatch`).

- **Input format (GUI):** Comma-separated glob patterns (e.g., `*.tmp, ~$*, secret/*, logs/*.log`).
- **Wildcards supported:**
  - `*` — matches any sequence of characters (including `/` when matching against relative paths)
  - `?` — matches any single character
  - `[seq]` / `[!seq]` — matches any character in (or not in) `seq`
- **Normalization & matching:** Backslashes (`\`) are normalized to forward slashes (`/`) and matched case-insensitively. Every pattern is tested against **both**:
  1. The **basename** of the file or folder (e.g., `~$*` excludes Word lock files in every folder; `temp*` prunes any directory starting with `temp`).
  2. The **source-relative path** (e.g., `secret/*` excludes everything inside the top-level `secret` folder; `archive/2024/*.zip` excludes `.zip` files under `archive/2024`).
- **Quick exclusions from the Desktop UI:** Right-clicking files in the table (**Exclude from Catalog → Add Path(s) to Excluded Globs / Exclude Extension(s) / Exclude Containing Folder(s)**) or folders in the tree (**Exclude Folder from Catalog** / **Exclude Folder Name Globally**) appends escaped patterns to `excluded_globs` (or folder names to `excluded_dirs`), saves `catalog.json`, and immediately marks matching `present` entries as `excluded`.

---

### Subdirectory Recursion (`recursive`)

- **Enabled (`true`, default):** Scans traverse all non-excluded subdirectories deterministically.
- **Disabled (`false`):** Only files directly inside each configured source root are scanned; all subdirectories are ignored.

---

### Built-In Safety Exclusions (Always Active)

Regardless of filter settings, FileCatalog always skips:

- **Catalog output directory:** If the catalog folder lives inside a source folder (for example, `<source>/_catalog`), that catalog directory subtree is never indexed.
- **Symlinks, junctions, and reparse points:** Symbolic links, Windows directory junctions, and NTFS reparse points are skipped to prevent loops and unintended out-of-tree reads.
- **Out-of-root paths:** Any path that resolves outside its configured source root is rejected.

---

### Rule Precedence & Effect of Changing Rules

1. **Exclusions take precedence over inclusions:** A file is indexed only if it passes built-in safety checks, `recursive`, `excluded_dirs`, `excluded_globs`, **and** `extensions`.
2. **Existing catalog entries are preserved when excluded:** Tightening scan rules never deletes previously cataloged rows, user notes, AI descriptions, or revision history.
   - On the next clean scan (or **Update Selected**), cataloged entries that no longer match the rules change status to **`excluded`** (recording an `excluded` revision event) instead of `missing`.
   - Marking entries `excluded` also prevents move detection from mistakenly linking them as moved or deleted files.
   - If you later broaden the rules and rescan, matching files still on disk return to **`present`** (`restored`).

### Example `catalog.json` Filter Configuration

```json
{
  "extensions": [".md", ".pdf", ".py", ".tar.gz", "<none>"],
  "excluded_dirs": [".git", ".venv", "node_modules", "__pycache__", "dist"],
  "excluded_globs": ["~$*", "*.tmp", "docs/drafts/*"],
  "recursive": true
}
```

---

## 2. Browse-Time View & Search Filters

Both the **Desktop Manager** and the standalone **`catalog.html`** export let you filter cataloged entries interactively. All active view controls combine with **`AND`** logic.

### Status Filter

Filters entries by their current catalog lifecycle state:

| Option | Meaning |
| --- | --- |
| **Present** *(default)* | Files matched and present on disk as of the last scan. |
| **All** / **All statuses** | Shows every entry in the catalog regardless of state. |
| **Missing** | Previously cataloged files that still match scan rules but were absent on disk. |
| **Excluded** | Previously cataloged files that are currently filtered out by scan rules. |
| **Source Removed** | Entries belonging to a source folder that was deactivated/removed without purging history. |

> Because **Present** is selected by default, newly excluded or missing entries are hidden until you switch **Status** to **Excluded**, **Missing**, or **All**.

### Folder Scope & Subfolders Toggle

- **All Folders:** Displays matching files across every source in the catalog.
- **Source root or subfolder selected:** Restricts the table to that source and folder path.
- **Include Subfolders** *(Desktop)* / **Subfolders** *(HTML)*:
  - **Checked *(default)*:** Shows files in the selected folder and all nested subfolders beneath it.
  - **Unchecked:** Shows only direct child files inside the selected folder.

### Quick Extension Filter *(Desktop Manager)*

- Right-clicking one or more rows in the file table and choosing **Filter to Selected Extension(s)** restricts the view to entries with those extensions and displays a removable filter chip in the top filter bar.
- Click the extension filter chip (or choose **Clear Extension Filter** from the table context menu, or **Reset All Filters** from the **All Folders** tree context menu) to clear it.

### Search Bar

Filters entries across seven fields:

- Relative file path (`rel_path_display`)
- AI or metadata description (`description`)
- User catalog note (`note`)
- AI provenance (`provider / model` or `metadata`)
- Entry status (`present`, `missing`, `excluded`, `source_removed`)
- SHA-256 content hash (`sha256`)
- Revision history text (historical paths, move paths, event types, prior notes/descriptions, and AI change excerpts)

#### Desktop Manager Search Behavior

Combines two search strategies (`OR`ed together) against `catalog.db`:

1. **SQLite FTS5 prefix search:** Splits alphanumeric/underscore words in your query and requires every word to match as a token prefix (`"word1"* AND "word2"*`), allowing multi-word queries in any order.
2. **Case-insensitive literal substring match:** Runs a `LIKE %query%` check across the same indexed fields so punctuation, path separators (`sub/file.py`), extensions (`.tar.gz`), and partial SHA-256 hashes match reliably.

Literal matches of the active search string are highlighted in yellow in the right-hand Inspector pane.

#### Offline HTML Viewer (`catalog.html`) Search Behavior

Performs an instant client-side, case-insensitive substring match against the same fields embedded in `catalog.html`, highlighting matches in the table and details pane and displaying a contextual snippet when a match occurs inside a description, note, or provenance string.
