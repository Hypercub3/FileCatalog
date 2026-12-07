# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build specification for FileCatalog (supports default --onedir and FILECATALOG_ONEFILE=1)."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)

ROOT = Path(SPECPATH).resolve()
SRC = ROOT / "src"
INIT_PY = SRC / "filecatalog" / "__init__.py"

_ver_match = re.search(r'__version__\s*=\s*"([^"]+)"', INIT_PY.read_text(encoding="utf-8"))
APP_VERSION = _ver_match.group(1) if _ver_match else "1.0.0"
_parts = [int(p) for p in re.findall(r"\d+", APP_VERSION)[:4]]
while len(_parts) < 4:
    _parts.append(0)
VER_TUPLE = tuple(_parts[:4])

ONEFILE = os.environ.get("FILECATALOG_ONEFILE", "0").strip() in ("1", "true", "True", "yes")

win_version = (
    VSVersionInfo(
        ffi=FixedFileInfo(
            filevers=VER_TUPLE,
            prodvers=VER_TUPLE,
            mask=0x3F,
            flags=0x0,
            OS=0x40004,
            fileType=0x1,
            subtype=0x0,
            date=(0, 0),
        ),
        kids=[
            StringFileInfo(
                [
                    StringTable(
                        "040904B0",
                        [
                            StringStruct("CompanyName", "FileCatalog"),
                            StringStruct("FileDescription", "FileCatalog Desktop & CLI Manager"),
                            StringStruct("FileVersion", APP_VERSION),
                            StringStruct("InternalName", "FileCatalog"),
                            StringStruct("OriginalFilename", "FileCatalog.exe"),
                            StringStruct("ProductName", "FileCatalog"),
                            StringStruct("ProductVersion", APP_VERSION),
                        ],
                    )
                ]
            ),
            VarFileInfo([VarStruct("Translation", [1033, 1200])]),
        ],
    )
    if sys.platform == "win32"
    else None
)

ICON_FILE = SRC / "filecatalog" / "ui" / "assets" / "filecatalog.ico"
APP_ICON = str(ICON_FILE) if ICON_FILE.is_file() else None

datas = [
    (str(SRC / "filecatalog" / "db" / "schema.sql"), "filecatalog/db"),
    (str(SRC / "filecatalog" / "export" / "template.html"), "filecatalog/export"),
    (str(SRC / "filecatalog" / "ui" / "assets" / "filecatalog.ico"), "filecatalog/ui/assets"),
    (str(SRC / "filecatalog" / "ui" / "assets" / "filecatalog.png"), "filecatalog/ui/assets"),
]

excludes = [
    "pytest",
    "pytestqt",
    "respx",
    "tkinter",
    "unittest",
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtWebChannel",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuickWidgets",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DRender",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtBluetooth",
    "PySide6.QtSensors",
    "PySide6.QtPositioning",
    "PySide6.QtCharts",
    "PySide6.QtDataVisualization",
    "PySide6.QtDesigner",
    "PySide6.QtHelp",
    "PySide6.QtSql",
    "PySide6.QtTest",
]

a = Analysis(
    [str(ROOT / "main.py")],
    pathex=[str(ROOT), str(SRC)],
    binaries=[],
    datas=datas,
    hiddenimports=[
        "filecatalog",
        "filecatalog.cli",
        "filecatalog.ai.providers.openrouter",
        "filecatalog.ai.providers.openai",
        "filecatalog.ai.providers.anthropic",
        "filecatalog.ai.providers.google",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(a.pure)

if ONEFILE:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name="FileCatalog",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=True,
        icon=APP_ICON,
        version=win_version,
    )
    exe_gui = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name="FileCatalogW",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        icon=APP_ICON,
        version=win_version,
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="FileCatalog",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=True,
        icon=APP_ICON,
        version=win_version,
    )
    exe_gui = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="FileCatalogW",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        icon=APP_ICON,
        version=win_version,
    )
    coll = COLLECT(
        exe,
        exe_gui,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        name="FileCatalog",
    )
