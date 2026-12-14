"""Comprehensive tests for unified search, relevance scoring, field-aware highlighting,
Desktop UI dynamic Relevance column, and Python ↔ HTML JavaScript exact parity."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from PySide6.QtCore import Qt

from filecatalog.db.connection import connect, immediate_transaction
from filecatalog.db.repository import CatalogRepository, EntryRecord, RevisionRecord, utc_now_iso
from filecatalog.export.html_builder import build_html_catalog
from filecatalog.scanner.engine import ScanEngine
from filecatalog.search import (
    SearchDocument,
    evaluate_documents,
    find_highlight_spans,
    highlight_html_text,
    highlight_path_html,
    highlight_terms_for_fields,
    parse_query,
)
from filecatalog.ui.main_window import MainWindow
from filecatalog.ui.models import RELEVANCE_COLUMN

_TEMPLATE_PATH = (
    Path(__file__).resolve().parents[1] / "src" / "filecatalog" / "export" / "template.html"
)


def _sample_entries_raw() -> list[dict]:
    return [
        {
            "entry_id": "e1",
            "rel_path_display": "2025/finance/Q4_budget.pdf",
            "extension": ".pdf",
            "description": "Annual financial report and quarterly budget forecast for Café Paris.",
            "note": "Urgent review before 12:30 board meeting",
            "provenance": "OpenRouter / openai/gpt-4o-mini",
            "status": "present",
            "sha256": "a1b2c3d4e5f60001",
            "history_search": "added moved 2024/draft_budget.pdf 2025/finance/Q4_budget.pdf Updated revenue projections",
            "source_label": "Work Docs",
        },
        {
            "entry_id": "e2",
            "rel_path_display": "archive/draft_invoice_2025.docx",
            "extension": ".docx",
            "description": "Draft client invoice for consulting services or retainers.",
            "note": "not final yet",
            "provenance": "OpenAI / gpt-4o",
            "status": "missing",
            "sha256": "deadbeef12345678",
            "history_search": "added missing archive/draft_invoice_2025.docx",
            "source_label": "Work Docs",
        },
        {
            "entry_id": "e3",
            "rel_path_display": "scripts/backup.tar.gz",
            "extension": ".gz",
            "description": "Compressed archive of server backup scripts and config.",
            "note": "",
            "provenance": "Metadata only",
            "status": "present",
            "sha256": "9988776655443322",
            "history_search": "added scripts/backup.tar.gz",
            "source_label": "Code Repo",
        },
        {
            "entry_id": "e4",
            "rel_path_display": "src/main.c",
            "extension": ".c",
            "description": "Core C entrypoint for parser.",
            "note": "Check resume parser for Café\u0301 UTF-8 handling",
            "provenance": "Anthropic / claude-3.5-sonnet",
            "status": "present",
            "sha256": "0011223344556677",
            "history_search": "added src/main.c",
            "source_label": "Code Repo",
        },
        {
            "entry_id": "e5",
            "rel_path_display": "Makefile",
            "extension": "<none>",
            "description": "Build automation targets.",
            "note": "receipt verification step",
            "provenance": "Metadata only",
            "status": "excluded",
            "sha256": "abcdef0123456789",
            "history_search": "added excluded Makefile",
            "source_label": "Code Repo",
        },
        {
            "entry_id": "e6",
            "rel_path_display": "reports/budget/budget.pdf",
            "extension": ".pdf",
            "description": "Concise summary.",
            "note": "",
            "provenance": "Google / gemini-2.5-flash",
            "status": "source_removed",
            "sha256": "ffeeddccbbaa9988",
            "history_search": "added source_removed reports/budget/budget.pdf",
            "source_label": "Old Drive",
        },
    ]


def _sample_docs() -> list[SearchDocument]:
    return [SearchDocument.from_fields(**row) for row in _sample_entries_raw()]


def test_query_operators_and_multiword_semantics():
    docs = _sample_docs()

    # Implicit AND in any order across different fields
    _, r1 = evaluate_documents(docs, "budget 2025")
    _, r2 = evaluate_documents(docs, "2025 budget")
    assert set(r1) == {"e1"}
    assert set(r2) == {"e1"}

    # Case- & diacritic-insensitive matching (precomposed Café & decomposed Cafe\u0301)
    _, rcafe = evaluate_documents(docs, "cafe")
    assert set(rcafe) == {"e1", "e4"}

    # Exact phrase vs separate words
    _, r_phrase = evaluate_documents(docs, '"annual financial report"')
    assert set(r_phrase) == {"e1"}
    _, r_no_phrase = evaluate_documents(docs, '"report annual"')
    assert set(r_no_phrase) == set()

    # Negation with -term, -"phrase", and uppercase NOT
    # Note: e1 has 'draft_budget.pdf' in history_search, so -draft excludes both e1 and e2,
    # while -path:draft and -invoice keep e1!
    _, r_neg_all = evaluate_documents(docs, "2025 -draft")
    assert set(r_neg_all) == set()
    _, r_neg_path = evaluate_documents(docs, "2025 -path:draft")
    assert set(r_neg_path) == {"e1"}
    _, r_neg = evaluate_documents(docs, "2025 -invoice")
    assert set(r_neg) == {"e1"}
    _, r_not = evaluate_documents(docs, "2025 NOT invoice")
    assert set(r_not) == {"e1"}
    _, r_neg_phrase = evaluate_documents(docs, 'budget -"quarterly budget"')
    assert set(r_neg_phrase) == {"e6"}

    # Hyphen inside token remains literal
    _, r_hyphen = evaluate_documents(docs, "gpt-4o-mini")
    assert set(r_hyphen) == {"e1"}
    _, r_neg_hyphen = evaluate_documents(docs, "gpt-4o -gpt-4o-mini")
    assert set(r_neg_hyphen) == {"e2"}

    # Uppercase OR and | vs lowercase 'or' / 'not' literal search
    _, r_or = evaluate_documents(docs, "(invoice OR receipt)")
    assert set(r_or) == {"e2", "e5"}
    _, r_pipe = evaluate_documents(docs, "invoice | receipt")
    assert set(r_pipe) == {"e2", "e5"}
    _, r_lower_or = evaluate_documents(docs, "services or retainers")
    assert set(r_lower_or) == {"e2"}
    _, r_lower_not = evaluate_documents(docs, "not final")
    assert set(r_lower_not) == {"e2"}

    # Precedence: NOT > AND > OR
    _, r_prec = evaluate_documents(docs, "invoice OR budget -2025")
    assert set(r_prec) == {"e2", "e6"}


def test_field_qualifiers_and_edge_cases():
    docs = _sample_docs()

    # ext: exact match (ext:c must NOT match .docx or .gz)
    _, r_ext_c = evaluate_documents(docs, "ext:c")
    assert set(r_ext_c) == {"e4"}
    _, r_ext_pdf = evaluate_documents(docs, "ext:.pdf")
    assert set(r_ext_pdf) == {"e1", "e6"}
    _, r_ext_targz = evaluate_documents(docs, "ext:tar.gz")
    assert set(r_ext_targz) == {"e3"}
    _, r_ext_none = evaluate_documents(docs, "ext:none")
    assert set(r_ext_none) == {"e5"}
    _, r_ext_none2 = evaluate_documents(docs, "type:<none>")
    assert set(r_ext_none2) == {"e5"}

    # name: vs path:
    _, r_name = evaluate_documents(docs, "name:finance")
    assert set(r_name) == set()
    _, r_path = evaluate_documents(docs, "path:finance")
    assert set(r_path) == {"e1"}
    _, r_name_hit = evaluate_documents(docs, "name:Q4_budget")
    assert set(r_name_hit) == {"e1"}

    # desc:, note:, hash:, prov:, history:, source:, status:
    assert set(evaluate_documents(docs, "desc:forecast")[1]) == {"e1"}
    assert set(evaluate_documents(docs, 'note:"board meeting"')[1]) == {"e1"}
    assert set(evaluate_documents(docs, "hash:deadbeef")[1]) == {"e2"}
    assert set(evaluate_documents(docs, "prov:anthropic")[1]) == {"e4"}
    assert set(evaluate_documents(docs, "history:revenue")[1]) == {"e1"}
    assert set(evaluate_documents(docs, 'source:"Code Repo"')[1]) == {"e3", "e4", "e5"}

    parsed_st, r_st = evaluate_documents(docs, "status:missing OR status:removed")
    assert parsed_st.has_status_qualifier is True
    assert set(r_st) == {"e2", "e6"}

    parsed_neg_st, r_neg_st = evaluate_documents(docs, "-status:present")
    assert parsed_neg_st.has_status_qualifier is True
    assert set(r_neg_st) == {"e2", "e5", "e6"}

    # Unknown colon prefix treated as literal term
    assert set(evaluate_documents(docs, "12:30")[1]) == {"e1"}


def test_forgiving_live_parsing():
    docs = _sample_docs()

    # Unclosed quote while typing
    assert set(evaluate_documents(docs, '"annual financial')[1]) == {"e1"}
    # Dangling operators & empty qualifiers
    assert set(evaluate_documents(docs, "budget OR")[1]) == {"e1", "e6"}
    assert set(evaluate_documents(docs, "OR budget")[1]) == {"e1", "e6"}
    assert set(evaluate_documents(docs, "budget -")[1]) == {"e1", "e6"}
    assert set(evaluate_documents(docs, "budget ext:")[1]) == {"e1", "e6"}
    assert set(evaluate_documents(docs, "(budget 2025")[1]) == {"e1"}
    assert set(evaluate_documents(docs, "budget ) 2025")[1]) == {"e1"}
    assert parse_query("   ").is_empty is True
    assert parse_query("()").is_empty is True
    assert parse_query("NOT").is_empty is True


def test_relevance_scoring_weights_and_breakdown():
    docs = _sample_docs()
    _, res = evaluate_documents(docs, "budget")

    # e6: reports/budget/budget.pdf -> exact stem 'budget' (+12 +6 = 18), dirname 'reports/budget' (+8), history (+2) = 28
    # e1: 2025/finance/Q4_budget.pdf -> word-boundary 'budget' in name (+12 +3 = 15), desc (+5), history (+2) = 22
    assert res["e6"].score == 28
    assert res["e1"].score == 22
    assert res["e6"].score > res["e1"].score

    # Verify tooltip breakdown numbers add up exactly to score
    for eid, r in res.items():
        nums = [int(m) for m in re.findall(r"\(\+(\d+)\)", r.tooltip)]
        assert sum(nums) == r.score, f"Breakdown mismatch for {eid}: {r.tooltip}"

    # Exclusion-only query yields 0 points
    _, neg_only = evaluate_documents(docs, "-draft")
    assert all(r.score == 0 for r in neg_only.values())


def test_field_aware_and_diacritic_highlighting():
    parsed = parse_query('budget note:urgent -draft cafe')
    # Negated term 'draft' is excluded from highlight terms
    assert "draft" not in highlight_terms_for_fields(parsed)
    # note:urgent applies to note, NOT desc
    assert "urgent" in highlight_terms_for_fields(parsed, fields=("note",))
    assert "urgent" not in highlight_terms_for_fields(parsed, fields=("desc",))

    # Diacritic-insensitive highlighting on precomposed & decomposed text
    h1 = highlight_html_text("Visit Café Paris for urgent draft notes", parsed, fields=("desc",))
    assert ">Café<" in h1
    assert ">urgent<" not in h1
    assert ">draft<" not in h1

    h2 = highlight_html_text("Check Cafe\u0301 urgent", parsed, fields=("note",))
    assert ">Cafe\u0301<" in h2
    assert ">urgent<" in h2

    # name: only highlights basename, not parent folder
    p_name = parse_query("name:budget")
    h_path = highlight_path_html("reports/budget/budget.pdf", p_name)
    assert h_path.startswith("reports/budget/")
    assert h_path.count("#fff2ad") == 1


def test_python_and_html_js_engine_exact_parity():
    node_exe = shutil.which("node")
    if not node_exe:
        pytest.skip("node.exe not installed; skipping JS engine parity check")

    template_text = _TEMPLATE_PATH.read_text(encoding="utf-8")
    m = re.search(
        r"// === FILECATALOG_SEARCH_ENGINE_START ===(.*?)// === FILECATALOG_SEARCH_ENGINE_END ===",
        template_text,
        re.DOTALL,
    )
    assert m is not None, "Search engine markers missing from template.html"
    js_engine = m.group(1)

    raw_entries = _sample_entries_raw()
    docs = _sample_docs()

    queries = [
        "",
        "budget",
        "budget 2025",
        "2025 budget",
        "cafe",
        '"annual financial report"',
        '"quarterly budget" 2025',
        "2025 -draft",
        "2025 NOT draft",
        "gpt-4o-mini",
        "gpt-4o -gpt-4o-mini",
        "(invoice OR receipt)",
        "invoice | receipt",
        "services or retainers",
        "not final",
        "invoice OR budget -2025",
        "ext:c",
        "ext:.pdf",
        "ext:tar.gz",
        "ext:none",
        "type:<none>",
        "name:budget",
        "path:budget",
        'path:"2025/finance"',
        "desc:forecast",
        'note:"board meeting"',
        "hash:deadbeef",
        "prov:anthropic",
        "history:revenue",
        'source:"Code Repo"',
        "status:missing OR status:removed",
        "-status:present",
        "-draft",
        "12:30",
        '"annual financial',
        "budget OR",
        "budget -",
        "budget ext:",
        "(budget 2025",
        "budget ) 2025",
    ]

    span_cases = [
        ("Visit Café Paris for Q4_budget!", 'cafe budget -paris'),
        ("Check Cafe\u0301 and resume", "cafe resume"),
        ("alpha beta alphabeta", "alpha beta"),
    ]

    driver_js = (
        js_engine
        + "\n"
        + """
const input = JSON.parse(require("fs").readFileSync(0, "utf8"));
const docs = input.entries.map(e => buildSearchDoc(e, e.source_label));
const queryResults = input.queries.map(q => {
  const parsed = parseQuery(q);
  const matches = {};
  for (const d of docs) {
    if (matchesDocument(d, parsed)) {
      matches[d.entryId] = scoreDocument(d, parsed);
    }
  }
  return {
    query: q,
    isEmpty: parsed.isEmpty,
    hasStatusQualifier: parsed.hasStatusQualifier,
    matches: matches
  };
});
const spanResults = input.spanCases.map(c => {
  const parsed = parseQuery(c.query);
  const needles = highlightTermsForFields(parsed, null);
  return findHighlightSpans(c.text, needles);
});
process.stdout.write(JSON.stringify({ queryResults, spanResults }));
"""
    )

    payload = json.dumps(
        {
            "entries": raw_entries,
            "queries": queries,
            "spanCases": [{"text": t, "query": q} for t, q in span_cases],
        }
    )
    proc = subprocess.run(
        [node_exe, "-e", driver_js],
        input=payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    js_out = json.loads(proc.stdout)

    for q, js_item in zip(queries, js_out["queryResults"]):
        py_parsed, py_res = evaluate_documents(docs, q)
        assert py_parsed.is_empty == js_item["isEmpty"], f"isEmpty mismatch for {q!r}"
        assert (
            py_parsed.has_status_qualifier == js_item["hasStatusQualifier"]
        ), f"hasStatusQualifier mismatch for {q!r}"
        assert set(py_res.keys()) == set(js_item["matches"].keys()), f"Match IDs mismatch for {q!r}"
        for eid, py_score in py_res.items():
            js_score = js_item["matches"][eid]
            assert py_score.score == js_score["score"], f"Score mismatch for {q!r} on {eid}"
            assert py_score.tooltip == js_score["tooltip"], f"Tooltip mismatch for {q!r} on {eid}"

    for (text, q), js_spans in zip(span_cases, js_out["spanResults"]):
        py_parsed = parse_query(q)
        py_spans = [
            [s, e] for s, e in find_highlight_spans(text, highlight_terms_for_fields(py_parsed))
        ]
        assert py_spans == js_spans, f"Highlight spans mismatch for {q!r} on {text!r}"


def test_repository_history_parity_and_html_export(make_catalog):
    src, cat, cfg = make_catalog("searchparity")
    (src / "report.txt").write_text("content v1", encoding="utf-8")
    ScanEngine(cat).run_scan(no_ai=True, export_html=False)

    conn = connect(cat)
    try:
        repo = CatalogRepository(conn)
        e = repo.get_entry_by_path(cfg.sources[0].source_id, "report.txt")
        assert e is not None
        now = utc_now_iso()
        with immediate_transaction(conn):
            # Revision with superseded old description + an AI changes excerpt
            repo.add_revision(
                RevisionRecord(
                    rev_id=None,
                    entry_id=e.entry_id,
                    observed_utc=now,
                    event_type="ai_updated",
                    observed_source_id=e.source_id,
                    observed_rel_path=e.rel_path_display,
                    status="present",
                    sha256=e.sha256,
                    description="SUPERSEDED_OLD_DESCRIPTION_ONLY",
                    note="SUPERSEDED_OLD_NOTE_ONLY",
                    ai_changes_excerpt="Added quarterly revenue breakdown",
                )
            )
            repo.sync_fts_entry(e.entry_id)

        # AI changes excerpt IS searchable in both repo and HTML
        assert e.entry_id in repo.search_entry_ids("history:revenue")
        # Superseded historical description/note are excluded for clean Desktop/HTML parity
        assert e.entry_id not in repo.search_entry_ids("SUPERSEDED_OLD_DESCRIPTION_ONLY")
        assert e.entry_id not in repo.search_entry_ids("SUPERSEDED_OLD_NOTE_ONLY")
    finally:
        conn.close()

    out = build_html_catalog(cat)
    raw_html = out.read_text(encoding="utf-8")
    assert "innerHTML" not in raw_html
    assert 'id="th-relevance"' in raw_html
    assert "Added quarterly revenue breakdown" in raw_html
    assert "SUPERSEDED_OLD_DESCRIPTION_ONLY" not in raw_html

    # Validate full generated <script> block syntax with node --check if available
    node_exe = shutil.which("node")
    if node_exe:
        scripts = re.findall(r"<script>(.*?)</script>", raw_html, re.DOTALL)
        assert len(scripts) == 1
        js_file = cat / "_check_template.js"
        js_file.write_text(scripts[0], encoding="utf-8")
        try:
            subprocess.run([node_exe, "--check", str(js_file)], check=True, capture_output=True)
        finally:
            js_file.unlink(missing_ok=True)


def test_desktop_ui_dynamic_relevance_column_and_status_override(
    make_catalog, qtbot, tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("FILECATALOG_DATA_DIR", str(tmp_path / "appdata"))
    src, cat, cfg = make_catalog("uisearch")
    (src / "budget.txt").write_text("Exact stem match", encoding="utf-8")
    (src / "notes.txt").write_text("Mentions budget only in description", encoding="utf-8")
    (src / "gone.txt").write_text("Will become missing", encoding="utf-8")

    ScanEngine(cat).run_scan(no_ai=True, export_html=False)

    # Mark gone.txt as missing and set descriptions/notes
    conn = connect(cat)
    try:
        repo = CatalogRepository(conn)
        src_id = cfg.sources[0].source_id
        e_notes = repo.get_entry_by_path(src_id, "notes.txt")
        e_gone = repo.get_entry_by_path(src_id, "gone.txt")
        assert e_notes is not None and e_gone is not None
        with immediate_transaction(conn):
            e_notes.description = "Mentions budget in description."
            e_notes.note = "urgent follow-up"
            repo.upsert_entry(e_notes)
            e_gone.status = "missing"
            repo.upsert_entry(e_gone)
    finally:
        conn.close()

    win = MainWindow(catalog_dir=cat)
    qtbot.addWidget(win)
    win.show()

    # Initially: 5 columns (no Relevance), only 2 present files shown
    assert win.table_model.columnCount() == 5
    assert win.table_model.rowCount() == 2

    # Typing a search query adds dynamic 6th column 'Relevance'
    win.search_edit.setText("budget")
    assert win.table_model.columnCount() == 6
    assert (
        win.table_model.headerData(RELEVANCE_COLUMN, Qt.Orientation.Horizontal) == "Relevance"
    )
    assert win.table_model.rowCount() == 2

    # Sort by Relevance (highest points first): budget.txt (exact stem) > notes.txt (desc only)
    win.table_view.sortByColumn(RELEVANCE_COLUMN, Qt.SortOrder.DescendingOrder)
    top_entry = win.table_model.entry_at(0)
    second_entry = win.table_model.entry_at(1)
    assert top_entry is not None and second_entry is not None
    assert top_entry.rel_path_display == "budget.txt"
    assert second_entry.rel_path_display == "notes.txt"
    top_pts = int(win.table_model.data(win.table_model.index(0, RELEVANCE_COLUMN)))
    sec_pts = int(win.table_model.data(win.table_model.index(1, RELEVANCE_COLUMN)))
    assert top_pts > sec_pts
    tip = win.table_model.data(
        win.table_model.index(0, RELEVANCE_COLUMN), Qt.ItemDataRole.ToolTipRole
    )
    assert "pts" in tip and "Name" in tip

    # Field-aware Inspector highlighting: note:urgent should NOT highlight in description
    win.search_edit.setText("budget note:urgent")
    assert win.table_model.rowCount() == 1
    win.table_view.selectRow(0)
    qtbot.wait(50)
    desc_html = win.insp_desc.toHtml()
    assert "#fff2ad" in desc_html  # 'budget' highlighted
    assert "urgent" not in desc_html.lower()

    # status:missing overrides the default 'Present' Status dropdown
    assert win.status_combo.currentData() == "present"
    win.search_edit.setText("status:missing")
    assert win.table_model.rowCount() == 1
    assert win.table_model.entry_at(0).rel_path_display == "gone.txt"

    # Clearing search removes dynamic Relevance column and resets sort column cleanly
    win.search_edit.clear()
    assert win.table_model.columnCount() == 5
    assert win.table_model.sort_column == 0
    assert win.table_model.rowCount() == 2
    win.close()
