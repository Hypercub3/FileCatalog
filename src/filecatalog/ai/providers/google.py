"""Google Gemini generateContent API adapter."""

from __future__ import annotations

import threading
from typing import Any, Optional
from urllib.parse import quote

import httpx

from filecatalog.ai.providers.base import AIProvider, AIRequest, AITerminalError, _safe_error_summary
from filecatalog.scanner.walker import ScanCancelled

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"


class GoogleProvider(AIProvider):
    provider_id = "google"

    def build_generate_request(self, req: AIRequest) -> tuple[str, dict[str, str], dict[str, Any]]:
        if not self.api_key:
            raise AITerminalError("google API key is missing.")
        model_id = req.model.strip()
        if model_id.startswith("models/"):
            model_id = model_id[len("models/") :]
        url = f"{GEMINI_BASE_URL}/{quote(model_id, safe='')}:generateContent"
        headers = {
            "x-goog-api-key": self.api_key,
            "Content-Type": "application/json",
        }
        parts: list[dict[str, Any]] = [{"text": req.user_prompt()}]
        img_b64 = req.image_base64()
        if img_b64:
            parts.append(
                {
                    "inline_data": {
                        "mime_type": "image/jpeg",
                        "data": img_b64,
                    }
                }
            )
        payload = {
            "system_instruction": {"parts": [{"text": req.system_prompt()}]},
            "contents": [{"role": "user", "parts": parts}],
        }
        return url, headers, payload

    def parse_generate_response(self, data: dict[str, Any]) -> str:
        candidates = data.get("candidates") or []
        if not candidates:
            return ""
        content = candidates[0].get("content") or {}
        parts = [
            str(p["text"])
            for p in (content.get("parts") or [])
            if isinstance(p, dict) and p.get("text")
        ]
        return "\n".join(parts)

    def list_models(self, cancel_event: Optional[threading.Event] = None) -> list[str]:
        if cancel_event is not None and cancel_event.is_set():
            raise ScanCancelled("Cancelled.")
        if not self.api_key:
            raise AITerminalError("google model discovery requires an API key.")
        headers = {"x-goog-api-key": self.api_key}
        with httpx.Client(timeout=httpx.Timeout(self.timeout)) as client:
            resp = client.get(GEMINI_BASE_URL, headers=headers)
        if resp.status_code != 200:
            raise AITerminalError(f"google model discovery failed: {_safe_error_summary(resp, self.api_key)}")
        data = resp.json()
        models: set[str] = set()
        for item in data.get("models") or []:
            if not isinstance(item, dict):
                continue
            methods = item.get("supportedGenerationMethods") or []
            if "generateContent" not in methods:
                continue
            name = str(item.get("name") or "").strip()
            if name.startswith("models/"):
                name = name[len("models/") :]
            if name:
                models.add(name)
        return sorted(models)
