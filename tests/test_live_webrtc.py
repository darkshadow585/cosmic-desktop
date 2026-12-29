"""Stage 3 direct WebRTC Live Interactions backend + loopback signaling bridge tests."""

from __future__ import annotations

import asyncio
import base64
import json
from io import BytesIO

import httpx
import pytest
from PIL import Image
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed

from freefall.config import Config
from freefall.live import TOOLS, fallbacks, make_backend
from freefall.live import interactions_webrtc as rtc
from freefall.providers.base import ProviderError
from freefall.server.session import Session
from freefall.types import Frame

KEY = "synthetic-gemini-secret-key-987654"
TOKEN = "a" * 64


def _make_noise_jpeg(w: int, h: int) -> bytes:
    import random

    rng = random.Random(42)
    raw = bytes(rng.getrandbits(8) for _ in range(w * h * 3))
    im = Image.frombytes("RGB", (w, h), raw)
    buf = BytesIO()
    im.save(buf, "JPEG", quality=95)
    return buf.getvalue()


def test_take_webrtc_bridge_config_reads_and_pops(monkeypatch):
    monkeypatch.setenv(rtc.WEBRTC_PORT_ENV, "54321")
    monkeypatch.setenv(rtc.WEBRTC_TOKEN_ENV, TOKEN)
    assert rtc.take_webrtc_bridge_config() == (54321, TOKEN)
    # Popped so child processes cannot inherit the token.
    assert rtc.take_webrtc_bridge_config() is None

    monkeypatch.setenv(rtc.WEBRTC_PORT_ENV, "54321")
    monkeypatch.setenv(rtc.WEBRTC_TOKEN_ENV, "too-short")
    assert rtc.take_webrtc_bridge_config() is None


def test_fallbacks_and_make_backend_webrtc(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    b = make_backend("gemini-webrtc:gemini-live-duplex-1", Config(), silence_ms=280, speak=True)
    assert isinstance(b, rtc.GeminiWebRTCBackend)
    assert b.name == "gemini-webrtc:gemini-live-duplex-1"
    assert b.handles_audio_directly is True
    assert b.full_duplex is True
    assert b.text_turns is False

    fb = fallbacks("gemini-webrtc:gemini-live-duplex-1")
    assert fb[0] == "gemini-webrtc:gemini-live-1"
    assert "gemini-live:gemini-4-live" in fb
    assert all(spec.startswith("gemini-") for spec in fb)

    # Verify 429 / too_many_requests triggers session dead-model cooldown
    Session._DEAD_LIVE_MODELS.clear()
    Session._mark_live_dead(
        "gemini-webrtc:gemini-live-duplex-1",
        "HTTP 429 (too_many_requests): Rate limit exceeded for model gemini-live-duplex-1",
    )
    assert Session._live_is_dead("gemini-webrtc:gemini-live-duplex-1") is True
    Session._DEAD_LIVE_MODELS.clear()


def test_fit_webrtc_frame_clamps_giant_jpeg_under_sctp_limit():
    big = _make_noise_jpeg(1600, 1000)
    assert len(big) > rtc.MAX_DATACHANNEL_JPEG_BYTES
    f = Frame(big, 1600, 1000, 1.0)
    out = rtc.fit_webrtc_frame(f)
    assert len(out) <= rtc.MAX_DATACHANNEL_JPEG_BYTES
    with Image.open(BytesIO(out)) as im:
        assert max(im.size) <= rtc.MAX_EDGE

    # Already small frame passes through zero-copy.
    buf = BytesIO()
    Image.new("RGB", (640, 360), (20, 30, 40)).save(buf, "JPEG", quality=75)
    small = buf.getvalue()
    assert rtc.fit_webrtc_frame(Frame(small, 640, 360, 2.0)) is small


def test_bridge_rejects_bad_token_and_bad_origin():
    async def run():
        async with rtc.WebRTCBridge(0, TOKEN) as bridge:
            port = bridge.actual_port
            # Wrong token
            async with ws_connect(
                f"ws://127.0.0.1:{port}/webrtc?token=wrong",
                origin="https://cosmic.media",
            ) as ws:
                with pytest.raises(ConnectionClosed) as exc:
                    await ws.recv()
                assert exc.value.rcvd.code == 1008

            # Disallowed Origin
            async with ws_connect(
                f"ws://127.0.0.1:{port}/webrtc?token={TOKEN}",
                origin="https://evil.example",
            ) as ws:
                with pytest.raises(ConnectionClosed) as exc:
                    await ws.recv()
                assert exc.value.rcvd.code == 1008

            # Valid Origin + token connects cleanly
            async with ws_connect(
                f"ws://127.0.0.1:{port}/webrtc?token={TOKEN}",
                origin="https://cosmic.media",
            ) as ws:
                assert await bridge.wait_peer(timeout=2.0) is True
                await ws.send(json.dumps({"type": "webrtc.hello", "version": 1}))

    asyncio.run(run())


def test_webrtc_backend_connect_events_tools_video_and_reconnect():
    http_calls: list[tuple[str, dict, dict]] = []
    peer_received: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        http_calls.append((str(request.url), dict(request.headers), body))
        if str(request.url).endswith("/interactions"):
            return httpx.Response(200, json={"id": "int_rtc_99", "status": "idle", "model": body["model"]})
        if str(request.url).endswith("/interactions/int_rtc_99:webrtc"):
            assert "offer_sdp" in body and "v=0" in body["offer_sdp"]
            return httpx.Response(200, json={"answer_sdp": "v=0\r\na=ice-lite\r\n"})
        return httpx.Response(404, json={"error": {"message": "not found"}})

    async def fake_webview_peer(port: int, script_after_ready: list[dict]):
        async with ws_connect(
            f"ws://127.0.0.1:{port}/webrtc?token={TOKEN}",
            origin="https://cosmic.media",
        ) as ws:
            await ws.send(json.dumps({"type": "webrtc.hello", "version": 1}))
            renegotiated = False
            async for raw in ws:
                msg = json.loads(raw)
                peer_received.append(msg)
                kind = msg.get("type")
                sid = msg.get("session_id")
                if kind in ("webrtc.start", "webrtc.renegotiate"):
                    if kind == "webrtc.renegotiate":
                        renegotiated = True
                    await ws.send(
                        json.dumps(
                            {
                                "type": "webrtc.offer",
                                "session_id": sid,
                                "offer_sdp": "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n",
                            }
                        )
                    )
                elif kind == "webrtc.answer":
                    await ws.send(
                        json.dumps(
                            {
                                "type": "webrtc.ready",
                                "session_id": sid,
                                "ice_ms": 118,
                                "dc_ms": 165,
                                "max_msg": 262144,
                            }
                        )
                    )
                    if not renegotiated:
                        for ev in script_after_ready:
                            await ws.send(json.dumps({"type": "webrtc.event", "session_id": sid, "payload": ev}))
                    else:
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "webrtc.event",
                                    "session_id": sid,
                                    "payload": {"event_type": "interaction.completed"},
                                }
                            )
                        )
                elif kind == "webrtc.stop":
                    return

    async def run():
        script = [
            {"event_type": "interaction.connected"},
            {"event_type": "output.transcript.start", "transcript_id": "u1", "source": "user"},
            {"event_type": "output.transcript.delta", "transcript_id": "u1", "text": "Open Notepad"},
            {"event_type": "output.transcript.stop", "transcript_id": "u1"},
            {"event_type": "function_call", "call_id": "c1", "name": "act", "arguments": {"lines": ['open "Notepad"']}},
            {"event_type": "output.transcript.start", "transcript_id": "m1", "source": "model"},
            {"event_type": "output.transcript.delta", "transcript_id": "m1", "text": "Opening Notepad."},
            {"event_type": "output.transcript.stop", "transcript_id": "m1"},
            {"event_type": "interaction.requires_reconnection"},
        ]
        async with rtc.WebRTCBridge(0, TOKEN) as bridge:
            peer_task = asyncio.create_task(fake_webview_peer(bridge.actual_port, script))
            http_client = httpx.AsyncClient(
                transport=httpx.MockTransport(handler),
                headers={"x-goog-api-key": KEY, "Content-Type": "application/json"},
            )
            b = rtc.GeminiWebRTCBackend(
                "gemini-live-duplex-1",
                api_key=KEY,
                bridge=bridge,
                http_client=http_client,
            )
            await b.connect("You are Cosmic.", TOOLS)
            assert b.interaction_id == "int_rtc_99"
            assert b.connect_timings_ms["ice_ms"] == 118
            assert b.connect_timings_ms["dc_ms"] == 165

            # Send a video frame and a tool result over DataChannel + barge-in
            buf = BytesIO()
            Image.new("RGB", (640, 360), (50, 60, 70)).save(buf, "JPEG")
            assert await b.send_frame(Frame(buf.getvalue(), 640, 360, 1.0)) is True
            await b.send_tool_result("c1", "act", {"ok": True})
            await b.notify_barge_in()
            await b.send_audio(b"\x00" * 960, 24000)  # no-op for direct WebRTC

            got = [ev async for ev in b.events()]
            await b.close()
            await http_client.aclose()
            await asyncio.wait_for(peer_task, timeout=3.0)

            assert b.reconnects == 1
            kinds = [e.kind for e in got]
            assert kinds == [
                "activity",
                "transcript_in",
                "transcript_in",
                "activity",
                "tool_call",
                "transcript_out",
                "turn_complete",
                "closed",
            ]
            assert got[4].call_id == "c1" and got[4].name == "act"

            # Verify API key NEVER leaked to the WebView2 JS peer!
            assert KEY not in json.dumps(peer_received)
            # Verify API key went strictly in HTTP header to Google
            assert http_calls[0][1]["x-goog-api-key"] == KEY
            # Verify renegotiation reused the exact same interaction_id
            webrtc_urls = [u for u, _, _ in http_calls if ":webrtc" in u]
            assert len(webrtc_urls) == 2
            assert all(u.endswith("/interactions/int_rtc_99:webrtc") for u in webrtc_urls)
            # Verify function_result & input.video.append reached DataChannel relay
            dc_types = [
                m["payload"]["event_type"]
                for m in peer_received
                if m.get("type") == "webrtc.event" and isinstance(m.get("payload"), dict)
            ]
            assert "input.video.append" in dc_types
            assert "function_result" in dc_types
            assert any(m.get("type") == "webrtc.barge_in" for m in peer_received)
            assert any(m.get("type") == "webrtc.stop" for m in peer_received)

    asyncio.run(run())


def test_webrtc_backend_429_cleans_up_mic_and_redacts_key():
    stopped = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={"error": {"code": "too_many_requests", "message": f"limit reached for {KEY}"}},
        )

    async def fake_peer(port: int):
        async with ws_connect(
            f"ws://127.0.0.1:{port}/webrtc?token={TOKEN}",
            origin="https://cosmic.media",
        ) as ws:
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("type") == "webrtc.start":
                    await ws.send(
                        json.dumps(
                            {
                                "type": "webrtc.offer",
                                "session_id": msg["session_id"],
                                "offer_sdp": "v=0\r\n",
                            }
                        )
                    )
                elif msg.get("type") == "webrtc.stop":
                    stopped.append(msg["session_id"])
                    return

    async def run():
        async with rtc.WebRTCBridge(0, TOKEN) as bridge:
            peer_task = asyncio.create_task(fake_peer(bridge.actual_port))
            http_client = httpx.AsyncClient(
                transport=httpx.MockTransport(handler),
                headers={"x-goog-api-key": KEY, "Content-Type": "application/json"},
            )
            b = rtc.GeminiWebRTCBackend(
                "gemini-live-duplex-1",
                api_key=KEY,
                bridge=bridge,
                http_client=http_client,
            )
            with pytest.raises(ProviderError) as exc:
                await b.connect("hi", TOOLS)
            assert "429" in str(exc.value)
            assert "too_many_requests" in str(exc.value)
            assert KEY not in str(exc.value)
            await http_client.aclose()
            await asyncio.wait_for(peer_task, timeout=3.0)
            assert len(stopped) == 1

    asyncio.run(run())
