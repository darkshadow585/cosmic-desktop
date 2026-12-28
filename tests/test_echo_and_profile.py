"""Tests for Live Duplex echo suppression, smarter prompt/profile injection, and UserProfile."""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall.app_notes import AppNotes
from freefall.fastlane import execute_fastlane, match_fastlane
from freefall.live.agent import LiveAgent
from freefall.user_profile import UserProfile


def _pcm(amp: int, ms: int = 100, rate: int = 24_000) -> bytes:
    n = int(rate * ms / 1000)
    return struct.pack(f"<{n}h", *([amp] * n))


def test_user_profile_classification_secrets_and_forget(tmp_path: Path) -> None:
    prof = UserProfile.in_data_dir(tmp_path)
    assert prof.is_empty()
    assert prof.prompt_block() == ""

    assert "Kuldeep" in prof.remember("Mera naam Kuldeep hai")
    assert "Developer" in prof.remember("I am a Developer")
    assert "Hinglish" in prof.remember("Speak in Hinglish")
    assert "preference" in prof.remember("I prefer short answers").lower()
    assert "note" in prof.remember("My laptop has an i5 CPU").lower()

    with pytest.raises(ValueError):
        prof.remember("my password is secret123")
    with pytest.raises(ValueError):
        prof.remember("OPENROUTER_API_KEY=sk-1234567890abcdef")

    block = prof.prompt_block()
    assert "Name: Kuldeep" in block
    assert "Role: Developer" in block
    assert "Language: Hinglish" in block
    assert "I prefer short answers" in block
    assert "My laptop has an i5 CPU" in block

    assert prof.forget("short answers") == 1
    assert "short answers" not in prof.summary_markdown()
    assert prof.forget("kuldeep") == 1
    assert prof.load()["name"] == ""


def test_fastlane_profile_intents_hinglish_and_english(tmp_path: Path) -> None:
    cfg = SimpleNamespace(data_dir=str(tmp_path))

    r1 = match_fastlane("Mera naam Kuldeep hai")
    assert r1 is not None and r1.kind == "profile_remember"
    out1 = asyncio.run(execute_fastlane(r1, cfg))
    assert "Kuldeep" in out1 and "0 vision tokens" in out1

    r2 = match_fastlane("Remember that I prefer concise Hinglish replies")
    assert r2 is not None and r2.kind == "profile_remember"
    asyncio.run(execute_fastlane(r2, cfg))

    r3 = match_fastlane("mere baare mein kya yaad hai")
    assert r3 is not None and r3.kind == "profile_show"
    out3 = asyncio.run(execute_fastlane(r3, cfg))
    assert "Kuldeep" in out3 and "Hinglish" in out3

    r4 = match_fastlane("forget my Hinglish")
    assert r4 is not None and r4.kind == "profile_forget"
    out4 = asyncio.run(execute_fastlane(r4, cfg))
    assert "Forgot 1" in out4


def test_live_agent_prompt_includes_profile_memory_notes_and_history(tmp_path: Path) -> None:
    UserProfile.in_data_dir(tmp_path).remember("My name is Kuldeep")
    AppNotes.in_data_dir(tmp_path).add("Chrome", "Use Kuldeep profile")

    session = SimpleNamespace(
        cfg=SimpleNamespace(data_dir=str(tmp_path)),
        memory="Currently working on Freefall",
        history=[("open youtube", "done", True)],
        clock=SimpleNamespace(now=lambda: 10.0),
    )
    agent = LiveAgent(session, SimpleNamespace(), SimpleNamespace(), SimpleNamespace(), speak=True)
    prompt = agent._system_prompt()
    assert "Name: Kuldeep" in prompt
    assert "Currently working on Freefall" in prompt
    assert "Use Kuldeep profile" in prompt
    assert "open youtube -> done" in prompt

    res_rem = asyncio.run(agent.tool_task("remember", "I like dark UI"))
    assert res_rem["ok"] is True
    res_bad = asyncio.run(agent.tool_task("remember", "my otp is 998877"))
    assert res_bad["ok"] is False
    res_prof = asyncio.run(agent.tool_task("profile"))
    assert "I like dark UI" in res_prof["profile"]["preferences"]
    res_del = asyncio.run(agent.tool_task("forget", "dark UI"))
    assert res_del == {"ok": True, "removed": 1}


def test_live_agent_audio_drops_speaker_echo_backstop() -> None:
    async def run():
        now = [10.0]
        sent: list[bytes] = []

        async def fake_send_audio(pcm: bytes, rate: int) -> None:
            sent.append(pcm)

        backend = SimpleNamespace(send_audio=AsyncMock(side_effect=fake_send_audio))
        session = SimpleNamespace(cfg=SimpleNamespace(), clock=SimpleNamespace(now=lambda: now[0]))
        agent = LiveAgent(session, backend, SimpleNamespace(), SimpleNamespace(), speak=True)
        agent.playing_until = 10.5

        task = asyncio.create_task(agent._audio())
        # Low-energy speaker echo while speaking -> dropped.
        agent.feed_audio(_pcm(2500))
        # High-energy user barge-in while speaking -> forwarded.
        agent.feed_audio(_pcm(12000))
        await asyncio.sleep(0.05)
        assert len(sent) == 1

        # Once playback tail (0.25s) finishes, normal speech forwards again.
        now[0] = 10.9
        agent.feed_audio(_pcm(2500))
        agent.feed_audio(None)
        await task
        assert len(sent) == 2

    asyncio.run(run())


def test_live_agent_emits_telemetry_events() -> None:
    async def run():
        events: list[tuple[str, dict]] = []

        class _FakeTel:
            def event(self, kind: str, **fields) -> None:
                events.append((kind, fields))

        class _EmptyBackend:
            name = "fake:live"
            model = "fake"
            max_fps = 1.0
            audio_rate = 16000
            prefers_crops = False

            async def connect(self, system, tools):
                pass

            async def send_audio(self, pcm, rate):
                pass

            async def send_frame(self, frame, note=""):
                return False

            async def send_text(self, text):
                pass

            async def send_tool_result(self, call_id, name, result):
                pass

            def events(self):
                async def _gen():
                    if False:
                        yield None

                return _gen()

            async def close(self):
                pass

        async def _wait_cancelled(*args, **kwargs):
            await asyncio.sleep(10)

        session = SimpleNamespace(
            cfg=SimpleNamespace(),
            clock=SimpleNamespace(now=lambda: 10.0),
            telemetry=_FakeTel(),
            ring=SimpleNamespace(wait_for=_wait_cancelled, newest=lambda: None),
            emit=AsyncMock(),
            live=None,
        )
        agent = LiveAgent(session, _EmptyBackend(), SimpleNamespace(stats={}), SimpleNamespace(), speak=True)
        await agent.start()
        from freefall.live.base import LiveEvent

        agent.agent_text = "Hello"
        await agent._on_event(LiveEvent(kind="turn_complete"))
        await agent._on_event(LiveEvent(kind="interrupted"))
        await agent.close()

        kinds = [k for k, _ in events]
        assert "live_start" in kinds
        assert "live_turn" in kinds
        assert "live_interrupted" in kinds
        assert "live_stop" in kinds

    asyncio.run(run())


def test_live_agent_mid_speech_prewarm_and_dedupe():
    from contextlib import contextmanager
    from freefall.commands import Command
    from freefall.live.agent import LiveAgent
    from freefall.live.base import LiveEvent
    from freefall.prewarm import PreWarmState, extract_prewarm_target

    t = extract_prewarm_target("चैट जीपीटी पे जाओ")
    assert t is not None and t.target == "https://chatgpt.com"

    async def run():
        prewarm_calls: list[tuple[str, str]] = []
        pw = PreWarmState()

        @contextmanager
        def _live_turn():
            yield True

        async def _fake_execute_prewarm(target, *, source: str, brain=None):
            prewarm_calls.append((target.target, source))
            cmd = Command("cdp_navigate", {"url": target.target}, f'cdp_navigate "{target.target}"')
            pw.mark(target, cmd=cmd)
            return cmd

        session = SimpleNamespace(
            cfg=SimpleNamespace(prewarm=True, data_dir=None),
            mode="drive",
            prewarm=pw,
            turn_busy=lambda: False,
            stopping=False,
            guard_tripped=lambda: False,
            state={},
            clock=SimpleNamespace(now=lambda: 12.0),
            ring=SimpleNamespace(newest=lambda: None),
            emit=AsyncMock(),
            live_turn=_live_turn,
            live_act=AsyncMock(return_value=['type "hi" (ok)']),
            _execute_prewarm=_fake_execute_prewarm,
        )
        agent = LiveAgent(session, SimpleNamespace(name="fake", model="fake"), SimpleNamespace(stats={}), SimpleNamespace())

        await agent._on_event(
            LiveEvent(kind="transcript_in", text="एक काम करो ChatGPT पे जाओ, यहां पर ये मैसेज करो", final=False)
        )
        await asyncio.sleep(0.02)
        assert prewarm_calls == [("https://chatgpt.com", "live_speech")]

        await agent._on_event(
            LiveEvent(kind="transcript_in", text=" और इमेज बन जाए तो डाउनलोड करके सेव कर देना", final=False)
        )
        await asyncio.sleep(0.02)
        assert prewarm_calls == [("https://chatgpt.com", "live_speech")]

        res = await agent.tool_act(['cdp_navigate "https://chatgpt.com"', 'open "ChatGPT"', 'type "hi"'])
        assert res["ok"] is True
        assert session.live_act.await_count == 1
        assert session.live_act.await_args.args == (['type "hi"'],)
        assert res["done"][0].endswith("(ok: already pre-warmed)")
        assert res["done"][1].endswith("(ok: already pre-warmed)")
        assert res["done"][2] == 'type "hi" (ok)'

    asyncio.run(run())
