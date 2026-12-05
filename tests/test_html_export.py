"""Phase 4 tests: offline catalog.html structure, XSS hardening, and raw sample exclusion."""

from __future__ import annotations

import json
import re
from pathlib import Path

from filecatalog.db.connection import connect, immediate_transaction
from filecatalog.db.repository import CatalogRepository
from filecatalog.export.html_builder import build_html_catalog, safe_embed_json
from filecatalog.scanner.engine import ScanEngine


def _extract_embedded_json(html_text: str) -> dict:
    m = re.search(
        r'<script id="catalog-data" type="application/json">(.*?)</script>',
        html_text,
        re.DOTALL,
    )
    assert m is not None, "catalog-data JSON script tag missing"
    return json.loads(m.group(1))


def test_html_export_xss_escaping_and_structure(make_catalog):
    src, cat, cfg = make_catalog("htmltest")
    (src / "copy1.txt").write_text("SECRET_RAW_SAMPLE_DO_NOT_EXPORT_12345", encoding="utf-8")
    (src / "copy2.txt").write_text("SECRET_RAW_SAMPLE_DO_NOT_EXPORT_12345", encoding="utf-8")

    ScanEngine(cat).run_scan(no_ai=True, export_html=False)

    # Inject XSS payload into catalog note & title
    evil = '</script><img src=x onerror=alert(1)>\u2028\u2029'
    conn = connect(cat)
    try:
        repo = CatalogRepository(conn)
        e1 = repo.get_entry_by_path(cfg.sources[0].source_id, "copy1.txt")
        assert e1 is not None
        with immediate_transaction(conn):
            repo.update_note(e1.entry_id, evil)
    finally:
        conn.close()

    out_path = build_html_catalog(cat)
    assert out_path.is_file()
    raw_html = out_path.read_text(encoding="utf-8")

    # 1. XSS hardening: raw </script><img must NOT appear unescaped inside script JSON
    m = re.search(
        r'<script id="catalog-data" type="application/json">(.*?)</script>',
        raw_html,
        re.DOTALL,
    )
    assert m is not None
    embedded = m.group(1)
    assert "</script>" not in embedded.lower()
    assert "<img" not in embedded.lower()
    assert "\u2028" not in embedded
    assert "\u2029" not in embedded

    # 2. Safe DOM rendering: no innerHTML usage in template JS, natural numeric sort enabled
    assert "innerHTML" not in raw_html
    assert "compareNaturalPath" in raw_html
    assert "numeric: true" in raw_html

    # 3. Valid JSON round-trip & expected fields
    data = _extract_embedded_json(raw_html)
    assert data["title"] == cfg.title
    assert len(data["entries"]) == 2
    assert len(data["sources"]) == 1
    assert data["sources"][0]["healthy"] is True

    # Deduplicated related group contains both identical copies
    assert len(data["related"]) == 1
    rel_list = next(iter(data["related"].values()))
    assert len(rel_list) == 2

    # Raw sample excluded from HTML JSON
    assert "SECRET_RAW_SAMPLE_DO_NOT_EXPORT_12345" not in raw_html
    for entry in data["entries"]:
        assert "current_sample" not in entry
        assert "prior_sample" not in entry
        if entry["rel_path_display"] == "copy1.txt":
            assert entry["note"] == evil
            assert entry["local_path"] is not None
            assert entry["href"] is not None


def test_safe_embed_json_escapes_all_dangerous_tokens():
    s = safe_embed_json({"x": "</script><a>&\u2028\u2029"})
    assert "<" not in s
    assert ">" not in s
    assert "&" not in s
    assert "\u2028" not in s
    assert "\u2029" not in s
    assert json.loads(s)["x"] == "</script><a>&\u2028\u2029"
