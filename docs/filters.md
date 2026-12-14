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

Both the **Desktop Manager** and the offline **`catalog.html`** viewer share the exact same query parser, matching semantics, relevance scoring, and field-aware highlighting.

#### Searchable Fields

Bare (unqualified) terms search across all of the following fields identically in both Desktop and HTML:

- Relative file path (`rel_path_display`) and filename
- File extension (`extension`)
- AI or metadata description (`description`)
- User catalog note (`note`)
- AI provenance (`Provider / model` or `Metadata only`)
- Entry status (`present`, `missing`, `excluded`, `source_removed`)
- SHA-256 content hash (`sha256`)
- Source label (`source`)
- Revision history (event types, observed/moved paths, and AI change excerpts; old superseded notes/descriptions are excluded so results stay clean and compact)

#### Query Syntax & Operators

All text matching is **case-insensitive** and **diacritic-insensitive** (e.g., `cafe` matches `Café`), with forgiving live parsing while you type:

- **Implicit & explicit `AND`:** Space-separated terms (`budget 2025`) or explicit uppercase `AND` (`budget AND 2025`) require all terms as substrings anywhere in the entry (in any order, even across different fields — e.g. `IMG_20250101_budget.pdf`).
- **Exact phrase (`"..."`):** `"annual report"` matches that exact substring including spaces (supports `\"` and `\\` escapes; unclosed quotes while typing are parsed forgivingly to end-of-input).
- **Exclusion (`-` or uppercase `NOT`):** `-draft`, `-"old copy"`, `-ext:tmp`, `-(draft OR tmp)`, or `NOT draft`. Hyphens inside words (such as `gpt-4o-mini`) stay literal, and dangling `-` or empty qualifiers (such as trailing `ext:`) while typing are ignored gracefully. Exclusion-only queries (e.g., `-draft`) match all entries not matching the excluded term and score `0 pts — exclusion filter match`.
- **Alternation (uppercase `OR` or `|`):** `invoice OR receipt` or `pdf | docx`. Lowercase `or`, `not`, and `and` remain normal literal search terms.
- **Grouping (`( ... )`):** `(invoice OR receipt) 2025 -draft`. Precedence is `NOT` > `AND` > `OR`.
- **Field qualifiers** (all negatable and combinable with quotes/`OR`, e.g., `path:"tax 2025"` or `-ext:tmp`):
  - `path:` — relative path
  - `name:` — filename (basename) only
  - `ext:` (alias `type:`) — exact normalized extension match (`ext:pdf` and `ext:.pdf` match `.pdf` but not `.pdfx`; `ext:tar.gz` matches compound suffixes; `ext:none` / `ext:<none>` matches extensionless files)
  - `desc:` (alias `description:`) — AI or metadata description
  - `note:` — catalog note
  - `hash:` (alias `sha256:`) — SHA-256 hash
  - `status:` — lifecycle status (`present`, `missing`, `excluded`, `source_removed`)
  - `prov:` (alias `provenance:`) — AI provenance / metadata label
  - `history:` — revision event types, historical/moved paths, and AI change excerpts
  - `source:` — configured source label
  - Unknown colon prefixes (such as `12:30` or `C:\docs`) are treated as literal search terms.
- **`status:` override:** Including a `status:` qualifier in the query (e.g., `status:missing` or `-status:present`) overrides the UI **Status** dropdown automatically while keeping folder/subfolder/extension filters active.

#### Relevance Column, Sorting & Highlighting

- **Dynamic Relevance column:** While a search query is active, both the Desktop table and `catalog.html` display a **Relevance** column showing raw weighted points (exact weighted sum across matched fields, with a hover tooltip showing the per-field breakdown). Your existing sort order is preserved by default; click the **Relevance** column header (or choose **Relevance** in `catalog.html`'s Sort dropdown) to rank higher-weighted filename/path matches first.
- **Clickable column sorting in `catalog.html`:** Clicking any column header (`Path`, `Type`, `Size`, `Modified`, `Status`, or `Relevance`) sorts by that column and toggles ascending/descending, staying synchronized with the Sort dropdown.
- **Field-aware highlighting & excerpts:** Positive terms and phrases are highlighted in yellow (never negated terms), with field-qualified terms scoped to their target field (`name:` highlights only the filename, `note:` only the note, etc.). In `catalog.html`, matching rows also display contextual excerpts for hits inside descriptions, notes, provenance, or revision history.

##### Relevance Scoring Weights

Each unique positive term in a query contributes points for every field it matches (bare terms score across all matched fields; field-qualified terms score only their target field):

| Field / Bonus | Points | Notes |
| --- | --- | --- |
| **Filename (`name`)** | `+12` | Base match in basename; adds `+6` for an exact filename or stem match, or `+3` for a word-boundary match. |
| **Folder / Relative Path (`path`)** | `+8` | Bare terms match directory path or multi-segment `a/b` paths; `path:` also adds `+4` Name bonus when the filename matches. |
| **Catalog Note (`note`)** | `+7` | Matches inside `entries.note`. |
| **Description (`desc`)** | `+5` | Matches inside AI or metadata description. |
| **Extension, Source, Status, Provenance, Hash** | `+4` each | `ext:` uses exact normalized extension matching. |
| **Revision History (`history`)** | `+2` | Matches event types, observed/moved paths, or AI change excerpts. |
| **Quoted Phrase Bonus** | `+2` | Added once per matching quoted multi-word phrase (containing a space). |

Exclusion-only queries (no positive terms) always score `0 pts` (`0 pts — exclusion filter match`).
