"""Phase 4 tests: CLI modes, JSON output, exit codes (0/1/2/130), launcher, and watcher."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from unittest import mock

from filecatalog import __version__
from filecatalog.cli import create_watcher_launcher, main
from filecatalog.ui.watcher_window import (
    WatcherWindow,
    load_watcher_paused,
    save_watcher_paused,
)


def test_cli_version_exits_zero(capsys):
    rc = main(["--version"])
    out = capsys.readouterr().out
    assert rc == 0
    assert __version__ in out


def test_cli_scan_exit_codes_and_export(make_catalog, tmp_path: Path, capsys):
    src, cat, _ = make_catalog("clitest")
    (src / "doc.txt").write_text("hello cli", encoding="utf-8")

    # Exit 0: clean scan with --no-ai --json
    rc0 = main(["scan", "--catalog", str(cat), "--no-ai", "--json"])
    assert rc0 == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["added"] == 1
    assert payload["exit_code"] == 0
    assert (cat / "catalog.html").is_file()
    assert (cat / "last-run.json").is_file()

    # Exit 1: fatal error on nonexistent catalog
    rc1 = main(["scan", "--catalog", str(tmp_path / "does_not_exist"), "--json"])
    assert rc1 == 1
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload["fatal_error"]

    # Exit 2: non-fatal warning (AI enabled with unpinned model)
    (src / "doc2.txt").write_text("needs ai warning", encoding="utf-8")
    rc2 = main(["scan", "--catalog", str(cat), "--json"])
    assert rc2 == 2
    warn_payload = json.loads(capsys.readouterr().out)
    assert warn_payload["exit_code"] == 2
    assert any("No model selected" in w for w in warn_payload["warnings"])

    # Exit 130: interrupted / cancelled
    with mock.patch("filecatalog.cli.ScanEngine.run_scan", side_effect=KeyboardInterrupt):
        rc130 = main(["scan", "--catalog", str(cat), "--json"])
    assert rc130 == 130
    capsys.readouterr()

    # Export subcommand
    (cat / "catalog.html").unlink()
    rc_exp = main(["export", "--catalog", str(cat)])
    assert rc_exp == 0
    assert (cat / "catalog.html").is_file()

    # Watcher launcher .cmd
    launcher = create_watcher_launcher(cat, create_lnk=False)
    assert launcher.is_file()
    text = launcher.read_text(encoding="utf-8")
    assert "watch --catalog" in text and "--tray" in text


def test_watcher_pause_persistence_and_manual_override(make_catalog, qtbot):
    src, cat, _ = make_catalog("watchtest")
    (src / "w.txt").write_text("watch me", encoding="utf-8")

    assert load_watcher_paused(cat) is False
    save_watcher_paused(cat, True)
    assert load_watcher_paused(cat) is True

    win = WatcherWindow(cat, start_in_tray=False, enable_tray=False)
    qtbot.addWidget(win)
    assert win.paused is True

    # Scheduled timer tick is suppressed while paused
    win._on_timer_tick()
    assert win._worker is None

    # Toggle pause -> persists False in watcher-state.json
    win.toggle_pause()
    assert win.paused is False
    assert load_watcher_paused(cat) is False

    # Pause again and verify manual Update Now STILL runs while paused
    win.toggle_pause()
    assert win.paused is True
    started = win.trigger_scan(manual=True)
    assert started is True
    assert win._worker is not None
    qtbot.waitUntil(lambda: win._worker is None, timeout=8000)
    win.close()
