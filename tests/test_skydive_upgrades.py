"""Tests for Skydive-grade stability and latency upgrades:
- `reply_cut` chunking guidance for oversized `type "..."` lines
- `Brain._decide` exponential cooldown on HTTP 429 rate limits
- `Session` foreground `ax.elements` acceptance in Drive mode only when advertised
- `Session.listen` optional wake-word filtering (ambient noise ignored, `stop` preserved)
"""

from __future__ import annotations

import asyncio
import json

import pytest

from freefall.brain.loop import Brain
from freefall.clock import SessionClock
from freefall.config import Config
from freefall.decide.base import Question
from freefall.providers.fake import FakeProvider
from freefall.server.session import Session, _strip_wake_word
from test_brain import _live
from test_reply_cut import CutProvider


class _FakeWS:
    def __init__(self):
        self.text: list[dict] = []
        self.closed = False

    async def send(self, msg):
        if isinstance(msg, str):
            self.text.append(json.loads(msg))

    async def close(self, *args, **kwargs):
        self.closed = True


def _create_msg(*, mode: str = "drive", capabilities: list[str] | None = None, drive_consent: bool = True) -> dict:
    return {
        "client": "freefall-windows/0.3",
        "displays": [{"id": 1, "width": 1280, "height": 720, "scale": 1.0}],
        "modes": sorted({"dry-run", mode}),
        "mode": mode,
        "input_backend": "dry-run" if mode == "dry-run" else "win32",
        "capabilities": capabilities if capabilities is not None else ["screen"],
        "drive_consent": drive_consent if mode == "drive" else None,
        "platform": "windows",
    }


def test_reply_cut_on_type_gives_chunking_guidance():
    giant = 'type "<!DOCTYPE html>\\n<html><body>' + ("x" * 120)
    brain, _, backend, _ = _live(giant, max_turns=2)
    brain.provider = CutProvider(script=[giant, 'done "ok"\n'])
    logged = []
    orig_log = brain._log
    brain._log = lambda kind, **kw: (logged.append((kind, kw)), orig_log(kind, **kw))
    asyncio.run(brain.run("write html file"))
    told = brain.provider.calls[1]["messages"][1].content
    assert "cut off at the token limit" in told
    assert "did not run" in told
    assert "short chunks" in told
    assert any(k == "reply_cut" for k, _ in logged)


def test_decide_backs_off_after_http_429():
    calls = 0

    class RateLimitedDecider:
        name = "fake-429"

        async def decide(self, questions, *, text="", images=()):
            nonlocal calls
            calls += 1
            raise RuntimeError("Gemini Decisions answered HTTP 429")

    brain, _, _, _ = _live('done "ok"\n')
    brain.decider = RateLimitedDecider()
    q = [Question("needs_replan", "predicate", "changed?")]

    async def run():
        assert await brain._decide(q, text="t") is None
        assert await brain._decide(q, text="t") is None
        assert await brain._decide(q, text="t") is None

    asyncio.run(run())
    assert calls == 1
    assert brain._decider_429_streak == 1


def test_strip_wake_word_variants():
    assert _strip_wake_word("head roll out", "freefall,skydive") is None
    assert _strip_wake_word("Khetan nahi hai", "freefall,skydive") is None
    assert _strip_wake_word("Hey Freefall open YouTube", "freefall,skydive") == "open YouTube"
    assert _strip_wake_word("ok skydive, play music", "freefall,skydive") == "play music"
    assert _strip_wake_word("फ्रीफॉल यूट्यूब खोलो", "freefall,skydive") == "यूट्यूब खोलो"
    assert _strip_wake_word("hey freefall", "freefall,skydive") is None


def test_session_accepts_ax_elements_in_drive_when_capability_advertised():
    async def run(mode: str, caps: list[str], should_accept: bool):
        ws = _FakeWS()
        s = Session(Config(provider="fake:demo", decider="fake", stt="fake:search", drive_allowed=True), ws)
        create = _create_msg(mode=mode, capabilities=caps, drive_consent=(mode == "drive"))
        create["target_app"] = None
        await s.create(create)
        payload = json.dumps(
            {
                "type": "ax.elements",
                "data": {
                    "table": "t1",
                    "frame_seq": 1,
                    "frame": [1280, 720],
                    "elements": [{"n": 1, "role": "button", "title": "Skip Ad", "x": 100, "y": 100, "w": 80, "h": 30}],
                },
            }
        )
        if should_accept:
            await s.receive(payload)
            assert s._use_elements is True
        else:
            with pytest.raises(ValueError, match="element tables need a client with a target app"):
                await s.receive(payload)
        await s.close()

    asyncio.run(run("drive", ["screen", "ax.elements"], True))
    asyncio.run(run("drive", ["screen"], False))
    asyncio.run(run("background", ["screen", "ax.elements"], False))


def test_session_listen_wake_word_ignores_ambient_and_keeps_stop():
    started: list[str] = []
    stopped = 0

    async def run():
        nonlocal stopped
        ws = _FakeWS()
        cfg = Config(
            provider="fake:demo",
            decider="fake",
            stt="fake:search",
            drive_allowed=True,
            wake_word="freefall,skydive",
        )
        s = Session(cfg, ws)
        await s.create(_create_msg(mode="drive", drive_consent=True))

        async def fake_start(text, **_kw):
            started.append(text)

        async def fake_stop(*_args):
            nonlocal stopped
            stopped += 1

        s.start = fake_start
        s.stop = fake_stop

        await s.listen(b"", transcript="head roll out")
        await s.listen(b"", transcript="Khetan nahi hai")
        assert started == []

        await s.listen(b"", transcript="Hey Skydive open YouTube")
        assert started == ["open YouTube"]

        await s.listen(b"", transcript="stop")
        assert stopped == 1
        await s.close()

    asyncio.run(run())


def test_token_saver_config_and_actionable_elements_filtering(monkeypatch):
    import brain_host
    from freefall.elements import ElementTable

    brain_host.as_brain_host(monkeypatch, "windows")

    tbl = ElementTable(
        table="t1",
        frame_seq=1,
        width=1280,
        height=720,
        elements={
            1: {"n": 1, "role": "button", "title": "Skip Ad", "x": 100, "y": 100, "w": 80, "h": 30},
            2: {"n": 2, "role": "text", "title": "Noise caption", "x": 200, "y": 100, "w": 80, "h": 30},
            3: {"n": 3, "role": "image", "title": "Thumbnail", "x": 300, "y": 100, "w": 80, "h": 30},
            4: {"n": 4, "role": "field", "title": "Search", "x": 400, "y": 100, "w": 180, "h": 30},
        },
    )
    compact = tbl.lines("pixels", limit=60, actionable_only=True)
    assert len(compact) == 2
    assert "Skip Ad" in compact[0] and "Search" in compact[1]
    assert len(tbl.lines("pixels", limit=60, actionable_only=False)) == 4

    async def run():
        ws = _FakeWS()
        cfg = Config(
            provider="fake:demo",
            decider="fake",
            stt="fake:search",
            drive_allowed=True,
            thinking_mode="ultra",
            token_saver=True,
        )
        s = Session(cfg, ws)
        await s.create(_create_msg(mode="drive", drive_consent=True))
        b = s.brain()
        assert b.cfg.frames_per_turn == 1
        assert b.cfg.replan_check is False
        assert b.cfg.actionable_elements_only is True
        assert b.cfg.max_elements_prompt == 60
        assert b.cfg.max_tokens == 600
        await s.close()

    asyncio.run(run())


def test_hinglish_and_media_instant_commands():
    from freefall import instant

    assert instant.match("youtube kholo", platform="windows") == instant.Intent("open", text="youtube")
    assert instant.match("niche scroll karo", platform="windows").dy > 0
    assert instant.match("thoda upar scroll karo", platform="windows").dy < 0
    assert instant.match("mute karo", platform="windows") == instant.Intent("press", keys=("mute",))
    assert instant.match("awaaz badhao", platform="windows") == instant.Intent("press", keys=("volumeup",))
    assert instant.match("awaaz kam karo", platform="windows") == instant.Intent("press", keys=("volumedown",))
    assert instant.match("refresh karo", platform="windows", app="chrome") == instant.Intent(
        "press", keys=("control", "r")
    )
    assert instant.match("youtube par gana chalao", platform="windows") is None

