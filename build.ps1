<#
.SYNOPSIS
    Builds FileCatalog standalone Windows executable, generates the offline sample catalog,
    runs the full pytest suite, and smoke-tests the built binary.

.PARAMETER OneFile
    Build a single-file executable (dist\FileCatalog.exe) instead of the default --onedir bundle
    (dist\FileCatalog\FileCatalog.exe).

.PARAMETER SkipTests
    Skip running pytest before packaging (not recommended for release builds).
#>
[CmdletBinding()]
param(
    [switch]$OneFile,
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RepoRoot

$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$VenvPytest = Join-Path $RepoRoot ".venv\Scripts\pytest.exe"
$VenvPyInstaller = Join-Path $RepoRoot ".venv\Scripts\pyinstaller.exe"

if (-not (Test-Path $VenvPython)) {
    throw "Virtual environment not found at $VenvPython. Create it with: python -m venv .venv && .\.venv\Scripts\python.exe -m pip install -e .[dev]"
}

# 1. Read version from single source of truth
$Version = & $VenvPython -c "import sys; sys.path.insert(0, 'src'); import filecatalog; print(filecatalog.__version__)"
if ($LASTEXITCODE -ne 0) { throw "Failed to read filecatalog.__version__" }
$Version = $Version.Trim()
Write-Host "=== Building FileCatalog $Version ===" -ForegroundColor Cyan

# 2. Run full pytest suite
if (-not $SkipTests) {
    Write-Host "`n[1/4] Running full pytest suite..." -ForegroundColor Yellow
    $PytestTmp = Join-Path $env:TEMP "filecatalog_pytest"
    & $VenvPytest --basetemp="$PytestTmp" -v
    if ($LASTEXITCODE -ne 0) {
        throw "pytest failed with exit code $LASTEXITCODE"
    }
}

# 3. Generate offline sample_catalog/ fixture (zero AI calls)
Write-Host "`n[2/4] Generating offline sample_catalog/ (zero AI calls)..." -ForegroundColor Yellow
$SampleScript = @'
import shutil
from pathlib import Path
from PIL import Image
from filecatalog.config import CatalogConfig, make_source_config, save_config
from filecatalog.db.connection import connect, immediate_transaction
from filecatalog.db.repository import CatalogRepository
from filecatalog.scanner.engine import ScanEngine

root = Path("sample_catalog").resolve()
if root.exists():
    shutil.rmtree(root)

src_dir = root / "source_files"
cat_dir = root / "_catalog"
(src_dir / "docs").mkdir(parents=True)
(src_dir / "code").mkdir(parents=True)
(src_dir / "media").mkdir(parents=True)

(src_dir / "README.md").write_text(
    "# FileCatalog Offline Sample\n\n"
    "This self-contained fixture demonstrates FileCatalog with zero external AI calls.\n",
    encoding="utf-8",
)
(src_dir / "docs" / "architecture.txt").write_text(
    "Three-phase non-blocking scan pipeline: Inspect -> AI Enrichment -> Atomic SQLite Commit.\n",
    encoding="utf-8",
)
(src_dir / "docs" / "architecture_copy.txt").write_text(
    "Three-phase non-blocking scan pipeline: Inspect -> AI Enrichment -> Atomic SQLite Commit.\n",
    encoding="utf-8",
)
(src_dir / "code" / "example.py").write_text(
    '"""Sample Python module for offline catalog demo."""\n\n'
    "def greet(name: str) -> str:\n"
    '    return f"Hello, {name}!"\n',
    encoding="utf-8",
)
img = Image.new("RGB", (320, 200), (42, 112, 210))
img.save(src_dir / "media" / "banner.png", format="PNG")

cat_dir.mkdir(parents=True)
src_cfg = make_source_config(src_dir, cat_dir, label="Sample Files")
cfg = CatalogConfig(title="Sample Files — File catalog", sources=[src_cfg])
save_config(cat_dir, cfg)

summary = ScanEngine(cat_dir).run_scan(no_ai=True, export_html=True)
assert summary.exit_code == 0, f"Sample scan failed: {summary}"

conn = connect(cat_dir)
try:
    repo = CatalogRepository(conn)
    readme = repo.get_entry_by_path(src_cfg.source_id, "readme.md")
    if readme:
        with immediate_transaction(conn):
            repo.update_note(readme.entry_id, "Sample catalog note (read-only source preserved).")
finally:
    conn.close()

from filecatalog.export.html_builder import build_html_catalog
out_html = build_html_catalog(cat_dir)
print(f"Generated sample catalog: {out_html} ({summary.added} files)")
'@
$SampleScript | & $VenvPython -
if ($LASTEXITCODE -ne 0) {
    throw "Failed to generate offline sample_catalog/"
}

# 4. Run PyInstaller
$ModeLabel = if ($OneFile) { "onefile" } else { "onedir" }
Write-Host "`n[3/4] Running PyInstaller ($ModeLabel)..." -ForegroundColor Yellow
$env:FILECATALOG_ONEFILE = if ($OneFile) { "1" } else { "0" }
& $VenvPyInstaller --clean --noconfirm FileCatalog.spec
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE"
}

# 5. Smoke-test built executable
Write-Host "`n[4/4] Smoke-testing standalone executable..." -ForegroundColor Yellow
$ExePath = if ($OneFile) {
    Join-Path $RepoRoot "dist\FileCatalog.exe"
} else {
    Join-Path $RepoRoot "dist\FileCatalog\FileCatalog.exe"
}
$GuiExePath = if ($OneFile) {
    Join-Path $RepoRoot "dist\FileCatalogW.exe"
} else {
    Join-Path $RepoRoot "dist\FileCatalog\FileCatalogW.exe"
}

if (-not (Test-Path $ExePath)) {
    throw "Expected executable not found at $ExePath"
}
if (-not (Test-Path $GuiExePath)) {
    throw "Expected windowless GUI executable not found at $GuiExePath"
}

$VerOut = & $ExePath --version
if ($LASTEXITCODE -ne 0) {
    throw "Smoke test '$ExePath --version' exited with code $LASTEXITCODE"
}
$VerOut = ($VerOut | Out-String).Trim()
Write-Host "Executable --version output: $VerOut" -ForegroundColor Green
if ($VerOut -notmatch [regex]::Escape($Version)) {
    throw "Version output '$VerOut' did not contain expected version '$Version'"
}

# Also smoke-test headless export on sample_catalog/_catalog
$SampleCatDir = Join-Path $RepoRoot "sample_catalog\_catalog"
& $ExePath export --catalog "$SampleCatDir"
if ($LASTEXITCODE -ne 0) {
    throw "Smoke test '$ExePath export' failed with exit code $LASTEXITCODE"
}

Write-Host "`n=== Build succeeded: $ExePath ===" -ForegroundColor Green
