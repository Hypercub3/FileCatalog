"""OpenRouter AI adapter (default provider)."""

from __future__ import annotations

import threading
from typing import Any, Optional

import httpx

from filecatalog.ai.providers.base import AIProvider, AIRequest, AITerminalError, _safe_error_summary
from filecatalog.scanner.walker import ScanCancelled

OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"


def _is_text_output_model(item: dict[str, Any]) -> bool:
    arch = item.get("architecture")
    if isinstance(arch, dict):
        out_mods = arch.get("output_modalities")
        if isinstance(out_mods, list) and out_mods:
            return "text" in [str(m).lower() for m in out_mods]
        modality = str(arch.get("modality") or "").lower()
        if "->" in modality:
            rhs = modality.split("->", 1)[1]
            return "text" in rhs
    return True


class OpenRouterProvider(AIProvider):
    provider_id = "openrouter"

    def build_generate_request(self, req: AIRequest) -> tuple[str, dict[str, str], dict[str, Any]]:
        if not self.api_key:
            raise AITerminalError("openrouter API key is missing.")
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "X-Title": "FileCatalog",
        }
        img_b64 = req.image_base64()
        if img_b64:
            user_content: Any = [
                {"type": "text", "text": req.user_prompt()},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"},
                },
            ]
        else:
            user_content = req.user_prompt()

        payload = {
            "model": req.model,
            "stream": False,
            "messages": [
                {"role": "system", "content": req.system_prompt()},
                {"role": "user", "content": user_content},
            ],
        }
        return OPENROUTER_CHAT_URL, headers, payload

    def parse_generate_response(self, data: dict[str, Any]) -> str:
        choices = data.get("choices") or []
        if not choices:
            return ""
        msg = choices[0].get("message") or {}
        content = msg.get("content", "")
        if isinstance(content, list):
            parts = [str(p.get("text", "")) for p in content if isinstance(p, dict)]
            return "\n".join(p for p in parts if p)
        return str(content or "")

    def list_models(self, cancel_event: Optional[threading.Event] = None) -> list[str]:
        if cancel_event is not None and cancel_event.is_set():
            raise ScanCancelled("Cancelled.")
        headers: dict[str, str] = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        with httpx.Client(timeout=httpx.Timeout(self.timeout)) as client:
            resp = client.get(OPENROUTER_MODELS_URL, headers=headers)
        if resp.status_code != 200:
            raise AITerminalError(f"openrouter model discovery failed: {_safe_error_summary(resp, self.api_key)}")
        data = resp.json()
        items = data.get("data") or []
        models = sorted(
            {
                str(item["id"]).strip()
                for item in items
                if isinstance(item, dict) and item.get("id") and _is_text_output_model(item)
            }
        )
        return models
