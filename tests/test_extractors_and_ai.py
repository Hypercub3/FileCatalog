"""Phase 2 tests: extractors, 4-provider httpx adapters (respx), retry/backoff,
budget caps, settings-fingerprint reuse, DPAPI round-trip, and secret redaction."""

from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

import httpx
import pytest
import respx
from PIL import Image
from pypdf import PdfWriter

from filecatalog.ai.discovery import fetch_and_cache_models, load_cached_models
from filecatalog.ai.extractor import extract_evidence
from filecatalog.ai.fingerprint import compute_settings_fingerprint
from filecatalog.ai.prompts import (
    delete_prompt_preset,
    load_prompt_library,
    strip_changes_section,
    upsert_prompt_preset,
)
from filecatalog.ai.providers.base import AIRequest, AITerminalError, get_provider
from filecatalog.ai.secrets import (
    delete_dpapi_key,
    load_dpapi_key,
    resolve_api_key,
    save_dpapi_key,
)
from filecatalog.config import load_config, save_config
from filecatalog.db.connection import connect
from filecatalog.db.repository import CatalogRepository
from filecatalog.scanner.engine import ScanEngine


def test_extractors_text_utf16_cp1252_binary_ipynb(tmp_path: Path):
    # UTF-8
    f_utf8 = tmp_path / "hello.py"
    f_utf8.write_text("print('café')\n" * 50, encoding="utf-8")
    ev = extract_evidence(f_utf8, "hello.py", sample_chars=60)
    assert ev.text_sample is not None and len(ev.text_sample) <= 60
    assert "café" in ev.text_sample

    # UTF-16 BOM
    f_u16 = tmp_path / "wide.txt"
    f_u16.write_bytes("Hello UTF16".encode("utf-16"))
    ev16 = extract_evidence(f_u16, "wide.txt", sample_chars=500)
    assert ev16.text_sample == "Hello UTF16"

    # cp1252 fallback (smart quotes 0x93/0x94 without NULs)
    f_cp = tmp_path / "legacy.txt"
    f_cp.write_bytes(b"Summary: \x93Quarterly Report\x94")
    ev_cp = extract_evidence(f_cp, "legacy.txt", sample_chars=500)
    assert ev_cp.text_sample is not None and "Quarterly Report" in ev_cp.text_sample
    assert ev_cp.limitation_note and "cp1252" in ev_cp.limitation_note

    # Binary with NUL bytes
    f_bin = tmp_path / "blob.bin"
    f_bin.write_bytes(b"\x89PNG\x00\x01\x02binary")
    ev_bin = extract_evidence(f_bin, "blob.bin", sample_chars=500)
    assert ev_bin.text_sample is None
    assert ev_bin.limitation_note and "Binary" in ev_bin.limitation_note

    # Jupyter notebook (.ipynb)
    f_nb = tmp_path / "analysis.ipynb"
    nb = {
        "cells": [
            {"cell_type": "markdown", "source": ["# Experiment\n", "Summary here"]},
            {"cell_type": "code", "source": ["x = 42\n", "print(x)"]},
        ],
        "metadata": {},
        "nbformat": 4,
    }
    f_nb.write_text(json.dumps(nb), encoding="utf-8")
    ev_nb = extract_evidence(f_nb, "analysis.ipynb", sample_chars=500)
    assert ev_nb.text_sample is not None
    assert "Experiment" in ev_nb.text_sample and "x = 42" in ev_nb.text_sample


def test_extractors_office_pdf_and_image(tmp_path: Path):
    # Office .docx XML extraction + oversized member skip
    docx_path = tmp_path / "memo.docx"
    with zipfile.ZipFile(docx_path, "w") as zf:
        zf.writestr(
            "word/document.xml",
            "<w:document xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'>"
            "<w:body><w:p><w:r><w:t>Project Orion Launch Plan</w:t></w:r></w:p></w:body></w:document>",
        )
        zf.writestr("word/huge.xml", "<r>" + ("A" * 2_000_100) + "</r>")

    ev_doc = extract_evidence(docx_path, "memo.docx", sample_chars=500)
    assert ev_doc.text_sample is not None and "Project Orion Launch Plan" in ev_doc.text_sample
    assert ev_doc.limitation_note and "oversized" in ev_doc.limitation_note

    # PDF (blank page -> reports no selectable text)
    pdf_path = tmp_path / "scan.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    with open(pdf_path, "wb") as fh:
        writer.write(fh)
    ev_pdf = extract_evidence(pdf_path, "scan.pdf", sample_chars=500)
    assert ev_pdf.limitation_note and "no selectable text" in ev_pdf.limitation_note.lower()

    # Image downscaling to <= 768x768 RGB JPEG
    img_path = tmp_path / "photo.png"
    img = Image.new("RGBA", (1600, 1200), (20, 120, 220, 255))
    img.save(img_path, format="PNG")
    ev_img = extract_evidence(img_path, "photo.png", image_analysis=True)
    assert ev_img.image_jpeg_bytes is not None
    assert ev_img.text_sample and "1600x1200" in ev_img.text_sample
    with Image.open(Path(tmp_path / "thumb.jpg").write_bytes(ev_img.image_jpeg_bytes) and (tmp_path / "thumb.jpg")) as thumb:
        assert thumb.format == "JPEG"
        assert thumb.mode == "RGB"
        assert max(thumb.size) <= 768


@respx.mock
def test_all_four_providers_payloads_and_discovery(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FILECATALOG_DATA_DIR", str(tmp_path / "appdata"))

    # Create tiny JPEG bytes
    img_path = tmp_path / "tiny.png"
    Image.new("RGB", (64, 64), (255, 0, 0)).save(img_path)
    ev_img = extract_evidence(img_path, "tiny.png", image_analysis=True)
    assert ev_img.image_jpeg_bytes is not None

    req = AIRequest(
        model="test-model",
        rel_path_display="photos/tiny.png",
        extension=".png",
        size_bytes=123,
        mtime_ns=1_700_000_000_000_000_000,
        text_sample=ev_img.text_sample,
        prior_sample=None,
        image_jpeg_bytes=ev_img.image_jpeg_bytes,
        limitation_note=None,
        effective_instructions="Describe clearly.",
    )

    # 1. OpenRouter
    r_or = respx.post("https://openrouter.ai/api/v1/chat/completions").mock(
        return_value=httpx.Response(200, json={"choices": [{"message": {"content": "OpenRouter desc"}}]})
    )
    out = get_provider("openrouter", "sk-or-secret-1234", backoff_seconds=(0.0, 0.0)).generate_description(req)
    assert out == "OpenRouter desc"
    sent_or = json.loads(r_or.calls[0].request.content)
    assert r_or.calls[0].request.headers["authorization"] == "Bearer sk-or-secret-1234"
    assert sent_or["stream"] is False
    assert sent_or["messages"][1]["content"][1]["type"] == "image_url"
    assert sent_or["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")

    # 2. OpenAI Responses API
    r_oa = respx.post("https://api.openai.com/v1/responses").mock(
        return_value=httpx.Response(200, json={"output_text": "OpenAI desc"})
    )
    out = get_provider("openai", "sk-oa-secret-1234", backoff_seconds=(0.0, 0.0)).generate_description(req)
    assert out == "OpenAI desc"
    sent_oa = json.loads(r_oa.calls[0].request.content)
    assert sent_oa["store"] is False
    assert sent_oa["input"][0]["content"][1]["type"] == "input_image"
    assert sent_oa["input"][0]["content"][1]["detail"] == "low"

    # 3. Anthropic Messages API
    r_an = respx.post("https://api.anthropic.com/v1/messages").mock(
        return_value=httpx.Response(200, json={"content": [{"type": "text", "text": "Anthropic desc"}]})
    )
    out = get_provider("anthropic", "sk-ant-secret-1234", backoff_seconds=(0.0, 0.0)).generate_description(req)
    assert out == "Anthropic desc"
    assert r_an.calls[0].request.headers["x-api-key"] == "sk-ant-secret-1234"
    assert r_an.calls[0].request.headers["anthropic-version"] == "2023-06-01"
    sent_an = json.loads(r_an.calls[0].request.content)
    assert sent_an["max_tokens"] == 1024
    assert sent_an["messages"][0]["content"][1]["source"]["media_type"] == "image/jpeg"

    # 4. Google Gemini generateContent
    r_gg = respx.post("https://generativelanguage.googleapis.com/v1beta/models/test-model:generateContent").mock(
        return_value=httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "Gemini desc"}]}}]},
        )
    )
    out = get_provider("google", "g-secret-1234", backoff_seconds=(0.0, 0.0)).generate_description(req)
    assert out == "Gemini desc"
    assert r_gg.calls[0].request.headers["x-goog-api-key"] == "g-secret-1234"
    sent_gg = json.loads(r_gg.calls[0].request.content)
    assert sent_gg["contents"][0]["parts"][1]["inline_data"]["mime_type"] == "image/jpeg"

    # Model Discovery + filtering + caching (OpenRouter + Google)
    respx.get("https://openrouter.ai/api/v1/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"id": "openai/gpt-4o-mini", "architecture": {"output_modalities": ["text"]}},
                    {"id": "stability/sdxl", "architecture": {"output_modalities": ["image"]}},
                ]
            },
        )
    )
    disc_or = fetch_and_cache_models("openrouter", None)
    assert disc_or.models == ["openai/gpt-4o-mini"]
    cached_or = load_cached_models("openrouter", None)
    assert cached_or is not None and cached_or.models == ["openai/gpt-4o-mini"]

    respx.get("https://generativelanguage.googleapis.com/v1beta/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "models": [
                    {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]},
                    {"name": "models/text-embedding-004", "supportedGenerationMethods": ["embedContent"]},
                ]
            },
        )
    )
    disc_gg = fetch_and_cache_models("google", "g-secret-1234")
    assert disc_gg.models == ["gemini-2.5-flash"]


@respx.mock
def test_retry_backoff_and_secret_redaction():
    secret = "sk-super-secret-value-9999"
    req = AIRequest(
        model="m1",
        rel_path_display="a.txt",
        extension=".txt",
        size_bytes=5,
        mtime_ns=1_700_000_000_000_000_000,
        text_sample="hello",
        prior_sample=None,
        image_jpeg_bytes=None,
        limitation_note=None,
        effective_instructions="Describe.",
    )

    # 429 -> 503 -> 200 succeeds on attempt 3
    route = respx.post("https://openrouter.ai/api/v1/chat/completions").mock(
        side_effect=[
            httpx.Response(429, json={"error": {"message": "rate limited"}}),
            httpx.Response(503, json={"error": {"message": "overloaded"}}),
            httpx.Response(200, json={"choices": [{"message": {"content": "Recovered ok"}}]}),
        ]
    )
    prov = get_provider("openrouter", secret, backoff_seconds=(0.0, 0.0))
    assert prov.generate_description(req) == "Recovered ok"
    assert len(route.calls) == 3

    # Terminal 401 does NOT retry and redacts key if echoed by server
    route.calls.clear()
    route_401 = respx.post("https://openrouter.ai/api/v1/chat/completions").mock(
        return_value=httpx.Response(401, json={"error": {"message": f"Invalid key {secret}"}})
    )
    with pytest.raises(AITerminalError) as exc_info:
        prov.generate_description(req)
    assert len(route_401.calls) == 1
    assert secret not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


@respx.mock
def test_scan_ai_unpinned_model_budget_terminal_error_and_reuse(make_catalog, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FILECATALOG_DATA_DIR", str(tmp_path / "appdata"))
    src, cat, cfg = make_catalog("aiscan")
    (src / "a.txt").write_text("identical content for reuse", encoding="utf-8")
    (src / "b.txt").write_text("unique file two", encoding="utf-8")
    (src / "c.txt").write_text("unique file three", encoding="utf-8")

    # 1. Unpinned model -> warning and zero API calls
    engine = ScanEngine(cat)
    s_unpinned = engine.run_scan(no_ai=False, session_api_key="sk-test-1234", export_html=False)
    assert s_unpinned.exit_code == 2
    assert any("No model selected" in w for w in s_unpinned.warnings)

    # 2. Pin model + ai_limit=2 -> describes 2 files, stops at budget
    cfg = load_config(cat)
    cfg.model = "openai/gpt-4o-mini"
    cfg.ai_limit = 2
    cfg.reuse_descriptions = True
    save_config(cat, cfg)

    route = respx.post("https://openrouter.ai/api/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": "Document describing reuse.\nTopics: test, catalog\n\nChanges:\nInitial version."
                        }
                    }
                ]
            },
        )
    )
    s_budget = engine.run_scan(no_ai=False, session_api_key="sk-test-1234", export_html=False)
    assert s_budget.ai_updated == 2
    assert len(route.calls) == 2
    assert any("budget" in w.lower() for w in s_budget.warnings)

    # 3. Add a duplicate of a.txt -> reused with 0 API calls and Changes: stripped!
    (src / "a_copy.txt").write_text("identical content for reuse", encoding="utf-8")
    cfg = load_config(cat)
    cfg.ai_limit = 1  # only 1 call left, should go to c.txt while a_copy.txt reuses a.txt
    save_config(cat, cfg)

    s_reuse = engine.run_scan(no_ai=False, session_api_key="sk-test-1234", export_html=False)
    assert s_reuse.ai_reused == 1
    assert s_reuse.ai_updated == 1

    conn = connect(cat)
    try:
        repo = CatalogRepository(conn)
        e_copy = repo.get_entry_by_path(cfg.sources[0].source_id, "a_copy.txt")
        assert e_copy is not None
        assert e_copy.description_source == "reused"
        assert "Changes:" not in e_copy.description
        assert e_copy.reused_from_path == "a.txt"
    finally:
        conn.close()

    # 4. Terminal 401 error on edit preserves previous AI description & records ai_last_error
    (src / "a.txt").write_text("edited content triggers terminal error", encoding="utf-8")
    respx.post("https://openrouter.ai/api/v1/chat/completions").mock(
        return_value=httpx.Response(401, json={"error": {"message": "Unauthorized"}})
    )
    s_err = engine.run_scan(no_ai=False, session_api_key="sk-test-1234", export_html=False)
    assert s_err.ai_errors == 1
    assert s_err.exit_code == 2

    conn = connect(cat)
    try:
        e_a = CatalogRepository(conn).get_entry_by_path(cfg.sources[0].source_id, "a.txt")
        assert e_a is not None
        assert e_a.description_source == "ai"  # previous successful AI description preserved!
        assert "Document describing reuse." in e_a.description
        assert e_a.ai_last_error and "401" in e_a.ai_last_error
    finally:
        conn.close()


def test_dpapi_roundtrip_key_resolution_and_prompt_library(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FILECATALOG_DATA_DIR", str(tmp_path / "appdata"))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    if sys.platform == "win32":
        key_file = save_dpapi_key("openrouter", "sk-dpapi-roundtrip-key")
        assert key_file.is_file()
        # Raw bytes on disk must NOT contain plaintext secret
        assert b"sk-dpapi-roundtrip-key" not in key_file.read_bytes()
        assert load_dpapi_key("openrouter") == "sk-dpapi-roundtrip-key"
        assert resolve_api_key("openrouter") == "sk-dpapi-roundtrip-key"

        # Env overrides DPAPI
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-env-key")
        assert resolve_api_key("openrouter") == "sk-env-key"

        # Session overrides env
        assert resolve_api_key("openrouter", session_key="sk-session-key") == "sk-session-key"

        assert delete_dpapi_key("openrouter") is True
        assert load_dpapi_key("openrouter") is None

    # Prompt library CRUD & Changes stripper & fingerprint determinism
    upsert_prompt_preset("Concise Code", "Summarize architecture and exports.")
    presets = load_prompt_library()
    assert len(presets) == 1 and presets[0].title == "Concise Code"
    delete_prompt_preset("Concise Code")
    assert load_prompt_library() == []

    assert strip_changes_section("Body text.\nTopics: a, b\n\nChanges:\nAdded line 2.") == "Body text.\nTopics: a, b"

    fp1 = compute_settings_fingerprint(
        provider="openrouter", model="m1", effective_instructions="x", sample_chars=12000, image_analysis=True
    )
    fp2 = compute_settings_fingerprint(
        provider="openrouter", model="m1", effective_instructions="x", sample_chars=12000, image_analysis=False
    )
    assert fp1 != fp2


@respx.mock
def test_scan_commits_files_upfront_and_preserves_ai_on_cancel(make_catalog, tmp_path: Path, monkeypatch):
    import threading

    monkeypatch.setenv("FILECATALOG_DATA_DIR", str(tmp_path / "appdata"))
    src, cat, cfg = make_catalog("upfront_cancel")
    (src / "a.txt").write_text("alpha content", encoding="utf-8")
    (src / "b.txt").write_text("beta content", encoding="utf-8")
    (src / "c.txt").write_text("gamma content", encoding="utf-8")

    cfg = load_config(cat)
    cfg.model = "openai/gpt-4o-mini"
    cfg.ai_limit = 0  # unlimited
    save_config(cat, cfg)

    cancel_event = threading.Event()
    commit_events = 0
    observed_mid_scan_counts: list[tuple[int, int]] = []
    call_count = 0

    def _ai_side_effect(_request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        # Check DB live during AI enrichment: all 3 files must ALREADY be committed!
        mid_conn = connect(cat)
        try:
            entries = CatalogRepository(mid_conn).list_entries()
            ai_done = sum(1 for e in entries if e.description_source == "ai")
            observed_mid_scan_counts.append((len(entries), ai_done))
        finally:
            mid_conn.close()

        if call_count == 2:
            # Cancel after 2nd AI response returns -> 3rd file must not be called
            cancel_event.set()
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": f"AI summary #{call_count}"}}]},
        )

    respx.post("https://openrouter.ai/api/v1/chat/completions").mock(side_effect=_ai_side_effect)

    def _on_commit() -> None:
        nonlocal commit_events
        commit_events += 1

    engine = ScanEngine(cat)
    summary = engine.run_scan(
        no_ai=False,
        session_api_key="sk-test-1234",
        cancel_event=cancel_event,
        on_commit_cb=_on_commit,
        export_html=False,
    )

    assert summary.cancelled is True
    assert summary.exit_code == 130
    assert summary.added == 3
    assert summary.ai_updated == 2
    assert call_count == 2
    # Before call #1: 3 entries already committed, 0 AI done; before call #2: 3 entries, 1 AI already persisted!
    assert observed_mid_scan_counts == [(3, 0), (3, 1)]
    assert commit_events >= 3  # 1 upfront commit + 2 incremental AI commits

    conn = connect(cat)
    try:
        entries = CatalogRepository(conn).list_entries()
        assert len(entries) == 3
        ai_entries = [e for e in entries if e.description_source == "ai"]
        meta_entries = [e for e in entries if e.description_source == "metadata"]
        assert len(ai_entries) == 2
        assert len(meta_entries) == 1
    finally:
        conn.close()

    # Also verify regenerate_ai preserves completed items on cancel
    cancel_regen = threading.Event()
    regen_calls = 0

    def _regen_side_effect(_request: httpx.Request) -> httpx.Response:
        nonlocal regen_calls
        regen_calls += 1
        if regen_calls == 1:
            cancel_regen.set()
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": f"Regenerated #{regen_calls}"}}]},
        )

    respx.post("https://openrouter.ai/api/v1/chat/completions").mock(side_effect=_regen_side_effect)
    s_regen = engine.regenerate_ai(
        session_api_key="sk-test-1234",
        cancel_event=cancel_regen,
        export_html=False,
    )
    assert s_regen.cancelled is True
    assert s_regen.ai_updated == 1

    conn = connect(cat)
    try:
        entries = CatalogRepository(conn).list_entries()
        assert any(e.description == "Regenerated #1" for e in entries)
    finally:
        conn.close()
