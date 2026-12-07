"""Comprehensive pytest-qt tests for single- and multi-select file table context menu actions."""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from unittest import mock

from PySide6.QtCore import QItemSelection, QItemSelectionModel, QPoint, Qt
from PySide6.QtWidgets import QApplication, QDialog, QMenu, QMessageBox

from filecatalog.config import load_config, save_config
from filecatalog.db.connection import connect, immediate_transaction
from filecatalog.db.repository import CatalogRepository
from filecatalog.moves.historical import find_historical_matches
from filecatalog.scanner.engine import ScanEngine
from filecatalog.ui.dialogs.batch_notes_dialog import BatchNotesDialog
from filecatalog.ui.main_window import MainWindow


def _find_action(menu: QMenu, prefix: str):
    for act in menu.actions():
        if act.text().startswith(prefix):
            return act
    raise AssertionError(f"Action starting with {prefix!r} not found in {[a.text() for a in menu.actions()]}")


def _find_submenu(menu: QMenu, title: str) -> QMenu:
    for act in menu.actions():
        if act.menu() is not None and act.text() == title:
            return act.menu()
    raise AssertionError(f"Submenu {title!r} not found in {[a.text() for a in menu.actions()]}")


def _select_rows(win: MainWindow, rows: list[int]) -> None:
    sel_model = win.table_view.selectionModel()
    selection = QItemSelection()
    last_col = win.table_model.columnCount() - 1
    for r in rows:
        selection.select(win.table_model.index(r, 0), win.table_model.index(r, last_col))
    sel_model.select(
        selection,
        QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
    )


def _row_by_rel(win: MainWindow, rel: str) -> int:
    for r in range(win.table_model.rowCount()):
        e = win.table_model.entry_at(r)
        if e is not None and e.rel_path_display == rel:
            return r
    raise AssertionError(f"Entry {rel!r} not found in visible table")


def test_context_menu_right_click_selection_preservation_and_header(
    make_catalog, qtbot, tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("FILECATALOG_DATA_DIR", str(tmp_path / "appdata"))
    src, cat, _ = make_catalog("ctx_sel")
    (src / "a.txt").write_text("alpha", encoding="utf-8")
    (src / "b.txt").write_text("beta content", encoding="utf-8")
    (src / "c.txt").write_text("gamma", encoding="utf-8")
    ScanEngine(cat).run_scan(no_ai=True, export_html=False)

    # Delete c.txt on disk and rescan so it becomes missing
    (src / "c.txt").unlink()
    ScanEngine(cat).run_scan(no_ai=True, export_html=False)

    win = MainWindow(catalog_dir=cat)
    qtbot.addWidget(win)
    win.status_combo.setCurrentIndex(win.status_combo.findData("all"))
    win.show()
    qtbot.wait(50)

    r_a = _row_by_rel(win, "a.txt")
    r_b = _row_by_rel(win, "b.txt")
    r_c = _row_by_rel(win, "c.txt")
    _select_rows(win, [r_a, r_c])

    captured_menus: list[QMenu] = []
    real_build = win.build_table_context_menu

    def _capture_build(entries):
        m = real_build(entries)
        m.exec = mock.MagicMock(return_value=None)
        captured_menus.append(m)
        return m

    # Right-click on already-selected row r_c -> must preserve [r_a, r_c]
    rect_c = win.table_view.visualRect(win.table_model.index(r_c, 0))
    with mock.patch.object(win, "build_table_context_menu", side_effect=_capture_build):
        win._on_table_context_menu(rect_c.center())

    assert sorted(i.row() for i in win.table_view.selectionModel().selectedRows()) == sorted([r_a, r_c])
    assert len(captured_menus) == 1
    assert captured_menus[0].exec.called
    header_act = captured_menus[0].actions()[0]
    assert not header_act.isEnabled()
    assert "2 files selected" in header_act.text()
    assert "1 present, 1 missing" in header_act.text()

    # Right-click on unselected row r_b -> must switch selection to [r_b]
    rect_b = win.table_view.visualRect(win.table_model.index(r_b, 0))
    with mock.patch.object(win, "build_table_context_menu", side_effect=_capture_build):
        win._on_table_context_menu(rect_b.center())

    assert [i.row() for i in win.table_view.selectionModel().selectedRows()] == [r_b]
    single_menu = captured_menus[1]
    assert _find_action(single_menu, "Update Entry").isEnabled()
    assert _find_action(single_menu, "Verify Hash").isEnabled()
    assert _find_action(single_menu, "Open File").isEnabled()
    assert _find_action(single_menu, "Show in File Explorer").isEnabled()
    win.close()


def test_context_menu_scan_and_ai_actions(make_catalog, qtbot, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FILECATALOG_DATA_DIR", str(tmp_path / "appdata"))
    src, cat, _ = make_catalog("ctx_ai")
    for i in range(6):
        (src / f"file_{i}.txt").write_text(f"payload {i}", encoding="utf-8")
    ScanEngine(cat).run_scan(no_ai=True, export_html=False)

    # Give file_0 an AI description and file_1 an AI error in DB
    conn = connect(cat)
    try:
        repo = CatalogRepository(conn)
        entries = repo.list_entries()
        e0, e1 = entries[0], entries[1]
        with immediate_transaction(conn):
            conn.execute(
                """
                UPDATE entries
                SET description = 'AI summary of file 0',
                    description_source = 'ai',
                    ai_provider = 'openai',
                    ai_model = 'gpt-4o-mini',
                    ai_last_error = 'rate limit'
                WHERE entry_id = ?
                """,
                (e0.entry_id,),
            )
            conn.execute(
                "UPDATE entries SET ai_last_error = 'timeout' WHERE entry_id = ?",
                (e1.entry_id,),
            )
            repo.sync_fts_entry(e0.entry_id)
    finally:
        conn.close()

    win = MainWindow(catalog_dir=cat)
    qtbot.addWidget(win)
    win.reload_from_db()

    all_entries = win.table_model.visible_entries()
    menu = win.build_table_context_menu(all_entries)

    # Verify Hashes calls start_update_selected(deep=True, no_ai=True)
    with mock.patch.object(win, "start_update_selected") as mock_upd:
        _find_action(menu, "Verify Hashes for Selected").trigger()
        mock_upd.assert_called_once()
        _, kwargs = mock_upd.call_args
        assert kwargs["deep"] is True
        assert kwargs["no_ai"] is True
        assert len(kwargs["entry_ids"]) == 6

    # Regenerate AI on > 5 files opens PreflightRegenerateDialog; rejecting cancels launch
    with (
        mock.patch(
            "filecatalog.ui.main_window.PreflightRegenerateDialog.exec",
            return_value=QDialog.DialogCode.Rejected,
        ) as mock_preflight,
        mock.patch.object(win, "_launch_worker") as mock_launch,
    ):
        _find_action(menu, "Regenerate AI Descriptions").trigger()
        assert mock_preflight.called
        assert not mock_launch.called

    # Clear AI Errors clears only ai_last_error, keeping AI description intact
    _find_action(menu, "Clear AI Errors (2)").trigger()
    conn = connect(cat)
    try:
        repo = CatalogRepository(conn)
        assert repo.get_entry(e0.entry_id).ai_last_error is None
        assert repo.get_entry(e1.entry_id).ai_last_error is None
        assert repo.get_entry(e0.entry_id).description_source == "ai"
    finally:
        conn.close()

    # Reset to Metadata Only resets e0 back to metadata placeholder + records revision
    menu2 = win.build_table_context_menu(win.table_model.visible_entries())
    assert not _find_action(menu2, "Clear AI Errors").isEnabled()
    with mock.patch(
        "filecatalog.ui.main_window.QMessageBox.question",
        return_value=QMessageBox.StandardButton.Yes,
    ):
        _find_action(menu2, "Reset to Metadata Only (1)").trigger()

    conn = connect(cat)
    try:
        repo = CatalogRepository(conn)
        updated_e0 = repo.get_entry(e0.entry_id)
        assert updated_e0.description_source == "metadata"
        assert updated_e0.ai_provider is None
        assert updated_e0.ai_model is None
        assert "Metadata placeholder" in updated_e0.description
        revs = repo.get_revisions(e0.entry_id)
        assert revs[0].event_type == "metadata_changed"
    finally:
        conn.close()
    win.close()


def test_context_menu_batch_notes_dialog_and_history(
    make_catalog, qtbot, tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("FILECATALOG_DATA_DIR", str(tmp_path / "appdata"))
    src, cat, _ = make_catalog("ctx_notes")
    (src / "one.txt").write_text("one", encoding="utf-8")
    (src / "two.txt").write_text("two", encoding="utf-8")
    ScanEngine(cat).run_scan(no_ai=True, export_html=False)

    win = MainWindow(catalog_dir=cat)
    qtbot.addWidget(win)
    entries = win.table_model.visible_entries()
    ids = [e.entry_id for e in entries]

    # Dialog smoke & mode checks
    dlg = BatchNotesDialog(target_count=2, existing_note_count=0)
    qtbot.addWidget(dlg)
    assert dlg.selected_mode() == "append"
    dlg.text_edit.setPlainText("Tag: finance")
    assert dlg.result_values() == ("append", "Tag: finance")
    dlg.rb_clear.setChecked(True)
    assert not dlg.text_edit.isEnabled()
    assert dlg.result_values() == ("clear", "")
    dlg.close()

    # Replace on first, then append on both, prepend on both, clear on both
    assert win.apply_batch_note_edit([ids[0]], mode="replace", text="Initial") == 1
    assert win.apply_batch_note_edit(ids, mode="append", text="Reviewed") == 2

    conn = connect(cat)
    try:
        repo = CatalogRepository(conn)
        assert repo.get_entry(ids[0]).note == "Initial\nReviewed"
        assert repo.get_entry(ids[1]).note == "Reviewed"
    finally:
        conn.close()

    assert win.apply_batch_note_edit(ids, mode="prepend", text="PRIORITY") == 2
    conn = connect(cat)
    try:
        repo = CatalogRepository(conn)
        assert repo.get_entry(ids[0]).note == "PRIORITY\nInitial\nReviewed"
        assert repo.get_entry(ids[1]).note == "PRIORITY\nReviewed"
    finally:
        conn.close()

    assert win.apply_batch_note_edit(ids, mode="clear") == 2
    # Calling clear again should be a no-op (0 updated, no extra revisions)
    assert win.apply_batch_note_edit(ids, mode="clear") == 0

    conn = connect(cat)
    try:
        repo = CatalogRepository(conn)
        assert repo.get_entry(ids[0]).note == ""
        note_revs = [r for r in repo.get_revisions(ids[0]) if r.event_type == "note_edited"]
        assert len(note_revs) == 4
    finally:
        conn.close()
    assert (src / "one.txt").read_text(encoding="utf-8") == "one"
    win.close()


def test_context_menu_open_and_reveal_guardrails(
    make_catalog, qtbot, tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("FILECATALOG_DATA_DIR", str(tmp_path / "appdata"))
    src, cat, _ = make_catalog("ctx_open")
    for i in range(6):
        sub = src / f"dir_{i}"
        sub.mkdir()
        (sub / f"f{i}.txt").write_text(f"file {i}", encoding="utf-8")
    ScanEngine(cat).run_scan(no_ai=True, export_html=False)

    win = MainWindow(catalog_dir=cat)
    qtbot.addWidget(win)
    entries = win.table_model.visible_entries()

    # 6 folders > MAX_EXPLORER_FOLDERS (5) -> reveal disabled with informative tooltip
    menu_6 = win.build_table_context_menu(entries)
    act_rev_6 = _find_action(menu_6, "Open Containing Folders in Explorer")
    assert not act_rev_6.isEnabled()
    assert "max 5" in act_rev_6.toolTip()

    # Opening 6 files triggers confirmation prompt; No opens 0, Yes opens 6
    with (
        mock.patch(
            "filecatalog.ui.main_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.No,
        ) as mock_q,
        mock.patch.object(win, "_open_local_path", return_value=True) as mock_open,
    ):
        _find_action(menu_6, "Open Selected Files (6)").trigger()
        assert mock_q.called
        assert mock_open.call_count == 0

    with (
        mock.patch(
            "filecatalog.ui.main_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ),
        mock.patch.object(win, "_open_local_path", return_value=True) as mock_open,
    ):
        _find_action(menu_6, "Open Selected Files (6)").trigger()
        assert mock_open.call_count == 6

    # 3 folders -> enabled with "Open 3 Containing Folders in Explorer"
    menu_3 = win.build_table_context_menu(entries[:3])
    with mock.patch.object(win, "_reveal_in_explorer") as mock_rev:
        _find_action(menu_3, "Open 3 Containing Folders in Explorer").trigger()
        mock_rev.assert_called_once()
        paths_arg, kwargs = mock_rev.call_args
        assert len(paths_arg[0]) == 3
        assert kwargs["select_single"] is False

    # Single file -> select_single=True
    menu_1 = win.build_table_context_menu([entries[0]])
    with mock.patch.object(win, "_reveal_in_explorer") as mock_rev:
        _find_action(menu_1, "Show in File Explorer").trigger()
        mock_rev.assert_called_once()
        assert mock_rev.call_args.kwargs["select_single"] is True

    # Simulate unresolved source -> Open, Reveal, and Copy Full Paths disabled with tooltip
    for rs in win.resolved_sources.values():
        rs.state = "unavailable"
        rs.resolved_path = None
    menu_unres = win.build_table_context_menu(entries[:2])
    act_open_u = _find_action(menu_unres, "Open Selected Files")
    assert not act_open_u.isEnabled()
    assert "unresolved" in act_open_u.toolTip().lower()
    act_rev_u = _find_action(menu_unres, "Show in File Explorer")
    assert not act_rev_u.isEnabled()
    copy_sub_u = _find_submenu(menu_unres, "Copy")
    act_full_u = _find_action(copy_sub_u, "Full Paths")
    assert not act_full_u.isEnabled()
    assert "unresolved" in act_full_u.toolTip().lower()
    win.close()


def test_context_menu_copy_and_export_formats(
    make_catalog, qtbot, tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("FILECATALOG_DATA_DIR", str(tmp_path / "appdata"))
    src, cat, _ = make_catalog("ctx_copy")
    (src / "sub").mkdir()
    (src / "sub" / "doc.md").write_text("# Doc <script>alert(1)</script>", encoding="utf-8")
    (src / "code.py").write_text("print('hi')\n", encoding="utf-8")
    (src / "extra.txt").write_text("not exported", encoding="utf-8")
    ScanEngine(cat).run_scan(no_ai=True, export_html=False)

    win = MainWindow(catalog_dir=cat)
    qtbot.addWidget(win)
    chosen = [
        win.table_model.entry_at(_row_by_rel(win, "code.py")),
        win.table_model.entry_at(_row_by_rel(win, "sub/doc.md")),
    ]
    menu = win.build_table_context_menu(chosen)
    copy_sub = _find_submenu(menu, "Copy")
    cb = QApplication.clipboard()

    _find_action(copy_sub, "Full Paths").trigger()
    full_lines = cb.text().splitlines()
    assert len(full_lines) == 2
    assert full_lines[0].endswith("code.py")
    assert full_lines[1].endswith("doc.md")

    _find_action(copy_sub, "Relative Paths").trigger()
    assert cb.text() == "code.py\nsub/doc.md"

    _find_action(copy_sub, "File Names").trigger()
    assert cb.text() == "code.py\ndoc.md"

    _find_action(copy_sub, "SHA-256 Checksums").trigger()
    sha_lines = cb.text().splitlines()
    assert len(sha_lines) == 2
    assert sha_lines[0].endswith("  code.py")

    _find_action(copy_sub, "Markdown Summary").trigger()
    md = cb.text()
    assert "| Path | Type | Size | Status | Description | Note |" in md
    assert "sub/doc.md" in md

    _find_action(copy_sub, "TSV Summary").trigger()
    tsv_lines = cb.text().splitlines()
    assert tsv_lines[0].startswith("Path\tType\tSize\tModified\tStatus\tSHA-256")
    assert len(tsv_lines) == 3

    # Single file SHA-256 Hash copies bare hash (no path suffix)
    single_copy = _find_submenu(win.build_table_context_menu([chosen[0]]), "Copy")
    _find_action(single_copy, "SHA-256 Hash").trigger()
    assert cb.text() == chosen[0].sha256

    # Export CSV, JSON, and filtered HTML report
    csv_out = tmp_path / "sel.csv"
    json_out = tmp_path / "sel.json"
    html_out = tmp_path / "sel.html"

    assert win.write_selected_export(chosen, csv_out) == csv_out
    with csv_out.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert [r["rel_path_display"] for r in rows] == ["code.py", "sub/doc.md"]
    assert "current_sample" not in rows[0]

    assert win.write_selected_export(chosen, json_out) == json_out
    jdata = json.loads(json_out.read_text(encoding="utf-8"))
    assert jdata["entry_count"] == 2
    assert [e["rel_path_display"] for e in jdata["entries"]] == ["code.py", "sub/doc.md"]

    assert win.write_selected_export(chosen, html_out) == html_out
    html_txt = html_out.read_text(encoding="utf-8")
    m = re.search(r'<script id="catalog-data" type="application/json">(.*?)</script>', html_txt, re.S)
    assert m is not None
    embedded = json.loads(m.group(1))
    assert [e["rel_path_display"] for e in embedded["entries"]] == ["code.py", "sub/doc.md"]
    assert "extra.txt" not in html_txt
    win.close()


def test_context_menu_exclusions_historical_moves_and_remove_from_db(
    make_catalog, qtbot, tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("FILECATALOG_DATA_DIR", str(tmp_path / "appdata"))
    src, cat, _ = make_catalog("ctx_maint")
    (src / "keep.py").write_text("keep = 1\n", encoding="utf-8")
    (src / "note[1].txt").write_text("bracketed filename", encoding="utf-8")
    (src / "debug.log").write_text("log line", encoding="utf-8")
    (src / "archive").mkdir()
    (src / "archive" / "old.dat").write_text("old data", encoding="utf-8")
    (src / "moveme.txt").write_text("historical move body v1", encoding="utf-8")
    ScanEngine(cat).run_scan(no_ai=True, export_html=False)

    # Edit moveme.txt -> v2, then delete moveme.txt and create copy of v1 at newloc.txt
    (src / "moveme.txt").write_text("historical move body v2", encoding="utf-8")
    ScanEngine(cat).run_scan(no_ai=True, export_html=False)
    (src / "moveme.txt").unlink()
    (src / "newloc.txt").write_text("historical move body v1", encoding="utf-8")
    ScanEngine(cat).run_scan(no_ai=True, export_html=False)

    win = MainWindow(catalog_dir=cat)
    qtbot.addWidget(win)
    win.status_combo.setCurrentIndex(win.status_combo.findData("all"))

    # 1. Exclude literal path containing [1] -> marks excluded in DB, file stays on disk!
    e_bracket = win.table_model.entry_at(_row_by_rel(win, "note[1].txt"))
    with mock.patch(
        "filecatalog.ui.main_window.QMessageBox.question",
        return_value=QMessageBox.StandardButton.Yes,
    ):
        menu_b = win.build_table_context_menu([e_bracket])
        excl_sub = _find_submenu(menu_b, "Exclude from Catalog")
        _find_action(excl_sub, "Add Path to Excluded Globs").trigger()

    assert (src / "note[1].txt").is_file()  # Strictly read-only source!
    cfg_after = load_config(cat)
    assert "note[[]1].txt" in cfg_after.excluded_globs
    conn = connect(cat)
    try:
        assert CatalogRepository(conn).get_entry(e_bracket.entry_id).status == "excluded"
    finally:
        conn.close()

    # 2. Exclude extension (.log)
    win.status_combo.setCurrentIndex(win.status_combo.findData("all"))
    e_log = win.table_model.entry_at(_row_by_rel(win, "debug.log"))
    with mock.patch(
        "filecatalog.ui.main_window.QMessageBox.question",
        return_value=QMessageBox.StandardButton.Yes,
    ):
        excl_sub = _find_submenu(win.build_table_context_menu([e_log]), "Exclude from Catalog")
        _find_action(excl_sub, "Exclude Extension (.log)").trigger()
    assert "*.log" in load_config(cat).excluded_globs
    assert (src / "debug.log").is_file()

    # 3. Exclude containing folder (archive)
    win.status_combo.setCurrentIndex(win.status_combo.findData("all"))
    e_arch = win.table_model.entry_at(_row_by_rel(win, "archive/old.dat"))
    with mock.patch(
        "filecatalog.ui.main_window.QMessageBox.question",
        return_value=QMessageBox.StandardButton.Yes,
    ):
        excl_sub = _find_submenu(win.build_table_context_menu([e_arch]), "Exclude from Catalog")
        _find_action(excl_sub, "Exclude Containing Folder (archive)").trigger()
    assert "archive" in load_config(cat).excluded_globs
    assert (src / "archive" / "old.dat").is_file()

    # 4. Extension exclusion disabled when > 3 distinct extensions selected
    win.status_combo.setCurrentIndex(win.status_combo.findData("all"))
    four_ext_entries = [
        win.table_model.entry_at(_row_by_rel(win, "keep.py")),
        win.table_model.entry_at(_row_by_rel(win, "note[1].txt")),
        win.table_model.entry_at(_row_by_rel(win, "debug.log")),
        win.table_model.entry_at(_row_by_rel(win, "archive/old.dat")),
    ]
    excl_4 = _find_submenu(win.build_table_context_menu(four_ext_entries), "Exclude from Catalog")
    assert not _find_action(excl_4, "Exclude Selected Extensions").isEnabled()

    # 5. Historical move check scoped to missing moveme.txt
    e_missing = win.table_model.entry_at(_row_by_rel(win, "moveme.txt"))
    e_present = win.table_model.entry_at(_row_by_rel(win, "keep.py"))
    assert not _find_action(win.build_table_context_menu([e_present]), "Check for Historical Moves").isEnabled()
    assert _find_action(win.build_table_context_menu([e_missing]), "Check for Historical Moves").isEnabled()

    conn = connect(cat)
    try:
        matches = find_historical_matches(conn, load_config(cat), orig_entry_ids=[e_missing.entry_id])
        assert len(matches) == 1
        assert matches[0].orig_entry_id == e_missing.entry_id
        assert matches[0].dest_rel_path == "newloc.txt"
    finally:
        conn.close()

    # 6. Remove from Catalog Database: disabled for present-only; removes ONLY non-present on mixed
    assert not _find_action(
        win.build_table_context_menu([e_present]), "Remove from Catalog Database"
    ).isEnabled()
    mixed_menu = win.build_table_context_menu([e_present, e_missing])
    act_rm = _find_action(mixed_menu, "Remove 1 Non-Present Entries from Catalog Database")
    assert act_rm.isEnabled()
    with mock.patch(
        "filecatalog.ui.main_window.QMessageBox.warning",
        return_value=QMessageBox.StandardButton.Yes,
    ):
        act_rm.trigger()

    conn = connect(cat)
    try:
        repo = CatalogRepository(conn)
        assert repo.get_entry(e_missing.entry_id) is None
        assert repo.get_entry(e_present.entry_id) is not None
    finally:
        conn.close()
    assert (src / "keep.py").is_file()
    win.close()


def test_context_menu_selection_and_view_helpers(
    make_catalog, qtbot, tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("FILECATALOG_DATA_DIR", str(tmp_path / "appdata"))
    src, cat, _ = make_catalog("ctx_view")
    (src / "sub").mkdir()
    (src / "dup_a.txt").write_text("identical bytes", encoding="utf-8")
    (src / "sub" / "dup_b.txt").write_text("identical bytes", encoding="utf-8")
    (src / "sub" / "unique.py").write_text("x = 42\n", encoding="utf-8")
    ScanEngine(cat).run_scan(no_ai=True, export_html=False)

    win = MainWindow(catalog_dir=cat)
    qtbot.addWidget(win)

    e_dup_a = win.table_model.entry_at(_row_by_rel(win, "dup_a.txt"))
    e_unique = win.table_model.entry_at(_row_by_rel(win, "sub/unique.py"))

    # Select Identical Content selects both dup_a.txt and sub/dup_b.txt
    menu_dup = win.build_table_context_menu([e_dup_a])
    _find_action(menu_dup, "Select Identical Content (2 visible)").trigger()
    selected_paths = {e.rel_path_display for e in win._selected_entries()}
    assert selected_paths == {"dup_a.txt", "sub/dup_b.txt"}

    # Unique file has Select Identical Content disabled
    menu_uniq = win.build_table_context_menu([e_unique])
    assert not _find_action(menu_uniq, "Select Identical Content").isEnabled()

    # Filter to Selected Extension(s) (.py) -> shows only unique.py and reveals clear button
    _find_action(menu_uniq, "Filter to Selected Extension(s) (.py)").trigger()
    assert win.table_model.rowCount() == 1
    assert win.table_model.entry_at(0).rel_path_display == "sub/unique.py"
    assert not win.ext_filter_btn.isHidden()

    # Clear Extension Filter restores all 3 rows
    menu_filtered = win.build_table_context_menu([win.table_model.entry_at(0)])
    _find_action(menu_filtered, "Clear Extension Filter").trigger()
    assert win.table_model.rowCount() == 3
    assert win.ext_filter_btn.isHidden()

    # Filter to Containing Folder: disabled across different folders, works for same folder
    menu_diff_folders = win.build_table_context_menu([e_dup_a, e_unique])
    assert not _find_action(menu_diff_folders, "Filter to Containing Folder").isEnabled()

    menu_same_folder = win.build_table_context_menu([e_unique])
    _find_action(menu_same_folder, "Filter to Containing Folder").trigger()
    visible_paths = {e.rel_path_display for e in win.table_model.visible_entries()}
    assert visible_paths == {"sub/dup_b.txt", "sub/unique.py"}
    win.close()
