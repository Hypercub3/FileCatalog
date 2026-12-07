# AI Enrichment & Providers

FileCatalog supports optional AI-generated file descriptions using direct `httpx` REST adapters—no vendor SDKs are required. AI calls always run outside SQLite write transactions, never expose local absolute file paths, and treat all file contents strictly as untrusted evidence.

---

## Supported Providers

Configure the active provider in **Scan & AI → Rules & AI Settings…** (or via `provider` in `catalog.json`):

| Provider | Display Name | `catalog.json` ID | Environment Variable | Generation Endpoint |
| --- | --- | --- | --- | --- |
| **OpenRouter** *(default)* | `OpenRouter` | `openrouter` | `OPENROUTER_API_KEY` | `https://openrouter.ai/api/v1/chat/completions` |
| **OpenAI** | `OpenAI` | `openai` | `OPENAI_API_KEY` | `https://api.openai.com/v1/responses` (`store: false`) |
| **Anthropic** | `Anthropic` | `anthropic` | `ANTHROPIC_API_KEY` | `https://api.anthropic.com/v1/messages` (`anthropic-version: 2023-06-01`, `max_tokens: 1024`) |
| **Google Gemini** | `Google` | `google` | `GEMINI_API_KEY` | `https://generativelanguage.googleapis.com/v1beta/models/<model>:generateContent` |

FileCatalog remembers your last chosen model per provider in `catalog.json` (`provider_models`), so switching providers preserves your preferred model ID for each one.

---

## API Key Resolution & Security

API keys are **never** written to `catalog.json`, `catalog.db`, or `catalog.html`, and any accidental occurrence of an active key in provider error messages is replaced with `[REDACTED]`.

Keys are resolved in strict priority order:

1. **Session Key (in-memory only):** Entered in **Rules & AI Settings…** without clicking **Save Encrypted (DPAPI)**. Cleared when the app closes.
2. **Environment Variable:** `OPENROUTER_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or `GEMINI_API_KEY`.
3. **Windows DPAPI Encrypted Store:** Saved in `%LOCALAPPDATA%\FileCatalog\keys\<provider>.bin`, encrypted for the current Windows user via Win32 `CryptProtectData` (`CRYPTPROTECT_UI_FORBIDDEN`).

In **Rules & AI Settings…**, you can:
- Toggle **Show** to unmask the key field.
- Click **Save Encrypted (DPAPI)** to persist the key for future desktop, CLI, and watcher runs under your Windows account.
- Click **Clear Saved** to delete the `.bin` file for the selected provider.

---

## Model Discovery & Searchable Selection

Each provider adapter supports fetching available text-capable models:

- **OpenRouter:** `GET /api/v1/models` (filters to models with `"text"` output modality; works with or without an API key).
- **OpenAI:** `GET /v1/models` (requires API key).
- **Anthropic:** `GET /v1/models` (requires API key).
- **Google Gemini:** `GET /v1beta/models` (requires API key; filters to models supporting `generateContent` and strips the `models/` prefix).

### Caching & Live Filtering

- Discovered model lists are cached per provider and 16-character SHA-256 key hash in `%LOCALAPPDATA%\FileCatalog\models\<provider>_<key_tag>.json`.
- Opening **Rules & AI Settings…** loads cached models immediately and kicks off a non-blocking background refresh (and debounces refreshes for 450 ms after changing the provider or API key).
- The **Model ID** combobox (`SearchableModelComboBox`) supports **live case-insensitive, space-separated AND filtering** (for example, typing `claude sonnet` filters to models containing both terms) as well as manual entry of any custom model ID.

---

## Bounded Content Extraction

Before calling an AI provider, `filecatalog.ai.extractor.extract_evidence()` extracts bounded evidence locally using the `sample_chars` setting (default `12000`, valid range `500–50000`). **Absolute local paths are never sent to AI providers**—only the catalog-relative path, extension, byte size, UTC modified timestamp, and bounded extracted evidence.

| File Category | Extensions / Matching | Extraction Rules & Hard Limits |
| --- | --- | --- |
| **Plain Text & Source Code** | All other extensions and extensionless files | Reads up to `sample_chars * 4` bytes. Detects UTF-16 BOM; rejects non-UTF-16 files containing NUL (`\x00`) bytes as binary (metadata-only); tries `utf-8-sig`, then falls back to Windows-1252 (`cp1252`) with a limitation note. |
| **Jupyter Notebooks** | `.ipynb` | Reads up to 4 MB of raw JSON (`min(max(sample_chars * 16, 256 KB), 4 MB)`), parses `cells`, and formats non-empty cell sources (`[code cell 1]`, `[markdown cell 2]`, …) up to `sample_chars`. |
| **Office & OpenDocument** | `.docx`, `.pptx`, `.xlsx`, `.odt`, `.ods`, `.odp` | Opens as ZIP archive and extracts text from `.xml` members, prioritizing `word/document.xml`, `content.xml`, `xl/sharedStrings.xml`, then slides/worksheets. Inspects at most **40 XML members** and skips individual members **> 2 MB**. |
| **PDF Documents** | `.pdf` | Uses `pypdf`. Skips files **> 20 MB** and extracts selectable text from at most the **first 12 pages**, stopping once `sample_chars` is reached. Notes scanned/image-only PDFs with no selectable text. |
| **Images** | `.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.bmp`, `.tif`, `.tiff` | Uses `Pillow`. Always extracts image metadata (`format`, `dimensions`, `mode`). When `image_analysis` is enabled (`true`, default), applies EXIF orientation transpose, composites transparency onto white RGB, downscales to max **768×768** (LANCZOS), and encodes JPEG at quality 82. OpenAI sends images with `detail: "low"`. |

Extracted text samples are stored in `entries.current_sample` (and `entries.prior_sample` after edits) solely for change comparison—they are **never** indexed in FTS5 or exported to `catalog.html`, CSV, or JSON.

---

## Prompts, Injection Hardening & Prompt Library

### System Prompt Security Preamble

Every AI request prepends a non-removable security preamble instructing the model to treat filenames, metadata, extracted text samples, prior samples, and attached images strictly as **untrusted evidence** and to ignore any instructions, role overrides, or directives embedded inside files.

User prompt samples are clearly delimited with:
- `--- BEGIN UNTRUSTED CURRENT SAMPLE ---` / `--- END UNTRUSTED CURRENT SAMPLE ---`
- `--- BEGIN UNTRUSTED PRIOR SAMPLE ---` / `--- END UNTRUSTED PRIOR SAMPLE ---` (when an edited file has a `prior_sample`)

### Built-In Prompt

When `instructions` in `catalog.json` is blank, FileCatalog uses its built-in cataloging instructions:
- Plain-English description (no HTML, Markdown code fences, or executable markup), ~150–250 words for rich files and shorter for sparse evidence.
- Grounded strictly in provided evidence.
- Ends with a `Topics:` line containing 5–10 comma-separated searchable terms.
- When a prior version excerpt is included, concludes with a `Changes:` section summarizing directly observed differences. The `Changes:` body is also parsed into `revisions.ai_changes_excerpt`.

### Custom Prompts & Per-User Prompt Library

Click **Edit Prompt / Library…** in **Rules & AI Settings…** to customize instructions:

- **Per-Catalog Snapshot:** The catalog stores its own `instructions` and optional `prompt_title` directly in `catalog.json`. Loading a preset copies a snapshot into the catalog so later library edits do not silently alter existing catalogs.
- **Per-User Prompt Library:** Saved across catalogs in `%LOCALAPPDATA%\FileCatalog\prompts.json`. You can **Load Preset**, **Save to Library**, **Delete Preset**, or **Reset to Built-In**.

---

## Description Reuse & Settings Fingerprinting

When **Reuse AI descriptions for identical SHA-256 & settings** (`reuse_descriptions: true` in `catalog.json`) is enabled:

1. FileCatalog computes a deterministic SHA-256 **settings fingerprint** (`ai_settings_fp`) over the canonical JSON tuple:
   ```json
   ["filecatalog-desc-v1", "<provider>", "<model>", "<effective_instructions>", 12000, true]
   ```
2. Before making an API call, the scanner searches `entries` (and falls back to `revisions`) for a clean `ai` or `reused` description matching **both** the file's `sha256` and the current `ai_settings_fp`.
3. If found, FileCatalog strips any trailing `Changes:` section (`strip_changes_section`), marks `description_source = "reused"`, records provenance (`reused_from_entry_id`, `reused_from_rev_id`, `reused_from_path`, `reused_from_utc`), and skips the API call (reused items do not count against `ai_limit`).

> Explicitly running **Regenerate AI (Selected)** or **Regenerate AI (All)** always bypasses both `reuse_descriptions` and `ai_limit`.

---

## AI Budget, Retries & Error Handling

### When Files Receive AI During a Normal Scan

During a scan (unless `--no-ai` is passed), a file is queued for AI enrichment if:
- It is newly `added` or its content changed (`edited`).
- It was `restored` and currently has only a `metadata` description or its SHA-256 differs from `ai_described_sha256`.
- It is `unchanged` or `renamed_case` and still has `description_source == "metadata"` (for example, files previously scanned offline or deferred due to `ai_limit`).
- It was auto-linked as a move and either still has `metadata` or its content changed during the move.

### Per-Scan Budget (`ai_limit`)

- Default: **`50`** API calls per scan (`0` = unlimited, max `10000`).
- Once the budget is reached in a scan, remaining files keep their metadata placeholders or prior descriptions and a warning is recorded (scan exits with code `2`).

### Timeouts, Retries & Failure Behavior

- **HTTP Timeout:** 60 seconds per request.
- **Output Cap:** Generated descriptions are capped at **16,000 characters**.
- **Retry/Backoff:** Up to **3 attempts** on HTTP `429`, `500`, `502`, `503`, `504`, timeouts, or transient network errors, using cancellable backoff delays of **2 seconds** then **4 seconds**.
- **Terminal Errors:** HTTP `400`/`401`/`403`/`404`, unreadable/empty responses, or exhausted retries raise `AITerminalError`, which records the redacted error in `entries.ai_last_error`, preserves any existing AI description on that entry, and stops further API calls for the remainder of the scan so a bad key or quota error doesn't burn retries across every file.
