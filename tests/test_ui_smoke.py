"""Phase 4 pytest-qt smoke tests: MainWindow, search highlighting, non-blocking note save
during a simulated slow scan, and all modal dialogs."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from unittest import mock

from PySide6.QtCore import QRect

from filecatalog.ai.prompts import BUILTIN_INSTRUCTIONS
from filecatalog.config import load_config
from filecatalog.db.connection import connect
from filecatalog.db.repository import CatalogRepository
from filecatalog.scanner.engine import ScanEngine
from filecatalog.ui.dialogs.moves_dialog import MovesDialog
from filecatalog.ui.dialogs.preflight_dialog import PreflightRegenerateDialog
from filecatalog.ui.dialogs.prompt_editor_dialog import PromptEditorDialog
from filecatalog.ui.dialogs.reconnect_dialog import ReconnectSourcesDialog
from filecatalog.ui.dialogs.rules_ai_dialog import RulesAIDialog
from filecatalog.ui.dialogs.sources_dialog import SourcesDialog
from filecatalog.ui.main_window import MainWindow, load_recent_catalogs


def test_main_window_browse_search_and_nonblocking_note_save_during_slow_scan(
    make_catalog, qtbot, tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("FILECATALOG_DATA_DIR", str(tmp_path / "appdata"))
    src, cat, cfg = make_catalog("uitest")
    (src / "alpha.txt").write_text("Alpha budget document", encoding="utf-8")
    (src / "sub").mkdir()
    (src / "sub" / "beta.md").write_text("# Beta Architecture", encoding="utf-8")

    # Initial offline scan
    ScanEngine(cat).run_scan(no_ai=True, export_html=True)

    win = MainWindow(catalog_dir=cat)
    qtbot.addWidget(win)
    win.show()

    assert win.table_model.rowCount() == 2

    # Instant search + #fff2ad highlight in inspector
    win.search_edit.setText("beta")
    assert win.table_model.rowCount() == 1
    win.table_view.selectRow(0)
    qtbot.wait(50)
    assert "#fff2ad" in win.insp_title.text()

    # Clear search, select alpha.txt
    win.search_edit.clear()
    assert win.table_model.rowCount() == 2
    alpha_row = next(
        r
        for r in range(win.table_model.rowCount())
        if win.table_model.entry_at(r).rel_path_display == "alpha.txt"
    )
    win.table_view.selectRow(alpha_row)
    qtbot.wait(50)
    alpha_id = win._current_entry_id
    assert alpha_id is not None

    # Simulate a slow background scan (blocks inside Phase 1 walk_source on an Event)
    scan_entered = threading.Event()
    release_scan = threading.Event()
    from filecatalog.scanner import engine as engine_mod

    real_walk = engine_mod.walk_source

    def slow_walk(*args, **kwargs):
        scan_entered.set()
        release_scan.wait(timeout=5.0)
        return real_walk(*args, **kwargs)

    with mock.patch.object(engine_mod, "walk_source", side_effect=slow_walk):
        assert not win.job_status_widget.isVisible()
        win.start_scan(deep=False, no_ai=True)
        assert scan_entered.wait(timeout=3.0), "Background scan never started"
        assert win.job_status_widget.isVisible()
        assert win.job_status_label.text() != ""

        # Switching filters/folders updates the left status message,
        # but the persistent job indicator must remain visible!
        win._on_filters_changed()
        assert win.job_status_widget.isVisible()
        assert win.job_status_label.text() != ""

        # Save a note WHILE the background scan is actively running!
        win.note_edit.setPlainText("Saved non-blocking during slow scan!")
        t0 = time.monotonic()
        ok = win.save_current_note()
        elapsed = time.monotonic() - t0
        assert ok is True
        assert elapsed < 1.0  # Instant WAL write, never blocked by slow scan!

        # Verify DB immediately has the note before scan finishes
        conn = connect(cat)
        try:
            assert CatalogRepository(conn).get_entry(alpha_id).note == "Saved non-blocking during slow scan!"
        finally:
            conn.close()

        # Now let scan finish and verify note is preserved after Phase 3 commit!
        release_scan.set()
        qtbot.waitUntil(lambda: win._scan_worker is None, timeout=8000)
        assert not win.job_status_widget.isVisible()

    conn = connect(cat)
    try:
        assert CatalogRepository(conn).get_entry(alpha_id).note == "Saved non-blocking during slow scan!"
    finally:
        conn.close()

    win.close()


def test_all_dialogs_smoke(make_catalog, qtbot, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FILECATALOG_DATA_DIR", str(tmp_path / "appdata"))
    src, cat, cfg = make_catalog("dlgtest")
    (src / "sample.txt").write_text("hello", encoding="utf-8")
    ScanEngine(cat).run_scan(no_ai=True, export_html=False)
    cfg = load_config(cat)

    # 1. PreflightRegenerateDialog
    d_pre = PreflightRegenerateDialog(
        target_count=12,
        estimated_sample_chars=48000,
        provider="openrouter",
        model="openai/gpt-4o-mini",
    )
    qtbot.addWidget(d_pre)
    assert "12" in d_pre.count_label.text()
    assert "48,000" in d_pre.chars_label.text()
    assert d_pre.provider_label.text() == "OpenRouter"

    # 2. PromptEditorDialog
    d_prompt = PromptEditorDialog(instructions="Custom prompt", prompt_title="My Preset")
    qtbot.addWidget(d_prompt)
    assert d_prompt.apply_preset_btn.text() == "Load Preset"
    assert d_prompt.result_values() == ("Custom prompt", "My Preset")

    # Reset to Built-In populates editable built-in text and still resolves to built-in default
    d_prompt._reset_builtin()
    assert d_prompt.text_edit.toPlainText() == BUILTIN_INSTRUCTIONS
    assert d_prompt.title_edit.text() == ""
    assert d_prompt.result_values() == ("", "")

    # Opening with built-in active presents editable built-in text
    d_builtin = PromptEditorDialog(instructions="", prompt_title="")
    qtbot.addWidget(d_builtin)
    assert d_builtin.text_edit.toPlainText() == BUILTIN_INSTRUCTIONS
    assert d_builtin.result_values() == ("", "")
    d_builtin.text_edit.setPlainText(BUILTIN_INSTRUCTIONS + " Extra detail.")
    assert d_builtin.result_values() == (BUILTIN_INSTRUCTIONS + " Extra detail.", "")

    # 3. SourcesDialog
    d_src = SourcesDialog(cat, cfg)
    qtbot.addWidget(d_src)
    assert d_src.list_widget.count() == 1

    # 4. ReconnectSourcesDialog
    d_rec = ReconnectSourcesDialog(cat, cfg)
    qtbot.addWidget(d_rec)
    assert len(d_rec._edits) == 1

    # 5. MovesDialog
    d_mov = MovesDialog(cat, cfg)
    qtbot.addWidget(d_mov)
    assert d_mov.tabs.count() == 2

    # 6. RulesAIDialog (prevent outbound network in smoke test)
    with mock.patch.object(RulesAIDialog, "_trigger_model_discovery", lambda self: None):
        d_ai = RulesAIDialog(cat, cfg)
        qtbot.addWidget(d_ai)
        provider_labels = [
            d_ai.provider_combo.itemText(i) for i in range(d_ai.provider_combo.count())
        ]
        provider_ids = [
            d_ai.provider_combo.itemData(i) for i in range(d_ai.provider_combo.count())
        ]
        assert provider_labels == ["Anthropic", "Google", "OpenAI", "OpenRouter"]
        assert provider_ids == ["anthropic", "google", "openai", "openrouter"]
        assert d_ai.provider_combo.currentText() == "OpenRouter"
        assert d_ai.provider_combo.currentData() == "openrouter"
        assert not hasattr(d_ai, "model_filter_edit")

        # Verify auto-sizing fits content horizontally on standard screens and clamps on small screens
        d_ai._fit_to_content_and_screen(available_geometry=QRect(0, 0, 1920, 1080))
        assert d_ai.width() >= d_ai._body.sizeHint().width()
        assert d_ai.key_edit.minimumWidth() >= d_ai.key_edit.fontMetrics().horizontalAdvance(
            d_ai.key_edit.placeholderText()
        )
        assert d_ai.width() <= int(1920 * 0.92)
        assert d_ai.height() <= int(1080 * 0.90)

        d_ai._fit_to_content_and_screen(available_geometry=QRect(0, 0, 800, 600))
        assert d_ai.width() <= int(800 * 0.92)
        assert d_ai.height() <= int(600 * 0.90)

        # Test combined searchable model dropdown with space = AND filtering
        d_ai.model_combo.set_models(
            [
                "anthropic/claude-3.5-sonnet",
                "google/gemini-2.5-flash",
                "openai/gpt-4o",
                "openai/gpt-4o-mini",
                "openai/gpt-5-mini",
            ]
        )
        d_ai.model_combo.lineEdit().setText("gpt mini")
        d_ai.model_combo._on_text_edited("gpt mini")
        filtered = [d_ai.model_combo.itemText(i) for i in range(d_ai.model_combo.count())]
        assert filtered == ["openai/gpt-4o-mini", "openai/gpt-5-mini"]
        assert d_ai.model_combo.currentText() == "gpt mini"

        # Order-independent & case-insensitive AND matching
        d_ai.model_combo._on_text_edited("MINI GPT")
        filtered_rev = [d_ai.model_combo.itemText(i) for i in range(d_ai.model_combo.count())]
        assert filtered_rev == ["openai/gpt-4o-mini", "openai/gpt-5-mini"]

        # Selecting a model sets it cleanly and saves it
        d_ai.model_combo._on_completer_activated("openai/gpt-4o-mini")
        assert d_ai.model_combo.currentText() == "openai/gpt-4o-mini"

        # Switch to OpenAI and verify canonical ID + model persist on save
        d_ai.provider_combo.setCurrentIndex(provider_labels.index("OpenAI"))
        d_ai.model_combo.set_model_text("gpt-4o-mini")
        d_ai._save()
        saved_cfg = load_config(cat)
        assert saved_cfg.provider == "openai"
        assert saved_cfg.model == "gpt-4o-mini"
        d_ai.close()


def test_recent_catalogs_dropdown_mru_switch_missing_and_clear(
    make_catalog, qtbot, tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("FILECATALOG_DATA_DIR", str(tmp_path / "appdata"))
    src1, cat1, _ = make_catalog("cat_one")
    src2, cat2, _ = make_catalog("cat_two")
    (src1 / "one.txt").write_text("one", encoding="utf-8")
    (src2 / "two.txt").write_text("two", encoding="utf-8")
    ScanEngine(cat1).run_scan(no_ai=True, export_html=False)
    ScanEngine(cat2).run_scan(no_ai=True, export_html=False)

    win = MainWindow()
    qtbot.addWidget(win)
    assert win.recent_btn.menu() is win.recent_menu
    assert [a.text() for a in win.recent_menu.actions()] == ["(No recent catalogs)"]

    # Open cat1 then cat2 -> MRU order is [cat2, cat1]
    assert win.open_catalog(cat1) is True
    assert win.open_catalog(cat2) is True
    recents = load_recent_catalogs()
    assert [Path(r["path"]) for r in recents] == [cat2.resolve(), cat1.resolve()]

    # Triggering cat1 from the dropdown switches back to cat1 and promotes it to top
    cat1_action = next(
        a for a in win.recent_menu.actions() if a.data() and Path(a.data()) == cat1.resolve()
    )
    cat1_action.trigger()
    assert win.catalog_dir == cat1.resolve()
    assert [Path(r["path"]) for r in load_recent_catalogs()] == [cat1.resolve(), cat2.resolve()]

    # Missing catalog is warned and removed from recent list
    (cat2 / "catalog.json").unlink()
    with mock.patch("filecatalog.ui.main_window.QMessageBox.warning") as mock_warn:
        assert win._open_recent_catalog(str(cat2)) is False
        assert mock_warn.called
    assert [Path(r["path"]) for r in load_recent_catalogs()] == [cat1.resolve()]

    # Clear recent catalogs empties list and restores placeholder
    clear_act = next(a for a in win.recent_menu.actions() if a.text() == "Clear Recent Catalogs")
    clear_act.trigger()
    assert load_recent_catalogs() == []
    assert [a.text() for a in win.recent_menu.actions()] == ["(No recent catalogs)"]
    win.close()


def test_catalog_table_and_folder_tree_natural_numeric_sort(
    make_catalog, qtbot, tmp_path: Path, monkeypatch
):
    from PySide6.QtCore import Qt

    monkeypatch.setenv("FILECATALOG_DATA_DIR", str(tmp_path / "appdata"))
    src, cat, _ = make_catalog("natsort")

    # Folders and files with numeric suffixes that lexicographical sort misorders
    for folder in ("Book 1", "Book 2", "Book 10"):
        (src / folder).mkdir()
    for name in (
        "Book 1/Page 1.png",
        "Book 1/Page 2.png",
        "Book 1/Page 10.png",
        "Book 1/Page 11.png",
        "Book 2/Page 1.png",
        "Book 10/Page 1.png",
        "Book 10/Page 2.png",
    ):
        (src / name).write_bytes(b"png")

    ScanEngine(cat).run_scan(no_ai=True, export_html=False)

    win = MainWindow(catalog_dir=cat)
    qtbot.addWidget(win)

    # Table ascending natural order
    expected = [
        "Book 1/Page 1.png",
        "Book 1/Page 2.png",
        "Book 1/Page 10.png",
        "Book 1/Page 11.png",
        "Book 2/Page 1.png",
        "Book 10/Page 1.png",
        "Book 10/Page 2.png",
    ]
    actual = [
        win.table_model.entry_at(r).rel_path_display
        for r in range(win.table_model.rowCount())
    ]
    assert actual == expected

    # Table descending natural order
    win.table_model.sort(0, Qt.SortOrder.DescendingOrder)
    actual_desc = [
        win.table_model.entry_at(r).rel_path_display
        for r in range(win.table_model.rowCount())
    ]
    assert actual_desc == list(reversed(expected))

    # Folder tree natural order (Book 1, Book 2, Book 10)
    root_all = win.folder_tree.topLevelItem(0)
    src_node = root_all.child(0)
    folder_labels = [src_node.child(i).text(0) for i in range(src_node.childCount())]
    assert folder_labels == ["Book 1", "Book 2", "Book 10"]
    win.close()
