"""Colab Pro / self-hosted vLLM-Omni WebSocket live backend.

Speaks the OpenAI/Qwen Realtime event shape (`session.update`,
`input_audio_buffer.append`, `input_image_buffer.append`, `response.*`) over
`wss://<colab-tunnel>/v1/realtime` (or loopback `ws://127.0.0.1:...`) with
optional Bearer token auth.
"""

from __future__ import annotations

import ssl
import uuid
from typing import Sequence
from urllib.parse import quote, urlsplit

import certifi
from websockets.asyncio.client import connect

from ..config import _is_loopback, ws_proxy
from ..providers.base import ProviderError
from ..types import ToolSpec
from .qwen import QwenOmniBackend


class ColabOmniBackend(QwenOmniBackend):
    max_fps = 2.0
    audio_rate = 16_000
    prefers_crops = False
    vendor = "colab-omni"
    function_call_event = "response.function_call_arguments.done"

    def __init__(self, model: str, *, api_key: str | None, base_url: str, **kw):
        self._has_token = bool(api_key)
        self._session_id = uuid.uuid4().hex[:16]
        super().__init__(model, api_key=api_key or "none", base_url=base_url, **kw)
        self.name = f"{self.vendor}:{self.model}"

    def url(self) -> str:
        base = self.base_url.rstrip("/")
        if base.startswith("https://"):
            ws_base = "wss://" + base[len("https://") :]
        elif base.startswith("http://"):
            ws_base = "ws://" + base[len("http://") :]
        else:
            ws_base = base
        return f"{ws_base}/realtime?model={quote(self.model, safe='')}"

    async def connect(self, system: str, tools: Sequence[ToolSpec]) -> None:
        url = self.url()
        parsed = urlsplit(url)
        use_tls = parsed.scheme == "wss"
        if parsed.scheme == "ws" and not _is_loopback(parsed.hostname):
            raise ProviderError("Colab Omni refuses cleartext ws:// to non-loopback hosts; use https:// tunnel")
        headers = {"X-Freefall-Session": self._session_id}
        if self._has_token:
            headers["Authorization"] = f"Bearer {self._key}"
        kwargs = {
            "max_size": 16 << 20,
            "proxy": ws_proxy(url),
            "ping_interval": 20,
            "ping_timeout": 20,
            "additional_headers": headers,
        }
        if use_tls:
            kwargs["ssl"] = ssl.create_default_context(cafile=certifi.where())
        self._cm = connect(url, **kwargs)
        self._ws = await self._cm.__aenter__()
        await self._send(self.session_update(system, tools))
        self._images.clear()
        self._crops_since_full = 0
        self.prefers_crops = False


def create(model: str, config, **kw) -> ColabOmniBackend:
    base_url = config.base_url("openai-compatible")
    if not base_url:
        raise ValueError("Colab Omni needs a Colab HTTPS URL (FREEFALL_OPENAI_COMPATIBLE_BASE_URL)")
    return ColabOmniBackend(
        model or "Qwen/Qwen3-Omni-30B-A3B-Instruct",
        api_key=config.api_key("openai-compatible"),
        base_url=base_url,
        **kw,
    )
