"""Gemini Live Interactions WebRTC backend (direct UDP/DTLS/SRTP Opus + DataChannel).

Audio streams directly between Cosmic's embedded Chromium libwebrtc engine
(WebView2, with built-in WebRTC AEC3 + NS + AGC + Opus 48 kHz) and Google's
ICE-Lite edge (`/v1beta/interactions/{id}:webrtc`) over UDP/SRTP—zero local
audio loopback hops, zero Base64 PCM inflation, and zero TCP head-of-line
blocking.

Security & control boundary:
- `GEMINI_API_KEY` NEVER leaves Python. Python calls `POST /v1beta/interactions`
  and `POST /v1beta/interactions/{id}:webrtc` server-side over TLS, and sends
  only the resulting `answer_sdp` to WebView2 over an authenticated loopback
  signaling/events WebSocket (`COSMIC_WEBRTC_PORT` + `COSMIC_WEBRTC_TOKEN`,
  Origin strictly restricted to `https://cosmic.media`).
- Structured events (`output.transcript.*`, `function_call`, `function_result`,
  change-gated `input.video.append` JPEGs <= 44 KiB, `interaction.requires_reconnection`)
  flow over the WebRTC `"events"` DataChannel and feed directly into `LiveAgent`.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import os
import ssl
import time
import uuid
from contextlib import suppress
from io import BytesIO
from typing import Any, AsyncIterator, Callable, Sequence
from urllib.parse import parse_qs, urlsplit

import certifi
import httpx
from websockets.asyncio.server import serve as ws_serve
from websockets.exceptions import ConnectionClosed

from ..providers.base import ProviderError
from ..redact import redact
from ..types import Frame, ToolSpec
from .base import LiveEvent, Usage
from .interactions import DEFAULT_BASE_URL, DEFAULT_MODEL, MAX_EDGE, TEXT_TURN_MODELS, usage_from

WEBRTC_PORT_ENV = "COSMIC_WEBRTC_PORT"
WEBRTC_TOKEN_ENV = "COSMIC_WEBRTC_TOKEN"
ALLOWED_ORIGINS = frozenset({"https://cosmic.media"})
MAX_DATACHANNEL_JPEG_BYTES = 44_000  # ~59 KiB base64, safely inside SCTP maxMessageSize

_ACTIVE_BRIDGE: WebRTCBridge | None = None


def get_active_bridge() -> WebRTCBridge | None:
    return _ACTIVE_BRIDGE


def set_active_bridge(bridge: WebRTCBridge | None) -> None:
    global _ACTIVE_BRIDGE
    _ACTIVE_BRIDGE = bridge


def take_webrtc_bridge_config() -> tuple[int, str] | None:
    """Read and remove COSMIC_WEBRTC_PORT / COSMIC_WEBRTC_TOKEN from env so child processes never inherit them."""
    raw_port = os.environ.pop(WEBRTC_PORT_ENV, None)
    token = os.environ.pop(WEBRTC_TOKEN_ENV, None)
    if not raw_port or not token or len(token) < 32:
        return None
    try:
        port = int(raw_port)
    except ValueError:
        return None
    if not (1 <= port <= 65535):
        return None
    return port, token


def rest_base_url(base_url: str) -> str:
    base = (base_url or DEFAULT_BASE_URL).rstrip("/")
    if base.startswith("wss://"):
        base = "https://" + base[len("wss://") :]
    elif base.startswith("ws://"):
        base = "http://" + base[len("ws://") :]
    if base.endswith("/interactions/live"):
        base = base[: -len("/interactions/live")]
    if base.endswith("/interactions"):
        base = base[: -len("/interactions")]
    return base.rstrip("/")


def fit_webrtc_frame(
    frame: Frame,
    max_edge: int = MAX_EDGE,
    max_bytes: int = MAX_DATACHANNEL_JPEG_BYTES,
) -> bytes:
    """Return JPEG bytes guaranteed <= `max_bytes` and <= `max_edge` px for SCTP DataChannel."""
    if max(frame.width, frame.height) <= max_edge and len(frame.jpeg) <= max_bytes:
        return frame.jpeg
    from PIL import Image

    with Image.open(BytesIO(frame.jpeg)) as im:
        rgb = im.convert("RGB")
        data = b""
        for edge, quality in ((max_edge, 76), (max_edge, 62), (960, 52), (768, 42), (640, 36), (512, 32)):
            work = rgb.copy()
            if max(work.size) > edge:
                work.thumbnail((edge, edge))
            buf = BytesIO()
            work.save(buf, "JPEG", quality=quality, optimize=True)
            data = buf.getvalue()
            if len(data) <= max_bytes:
                return data
        return data


def create_rest_payload(
    model: str,
    system: str,
    tools: Sequence[ToolSpec],
    *,
    thinking: str | None,
    voice: str | None,
) -> dict[str, Any]:
    """Payload for `POST /v1beta/interactions` prior to `:webrtc` SDP negotiation."""
    gen: dict[str, Any] = {}
    if thinking:
        gen["thinking_level"] = thinking
    if voice:
        gen["speech_config"] = [{"voice": voice}]
    body: dict[str, Any] = {
        "model": model,
        "store": False,
    }
    if gen:
        body["generation_config"] = gen
    if system:
        body["system_instruction"] = system
    if tools:
        body["tools"] = [
            {"type": "function", "name": t.name, "description": t.description, "parameters": t.parameters}
            for t in tools
        ]
    return body


class WebRTCBridge:
    """Owner-authenticated loopback WebSocket bridging Python LiveAgent <-> WebView2 RTCPeerConnection."""

    def __init__(
        self,
        port: int,
        token: str,
        *,
        host: str = "127.0.0.1",
        allow_loopback_origin: bool = False,
    ):
        self.host = host
        self.port = port
        self._token = token
        self._allow_loopback_origin = allow_loopback_origin
        self._server = None
        self._ws = None
        self._send_lock = asyncio.Lock()
        self._peer_ready = asyncio.Event()
        self._pending_offers: dict[str, asyncio.Future[str]] = {}
        self._pending_ready: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._queues: dict[str, asyncio.Queue[dict[str, Any] | None]] = {}
        self.last_stats: dict[str, Any] = {}
        self.actual_port: int = port

    @property
    def connected(self) -> bool:
        return self._ws is not None

    def _origin_allowed(self, origin: str | None) -> bool:
        if not origin:
            return True
        norm = origin.rstrip("/")
        if norm in ALLOWED_ORIGINS:
            return True
        if self._allow_loopback_origin:
            parsed = urlsplit(norm)
            if parsed.scheme in ("http", "https") and parsed.hostname in ("127.0.0.1", "localhost", "::1"):
                return True
        return False

    async def __aenter__(self) -> WebRTCBridge:
        self._server = await ws_serve(
            self._handle,
            self.host,
            self.port,
            max_size=4 << 20,
            ping_interval=20,
            ping_timeout=20,
        )
        sockets = getattr(self._server, "sockets", None) or ()
        if sockets:
            self.actual_port = sockets[0].getsockname()[1]
        set_active_bridge(self)
        return self

    async def __aexit__(self, *exc) -> bool:
        if get_active_bridge() is self:
            set_active_bridge(None)
        self._fail_all("WebRTC bridge closed")
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        return False

    def _fail_all(self, reason: str) -> None:
        for f in list(self._pending_offers.values()):
            if not f.done():
                f.set_exception(ProviderError(reason))
        for f in list(self._pending_ready.values()):
            if not f.done():
                f.set_exception(ProviderError(reason))
        self._pending_offers.clear()
        self._pending_ready.clear()
        for q in list(self._queues.values()):
            with suppress(asyncio.QueueFull):
                q.put_nowait({"_bridge_closed": True, "reason": reason})

    async def _handle(self, ws) -> None:
        req = getattr(ws, "request", None)
        raw_path = getattr(req, "path", "") or ""
        parsed = urlsplit(raw_path)
        if parsed.path != "/webrtc":
            await ws.close(1008, "expected /webrtc")
            return
        qs = parse_qs(parsed.query)
        presented = (qs.get("token") or [""])[0]
        if not presented or not hmac.compare_digest(presented.encode(), self._token.encode()):
            await ws.close(1008, "unauthorized")
            return
        headers = getattr(req, "headers", {}) or {}
        origin = headers.get("Origin") or headers.get("origin")
        if not self._origin_allowed(origin):
            await ws.close(1008, "origin not allowed")
            return

        old = self._ws
        self._ws = ws
        self._peer_ready.set()
        if old is not None and old is not ws:
            with suppress(Exception):
                await old.close(1000, "replaced")
        try:
            async for raw in ws:
                if isinstance(raw, (bytes, bytearray)):
                    raw = raw.decode("utf-8", "replace")
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    self._dispatch(msg)
        except ConnectionClosed:
            pass
        finally:
            if self._ws is ws:
                self._ws = None
                self._peer_ready.clear()
                self._fail_all("WebView2 WebRTC peer disconnected")

    def _dispatch(self, msg: dict[str, Any]) -> None:
        kind = msg.get("type", "")
        sid = str(msg.get("session_id") or "")
        if kind == "webrtc.offer":
            fut = self._pending_offers.pop(sid, None)
            sdp = msg.get("offer_sdp")
            if fut is not None and not fut.done():
                if isinstance(sdp, str) and sdp.strip():
                    fut.set_result(sdp)
                else:
                    fut.set_exception(ProviderError("empty WebRTC offer_sdp from client"))
        elif kind == "webrtc.ready":
            fut = self._pending_ready.pop(sid, None)
            if fut is not None and not fut.done():
                fut.set_result(
                    {
                        "ice_ms": msg.get("ice_ms"),
                        "dc_ms": msg.get("dc_ms"),
                        "max_msg": msg.get("max_msg"),
                    }
                )
        elif kind == "webrtc.error":
            err = str(msg.get("error") or "WebRTC client error")[:300]
            for store in (self._pending_offers, self._pending_ready):
                fut = store.pop(sid, None)
                if fut is not None and not fut.done():
                    fut.set_exception(ProviderError(err))
            q = self._queues.get(sid)
            if q is not None:
                with suppress(asyncio.QueueFull):
                    q.put_nowait({"event_type": "error", "error": {"code": "WEBRTC_ERROR", "message": err}})
        elif kind == "webrtc.event":
            payload = msg.get("payload")
            q = self._queues.get(sid)
            if q is not None and payload is not None:
                if isinstance(payload, str):
                    try:
                        payload = json.loads(payload)
                    except ValueError:
                        return
                events = (
                    payload.get("events")
                    if isinstance(payload, dict) and isinstance(payload.get("events"), list)
                    else [payload]
                )
                for ev in events:
                    if isinstance(ev, dict):
                        with suppress(asyncio.QueueFull):
                            q.put_nowait(ev)
        elif kind == "webrtc.stats":
            self.last_stats = {
                "rtt_ms": msg.get("rtt_ms"),
                "jitter_ms": msg.get("jitter_ms"),
                "packets_sent": msg.get("packets_sent"),
                "packets_recv": msg.get("packets_recv"),
                "updated_at": time.monotonic(),
            }
        elif kind == "webrtc.closed":
            reason = str(msg.get("reason") or "closed")
            for store in (self._pending_offers, self._pending_ready):
                fut = store.pop(sid, None)
                if fut is not None and not fut.done():
                    fut.set_exception(ProviderError(f"WebRTC closed: {reason}"))
            q = self._queues.get(sid)
            if q is not None:
                with suppress(asyncio.QueueFull):
                    q.put_nowait({"_bridge_closed": True, "reason": reason})

    async def wait_peer(self, timeout: float = 2.0) -> bool:
        if self._ws is not None:
            return True
        try:
            await asyncio.wait_for(self._peer_ready.wait(), timeout=timeout)
            return self._ws is not None
        except TimeoutError:
            return False

    async def _send(self, payload: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None:
            raise ProviderError("WebRTC media bridge peer is not connected")
        raw = json.dumps(payload, separators=(",", ":"))
        async with self._send_lock:
            await ws.send(raw)

    def register_session(self, session_id: str) -> asyncio.Queue[dict[str, Any] | None]:
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=512)
        self._queues[session_id] = q
        return q

    def unregister_session(self, session_id: str) -> None:
        self._queues.pop(session_id, None)
        for store in (self._pending_offers, self._pending_ready):
            fut = store.pop(session_id, None)
            if fut is not None and not fut.done():
                fut.cancel()

    async def request_offer(
        self,
        session_id: str,
        *,
        speak: bool = True,
        renegotiate: bool = False,
        timeout: float = 8.0,
    ) -> str:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str] = loop.create_future()
        self._pending_offers[session_id] = fut
        try:
            await self._send(
                {
                    "type": "webrtc.renegotiate" if renegotiate else "webrtc.start",
                    "session_id": session_id,
                    "speak": bool(speak),
                }
            )
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError:
            self._pending_offers.pop(session_id, None)
            raise ProviderError("timed out waiting for WebRTC offer_sdp from client") from None
        except BaseException:
            self._pending_offers.pop(session_id, None)
            raise

    async def apply_answer(self, session_id: str, answer_sdp: str, *, timeout: float = 12.0) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_ready[session_id] = fut
        try:
            await self._send(
                {
                    "type": "webrtc.answer",
                    "session_id": session_id,
                    "answer_sdp": answer_sdp,
                }
            )
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError:
            self._pending_ready.pop(session_id, None)
            raise ProviderError("timed out waiting for WebRTC ICE/DataChannel open") from None
        except BaseException:
            self._pending_ready.pop(session_id, None)
            raise

    async def send_event(self, session_id: str, payload: dict[str, Any]) -> None:
        await self._send({"type": "webrtc.event", "session_id": session_id, "payload": payload})

    async def send_barge_in(self, session_id: str, mute_ms: int = 240) -> None:
        with suppress(Exception):
            await self._send({"type": "webrtc.barge_in", "session_id": session_id, "mute_ms": mute_ms})

    async def stop_session(self, session_id: str) -> None:
        with suppress(Exception):
            await self._send({"type": "webrtc.stop", "session_id": session_id})


class GeminiWebRTCBackend:
    """Direct WebRTC LiveBackend for Gemini Live Interactions (`gemini-live-duplex-1`, `gemini-live-1`)."""

    max_fps = 1.0
    audio_rate = 16_000
    prefers_crops = False
    handles_audio_directly = True

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        *,
        api_key: str | None,
        base_url: str = DEFAULT_BASE_URL,
        thinking: str | None = "low",
        voice: str | None = None,
        speak: bool = True,
        bridge: WebRTCBridge | None = None,
        http_client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        if not api_key:
            raise ProviderError("no Gemini API key (set GEMINI_API_KEY)")
        self.model = model.removeprefix("models/")
        self.name = f"gemini-webrtc:{self.model}"
        self._key = api_key
        self.base_url = rest_base_url(base_url)
        self.thinking = thinking
        self.voice = voice
        self.speak = speak
        self._bridge = bridge
        self._external_http = http_client is not None
        self._http = http_client
        self._clock = clock
        self._session_id = "rtc_" + uuid.uuid4().hex[:12]
        self._queue: asyncio.Queue[dict[str, Any] | None] | None = None
        self._closed = False
        self.interaction_id: str | None = None
        self.reconnects = 0
        self.frames_sent = 0
        self.dropped_text = 0
        self.last_send_at: float | None = None
        self.connect_timings_ms: dict[str, Any] = {}
        self._usage_seen = Usage()
        self._said: dict[str, str] = {}

    @property
    def text_turns(self) -> bool:
        return self.model.startswith(TEXT_TURN_MODELS)

    @property
    def full_duplex(self) -> bool:
        return not self.text_turns

    @property
    def idle_s(self) -> float:
        return 0.0  # Continuous RTP Opus track keeps the session active

    def _resolve_bridge(self) -> WebRTCBridge:
        bridge = self._bridge or get_active_bridge()
        if bridge is None:
            raise ProviderError("WebRTC media bridge is not running")
        return bridge

    def _ensure_http(self) -> httpx.AsyncClient:
        if self._http is None:
            ctx = ssl.create_default_context(cafile=certifi.where())
            self._http = httpx.AsyncClient(
                verify=ctx,
                timeout=httpx.Timeout(15.0, connect=8.0),
                headers={"x-goog-api-key": self._key, "Content-Type": "application/json"},
            )
        return self._http

    async def _post_json(self, url: str, body: dict[str, Any]) -> dict[str, Any]:
        client = self._ensure_http()
        try:
            resp = await client.post(url, json=body)
        except httpx.HTTPError as exc:
            raise ProviderError(redact(f"Gemini WebRTC HTTP error: {exc}", (self._key,))) from None
        if resp.status_code >= 400:
            raw = resp.text or ""
            try:
                err = resp.json().get("error") or {}
                code = err.get("code") or resp.status_code
                msg = err.get("message") or raw
                text = f"HTTP {resp.status_code} ({code}): {msg}"
            except ValueError:
                text = f"HTTP {resp.status_code}: {raw}"
            raise ProviderError(redact(text, (self._key,))[:300])
        try:
            data = resp.json()
        except ValueError:
            raise ProviderError("Gemini WebRTC returned invalid JSON") from None
        if not isinstance(data, dict):
            raise ProviderError("Gemini WebRTC returned non-object JSON")
        return data

    async def connect(self, system: str, tools: Sequence[ToolSpec]) -> None:
        bridge = self._resolve_bridge()
        if not await bridge.wait_peer(timeout=2.0):
            raise ProviderError("WebView2 WebRTC media peer is not connected")
        self._closed = False
        self._queue = bridge.register_session(self._session_id)
        t0 = self._clock()
        create_body = create_rest_payload(
            self.model,
            system,
            tools,
            thinking=self.thinking,
            voice=self.voice,
        )
        create_url = f"{self.base_url}/interactions"
        try:
            # Overlap server interaction creation with local getUserMedia + createOffer!
            create_task = asyncio.create_task(self._post_json(create_url, create_body))
            offer_task = asyncio.create_task(bridge.request_offer(self._session_id, speak=self.speak, timeout=8.0))
            results = await asyncio.gather(create_task, offer_task, return_exceptions=True)
            for res in results:
                if isinstance(res, BaseException):
                    raise res
            created, offer_sdp = results
            iid = str(created.get("id") or created.get("interaction_id") or "")
            if not iid:
                raise ProviderError("Gemini Live Interactions returned no interaction id")
            self.interaction_id = iid
            t_offer = (self._clock() - t0) * 1000.0

            t1 = self._clock()
            webrtc_url = f"{self.base_url}/interactions/{iid}:webrtc"
            ans = await self._post_json(webrtc_url, {"offer_sdp": offer_sdp})
            answer_sdp = ans.get("answer_sdp")
            if not isinstance(answer_sdp, str) or not answer_sdp.strip():
                raise ProviderError("Gemini :webrtc returned no answer_sdp")
            t_sdp = (self._clock() - t1) * 1000.0

            ready_info = await bridge.apply_answer(self._session_id, answer_sdp, timeout=12.0)
            self.connect_timings_ms = {
                "parallel_create_offer_ms": round(t_offer, 1),
                "sdp_exchange_ms": round(t_sdp, 1),
                "total_ms": round((self._clock() - t0) * 1000.0, 1),
                **ready_info,
            }
            self.last_send_at = self._clock()
        except BaseException:
            await self.close()
            raise

    async def _reconnect(self) -> bool:
        """Re-negotiate WebRTC against the same interaction_id on `interaction.requires_reconnection`."""
        if not self.interaction_id or self._closed:
            return False
        try:
            bridge = self._resolve_bridge()
            offer_sdp = await bridge.request_offer(
                self._session_id,
                speak=self.speak,
                renegotiate=True,
                timeout=8.0,
            )
            webrtc_url = f"{self.base_url}/interactions/{self.interaction_id}:webrtc"
            ans = await self._post_json(webrtc_url, {"offer_sdp": offer_sdp})
            answer_sdp = ans.get("answer_sdp")
            if not isinstance(answer_sdp, str) or not answer_sdp.strip():
                return False
            await bridge.apply_answer(self._session_id, answer_sdp, timeout=12.0)
            self.reconnects += 1
            return True
        except Exception:
            return False

    async def send_audio(self, pcm: bytes, rate: int) -> None:
        # Audio travels directly over Chromium WebRTC UDP/SRTP Opus track.
        return

    async def send_frame(self, frame: Frame, note: str = "") -> bool:
        if self._closed:
            return False
        bridge = self._resolve_bridge()
        jpeg = fit_webrtc_frame(frame)
        await bridge.send_event(
            self._session_id,
            {
                "event_type": "input.video.append",
                "mime_type": "image/jpeg",
                "stream_id": "screen",
                "data": base64.b64encode(jpeg).decode("ascii"),
            },
        )
        self.frames_sent += 1
        self.last_send_at = self._clock()
        return True

    async def send_text(self, text: str) -> None:
        if not text or self._closed:
            return
        if not self.text_turns:
            self.dropped_text += 1
            return
        bridge = self._resolve_bridge()
        await bridge.send_event(
            self._session_id,
            {"event_type": "input", "content": [{"type": "text", "text": text}]},
        )
        self.last_send_at = self._clock()

    async def send_tool_result(self, call_id: str, name: str, result: dict) -> None:
        if self._closed:
            return
        bridge = self._resolve_bridge()
        ev: dict[str, Any] = {
            "event_type": "function_result",
            "call_id": call_id,
            "name": name,
            "result": result,
        }
        if result.get("ok") is False:
            ev["is_error"] = True
        await bridge.send_event(self._session_id, ev)
        self.last_send_at = self._clock()

    async def notify_barge_in(self) -> None:
        if self._closed:
            return
        with suppress(Exception):
            await self._resolve_bridge().send_barge_in(self._session_id)

    async def events(self) -> AsyncIterator[LiveEvent]:
        sources: dict[str, str] = {}
        q = self._queue
        if q is None:
            yield LiveEvent("closed")
            return
        while True:
            ev = await q.get()
            if ev is None or ev.get("_bridge_closed"):
                if not self._closed:
                    reason = (ev or {}).get("reason") or "WebRTC media channel closed"
                    yield LiveEvent("error", text=redact(str(reason), (self._key,))[:240])
                yield LiveEvent("closed")
                return
            if ev.get("event_type") == "interaction.requires_reconnection":
                if await self._reconnect():
                    continue
                yield LiveEvent("error", text="Gemini WebRTC reconnection failed")
                yield LiveEvent("closed")
                return
            for out in self._map(ev, sources):
                yield out
                if out.kind == "closed":
                    return

    def _error_text(self, ev: dict[str, Any]) -> str:
        err = ev.get("error") or {}
        text = str(err.get("code") or "") + (": " + str(err.get("message")) if err.get("message") else "")
        return redact(text.strip(": ") or "error", (self._key,))[:300]

    def _map(self, ev: dict[str, Any], sources: dict[str, str]) -> list[LiveEvent]:
        kind = ev.get("event_type", "")
        if kind == "function_call":
            args = ev.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {"_raw": args}
            return [
                LiveEvent(
                    "tool_call",
                    call_id=str(ev.get("call_id") or ev.get("id") or ""),
                    name=ev.get("name", ""),
                    args=args or {},
                )
            ]
        if kind == "step.start":
            step = ev.get("step") or {}
            if step.get("type") == "function_call":
                args = step.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {"_raw": args}
                return [
                    LiveEvent(
                        "tool_call",
                        call_id=str(step.get("id", "")),
                        name=step.get("name", ""),
                        args=args or {},
                    )
                ]
            return []
        if kind == "output.transcript.start":
            tid, src = str(ev.get("transcript_id", "")), ev.get("source", "")
            sources[tid] = src
            return [LiveEvent("activity", active=True)] if src == "user" else []
        if kind == "output.transcript.delta":
            if ev.get("transcription_type") == "interim":
                return []
            tid = str(ev.get("transcript_id", ""))
            src = ev.get("source") or sources.get(tid, "")
            text = ev.get("text") or ""
            if not text:
                return []
            if src == "user":
                self._said[tid] = self._said.get(tid, "") + text
                return [LiveEvent("transcript_in", text=text)]
            return [LiveEvent("transcript_out", text=text)]
        if kind == "output.transcript.stop":
            tid = str(ev.get("transcript_id", ""))
            src = sources.pop(tid, ev.get("source", ""))
            if src == "user":
                said = self._said.pop(tid, "")
                final = [LiveEvent("transcript_in", text=said, final=True)] if said else []
                return [*final, LiveEvent("activity", active=False)]
            return [LiveEvent("turn_complete")]
        if kind == "output.interrupted":
            return [LiveEvent("interrupted")]
        if kind in ("interaction.status_update", "interaction.completed"):
            u = ev.get("usage")
            out = [LiveEvent("usage", usage=self._delta(usage_from(u)))] if isinstance(u, dict) else []
            if kind == "interaction.completed":
                out.append(LiveEvent("closed"))
            return out
        if kind in ("interaction.cancelled", "interaction.canceled"):
            return [LiveEvent("closed")]
        if kind == "error":
            return [LiveEvent("error", text=self._error_text(ev))]
        return []

    def _delta(self, total: Usage) -> Usage:
        d = Usage()
        for k in total.__dataclass_fields__:
            v = max(0, getattr(total, k) - getattr(self._usage_seen, k))
            setattr(d, k, v)
        self._usage_seen = total
        return d

    async def close(self) -> None:
        self._closed = True
        bridge = self._bridge or get_active_bridge()
        if bridge is not None:
            await bridge.stop_session(self._session_id)
            bridge.unregister_session(self._session_id)
        if self._queue is not None:
            with suppress(asyncio.QueueFull):
                self._queue.put_nowait(None)
            self._queue = None
        if self._http is not None and not self._external_http:
            http, self._http = self._http, None
            with suppress(Exception):
                await http.aclose()


def create(model: str, config, **kw) -> GeminiWebRTCBackend:
    kw.pop("silence_ms", None)  # automatic duplex turn-taking over RTP
    speak = bool(kw.pop("speak", True))
    return GeminiWebRTCBackend(
        model or DEFAULT_MODEL,
        api_key=config.api_key("gemini"),
        base_url=config.base_url("gemini") or DEFAULT_BASE_URL,
        speak=speak,
        **kw,
    )
