"""pytest-qt tests for the Sources & Folders tree context menu (All Folders, Source Root, Subfolder)."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QTreeWidgetItem

from filecatalog.config import load_config
from filecatalog.db.connection import connect, immediate_transaction
from filecatalog.db.repository import CatalogRepository
from filecatalog.scanner.engine import ScanEngine
from filecatalog.ui.main_window import MainWindow


def _find_action(menu: QMenu, prefix: str):
    for act in menu.actions():
        if act.text().startswith(prefix):
            return act
    raise AssertionError(
        f"Action starting with {prefix!r} not found in {[a.text() for a in menu.actions()]}"
    )


def _find_submenu(menu: QMenu, title: str) -> QMenu:
    for act in menu.actions():
        if act.menu() is not None and act.text() == title:
            return act.menu()
    raise AssertionError(
        f"Submenu {title!r} not found in {[a.text() for a in menu.actions()]}"
    )


def _find_tree_item(win: MainWindow, rel_folder: str, *, is_all_root: bool = False) -> QTreeWidgetItem:
    def _walk(item: QTreeWidgetItem):
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if is_all_root and data == (None, ""):
            return item
        if not is_all_root and isinstance(data, tuple) and data[0] is not None and data[1] == rel_folder:
            return item
        for i in range(item.childCount()):
            found = _walk(item.child(i))
            if found is not None:
                return found
        return None

    for i in range(win.folder_tree.topLevelItemCount()):
        found = _walk(win.folder_tree.topLevelItem(i))
        if found is not None:
            return found
    raise AssertionError(f"Tree item not found (is_all_root={is_all_root}, rel_folder={rel_folder!r})")


def test_folder_context_menu_all_folders_root(make_catalog, qtbot, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FILECATALOG_DATA_DIR", str(tmp_path / "appdata"))
    src, cat, _ = make_catalog("fld_root")
    (src / "docs").mkdir()
    (src / "docs" / "sub").mkdir()
    (src / "docs" / "sub" / "readme.md").write_text("hello", encoding="utf-8")
    (src / "top.txt").write_text("top", encoding="utf-8")
    ScanEngine(cat).run_scan(no_ai=True, export_html=False)

    win = MainWindow(catalog_dir=cat)
    qtbot.addWidget(win)
    root_item = _find_tree_item(win, "", is_all_root=True)
    menu = win.build_folder_context_menu(root_item)

    header = menu.actions()[0]
    assert not header.isEnabled()
    assert "2 files" in header.text()

    # Reconnect Sources disabled when all sources are healthy
    act_reconn = _find_action(menu, "Reconnect Sources")
    assert not act_reconn.isEnabled()

    # Expand All & Collapse All (keeps All Folders root expanded)
    _find_action(menu, "Expand All").trigger()
    docs_item = _find_tree_item(win, "docs")
    assert docs_item.isExpanded()

    _find_action(menu, "Collapse All").trigger()
    assert root_item.isExpanded()
    assert not docs_item.isExpanded()

    # Reset All Filters clears search, extension filter, status, and checks Include Subfolders
    win.search_edit.setText("readme")
    win.set_extension_filter({".md"})
    win.status_combo.setCurrentIndex(win.status_combo.findData("missing"))
    win.subfolders_cb.setChecked(False)
    _find_action(menu, "Reset All Filters").trigger()
    assert win.search_edit.text() == ""
    assert win._active_extension_filter is None
    assert win.status_combo.currentData() == "present"
    assert win.subfolders_cb.isChecked()

    # Scan action wires cleanly
    with mock.patch.object(win, "start_scan") as mock_scan:
        _find_action(menu, "Verify All Hashes (Deep Scan)").trigger()
        mock_scan.assert_called_once_with(deep=True)
    win.close()


def test_folder_context_menu_source_root_actions(make_catalog, qtbot, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FILECATALOG_DATA_DIR", str(tmp_path / "appdata"))
    src, cat, cfg = make_catalog("fld_src")
    source_id = cfg.sources[0].source_id
    (src / "top.txt").write_text("root file", encoding="utf-8")
    (src / "nested").mkdir()
    (src / "nested" / "child.txt").write_text("child file", encoding="utf-8")
    ScanEngine(cat).run_scan(no_ai=True, export_html=False)

    win = MainWindow(catalog_dir=cat)
    qtbot.addWidget(win)
    src_item = _find_tree_item(win, "")

    # Include Subfolders checked -> 2 files
    menu = win.build_folder_context_menu(src_item)
    assert "2 files" in menu.actions()[0].text()
    assert "incl. subfolders" in menu.actions()[0].text()

    # Open Source Folder in File Explorer
    with mock.patch.object(win, "_reveal_in_explorer") as mock_rev:
        _find_action(menu, "Open Source Folder in File Explorer").trigger()
        mock_rev.assert_called_once()
        assert mock_rev.call_args.args[0] == [src.resolve()]
        assert mock_rev.call_args.kwargs["select_single"] is False

    # Copy Source Root Path & Source Label
    cb = QApplication.clipboard()
    copy_sub = _find_submenu(menu, "Copy")
    _find_action(copy_sub, "Source Root Path").trigger()
    assert Path(cb.text()) == src.resolve()
    _find_action(copy_sub, "Source Label").trigger()
    assert cb.text() == cfg.sources[0].label

    # Uncheck Include Subfolders -> direct only (1 file)
    win.subfolders_cb.setChecked(False)
    menu_direct = win.build_folder_context_menu(src_item)
    assert "1 file" in menu_direct.actions()[0].text()
    assert "direct only" in menu_direct.actions()[0].text()
    assert _find_action(menu_direct, "Update Direct Files in Source (1)").isEnabled()

    # Rename Source Label updates catalog.json and tree text without touching disk
    with mock.patch(
        "filecatalog.ui.main_window.QInputDialog.getText",
        return_value=("My Renamed Source", True),
    ):
        _find_action(menu_direct, "Rename Source Label").trigger()
    assert load_config(cat).get_source(source_id).label == "My Renamed Source"
    assert src.is_dir()

    # Unresolved source disables Open Source Folder with tooltip
    for rs in win.resolved_sources.values():
        rs.state = "unavailable"
        rs.resolved_path = None
    src_item_after = _find_tree_item(win, "")
    menu_unres = win.build_folder_context_menu(src_item_after)
    act_open_u = _find_action(menu_unres, "Open Source Folder in File Explorer")
    assert not act_open_u.isEnabled()
    assert "unresolved" in act_open_u.toolTip().lower()
    win.close()


def test_folder_context_menu_subfolder_scope_exclusions_and_right_click(
    make_catalog, qtbot, tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("FILECATALOG_DATA_DIR", str(tmp_path / "appdata"))
    src, cat, _ = make_catalog("fld_sub")
    (src / "docs").mkdir()
    (src / "docs" / "a.txt").write_text("direct doc", encoding="utf-8")
    (src / "docs" / "build").mkdir()
    (src / "docs" / "build" / "out.txt").write_text("build artifact", encoding="utf-8")
    (src / "other").mkdir()
    (src / "other" / "build").mkdir()
    (src / "other" / "build" / "out2.txt").write_text("other build artifact", encoding="utf-8")
    (src / "docs" / "gone.txt").write_text("will go missing", encoding="utf-8")
    ScanEngine(cat).run_scan(no_ai=True, export_html=False)

    # Make docs/gone.txt missing and give docs/a.txt an AI error + AI description
    (src / "docs" / "gone.txt").unlink()
    ScanEngine(cat).run_scan(no_ai=True, export_html=False)

    conn = connect(cat)
    try:
        repo = CatalogRepository(conn)
        a_entry = next(e for e in repo.list_entries() if e.rel_path_display == "docs/a.txt")
        with immediate_transaction(conn):
            conn.execute(
                """
                UPDATE entries
                SET description = 'AI doc summary',
                    description_source = 'ai',
                    ai_provider = 'openai',
                    ai_model = 'gpt-4o-mini',
                    ai_last_error = 'api err'
                WHERE entry_id = ?
                """,
                (a_entry.entry_id,),
            )
            repo.sync_fts_entry(a_entry.entry_id)
    finally:
        conn.close()

    win = MainWindow(catalog_dir=cat)
    qtbot.addWidget(win)
    win.folder_tree.expandAll()
    win.show()
    qtbot.wait(50)

    docs_item = _find_tree_item(win, "docs")
    docs_rect = win.folder_tree.visualItemRect(docs_item)

    # Right-clicking 'docs' selects it in folder_tree and opens context menu
    captured: list[QMenu] = []
    real_build = win.build_folder_context_menu

    def _capture(it):
        m = real_build(it)
        m.exec = mock.MagicMock(return_value=None)
        captured.append(m)
        return m

    with mock.patch.object(win, "build_folder_context_menu", side_effect=_capture):
        win._on_folder_tree_context_menu(docs_rect.center())

    assert win.folder_tree.currentItem() is docs_item
    assert len(captured) == 1
    menu = captured[0]

    # docs has 3 entries with subfolders: a.txt, gone.txt, build/out.txt
    assert "docs — 3 files" in menu.actions()[0].text()
    assert "incl. subfolders" in menu.actions()[0].text()

    # Copy submenu checks
    cb = QApplication.clipboard()
    copy_sub = _find_submenu(menu, "Copy")
    _find_action(copy_sub, "Full Folder Path").trigger()
    assert Path(cb.text()) == (src / "docs").resolve()
    _find_action(copy_sub, "Relative Folder Path").trigger()
    assert cb.text() == "docs"
    _find_action(copy_sub, "Folder Name").trigger()
    assert cb.text() == "docs"
    _find_action(copy_sub, "File List (Relative Paths)").trigger()
    assert set(cb.text().splitlines()) == {"docs/a.txt", "docs/build/out.txt", "docs/gone.txt"}

    # Scan & AI actions receive exact folder-scoped entry IDs
    with mock.patch.object(win, "start_update_selected") as mock_upd:
        _find_action(menu, "Verify Hashes in Folder (3)").trigger()
        mock_upd.assert_called_once()
        assert mock_upd.call_args.kwargs["deep"] is True
        assert mock_upd.call_args.kwargs["no_ai"] is True
        assert len(mock_upd.call_args.kwargs["entry_ids"]) == 3

    # Clear AI Errors in Folder (1) clears docs/a.txt's error
    _find_action(menu, "Clear AI Errors in Folder (1)").trigger()
    conn = connect(cat)
    try:
        assert CatalogRepository(conn).get_entry(a_entry.entry_id).ai_last_error is None
    finally:
        conn.close()

    # Show Only Direct Files unchecks Include Subfolders -> drops docs/build/out.txt
    _find_action(menu, "Show Only Direct Files").trigger()
    assert not win.subfolders_cb.isChecked()
    docs_item = _find_tree_item(win, "docs")
    menu_direct = win.build_folder_context_menu(docs_item)
    assert "docs — 2 files" in menu_direct.actions()[0].text()
    assert "direct only" in menu_direct.actions()[0].text()
    assert not _find_action(menu_direct, "Show Only Direct Files").isEnabled()

    # Historical moves & Remove Non-Present Entries are enabled (docs/gone.txt is missing)
    assert _find_action(menu_direct, "Check for Historical Moves (1 missing)").isEnabled()
    with mock.patch(
        "filecatalog.ui.main_window.QMessageBox.warning",
        return_value=QMessageBox.StandardButton.Yes,
    ):
        _find_action(menu_direct, "Remove Non-Present Entries from Catalog Database (1)").trigger()

    conn = connect(cat)
    try:
        paths_left = {e.rel_path_display for e in CatalogRepository(conn).list_entries()}
        assert "docs/gone.txt" not in paths_left
        assert "docs/a.txt" in paths_left
    finally:
        conn.close()

    # Exclude Folder Name Globally on 'docs/build' excludes BOTH docs/build and other/build!
    win.subfolders_cb.setChecked(True)
    win.folder_tree.expandAll()
    build_item = _find_tree_item(win, "docs/build")
    menu_build = win.build_folder_context_menu(build_item)
    with mock.patch(
        "filecatalog.ui.main_window.QMessageBox.question",
        return_value=QMessageBox.StandardButton.Yes,
    ):
        _find_action(menu_build, "Exclude Folder Name Globally (build)").trigger()

    assert "build" in load_config(cat).excluded_dirs
    conn = connect(cat)
    try:
        by_path = {e.rel_path_display: e.status for e in CatalogRepository(conn).list_entries()}
        assert by_path["docs/build/out.txt"] == "excluded"
        assert by_path["other/build/out2.txt"] == "excluded"
        assert by_path["docs/a.txt"] == "present"
    finally:
        conn.close()
    # Strictly read-only sources: files remain untouched on disk!
    assert (src / "docs" / "build" / "out.txt").is_file()
    assert (src / "other" / "build" / "out2.txt").is_file()
    win.close()


def test_update_all_files_in_source_loads_uncataloged_source(
    make_catalog, qtbot, tmp_path: Path, monkeypatch
):
    from filecatalog.config import make_source_config, save_config

    monkeypatch.setenv("FILECATALOG_DATA_DIR", str(tmp_path / "appdata"))
    src1, cat, cfg = make_catalog("fld_src1")
    (src1 / "existing.txt").write_text("already cataloged", encoding="utf-8")
    ScanEngine(cat).run_scan(no_ai=True, export_html=False)

    # Add a second source with files on disk that have never been scanned yet
    src2 = tmp_path / "POSTED"
    src2.mkdir()
    (src2 / "post1.md").write_text("# Post 1", encoding="utf-8")
    (src2 / "sub").mkdir()
    (src2 / "sub" / "post2.txt").write_text("Post 2", encoding="utf-8")

    cfg = load_config(cat)
    src2_cfg = make_source_config(src2, cat, label="POSTED")
    cfg.sources.append(src2_cfg)
    save_config(cat, cfg)

    win = MainWindow(catalog_dir=cat)
    qtbot.addWidget(win)
    root_all = win.folder_tree.topLevelItem(0)
    posted_item = None
    for i in range(root_all.childCount()):
        ch = root_all.child(i)
        if ch.data(0, Qt.ItemDataRole.UserRole) == (src2_cfg.source_id, ""):
            posted_item = ch
            break
    assert posted_item is not None

    menu = win.build_folder_context_menu(posted_item)
    act_upd = _find_action(menu, "Update All Files in Source (0)")
    assert act_upd.isEnabled()

    with mock.patch.object(win, "start_scan") as mock_scan:
        act_upd.trigger()
        mock_scan.assert_called_once_with(deep=False, no_ai=False, source_ids=[src2_cfg.source_id])

    # Running a source-scoped scan loads POSTED without disturbing src1
    (src1 / "unscanned_in_src1.txt").write_text("should not be scanned yet", encoding="utf-8")
    summary = ScanEngine(cat).run_scan(
        no_ai=True, source_ids=[src2_cfg.source_id], export_html=False
    )
    assert summary.exit_code == 0
    assert summary.added == 2

    conn = connect(cat)
    try:
        repo = CatalogRepository(conn)
        src1_paths = {e.rel_path_display for e in repo.list_entries(source_id=cfg.sources[0].source_id)}
        src2_paths = {e.rel_path_display for e in repo.list_entries(source_id=src2_cfg.source_id)}
        assert src1_paths == {"existing.txt"}
        assert src2_paths == {"post1.md", "sub/post2.txt"}
    finally:
        conn.close()
    win.close()
