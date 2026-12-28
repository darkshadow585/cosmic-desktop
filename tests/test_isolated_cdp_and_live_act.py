"""Tests for Isolated CDP Chrome + Foreground Conflict Guard + Multi-Stage Act-While-Speaking."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import brain_host
from websockets.asyncio.server import serve as ws_serve

from freefall import cdp as cdp_mod
from freefall.audio.early import EarlyTranscriber
from freefall.brain import BrainConfig
from freefall.brain.loop import Brain
from freefall.capture.ring import FrameRing
from freefall.cdp import CdpBridge, discover_cdp_endpoints
from freefall.clock import SessionClock
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.prewarm import extract_prewarm_target
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.server.session import HEADER, Session
from test_early_stt import feed_all, quiet, voiced
from test_protocol_spec import client_says, errors, jpeg

RATE = 24000


class _ScriptedPartialSTT:
    name = "gemini:gemini-3.5-flash-lite"

    def __init__(self, responses: list[str]):
        self.responses = list(responses)
        self.calls: list[int] = []

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        idx = len(self.calls)
        self.calls.append(len(pcm))
        if idx < len(self.responses):
            return self.responses[idx]
        return self.responses[-1] if self.responses else ""


class _LiveActApp:
    def __init__(
        self,
        tmp_path: Path,
        *,
        stt: str = "gemini:gemini-3.5-flash-lite",
        prewarm: bool = True,
        cdp_bridge: bool = False,
    ):
        self.events: list[dict] = []
        self.sent: list[dict] = []
        self.commands: list[dict] = []
        self.session = Session(
            Config(
                provider="gemini:gemini-2.5-flash",
                decider="fake",
                data_dir=str(tmp_path),
                runs_dir=str(tmp_path / "logs"),
                log_sessions=True,
                app_response_timeout_s=0.1,
                prewarm=prewarm,
                skill_cache=True,
                stt=stt,
                cdp_bridge=cdp_bridge,
                drive_allowed=True,
            ),
            self,
        )

    async def receive(self, kind: str, **data):
        await client_says(self.session, kind, self.sent, **data)

    async def send(self, message: str):
        event = json.loads(message)
        self.events.append(event)
        assert not errors(event), f"protocol violation: {errors(event)}"
        data = event["data"]
        if event["type"] == "computer.commands":
            cmd = data["cmds"][0]
            self.commands.append(cmd)
            await self.receive("computer.command.results", results=[dict(cmd_id=cmd["cmd_id"], at=0.5, ok=True)])
            self.frame()
        elif event["type"] == "confirm.request":
            await self.receive("confirm.reply", confirm_id=data["confirm_id"], approved=True)

    def frame(self):
        seq = self.session.ring.seq + 1
        self.session.clock.t0_mono -= 0.05
        self.session.media(HEADER.pack(1, 0.1, seq) + jpeg())

    async def create(self, *, mode: str = "drive", target_app: str | None = None):
        payload = dict(
            mode=mode,
            modes=["dry-run", "drive", "background", "guide"],
            drive_consent=(mode == "drive"),
            platform="windows",
            capabilities=["screen"],
        )
        if target_app is not None:
            payload["target_app"] = target_app
        await self.session.create(payload)
        self.frame()


def test_discover_cdp_skips_personal_profile_by_default(tmp_path, monkeypatch):
    port_file = tmp_path / "DevToolsActivePort"
    port_file.write_text("57247\n/devtools/browser/personal\n", encoding="utf-8")
    monkeypatch.setattr(cdp_mod, "default_active_port_paths", lambda: [port_file])

    default_eps = discover_cdp_endpoints()
    assert default_eps == ["http://127.0.0.1:9222", "http://127.0.0.1:9223"]
    assert all("57247" not in ep for ep in default_eps)

    personal_eps = discover_cdp_endpoints(include_default_profiles=True)
    assert "ws://127.0.0.1:57247/devtools/browser/personal" in personal_eps

    explicit_eps = discover_cdp_endpoints(active_port_paths=[port_file])
    assert "ws://127.0.0.1:57247/devtools/browser/personal" in explicit_eps


def test_foreground_pid_guard_blocks_cross_window_dom_and_clicks(tmp_path, monkeypatch):
    brain_host.as_brain_host(monkeypatch, "windows")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: FakeDecider({"step_done": 1.0}))

    class _GuardedCdp:
        connected = True
        auto_launch = False
        browser_pid = 2222

        def __init__(self, fg_pid: int):
            self.fg_pid = fg_pid
            self.clicks: list[str] = []
            self.navigated: list[str] = []
            self.snapshots = 0

        def is_foreground_browser(self, *, foreground_pid: int | None = None) -> bool:
            return (foreground_pid if foreground_pid is not None else self.fg_pid) == self.browser_pid

        async def connect(self):
            return True

        async def list_pages(self):
            return [{"targetId": "p1", "url": "https://www.youtube.com"}]

        async def dom_snapshot(self, limit=25):
            self.snapshots += 1
            return [{"tag": "button", "role": "button", "text": "Play", "selector": "#play"}]

        async def click_element(self, query: str):
            self.clicks.append(query)
            return {"ok": True, "tag": "button", "text": query}

        async def navigate(self, url: str):
            self.navigated.append(url)
            return {"ok": True, "url": url}

        async def close(self):
            pass

    async def run():
        # Personal Chrome (PID 1111) is foreground while dedicated CDP Chrome is PID 2222.
        bridge_bg = _GuardedCdp(fg_pid=1111)
        provider = FakeProvider(script=['cdp_click "Play"\ndone "ok"\n'])
        monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: provider)

        app = _LiveActApp(tmp_path)
        app.session.cdp = bridge_bg
        try:
            await app.create(mode="drive")
            await app.receive("client.state", held=[], pointer={"x": 100, "y": 100}, frontmost_app="chrome.exe")
            await app.receive("input.text.append", text="click play")
            await asyncio.wait_for(app.session.job, timeout=4)
            # DOM snapshot MUST NOT be injected when personal Chrome is in front.
            assert bridge_bg.snapshots == 0
            # cdp_click MUST be refused as recoverable cdp_not_found instead of clicking background CDP Chrome.
            assert bridge_bg.clicks == []
            # Navigation is still allowed since it brings dedicated CDP Chrome to the front.
            res = await bridge_bg.navigate("https://www.youtube.com")
            assert res["ok"] is True
        finally:
            await app.session.close()

        # When dedicated CDP Chrome (PID 2222) IS foreground, DOM snapshot and click proceed.
        bridge_fg = _GuardedCdp(fg_pid=2222)
        provider2 = FakeProvider(script=['cdp_click "Play"\ndone "ok"\n'])
        monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: provider2)

        app2 = _LiveActApp(tmp_path / "fg")
        app2.session.cdp = bridge_fg
        try:
            await app2.create(mode="drive")
            await app2.receive("client.state", held=[], pointer={"x": 100, "y": 100}, frontmost_app="chrome.exe")
            await app2.receive("input.text.append", text="click play")
            await asyncio.wait_for(app2.session.job, timeout=4)
            assert bridge_fg.snapshots == 1
            assert bridge_fg.clicks == ["Play"]
        finally:
            await app2.session.close()

    asyncio.run(run())


def test_ensure_browser_launches_isolated_profile(tmp_path, monkeypatch):
    spawned: list[list[str]] = []

    class _FakeProc:
        pid = 43210

    def fake_popen(args, **kwargs):
        spawned.append(list(args))
        return _FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    async def run():
        async def handler(ws):
            async for raw in ws:
                msg = json.loads(raw)
                if msg["method"] == "SystemInfo.getProcessInfo":
                    result = {"processInfo": [{"type": "browser", "id": 43210}]}
                else:
                    result = {}
                await ws.send(json.dumps({"id": msg["id"], "result": result}))

        async with ws_serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            fake_exe = tmp_path / "chrome.exe"
            fake_exe.write_bytes(b"")
            profile = tmp_path / "cdp-profile"
            bridge = CdpBridge(
                f"http://127.0.0.1:{port}",
                profile_dir=profile,
                browser_bin=fake_exe,
                auto_launch=True,
            )
            connect_calls = {"n": 0}

            async def fake_resolve(ep: str):
                connect_calls["n"] += 1
                if connect_calls["n"] == 1:
                    return None
                return f"ws://127.0.0.1:{port}/devtools/browser/iso"

            monkeypatch.setattr(bridge, "_resolve_ws_url", fake_resolve)
            try:
                ok = await bridge.ensure_browser(initial_url="https://www.youtube.com")
                assert ok is True
                assert len(spawned) == 1
                argv = spawned[0]
                assert f"--remote-debugging-port={port}" in argv
                assert f"--user-data-dir={profile}" in argv
                assert "--no-first-run" in argv
                assert "https://www.youtube.com" in argv
                assert bridge.browser_pid == 43210
                assert bridge.is_foreground_browser(foreground_pid=43210) is True
                assert bridge.is_foreground_browser(foreground_pid=9999) is False
            finally:
                await bridge.close()

    asyncio.run(run())


def test_extract_prewarm_target_all_apps_and_stage2_search():
    # Stage 1 desktop apps (English, Hinglish, Devanagari).
    t_wa = extract_prewarm_target("WhatsApp खोलो")
    assert t_wa is not None and t_wa.kind == "app" and t_wa.target == "WhatsApp" and t_wa.stage == 1

    t_wa_web = extract_prewarm_target("open whatsapp web")
    assert t_wa_web is not None and t_wa_web.kind == "url" and t_wa_web.target == "https://web.whatsapp.com"

    t_np = extract_prewarm_target("Notepad kholo")
    assert t_np is not None and t_np.kind == "app" and t_np.target == "Notepad"

    t_paint = extract_prewarm_target("paint open karo")
    assert t_paint is not None and t_paint.kind == "app" and t_paint.target == "Paint"

    t_tg = extract_prewarm_target("टेलीग्राम खोलो")
    assert t_tg is not None and t_tg.kind == "app" and t_tg.target == "Telegram"

    # Generic song phrase stays Stage 1 YouTube home.
    t_gen = extract_prewarm_target("youtube par gana chalao")
    assert t_gen is not None and t_gen.stage == 1 and t_gen.target == "https://www.youtube.com"

    # Specific query extracts Stage 2 direct YouTube search URL.
    t_hi = extract_prewarm_target("YouTube खोलो उसमें अरिजीत सिंह का गाना सर्च करो और पहला वीडियो चला दो")
    assert t_hi is not None and t_hi.stage == 2 and t_hi.domain == "youtube.com"
    q_hi = parse_qs(urlsplit(t_hi.target).query)["search_query"][0]
    assert "अरिजीत" in q_hi and "सिंह" in q_hi
    assert "पहला" not in q_hi and "वीडियो" not in q_hi

    t_en = extract_prewarm_target("search python tutorial on google")
    assert t_en is not None and t_en.stage == 2 and t_en.domain == "google.com"
    q_en = parse_qs(urlsplit(t_en.target).query)["q"][0].lower()
    assert "python" in q_en and "tutorial" in q_en

    # Personal Chrome hint avoids redirecting to dedicated CDP browser.
    t_personal = extract_prewarm_target("mere personal chrome pe youtube kholo")
    assert t_personal is not None and t_personal.prefer_personal_browser is True


def test_multistage_mid_speech_cloud_stt_and_instant_dedup(tmp_path, monkeypatch):
    brain_host.as_brain_host(monkeypatch, "windows")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: FakeDecider({"step_done": 1.0}))

    class _FakeCdp:
        connected = True
        auto_launch = True
        browser_pid = 555

        def __init__(self):
            self.navigated: list[str] = []

        def is_foreground_browser(self, *, foreground_pid: int | None = None) -> bool:
            return True

        async def connect(self):
            return True

        async def list_pages(self):
            return [{"targetId": "p1", "url": u} for u in (self.navigated or ["about:blank"])]

        async def dom_snapshot(self, limit=25):
            return []

        async def navigate(self, url: str):
            self.navigated.append(url)
            return {"ok": True, "url": url}

        async def close(self):
            pass

    async def run():
        stt = _ScriptedPartialSTT(
            [
                "youtube kholo",
                "youtube kholo usme arijit singh ka gana search karo",
                "youtube kholo usme arijit singh ka gana search karo aur pehla video chala do",
            ]
        )
        monkeypatch.setattr("freefall.server.session.make_stt", lambda *a, **kw: stt)
        planner = FakeProvider(script=['done "playing"\n'])
        monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

        app = _LiveActApp(tmp_path, stt="gemini:gemini-3.5-flash-lite")
        fake_cdp = _FakeCdp()
        app.session.cdp = fake_cdp
        try:
            await app.create(mode="drive")
            # Send 1.2s speech -> Probe 1 triggers Stage 1 YouTube launch.
            chunk1 = voiced(1200)
            for i in range(0, len(chunk1), 960):
                app.session.media(HEADER.pack(2, 0.0, i // 960 + 1) + chunk1[i : i + 960])
            await asyncio.sleep(0.1)
            assert fake_cdp.navigated == ["https://www.youtube.com"]

            # Continue speaking another 1.6s (2.8s total) -> Probe 2 triggers Stage 2 search URL!
            chunk2 = voiced(1600)
            for i in range(0, len(chunk2), 960):
                app.session.media(HEADER.pack(2, 0.0, 100 + i // 960) + chunk2[i : i + 960])
            await asyncio.sleep(0.12)
            assert len(fake_cdp.navigated) == 2
            assert fake_cdp.navigated[1].startswith("https://www.youtube.com/results?search_query=")
            assert "arijit" in fake_cdp.navigated[1].lower()

            # Pause & finish utterance -> Turn 1 receives combined Pre-warmed hint (no double navigate).
            await app.receive("input.audio.end")
            await asyncio.wait_for(app.session.transcription, timeout=4)
            await asyncio.wait_for(app.session.job, timeout=4)
            assert len(fake_cdp.navigated) == 2
            turn1_ctx = planner.calls[0]["messages"][1].content
            assert "Pre-warmed: YouTube" in turn1_ctx
            assert "search results page is already loaded" in turn1_ctx
        finally:
            await app.session.close()

        # Instant "open youtube" deduplicates when YouTube was already pre-warmed.
        app2 = _LiveActApp(tmp_path / "dedup", stt="gemini:gemini-3.5-flash-lite")
        fake_cdp2 = _FakeCdp()
        app2.session.cdp = fake_cdp2
        try:
            await app2.create(mode="drive")
            t_yt = extract_prewarm_target("youtube kholo")
            assert t_yt is not None
            app2.session.prewarm.mark(t_yt)
            await app2.receive("input.text.append", text="YouTube खोलो")
            await asyncio.wait_for(app2.session.job, timeout=4)
            assert fake_cdp2.navigated == []
            assert app2.commands == []
            done = [e["data"] for e in app2.events if e["type"] == "task.updated"][-1]
            assert done["state"] == "done"
            assert any("already pre-warmed" in n for n in done["notes"])
        finally:
            await app2.session.close()

    asyncio.run(run())


def test_early_transcriber_multi_stage_schedule():
    async def run():
        seen: list[str] = []
        stt = _ScriptedPartialSTT(["youtube kholo", "youtube kholo arijit singh"])
        early = EarlyTranscriber(
            stt,
            RATE,
            pause_ms=250,
            partial_schedule_ms=(600, 1400),
            on_partial=seen.append,
        )
        feed_all(early, voiced(700))
        await asyncio.sleep(0.05)
        assert seen == ["youtube kholo"]
        feed_all(early, voiced(900))
        await asyncio.sleep(0.05)
        assert seen == ["youtube kholo", "youtube kholo arijit singh"]
        feed_all(early, quiet(350))
        assert await early.take() is not None
        assert early.stats.partials == 2

    asyncio.run(run())


def test_continuous_listen_wake_miss_clears_thinking_and_panda_wake_word(tmp_path, monkeypatch):
    brain_host.as_brain_host(monkeypatch, "windows")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    from freefall.server.session import _strip_wake_word

    assert _strip_wake_word("पांडा यूट्यूब खोलो", "freefall,skydive,panda") == "यूट्यूब खोलो"
    assert _strip_wake_word("hey panda open notepad", "freefall,skydive,panda") == "open notepad"

    async def run():
        app = _LiveActApp(tmp_path, prewarm=False)
        app.session.cfg.wake_word = "freefall,skydive,panda"
        try:
            await app.create(mode="drive")
            app.events.clear()
            # No wake word -> must emit computer.label.updated(label="Listening") forcibly so UI exits Thinking.
            await app.session.listen(b"", transcript="kya haal hai bhai")
            labels = [e["data"]["label"] for e in app.events if e["type"] == "computer.label.updated"]
            assert "Listening" in labels
            assert app.session.current is None
        finally:
            await app.session.close()

    asyncio.run(run())


def test_messy_multisentenсe_youtube_query_extracts_clean_song_title():
    noisy = (
        "Open YouTube and play any song for me. "
        "Like, uh, you can play uh, a song, uh, fallen uh, Leaf of Autumn. "
        "You play Leaf of Autumn."
    )
    target = extract_prewarm_target(noisy)
    assert target is not None and target.stage == 2 and target.domain == "youtube.com"
    q = parse_qs(urlsplit(target.target).query)["search_query"][0]
    assert q == "Leaf of Autumn", q


def test_drive_mode_none_frontmost_still_uses_cdp_dom_when_pid_matches(tmp_path, monkeypatch):
    brain_host.as_brain_host(monkeypatch, "windows")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: FakeDecider({"step_done": 1.0}))

    class _PidCdp:
        connected = True
        auto_launch = False
        browser_pid = 7777

        def __init__(self):
            self.snapshots = 0

        def is_foreground_browser(self, *, foreground_pid: int | None = None) -> bool:
            return True

        async def connect(self):
            return True

        async def list_pages(self):
            return [{"targetId": "p1", "url": "https://www.youtube.com"}]

        async def dom_snapshot(self, limit=25):
            self.snapshots += 1
            return [{"tag": "button", "role": "button", "text": "Play", "selector": "#play"}]

        async def close(self):
            pass

    async def run():
        cdp = _PidCdp()
        provider = FakeProvider(script=['done "ok"\n'])
        monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: provider)
        app = _LiveActApp(tmp_path, prewarm=False)
        app.session.cdp = cdp
        try:
            await app.create(mode="drive")
            await app.receive("client.state", held=[], pointer={"x": 100, "y": 100}, frontmost_app=None)
            await app.receive("input.text.append", text="play video")
            await asyncio.wait_for(app.session.job, timeout=4)
            assert cdp.snapshots == 1
        finally:
            await app.session.close()

    asyncio.run(run())
