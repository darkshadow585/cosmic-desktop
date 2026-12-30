"""Fast streaming-STT + text-only backend (`gemini-stt:gemini-transcribe-live-1`).

Streams microphone audio over a persistent `gemini-transcribe-live-1` WebSocket
for real-time interim/final Hindi/Hinglish/English transcription (zero speaker
echo, mid-sentence safe), then answers and calls tools via a warm keep-alive
`gemini-3.5-flash-lite` SSE stream (zero TTS audio generation delay).
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
import uuid
from contextlib import suppress
from typing import Any, AsyncIterator, Sequence

import httpx

from ..providers._http import _safe_error_text, client as pooled_http_client
from ..providers.gemini_live import DEFAULT_BASE_URL, GeminiLiveSession, LiveSessionConfig, ProviderError
from ..types import Frame, ToolSpec
from .base import LiveEvent, Usage, resample_pcm16

DEFAULT_STT_MODEL = "gemini-transcribe-live-1"
DEFAULT_TEXT_MODEL = "gemini-3-flash-preview"
FALLBACK_TEXT_MODEL = "gemini-3.5-flash-lite"
TEXT_MODEL_CHAIN = (
    "gemini-3-flash-preview",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3.1-flash-lite-preview",
)
MODEL_COOLDOWN_S = 120.0
MAX_HISTORY_MESSAGES = 12
WAKE_FOLLOWUP_S = 6.0

_NOISE_ONLY_RE = re.compile(
    r"^(?:uh+|um+|erm+|hmm+|hm+|ah+|oh+|ok|okay|yeah|yes|yep|haan|han|the|a|an|to|it|is|so|hi|hey|hello)[\s,.!?]*$",
    re.I,
)

_ACTION_INTENT_RE = re.compile(
    r"\b(?:open|launch|click|tap|press|double|play|pause|resume|search|find|type|write|scroll|close|switch|"
    r"create|make|rename|save|delete|download|mute|unmute|volume|go\s+to|kh?olo|bajao|chalao|likho|band\s+karo|"
    r"search\s+karo|click\s+karo|play\s+karo|open\s+karo)\b|"
    r"(?:खोल|बजा|चला|सर्च|खोज|क्लिक|लिख|बंद|सेव|डाउनलोड|प्ले)",
    re.I,
)
_PURE_QUESTION_RE = re.compile(
    r"^(?:what|why|how|who|when|where|explain|define|tell\s+me\s+about|kya\s+hai|kaise|kyon|kaun|batao\s+kya)\b",
    re.I,
)
_FAKE_PROGRESS_RE = re.compile(
    r"\b(?:clicking|opening|playing|searching|starting\s+the\s+process|i(?:'m|\s+am)\s+(?:clicking|opening|playing|searching|starting)|"
    r"i\s+(?:clicked|opened|played|started))\b|"
    r"(?:क्लिक\s+कर\s+रहा|खोल\s+रहा|चला\s+रहा|बजा\s+रहा|सर्च\s+कर\s+रहा|प्रोसेस\s+स्टार्ट|स्टार्ट\s+हो\s+रहा|क्लिक\s+कर\s+दिया|खोल\s+दिया)",
    re.I,
)


def looks_like_action_request(text: str) -> bool:
    s = (text or "").strip()
    if not s or _PURE_QUESTION_RE.match(s):
        return False
    return bool(_ACTION_INTENT_RE.search(s))


def looks_like_fake_progress(text: str) -> bool:
    return bool(_FAKE_PROGRESS_RE.search(text or ""))

_WAKE_ALIASES: dict[str, tuple[str, ...]] = {
    "cosmic": (
        "cosmos",
        "cosmik",
        "kosmic",
        "cosmick",
        "cosmiq",
        "kasmic",
        "कॉस्मिक",
        "कौस्मिक",
        "कॉसमिक",
        "कास्मिक",
        "कॉस्मेटिक",
        "कॉसमक",
    ),
    "freefall": ("फ्रीफॉल", "फ्री फॉल"),
    "skydive": ("स्काईडाइव", "स्काई डाइव"),
    "panda": ("पांडा", "पंडा"),
}


def strip_wake_word(text: str, spec: str) -> str | None:
    """Return command after wake word, '' if wake word only, or None if absent."""
    raw = (text or "").strip()
    if not raw:
        return None
    words = [w.strip().lower() for w in (spec or "").split(",") if w.strip()]
    if not words:
        return raw
    phrases: list[str] = []
    for w in words:
        phrases.append(w)
        phrases.extend(_WAKE_ALIASES.get(w, ()))
    phrases.sort(key=len, reverse=True)
    alt = "|".join(re.escape(p) for p in phrases)
    m = re.search(
        rf"(?i)(?:^|[\s,.;!?])(?:(?:hey|hi|hello|ok|okay|yo|sun|suno|listen|अरे|हे|ओके|हाय|सुन|सुनो|ओ)\s+)?(?:{alt})(?=$|[\s,.;!?])",
        raw,
    )
    if not m:
        return None
    tail = raw[m.end() :].lstrip(" ,.;:!?\t")
    if tail:
        return tail
    return raw[: m.start()].rstrip(" ,.;:!?\t")


def _gemini_tools(tools: Sequence[ToolSpec]) -> list[dict[str, Any]]:
    if not tools:
        return []
    return [
        {
            "functionDeclarations": [
                {
                    "name": t.name,
                    "description": t.description,
                    **({"parameters": t.parameters} if t.parameters else {}),
                }
                for t in tools
            ]
        }
    ]


class GeminiTranscribeTextBackend:
    """Implements `LiveBackend` using streaming STT WS + warm text SSE."""

    max_fps = 1.0
    burst_fps = 1.0
    audio_rate = 16_000
    prefers_crops = False
    text_only = True

    def __init__(
        self,
        model: str = DEFAULT_STT_MODEL,
        *,
        api_key: str | None,
        base_url: str = DEFAULT_BASE_URL,
        text_model: str = DEFAULT_TEXT_MODEL,
        silence_ms: int | None = 260,
        prefix_padding_ms: int | None = 160,
        max_output_tokens: int = 260,
        wake_word: str = "",
        **_unused: Any,
    ):
        if not api_key:
            raise ProviderError("no Gemini API key (set GEMINI_API_KEY)")
        self.model = (model or DEFAULT_STT_MODEL).removeprefix("models/")
        self.text_model = text_model.removeprefix("models/")
        self.name = f"gemini-stt:{self.model}"
        self._key = api_key
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self._max_output_tokens = max_output_tokens
        self.wake_word = (wake_word or "").strip()
        self._awake_until: float = 0.0
        self.config = LiveSessionConfig(
            response_modalities=("TEXT",),
            input_audio_transcription=True,
            output_audio_transcription=False,
            silence_duration_ms=silence_ms,
            prefix_padding_ms=prefix_padding_ms,
            max_reconnects=1_000_000,
        )
        self.session: GeminiLiveSession | None = None
        self._system = ""
        self._tools: list[ToolSpec] = []
        self._events: asyncio.Queue[LiveEvent] = asyncio.Queue()
        self._reader_task: asyncio.Task[None] | None = None
        self._gen_task: asyncio.Task[None] | None = None
        self._history: list[dict[str, Any]] = []
        self._latest_frame: Frame | None = None
        self._frame_dirty = False
        self._pending_interim = ""
        self._emitted_interim = ""
        self._final_buf: list[str] = []
        self._last_sent_turn = ""
        self._last_send_at: float | None = None
        self._closed = False
        self.frames_sent = 0
        self._pending_tool_names: dict[str, str] = {}
        self._last_user_utterance: str = ""
        self._tool_ran_this_turn: bool = False
        self._latest_som_context: str = ""
        self._model_cooldown_until: dict[str, float] = {}

    async def connect(self, system: str, tools: Sequence[ToolSpec]) -> None:
        self._system = system
        self._tools = list(tools)
        self._closed = False
        self.session = GeminiLiveSession(
            model=self.model,
            api_key=self._key,
            base_url=self.base_url,
            config=self.config,
        )
        await self.session.connect()
        self._last_send_at = time.monotonic()
        self._reader_task = asyncio.create_task(self._read_stt_loop(), name="gemini-stt-reader")
        # Pre-warm TLS pool for the text model without blocking session readiness.
        asyncio.create_task(self._warm_http(), name="gemini-stt-warm")

    async def _warm_http(self) -> None:
        with suppress(Exception):
            cli = pooled_http_client(self.base_url)
            await cli.head(f"{self.base_url}/models/{self.text_model}", timeout=httpx.Timeout(4.0))

    @property
    def reconnects(self) -> int:
        return self.session.state.reconnect_count if self.session else 0

    @property
    def idle_s(self) -> float:
        return (time.monotonic() - self._last_send_at) if self._last_send_at is not None else 0.0

    async def send_audio(self, pcm: bytes, rate: int) -> None:
        if self.session is None or self._closed:
            return
        chunk = resample_pcm16(pcm, rate, self.audio_rate)
        await self.session.send_audio(chunk, sample_rate=self.audio_rate)
        self._last_send_at = time.monotonic()

    async def send_frame(self, frame: Frame, note: str = "") -> bool:
        self._latest_frame = frame
        self._frame_dirty = True
        if note and note.strip():
            self._latest_som_context = note.strip()[:1400]
        self.frames_sent += 1
        return True

    async def send_context(self, text: str) -> None:
        """Silently update the cached [SoM #1..#N] page legend without triggering an unsolicited LLM turn."""
        cleaned = (text or "").strip()
        if cleaned:
            self._latest_som_context = cleaned[:1400]

    async def send_text(self, text: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        self._cancel_generation()
        self._start_turn(text)

    @staticmethod
    def _has_part(item: dict[str, Any], key: str) -> bool:
        return any(isinstance(p, dict) and key in p for p in (item.get("parts") or ()))

    def _sanitize_history(self) -> None:
        """Guarantee strict Gemini REST turn invariants so HTTP 400 can never poison a session."""
        cleaned: list[dict[str, Any]] = []
        for item in self._history:
            role = item.get("role")
            parts = item.get("parts")
            if role not in ("user", "model") or not isinstance(parts, list) or not parts:
                continue
            has_fr = self._has_part(item, "functionResponse")
            if has_fr:
                # A functionResponse turn is ONLY valid immediately after a model functionCall turn.
                if not cleaned or cleaned[-1].get("role") != "model" or not self._has_part(cleaned[-1], "functionCall"):
                    continue
                cleaned.append(item)
                continue
            if role == "user":
                # Drop any preceding dangling model functionCall that never received a response.
                if cleaned and cleaned[-1].get("role") == "model" and self._has_part(cleaned[-1], "functionCall"):
                    cleaned.pop()
                if cleaned and cleaned[-1].get("role") == "user":
                    cleaned[-1] = item
                else:
                    cleaned.append(item)
            else:
                if not cleaned or cleaned[-1].get("role") != "user":
                    continue
                cleaned.append(item)
        while cleaned and (cleaned[0].get("role") != "user" or self._has_part(cleaned[0], "functionResponse")):
            cleaned.pop(0)
        self._history = cleaned[-MAX_HISTORY_MESSAGES:]
        while self._history and (
            self._history[0].get("role") != "user" or self._has_part(self._history[0], "functionResponse")
        ):
            self._history.pop(0)

    async def send_tool_result(self, call_id: str, name: str, result: dict) -> None:
        # Ignore late results from tool calls whose turn was already interrupted by new user speech.
        if call_id not in self._pending_tool_names:
            return
        resolved_name = name or self._pending_tool_names.get(call_id, "tool")
        self._pending_tool_names.pop(call_id, None)
        self._tool_ran_this_turn = True
        fr_part: dict[str, Any] = {
            "functionResponse": {
                "name": resolved_name,
                "response": result if isinstance(result, dict) else {"result": result},
            }
        }
        img_part: dict[str, Any] | None = None
        if self._latest_frame is not None and self._frame_dirty:
            self._strip_old_images()
            b64 = base64.b64encode(self._latest_frame.jpeg).decode("ascii")
            img_part = {"inlineData": {"mimeType": "image/jpeg", "data": b64}}
            self._frame_dirty = False

        if self._history and self._history[-1].get("role") == "model" and self._has_part(self._history[-1], "functionCall"):
            parts: list[dict[str, Any]] = [fr_part]
            if img_part is not None:
                parts.append(img_part)
            if self._latest_som_context:
                parts.append({"text": self._latest_som_context})
            self._append_history({"role": "user", "parts": parts})
        elif (
            len(self._history) >= 2
            and self._history[-1].get("role") == "user"
            and self._has_part(self._history[-1], "functionResponse")
            and self._history[-2].get("role") == "model"
            and self._has_part(self._history[-2], "functionCall")
        ):
            # Merge sibling tool results from the same parallel model turn into one user turn.
            existing_parts = [p for p in (self._history[-1].get("parts") or []) if "inlineData" not in p]
            existing_parts.append(fr_part)
            if img_part is not None:
                existing_parts.append(img_part)
            self._history[-1]["parts"] = existing_parts
        else:
            # Stale late result with no active preceding functionCall turn: never poison history.
            return

        # Wait until all sibling tool calls from this batch have reported before asking the LLM.
        if self._pending_tool_names:
            return
        self._cancel_generation(emit_interrupt=False)
        self._gen_task = asyncio.create_task(self._generate_sse(force_tool=False), name="gemini-stt-tool-reply")

    def _cancel_generation(self, *, emit_interrupt: bool = True) -> None:
        if self._gen_task is not None and not self._gen_task.done():
            self._gen_task.cancel()
            if emit_interrupt:
                self._events.put_nowait(LiveEvent("interrupted"))

    def _append_history(self, item: dict[str, Any]) -> None:
        self._history.append(item)
        while len(self._history) > MAX_HISTORY_MESSAGES:
            self._history.pop(0)
        # Keep history starting on a user message for Gemini REST turn validity.
        while self._history and self._history[0].get("role") != "user":
            self._history.pop(0)

    def _strip_old_images(self) -> None:
        """Keep at most the newest screenshot in history so turns stay small and fast."""
        for item in self._history:
            if item.get("role") == "user" and isinstance(item.get("parts"), list):
                kept = [p for p in item["parts"] if "inlineData" not in p]
                if len(kept) != len(item["parts"]):
                    item["parts"] = kept or [{"text": "(prior screenshot omitted)"}]

    def _start_turn(self, user_text: str) -> None:
        # If the user interrupted before a prior functionCall got its functionResponse,
        # drop the dangling model tool turn so Gemini REST never stalls on mismatched history.
        if self._history and self._history[-1].get("role") == "model":
            if any("functionCall" in p for p in (self._history[-1].get("parts") or [])):
                self._history.pop()
                self._pending_tool_names.clear()
        self._strip_old_images()
        parts: list[dict[str, Any]] = []
        if self._latest_frame is not None and (self._frame_dirty or not self._history):
            b64 = base64.b64encode(self._latest_frame.jpeg).decode("ascii")
            parts.append({"inlineData": {"mimeType": "image/jpeg", "data": b64}})
            self._frame_dirty = False
        if self._latest_som_context:
            parts.append({"text": f"{self._latest_som_context}\nUser: {user_text}"})
        else:
            parts.append({"text": user_text})
        self._last_user_utterance = user_text
        self._tool_ran_this_turn = False
        self._append_history({"role": "user", "parts": parts})
        self._last_send_at = time.monotonic()
        self._gen_task = asyncio.create_task(self._generate_sse(force_tool=False), name="gemini-stt-reply")

    async def _flush_utterance(self) -> None:
        raw_text = " ".join(self._final_buf).strip() or self._pending_interim.strip()
        self._final_buf.clear()
        self._pending_interim = ""
        self._emitted_interim = ""
        if not raw_text or raw_text == self._last_sent_turn:
            return
        # Drop tiny 1-word ambient/background noise fragments so room chatter or music lyrics
        # never trigger phantom clicks or burn API quota.
        if len(raw_text) < 3 or _NOISE_ONLY_RE.match(raw_text):
            return
        self._last_sent_turn = raw_text
        text = raw_text
        if self.wake_word:
            now = time.monotonic()
            matched = strip_wake_word(raw_text, self.wake_word)
            if matched is not None:
                self._awake_until = now + WAKE_FOLLOWUP_S
                text = matched.strip()
                if not text:
                    # User only said "Cosmic" — open follow-up window and wait quietly.
                    await self._events.put(LiveEvent("transcript_in", text=raw_text, final=True))
                    return
            elif now < self._awake_until:
                self._awake_until = now + WAKE_FOLLOWUP_S
            else:
                # Background audio / YouTube music without wake word -> ignore silently.
                print(f"[wake-gate] ignored (no wake word): {raw_text[:120]}", flush=True)
                return
        await self._events.put(LiveEvent("transcript_in", text=text, final=True))
        self._cancel_generation()
        self._start_turn(text)

    async def _read_stt_loop(self) -> None:
        assert self.session is not None
        while not self._closed:
            try:
                msg = await self.session.recv_message()
            except ProviderError as exc:
                if not self._closed:
                    await self._events.put(LiveEvent("error", text=str(exc)))
                    await self._events.put(LiveEvent("closed"))
                return
            except asyncio.CancelledError:
                return
            if "error" in msg:
                err = msg["error"]
                await self._events.put(LiveEvent("error", text=str(err.get("status") or err.get("code") or "error")))
                continue
            va = msg.get("voiceActivity")
            if isinstance(va, dict):
                vtype = va.get("type")
                if vtype == "ACTIVITY_START":
                    self._last_sent_turn = ""
                    self._emitted_interim = ""
                    # Avoid cancelling an in-flight tool call on minor noise/breath;
                    # _flush_utterance() cancels only once real speech text is ready.
                    if not self.wake_word or time.monotonic() < self._awake_until:
                        await self._events.put(LiveEvent("activity", active=True))
                elif vtype == "ACTIVITY_END":
                    await self._events.put(LiveEvent("activity", active=False))
                    await self._flush_utterance()
            sc = msg.get("serverContent")
            if isinstance(sc, dict):
                interim = sc.get("interimInputTranscription")
                if isinstance(interim, dict) and interim.get("text"):
                    t = str(interim["text"]).strip()
                    if t and t != self._pending_interim:
                        self._pending_interim = t
                        # Gate interim transcript emissions so YouTube music never triggers prewarm,
                        # and emit ONLY the new suffix delta because LiveAgent appends non-final text.
                        allow = (not self.wake_word) or (time.monotonic() < self._awake_until) or (strip_wake_word(t, self.wake_word) is not None)
                        if allow:
                            if t.startswith(self._emitted_interim):
                                delta = t[len(self._emitted_interim) :]
                            else:
                                delta = ""
                            if delta:
                                self._emitted_interim = t
                                await self._events.put(LiveEvent("transcript_in", text=delta, final=False))
                final = sc.get("inputTranscription")
                if isinstance(final, dict) and final.get("text"):
                    t = str(final["text"]).strip()
                    if t:
                        self._final_buf.append(t)
                        self._pending_interim = ""
                if sc.get("generationComplete") or sc.get("turnComplete"):
                    await self._flush_utterance()
            meta = msg.get("usageMetadata")
            if isinstance(meta, dict):
                in_aud = int(meta.get("promptTokenCount") or 0)
                out_txt = int(meta.get("responseTokenCount") or 0)
                await self._events.put(LiveEvent("usage", usage=Usage(in_audio=in_aud, out_text=out_txt)))

    def _pick_healthy_model(self, tried: set[str]) -> str | None:
        now = time.monotonic()
        ordered: list[str] = [self.text_model]
        for m in TEXT_MODEL_CHAIN:
            if m not in ordered:
                ordered.append(m)
        for m in ordered:
            if m in tried:
                continue
            if now >= self._model_cooldown_until.get(m, 0.0):
                return m
        return None

    async def _generate_sse(
        self,
        *,
        force_tool: bool = False,
        _tried_models: set[str] | None = None,
    ) -> None:
        self._sanitize_history()
        if not self._history:
            await self._events.put(LiveEvent("turn_complete"))
            return
        tried = set(_tried_models or ())
        active_model = self._pick_healthy_model(tried)
        if active_model is None:
            await self._events.put(
                LiveEvent(
                    "transcript_out",
                    text="Gemini API का कोटा अभी पूरा हो गया है (HTTP 429) — कृपया Settings में नई API key डालें या कुछ देर बाद प्रयास करें।",
                )
            )
            await self._events.put(LiveEvent("turn_complete"))
            return
        tried.add(active_model)
        url = f"{self.base_url}/models/{active_model}:streamGenerateContent?alt=sse"
        has_img = any(
            isinstance(p, dict) and "inlineData" in p
            for item in self._history
            for p in (item.get("parts") or [])
        )
        gen_cfg: dict[str, Any] = {
            "maxOutputTokens": self._max_output_tokens,
            "temperature": 0.1,
            "thinkingConfig": {"thinkingLevel": "minimal"},
        }
        if has_img:
            gen_cfg["mediaResolution"] = "MEDIA_RESOLUTION_LOW"
        body: dict[str, Any] = {
            "contents": list(self._history),
            "generationConfig": gen_cfg,
        }
        if self._system:
            body["systemInstruction"] = {"parts": [{"text": self._system}]}
        tools = _gemini_tools(self._tools)
        if tools:
            body["tools"] = tools
            if force_tool:
                allowed = [t.name for t in self._tools if t.name in ("act", "task", "find")]
                if allowed:
                    body["toolConfig"] = {
                        "functionCallingConfig": {
                            "mode": "ANY",
                            "allowedFunctionNames": allowed,
                        }
                    }

        model_parts: list[dict[str, Any]] = []
        buffered_texts: list[str] = []
        pending_tools: list[LiveEvent] = []
        last_usage: Usage | None = None
        try:
            cli = pooled_http_client(self.base_url)
            async with cli.stream("POST", url, headers={"x-goog-api-key": self._key}, json=body) as resp:
                if resp.status_code >= 400:
                    err = _safe_error_text(await resp.aread(), 200)
                    if resp.status_code in (429, 502, 503, 504):
                        # Cool down rate-limited/overloaded model and rotate immediately across TEXT_MODEL_CHAIN.
                        self._model_cooldown_until[active_model] = time.monotonic() + (
                            MODEL_COOLDOWN_S if resp.status_code == 429 else 30.0
                        )
                        if self._pick_healthy_model(tried) is not None:
                            await asyncio.sleep(0.15)
                            await self._generate_sse(force_tool=force_tool, _tried_models=tried)
                            return
                        if resp.status_code == 429:
                            await self._events.put(
                                LiveEvent(
                                    "transcript_out",
                                    text="Gemini API का कोटा पूरा हो गया है (HTTP 429) — Settings में दूसरी API key जोड़ें या कोटा रीसेट होने का इंतज़ार करें।",
                                )
                            )
                    await self._events.put(LiveEvent("error", text=f"text LLM HTTP {resp.status_code}: {err}"))
                    await self._events.put(LiveEvent("turn_complete"))
                    return
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if not raw or raw == "[DONE]":
                        continue
                    with suppress(json.JSONDecodeError):
                        data = json.loads(raw)
                        meta = data.get("usageMetadata")
                        if isinstance(meta, dict):
                            last_usage = Usage(
                                in_text=int(meta.get("promptTokenCount") or 0),
                                out_text=int(meta.get("candidatesTokenCount") or 0),
                            )
                        for cand in data.get("candidates") or []:
                            content = cand.get("content") or {}
                            for part in content.get("parts") or []:
                                if not isinstance(part, dict) or part.get("thought"):
                                    continue
                                if part.get("text"):
                                    txt = str(part["text"])
                                    model_parts.append(dict(part))
                                    buffered_texts.append(txt)
                                fc = part.get("functionCall")
                                if isinstance(fc, dict) and fc.get("name"):
                                    call_id = str(fc.get("id") or f"call_{uuid.uuid4().hex[:10]}")
                                    name = str(fc["name"])
                                    args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                                    self._pending_tool_names[call_id] = name
                                    # Preserve raw part verbatim (including required thoughtSignature!).
                                    model_parts.append(dict(part))
                                    pending_tools.append(
                                        LiveEvent("tool_call", call_id=call_id, name=name, args=args)
                                    )
            if last_usage is not None:
                await self._events.put(LiveEvent("usage", usage=last_usage))
            joined_text = "".join(buffered_texts).strip()
            # ZERO-HALLUCINATION GUARD (strict): ONLY force mode=ANY when the model itself
            # emitted fake progress narration ("clicking...", "प्रोसेस स्टार्ट हो रहा है") with
            # zero tool calls. Never force clicks on vague/ambient speech so background noise or
            # YouTube lyrics never trigger unprompted clicks!
            if (
                not pending_tools
                and not force_tool
                and tools
                and looks_like_fake_progress(joined_text)
            ):
                await self._generate_sse(force_tool=True, _tried_models=tried - {active_model})
                return
            # Append model turn BEFORE emitting tool calls so send_tool_result never races ahead of it.
            if model_parts:
                self._append_history({"role": "model", "parts": model_parts})
            if pending_tools:
                # Suppress pre-tool filler narration; emit real tool calls immediately!
                for ev in pending_tools:
                    await self._events.put(ev)
                return
            if joined_text:
                await self._events.put(LiveEvent("transcript_out", text=joined_text))
            await self._events.put(LiveEvent("turn_complete"))
        except asyncio.CancelledError:
            return
        except Exception as exc:
            await self._events.put(LiveEvent("error", text=f"text LLM: {exc}"[:200]))
            await self._events.put(LiveEvent("turn_complete"))

    async def events(self) -> AsyncIterator[LiveEvent]:
        while True:
            ev = await self._events.get()
            yield ev
            if ev.kind == "closed":
                return

    async def close(self) -> None:
        self._closed = True
        if self._gen_task is not None and not self._gen_task.done():
            self._gen_task.cancel()
            with suppress(BaseException):
                await self._gen_task
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()
            with suppress(BaseException):
                await self._reader_task
        if self.session is not None:
            await self.session.close()


def create(model: str, config, **kw) -> GeminiTranscribeTextBackend:
    return GeminiTranscribeTextBackend(
        model or DEFAULT_STT_MODEL,
        api_key=config.api_key("gemini"),
        base_url=config.base_url("gemini") or DEFAULT_BASE_URL,
        **kw,
    )
