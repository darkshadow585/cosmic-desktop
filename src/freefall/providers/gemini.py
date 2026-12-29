"""Google Gemini `streamGenerateContent` (SSE) over httpx."""

from __future__ import annotations

import re
from typing import AsyncIterator, Sequence

from ..redact import redact_provider_text
from ._http import sse_json
from .base import Frame, Message, ProviderError, StreamTiming, ToolSpec


_GEMINI4_NAMED = ("helium", "hydrogen", "neon", "carbon", "argon")


def _is_gemini4_named(model: str) -> bool:
    low = model.lower()
    return any(name in low for name in _GEMINI4_NAMED)


def default_thinking(model: str) -> dict | None:
    """Lowest-latency thinking setting for a control loop.

    Gemini 2.x Flash takes `thinkingBudget: 0`; Gemini 3.x Flash (except 3.8)
    uses `thinkingLevel: minimal`; Gemini 4 models and `gemini-3.8-flash`
    reject `minimal` and support `low` as their lowest level. Gemini 2/3 Pro
    models keep defaults.
    """
    m = re.search(r"gemini-(\d+)(?:\.(\d+))?", model)
    major = int(m.group(1)) if m else (4 if _is_gemini4_named(model) else 2)
    minor = int(m.group(2)) if m and m.group(2) is not None else 0
    if major >= 4:
        if any(tag in model for tag in ("live", "image", "tts", "embedding", "decision")):
            return None
        return {"thinkingLevel": "low"}
    if "flash" not in model:
        return None
    if major < 3:
        return {"thinkingBudget": 0}
    if major == 3 and minor >= 8:
        return {"thinkingLevel": "low"}
    return {"thinkingLevel": "minimal"}


def thinking_for_mode(model: str, thinking_mode: str) -> dict | None:
    """Resolve Gemini thinkingConfig from config.thinking_mode (`fast` | `balanced` | `ultra`)."""
    mode = (thinking_mode or "fast").strip().lower()
    if mode not in ("balanced", "ultra"):
        return default_thinking(model)
    m = re.search(r"gemini-(\d+)", model)
    major = int(m.group(1)) if m else (4 if _is_gemini4_named(model) else 2)
    if any(tag in model for tag in ("live", "image", "tts", "embedding", "decision")):
        return None
    if major < 3:
        return {"thinkingBudget": 4096 if mode == "ultra" else 1024}
    return {"thinkingLevel": "high" if mode == "ultra" else "medium"}


# Gemini counts thinking tokens against maxOutputTokens: gemini-4-hydrogen at
# thinkingLevel low spent 53 to 183 of them on one planner turn, and with a
# budget below that it returned no text (finishReason MAX_TOKENS). A model
# that may think gets this much room on top of the turn's own max_tokens;
# unused room costs nothing.
THINKING_HEADROOM = 2048
# The lowest output cap among current models (gemini-4-argon and -carbon).
MAX_OUTPUT_CAP = 32768


def output_budget(max_tokens: int, thinking: dict | None) -> int:
    """maxOutputTokens for a turn of `max_tokens` visible tokens. No headroom
    when thinking is off (thinkingBudget 0) or minimal; otherwise the model
    may think, at the level asked or at its own default."""
    if thinking and (thinking.get("thinkingBudget") == 0 or thinking.get("thinkingLevel") == "minimal"):
        return max_tokens
    headroom = 4096 if thinking and (thinking.get("thinkingLevel") == "high" or (thinking.get("thinkingBudget") or 0) >= 2048) else THINKING_HEADROOM
    return max(max_tokens, min(max_tokens + headroom, MAX_OUTPUT_CAP))


def build_payload(
    messages: list[Message],
    images: Sequence[Frame],
    max_tokens: int,
    thinking: dict | None,
    *,
    media_resolution: str | None = None,
) -> dict:
    system = "\n\n".join(m.content for m in messages if m.role == "system")
    contents: list[dict] = []
    for m in messages:
        if m.role == "system":
            continue
        role = "model" if m.role == "assistant" else "user"
        contents.append({"role": role, "parts": [{"text": m.content}]})
    if images:
        if not contents or contents[-1]["role"] != "user":
            contents.append({"role": "user", "parts": []})
        parts = [{"inline_data": {"mime_type": f.mime, "data": f.b64()}} for f in images]
        contents[-1]["parts"] = parts + contents[-1]["parts"]
    gen: dict = {"maxOutputTokens": output_budget(max_tokens, thinking), "temperature": 0.2}
    if thinking:
        gen["thinkingConfig"] = dict(thinking)
    if images and media_resolution:
        gen["mediaResolution"] = media_resolution
    payload: dict = {"contents": contents, "generationConfig": gen}
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    return payload


def _drop_unsupported_for_retry(payload: dict, exc: ProviderError) -> str | None:
    """Retry a bad request once, dropping unsupported optional generationConfig keys."""
    # Only the prefix comes from the HTTP status. The error body or an SSE
    # error on a successful response can also mention "HTTP 400".
    if not str(exc).startswith("HTTP 400 from "):
        return None
    gen = payload["generationConfig"]
    if "mediaResolution" in gen:
        gen.pop("mediaResolution", None)
        return "mediaResolution"
    if "thinkingConfig" in gen:
        gen.pop("thinkingConfig", None)
        return "thinkingConfig"
    return None


def _drop_thinking_for_retry(payload: dict, exc: ProviderError) -> bool:
    """Backwards-compatible helper for tests checking thinkingConfig fallback."""
    if not str(exc).startswith("HTTP 400 from "):
        return False
    return payload["generationConfig"].pop("thinkingConfig", None) is not None


class GeminiProvider:
    supports_images = True
    supports_audio_in = True  # via inline audio parts; the MVP streams text only
    # Gemini writes points on a 0-1000 grid whatever the prompt asks; the brain
    # converts them to the frame's pixels (commands.grid_to_frame).
    coordinate_space = "norm1000"

    def __init__(
        self,
        model: str,
        api_key: str | None,
        base_url: str,
        thinking: dict | None | str = "auto",
        media_resolution: str | None = "MEDIA_RESOLUTION_LOW",
    ):
        self.model = model.removeprefix("models/")
        self.name = f"gemini:{self.model}"
        self._key = api_key
        self.base_url = base_url
        # Flash models think by default; for a control loop latency matters more.
        self.thinking = default_thinking(self.model) if thinking == "auto" else thinking
        self.media_resolution = media_resolution
        self.next_media_resolution: str | None = None
        self.timing = StreamTiming()

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        if not self._key:
            raise ProviderError("no Gemini API key (set GEMINI_API_KEY)")
        url = f"{self.base_url}/models/{self.model}:streamGenerateContent?alt=sse"
        headers = {"x-goog-api-key": self._key, "content-type": "application/json"}
        self.timing = StreamTiming()
        active_res = self.next_media_resolution or self.media_resolution
        self.next_media_resolution = None
        payload = build_payload(
            messages,
            images,
            max_tokens,
            self.thinking,
            media_resolution=active_res,
        )
        dropped: list[str] = []
        while True:
            yielded = False
            try:
                async for ev in sse_json(
                    url,
                    headers=headers,
                    payload=payload,
                    timing=self.timing,
                    base_url=self.base_url,
                    model_spec=self.name,
                ):
                    if "error" in ev:
                        err = ev["error"] if isinstance(ev["error"], dict) else {}
                        status = err.get("status", "unknown")
                        detail = redact_provider_text(str(err.get("message") or ""))[:200]
                        raise ProviderError(f"Gemini error: {status}" + (f": {detail}" if detail else ""))
                    for cand in ev.get("candidates", []):
                        for part in cand.get("content", {}).get("parts", []):
                            text = part.get("text")
                            if text and not part.get("thought"):
                                self.timing.mark_token()
                                # Any output rules out retrying the first request.
                                # Only a nonblank reply confirms the fallback.
                                if not yielded:
                                    yielded = not dropped or not text.isspace()
                                yield text
                        if cand.get("finishReason") == "MAX_TOKENS":
                            self.timing.truncated = True
                    usage = ev.get("usageMetadata")
                    if usage:
                        self.timing.input_tokens = usage.get("promptTokenCount")
                        self.timing.output_tokens = usage.get("candidatesTokenCount")
            except ProviderError as exc:
                dropped_key = None if yielded else _drop_unsupported_for_retry(payload, exc)
                if dropped_key:
                    dropped.append(dropped_key)
                    self.timing = StreamTiming()
                    continue
                raise
            if yielded:
                if "mediaResolution" in dropped:
                    self.media_resolution = None
                if "thinkingConfig" in dropped:
                    self.thinking = None
            self.timing.mark_done()
            return


def create(model: str, config) -> GeminiProvider:
    mode = getattr(config, "thinking_mode", "fast")
    thinking = thinking_for_mode(model.removeprefix("models/"), mode) if mode != "fast" else "auto"
    return GeminiProvider(model, config.api_key("gemini"), config.base_url("gemini"), thinking=thinking)
