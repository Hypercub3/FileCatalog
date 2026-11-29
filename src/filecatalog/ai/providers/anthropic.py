"""Anthropic Messages API adapter."""

from __future__ import annotations

import threading
from typing import Any, Optional

import httpx

from filecatalog.ai.providers.base import AIProvider, AIRequest, AITerminalError, _safe_error_summary
from filecatalog.scanner.walker import ScanCancelled

ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_MODELS_URL = "https://api.anthropic.com/v1/models"
ANTHROPIC_VERSION = "2023-06-01"


class AnthropicProvider(AIProvider):
    provider_id = "anthropic"

    def build_generate_request(self, req: AIRequest) -> tuple[str, dict[str, str], dict[str, Any]]:
        if not self.api_key:
            raise AITerminalError("anthropic API key is missing.")
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "Content-Type": "application/json",
        }
        content_blocks: list[dict[str, Any]] = [
            {"type": "text", "text": req.user_prompt()},
        ]
        img_b64 = req.image_base64()
        if img_b64:
            content_blocks.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/jpeg",
                        "data": img_b64,
                    },
                }
            )
        payload = {
            "model": req.model,
            "system": req.system_prompt(),
            "max_tokens": 1024,
            "messages": [{"role": "user", "content": content_blocks}],
        }
        return ANTHROPIC_MESSAGES_URL, headers, payload

    def parse_generate_response(self, data: dict[str, Any]) -> str:
        parts: list[str] = []
        for block in data.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                parts.append(str(block["text"]))
        return "\n".join(parts)

    def list_models(self, cancel_event: Optional[threading.Event] = None) -> list[str]:
        if cancel_event is not None and cancel_event.is_set():
            raise ScanCancelled("Cancelled.")
        if not self.api_key:
            raise AITerminalError("anthropic model discovery requires an API key.")
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": ANTHROPIC_VERSION,
        }
        with httpx.Client(timeout=httpx.Timeout(self.timeout)) as client:
            resp = client.get(ANTHROPIC_MODELS_URL, headers=headers)
        if resp.status_code != 200:
            raise AITerminalError(f"anthropic model discovery failed: {_safe_error_summary(resp, self.api_key)}")
        data = resp.json()
        items = data.get("data") or []
        return sorted(
            {str(item["id"]).strip() for item in items if isinstance(item, dict) and item.get("id")}
        )
