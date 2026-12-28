"""Tests for Phase 3 of the Semantic-First Zero-Vision Stack — Pre-Warming ('Talk-While-Acting'):
- `extract_prewarm_target` (English, Hinglish, Devanagari, URL-over-app priority,
  negation/destructive/sensitive/question rejection, frontmost & CDP URL deduplication)
- `EarlyTranscriber` 1-shot mid-speech partial (`partial_ms`/`on_partial`) and `on_transcript`
- Pre-Turn pre-warming for cloud STT / typed requests (saves Turn 1 on Gemini, compiles skill)
- Mid-speech Talk-While-Acting with local STT (pre-opens while speaking, deduplicates at Turn 1)
- Safety invariants: dry-run/guide never pre-warm, Private mode refuses non-target app,
  wake-word gate blocks ambient speech pre-warm, CDP routes URLs to `cdp_navigate`
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import brain_host
import pytest

from freefall.audio.early import EarlyTranscriber
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.prewarm import extract_prewarm_target
from freefall.providers.fake import FakeProvider
from freefall.server.session import HEADER, Session
from freefall.tasks.skills import SKILLS_FILE, SkillStore
from test_early_stt import CountingSTT, feed_all, quiet, voiced
from test_protocol_spec import client_says, errors, jpeg

RATE = 24000


class _PreWarmApp:
    def __init__(
        self,
        tmp_path: Path,
        *,
        prewarm: bool = True,
        skill_cache: bool = True,
        wake_word: str = "",
        stt: str = "fake:youtube par gana chalao",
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
                skill_cache=skill_cache,
                wake_word=wake_word,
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
        create_data = dict(
            mode=mode,
            modes=["dry-run", "drive", "background", "guide"],
            drive_consent=(mode == "drive"),
            platform="windows",
            capabilities=["screen"],
        )
        if target_app is not None:
            create_data["target_app"] = target_app
        await self.session.create(create_data)
        self.frame()

    async def ask(self, text: str):
        await self.receive("input.text.append", text=text)
        await asyncio.wait_for(self.session.job, timeout=4)
        return [e["data"] for e in self.events if e["type"] == "task.updated"][-1]


def test_extract_prewarm_target_rules_and_deduplication():
    t_yt = extract_prewarm_target("open chrome and play a song on youtube")
    assert t_yt is not None and t_yt.kind == "url" and t_yt.target == "https://www.youtube.com"

    t_hi = extract_prewarm_target("यूट्यूब पर गाना चलाओ")
    assert t_hi is not None and t_hi.kind == "url" and t_hi.label == "YouTube"

    t_np = extract_prewarm_target("notepad kholo aur notes likho")
    assert t_np is not None and t_np.kind == "app" and t_np.target == "Notepad"

    # Bare "google chrome" must match Chrome app, not google.com URL.
    t_chrome = extract_prewarm_target("open google chrome")
    assert t_chrome is not None and t_chrome.kind == "app" and t_chrome.target == "Chrome"

    # Negation, close, destructive, sensitive, and info questions are rejected.
    for blocked in (
        "don't open youtube",
        "youtube band karo",
        "close chrome",
        "delete notepad file",
        "open gmail and check password",
        "what is youtube",
        "chrome kya hai",
        "यूट्यूब मत खोलो",
        "stop",
    ):
        assert extract_prewarm_target(blocked) is None, blocked

    # Deduplicate against frontmost app and open CDP URLs.
    assert extract_prewarm_target("open chrome", frontmost_app="chrome.exe") is None
    assert (
        extract_prewarm_target(
            "youtube par gana chalao",
            active_urls=["https://www.youtube.com/watch?v=abc"],
        )
        is None
    )


def test_early_transcriber_one_shot_mid_speech_partial():
    async def run():
        partials: list[str] = []
        finals: list[str] = []
        stt = CountingSTT(text="youtube par gana chalao")
        early = EarlyTranscriber(
            stt,
            RATE,
            pause_ms=250,
            partial_ms=600,
            on_partial=partials.append,
            on_transcript=finals.append,
        )
        # 1.2s continuous speech -> fires 1 partial probe, no pause run yet.
        feed_all(early, voiced(1200))
        await asyncio.sleep(0.05)
        assert early.stats.partials == 1
        assert partials == ["youtube par gana chalao"]
        assert early.stats.started == 0

        # Pause -> fires early transcript and calls on_transcript; take() returns it cleanly.
        feed_all(early, quiet(400))
        assert await early.take() == "youtube par gana chalao"
        assert finals == ["youtube par gana chalao"]
        assert early.stats.partials == 1
        assert early.stats.started == 1

    asyncio.run(run())


def test_pre_turn_prewarm_saves_turn1_and_compiles_skill(tmp_path, monkeypatch):
    brain_host.as_brain_host(monkeypatch, "windows")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: FakeDecider({"step_done": 1.0}))
    planner = FakeProvider(script=['click_text "Search"\ndone "ready"\n'])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def run():
        app = _PreWarmApp(tmp_path)
        try:
            await app.create(mode="drive")
            done = await app.ask("youtube par gana chalao")
            assert done["state"] == "done"
            assert len(planner.calls) == 1
            assert [c["line"] for c in app.commands if not c["line"].startswith("done ")] == [
                'open "https://www.youtube.com"',
                'click_text "Search"',
            ]
            # Turn 1 must receive the Pre-warmed hint so Gemini does not re-open YouTube.
            turn1_ctx = planner.calls[0]["messages"][1].content
            assert "Pre-warmed: YouTube" in turn1_ctx
            assert "Do NOT call open on it again" in turn1_ctx

            # Skill compiled from the run should include the pre-warmed open step.
            store = SkillStore(tmp_path / SKILLS_FILE)
            try:
                saved = store.list()
                assert len(saved) == 1
                assert [s.kind for s in saved[0].steps] == ["open", "click_text"]
            finally:
                store.close()
        finally:
            await app.session.close()

    asyncio.run(run())


def test_mid_speech_talk_while_acting_deduplicates_on_turn1(tmp_path, monkeypatch):
    brain_host.as_brain_host(monkeypatch, "windows")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    stt = CountingSTT(text="youtube par gana chalao")
    monkeypatch.setattr("freefall.server.session.make_stt", lambda *a, **kw: stt)
    monkeypatch.setattr("freefall.server.session.voice_stays_local", lambda _cfg: True)
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: FakeDecider({"step_done": 1.0}))
    planner = FakeProvider(script=['done "playing"\n'])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def run():
        app = _PreWarmApp(tmp_path, stt="whisper-local")
        try:
            await app.create(mode="drive")
            # Stream 1.2s of speech (triggers mid-speech partial probe + pre-warm BEFORE audio.end!).
            chunk = voiced(1200)
            for i in range(0, len(chunk), 960):
                app.session.media(HEADER.pack(2, 0.0, i // 960 + 1) + chunk[i : i + 960])
            await asyncio.sleep(0.12)
            assert [c["line"] for c in app.commands] == ['open "https://www.youtube.com"']

            # End utterance: must NOT open YouTube a second time.
            await app.receive("input.audio.end")
            await asyncio.sleep(0.05)
            await asyncio.wait_for(app.session.transcription, timeout=4)
            await asyncio.wait_for(app.session.job, timeout=4)
            assert [c["line"] for c in app.commands if not c["line"].startswith("done ")] == [
                'open "https://www.youtube.com"'
            ]
            assert "Pre-warmed: YouTube" in planner.calls[0]["messages"][1].content
        finally:
            await app.session.close()

    asyncio.run(run())


def test_prewarm_safety_guards_and_cdp_navigate(tmp_path, monkeypatch):
    brain_host.as_brain_host(monkeypatch, "windows")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: FakeDecider({"step_done": 1.0}))

    class _FakeCdp:
        connected = True

        def __init__(self, urls: list[str]):
            self.urls = urls
            self.navigated: list[str] = []

        async def connect(self):
            return True

        async def list_pages(self):
            return [{"targetId": "p1", "url": u} for u in self.urls]

        async def dom_snapshot(self, limit=25):
            return []

        async def navigate(self, url: str):
            self.navigated.append(url)
            return {"ok": True, "url": url}

        async def close(self):
            pass

    async def run():
        # 1. dry-run never pre-warms.
        p1 = FakeProvider(script=['done "ok"\n'])
        monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: p1)
        dry = _PreWarmApp(tmp_path / "dry")
        try:
            await dry.create(mode="dry-run")
            await dry.ask("youtube par gana chalao")
            assert not any(c["line"].startswith(("open ", "cdp_navigate ")) for c in dry.commands)
        finally:
            await dry.session.close()

        # 2. Private mode bound to Notepad refuses pre-warming YouTube.
        p2 = FakeProvider(script=['done "ok"\n'])
        monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: p2)
        priv = _PreWarmApp(tmp_path / "priv")
        try:
            await priv.create(mode="background", target_app="Notepad")
            await priv.ask("youtube par gana chalao")
            assert not any(c["line"].startswith(("open ", "cdp_navigate ")) for c in priv.commands)
        finally:
            await priv.session.close()

        # 3. Wake-word gate blocks ambient speech pre-warm.
        amb = _PreWarmApp(tmp_path / "wake", wake_word="freefall")
        try:
            await amb.create(mode="drive")
            amb.session._on_early_text("youtube par gana chalao")
            await asyncio.sleep(0.05)
            assert amb.commands == []
        finally:
            await amb.session.close()

        # 4. Connected CDP routes URL pre-warm to cdp_navigate (5ms) when tab is not open yet.
        p3 = FakeProvider(script=['done "ok"\n'])
        monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: p3)
        cdp_app = _PreWarmApp(tmp_path / "cdp")
        fake_cdp = _FakeCdp(urls=["https://example.com"])
        cdp_app.session.cdp = fake_cdp
        try:
            await cdp_app.create(mode="drive")
            await cdp_app.ask("youtube par gana chalao")
            assert fake_cdp.navigated == ["https://www.youtube.com"]
            assert not any(c["line"].startswith("open ") for c in cdp_app.commands)
            assert "Pre-warmed: YouTube" in p3.calls[0]["messages"][1].content
        finally:
            await cdp_app.session.close()

        # 5. Connected CDP skips pre-warm when YouTube is already open in a tab.
        p4 = FakeProvider(script=['done "ok"\n'])
        monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: p4)
        cdp_open = _PreWarmApp(tmp_path / "cdp_open")
        fake_cdp2 = _FakeCdp(urls=["https://www.youtube.com/watch?v=123"])
        cdp_open.session.cdp = fake_cdp2
        try:
            await cdp_open.create(mode="drive")
            await cdp_open.ask("youtube par gana chalao")
            assert fake_cdp2.navigated == []
            assert not any(c["line"].startswith(("open ", "cdp_navigate ")) for c in cdp_open.commands)
        finally:
            await cdp_open.session.close()

    asyncio.run(run())
