"""OpenAI Responses API adapter."""

from __future__ import annotations

import threading
from typing import Any, Optional

import httpx

from filecatalog.ai.providers.base import AIProvider, AIRequest, AITerminalError, _safe_error_summary
from filecatalog.scanner.walker import ScanCancelled

OPENAI_RESPONSES_URL = "https://api.openai.com/v1/responses"
OPENAI_MODELS_URL = "https://api.openai.com/v1/models"


class OpenAIProvider(AIProvider):
    provider_id = "openai"

    def build_generate_request(self, req: AIRequest) -> tuple[str, dict[str, str], dict[str, Any]]:
        if not self.api_key:
            raise AITerminalError("openai API key is missing.")
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        content_items: list[dict[str, Any]] = [
            {"type": "input_text", "text": req.user_prompt()},
        ]
        img_b64 = req.image_base64()
        if img_b64:
            content_items.append(
                {
                    "type": "input_image",
                    "image_url": f"data:image/jpeg;base64,{img_b64}",
                    "detail": "low",
                }
            )
        payload = {
            "model": req.model,
            "instructions": req.system_prompt(),
            "store": False,
            "input": [{"role": "user", "content": content_items}],
        }
        return OPENAI_RESPONSES_URL, headers, payload

    def parse_generate_response(self, data: dict[str, Any]) -> str:
        if isinstance(data.get("output_text"), str) and data["output_text"].strip():
            return data["output_text"]
        parts: list[str] = []
        for item in data.get("output") or []:
            if not isinstance(item, dict):
                continue
            for block in item.get("content") or []:
                if isinstance(block, dict) and block.get("text"):
                    parts.append(str(block["text"]))
        return "\n".join(parts)

    def list_models(self, cancel_event: Optional[threading.Event] = None) -> list[str]:
        if cancel_event is not None and cancel_event.is_set():
            raise ScanCancelled("Cancelled.")
        if not self.api_key:
            raise AITerminalError("openai model discovery requires an API key.")
        headers = {"Authorization": f"Bearer {self.api_key}"}
        with httpx.Client(timeout=httpx.Timeout(self.timeout)) as client:
            resp = client.get(OPENAI_MODELS_URL, headers=headers)
        if resp.status_code != 200:
            raise AITerminalError(f"openai model discovery failed: {_safe_error_summary(resp, self.api_key)}")
        data = resp.json()
        items = data.get("data") or []
        return sorted(
            {str(item["id"]).strip() for item in items if isinstance(item, dict) and item.get("id")}
        )
