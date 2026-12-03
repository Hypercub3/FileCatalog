"""Unified CLI router & watcher launcher helper for FileCatalog."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional, Sequence

from filecatalog import __app_name__, __version__
from filecatalog.export.html_builder import build_html_catalog
from filecatalog.scanner.engine import ScanEngine


def _ensure_stdio() -> None:
    """Prevent NoneType write errors when running under pythonw.exe or console=False."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def resolve_executable_command(*, windowless: bool = False) -> list[str]:
    """Return the invocation prefix for spawning FileCatalog (frozen .exe or python main.py)."""
    exe = Path(sys.executable)
    if getattr(sys, "frozen", False):
        if windowless and sys.platform == "win32":
            gui_exe = exe.with_name("FileCatalogW.exe")
            if gui_exe.is_file():
                return [str(gui_exe)]
        return [str(exe)]
    py_exe = exe
    if windowless and sys.platform == "win32":
        pyw = exe.with_name("pythonw.exe")
        if pyw.is_file():
            py_exe = pyw
    main_py = Path(__file__).resolve().parents[2] / "main.py"
    if main_py.is_file():
        return [str(py_exe), str(main_py)]
    return [str(py_exe), "-m", "filecatalog.cli"]


def create_watcher_launcher(
    catalog_dir: str | Path, *, create_lnk: bool = False
) -> Path:
    """Generate a lightweight .cmd launcher (or .lnk shortcut) inside catalog_dir."""
    cat = Path(catalog_dir)
    cat.mkdir(parents=True, exist_ok=True)
    cmd_parts = resolve_executable_command(windowless=True)

    if create_lnk and sys.platform == "win32":
        lnk_path = cat / "Watch FileCatalog.lnk"
        target = cmd_parts[0]
        extra = " ".join(f'"{p}"' for p in cmd_parts[1:])
        args = f'{extra} watch --catalog "{cat}" --tray'.strip()
        ps = (
            "$s=(New-Object -ComObject WScript.Shell).CreateShortcut("
            + json.dumps(str(lnk_path))
            + ");"
            + "$s.TargetPath="
            + json.dumps(target)
            + ";$s.Arguments="
            + json.dumps(args)
            + ";$s.WorkingDirectory="
            + json.dumps(str(cat))
            + ";$s.Save()"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0 and lnk_path.is_file():
            return lnk_path

    # Lightweight .cmd launcher referencing the installed/portable executable
    cmd_path = cat / "watch-catalog.cmd"
    quoted = " ".join(f'"{p}"' for p in cmd_parts)
    script = (
        "@echo off\r\n"
        f'start "" {quoted} watch --catalog "%~dp0." --tray\r\n'
    )
    cmd_path.write_text(script, encoding="utf-8")
    return cmd_path


def _cmd_scan(args: argparse.Namespace) -> int:
    try:
        engine = ScanEngine(args.catalog)
        summary = engine.run_scan(
            deep=bool(args.deep),
            no_ai=bool(args.no_ai),
            export_html=True,
        )
    except KeyboardInterrupt:
        if args.json:
            print(json.dumps({"cancelled": True, "exit_code": 130}))
        return 130
    except Exception as exc:
        if args.json:
            print(json.dumps({"fatal_error": str(exc), "exit_code": 1}))
        else:
            print(f"Fatal error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(summary.to_dict(), indent=2, ensure_ascii=False))
    else:
        if summary.fatal_error:
            print(f"Error: {summary.fatal_error}", file=sys.stderr)
        else:
            print(
                f"Scan finished ({summary.exit_code}): "
                f"+{summary.added} added, ~{summary.edited} edited, "
                f"-{summary.missing} missing, {summary.moves_auto_linked} auto-moved, "
                f"{summary.ai_updated} AI updated, {len(summary.warnings)} warnings."
            )
            for w in summary.warnings:
                print(f"  WARNING: {w}", file=sys.stderr)
    return int(summary.exit_code)


def _cmd_export(args: argparse.Namespace) -> int:
    try:
        out = build_html_catalog(args.catalog)
        print(f"Exported {out}")
        return 0
    except Exception as exc:
        print(f"Export failed: {exc}", file=sys.stderr)
        return 1


def _hide_own_console_if_double_clicked() -> None:
    """When frozen on Windows and double-clicked from Explorer, hide the auto-spawned console."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        pids = (ctypes.c_ulong * 4)()
        count = kernel32.GetConsoleProcessList(pids, 4)
        if count == 1:
            hwnd = kernel32.GetConsoleWindow()
            if hwnd:
                user32.ShowWindow(hwnd, 0)  # SW_HIDE
    except Exception:
        pass


def _cmd_watch(args: argparse.Namespace) -> int:
    _hide_own_console_if_double_clicked()
    from filecatalog.ui.watcher_window import run_watcher_app

    return run_watcher_app(args.catalog, start_in_tray=bool(args.tray))


def _cmd_gui(catalog_dir: Optional[str]) -> int:
    _hide_own_console_if_double_clicked()
    from filecatalog.ui.main_window import run_desktop_app

    return run_desktop_app(catalog_dir)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=__app_name__,
        description="FileCatalog — incremental, searchable, AI-annotated file catalog.",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="Print build version and exit 0.",
    )
    sub = parser.add_subparsers(dest="subcommand")

    p_scan = sub.add_parser("scan", help="Run a one-shot headless scan.")
    p_scan.add_argument("--catalog", required=True, help="Path to catalog directory.")
    p_scan.add_argument("--deep", action="store_true", help="Hash all files regardless of fast-path metadata.")
    p_scan.add_argument("--no-ai", action="store_true", help="Skip AI enrichment.")
    p_scan.add_argument("--json", action="store_true", help="Emit JSON scan summary to stdout.")

    p_watch = sub.add_parser("watch", help="Run periodic background watcher (window or system tray).")
    p_watch.add_argument("--catalog", required=True, help="Path to catalog directory.")
    p_watch.add_argument("--tray", action="store_true", help="Start minimized to Windows system tray.")

    p_export = sub.add_parser("export", help="Rebuild catalog.html from catalog.db.")
    p_export.add_argument("--catalog", required=True, help="Path to catalog directory.")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    _ensure_stdio()
    raw_args = list(sys.argv[1:] if argv is None else argv)

    # Fast-path --version before touching Qt or catalogs
    if "--version" in raw_args and (len(raw_args) == 1 or raw_args[0] == "--version"):
        print(f"{__app_name__} {__version__}")
        return 0

    # Support default GUI invocation: FileCatalog.exe [catalog_dir]
    known_subs = {"scan", "watch", "export", "-h", "--help", "--version"}
    if not raw_args:
        return _cmd_gui(None)
    if raw_args[0] not in known_subs and not raw_args[0].startswith("-"):
        return _cmd_gui(raw_args[0])

    parser = build_parser()
    ns = parser.parse_args(raw_args)

    if ns.version:
        print(f"{__app_name__} {__version__}")
        return 0
    if ns.subcommand == "scan":
        return _cmd_scan(ns)
    if ns.subcommand == "export":
        return _cmd_export(ns)
    if ns.subcommand == "watch":
        return _cmd_watch(ns)
    return _cmd_gui(None)


if __name__ == "__main__":
    raise SystemExit(main())
