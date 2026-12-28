"""Unit tests for Freefall v5 upgrades: Art Sandbox, Canvas Fast-Path,
Smart Vision-Last Bypass, Click Loop Breaker, Double-Click Escalation,
Adaptive Turn Budget, and Dual-Brain SmartRouterProvider.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import AsyncIterator, Sequence

import pytest
from PIL import Image

from freefall.art_sandbox import make_artifact, render_art
from freefall.brain.loop import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.commands import Command, parse_line
from freefall.config import Config
from freefall.decide.base import Answer, Question
from freefall.providers import get_provider
from freefall.providers.base import Frame, Message, ProviderError, StreamTiming, ToolSpec
from freefall.providers.smart import SmartRouterProvider, classify_task_complexity
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.tasks import TaskStore


class ScriptedProvider:
    coordinate_space = "pixels"
    supports_images = True

    def __init__(self, replies: list[str], name: str = "fake:scripted") -> None:
        self.replies = list(replies)
        self.name = name
        self.vendor = "fake"
        self.timing = StreamTiming()
        self.seen_images: list[int] = []
        self.seen_messages: list[str] = []
        self.calls = 0

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        self.seen_images.append(len(images))
        self.seen_messages.append("\n".join(m.content for m in messages))
        self.calls += 1
        reply = self.replies.pop(0) if self.replies else 'done "ok"\n'
        self.timing = StreamTiming()
        self.timing.mark_token()
        yield reply
        self.timing.mark_done()


class ErrorProvider:
    coordinate_space = "norm1000"
    supports_images = True

    def __init__(self, msg: str, name: str = "gemini:gemini-helium") -> None:
        self.msg = msg
        self.name = name
        self.vendor = "gemini"
        self.timing = StreamTiming()

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        raise ProviderError(self.msg)
        yield ""  # pragma: no cover


class CountingDecider:
    name = "counting"

    def __init__(self) -> None:
        self.calls = 0

    async def decide(self, questions: list[Question], *, text: str = "", images: Sequence[Frame] = ()):
        self.calls += 1
        return [Answer(name=q.name, score=1) for q in questions]


class FakeExec:
    def __init__(self, ring: FrameRing | None = None, bump_on: set[str] | None = None) -> None:
        self.cmds: list[Command] = []
        self.ring = ring
        self.bump_on = bump_on or set()
        self._seq = 10
        self.killswitch = KillSwitch()

        class _Held:
            def describe(self) -> str:
                return "none"

        self.held = _Held()

    async def execute(self, cmd: Command, frame: Frame):
        from freefall.act.executor import ExecResult

        self.cmds.append(cmd)
        if self.ring is not None and cmd.verb in self.bump_on:
            self._seq += 1
            self.ring.push(Frame(jpeg=frame.jpeg, width=frame.width, height=frame.height, t=frame.t + 1.0, seq=self._seq, changed=True))
        return ExecResult(cmd, events=[], posted_t=frame.t + 0.01)

    def release_all(self):
        return []


def _frame(seq: int = 1, changed: bool = True) -> Frame:
    return Frame(jpeg=b"\xff\xd8\xff\xd9", width=1280, height=720, t=float(seq), seq=seq, changed=changed)


# ---------------------------------------------------------------------------
# 1. Art Sandbox & Artifact Sandbox
# ---------------------------------------------------------------------------


def test_render_art_presets_and_json(tmp_path: Path):
    for spec, exp_kind in [
        ("3d_chessboard", "3d_chessboard"),
        ("solar_system", "solar_system"),
        ('json:{"bg":["#111122","#332244"],"shapes":[{"type":"iso_box","x":300,"y":260,"rx":60,"ry":32,"rz":80,"fill":"#38bdf8"},{"type":"circle","x":120,"y":120,"r":40,"fill":"#f59e0b"}]}', "json_dsl"),
    ]:
        info = render_art(spec, width=640, height=360, out_dir=tmp_path, copy_clipboard=False)
        assert info["kind"] == exp_kind
        out = Path(info["path"])
        assert out.is_file()
        with Image.open(out) as im:
            assert im.size == (640, 360)


def test_render_art_safe_code_and_blocks_unsafe(tmp_path: Path):
    ok = render_art(
        'code:draw.ellipse([100, 100, 300, 300], fill=(245, 158, 11))',
        width=640,
        height=360,
        out_dir=tmp_path,
        copy_clipboard=False,
    )
    assert ok["kind"] == "safe_code"
    assert Path(ok["path"]).is_file()

    for bad in (
        "code:import os\nos.system('echo hi')",
        "code:open('C:/Windows/win.ini').read()",
        "code:x = ().__class__.__bases__",
    ):
        with pytest.raises(ValueError):
            render_art(bad, width=320, height=240, out_dir=tmp_path, copy_clipboard=False)


def test_make_artifact_valid_and_rejects_traversal(tmp_path: Path):
    info = make_artifact("scene.html", "3d_html:Orbit Test", out_dir=tmp_path)
    p = Path(info["path"])
    assert p.is_file()
    html = p.read_text(encoding="utf-8")
    assert "<canvas" in html and "Orbit Test" in html

    with pytest.raises(ValueError):
        make_artifact("../escape.html", "<b>nope</b>", out_dir=tmp_path)
    with pytest.raises(ValueError):
        make_artifact("evil.ps1", "Write-Host hi", out_dir=tmp_path)


def test_parse_new_verbs():
    c1 = parse_line('render_art "3d_chessboard"', width=1280, height=720)
    assert isinstance(c1, Command) and c1.verb == "render_art" and c1.args["spec"] == "3d_chessboard"
    c2 = parse_line('make_artifact "demo.html" "3d_html:Demo"', width=1280, height=720)
    assert isinstance(c2, Command) and c2.verb == "make_artifact" and c2.args["filename"] == "demo.html"


# ---------------------------------------------------------------------------
# 2. Canvas Fast-Path
# ---------------------------------------------------------------------------


def test_canvas_fast_path_skips_decider_only_for_safe_canvas_strokes():
    dec = CountingDecider()
    gate = SafetyGate(decider=dec, mode="mutating", confirmations=True, fast_path=True)
    drag = parse_line("drag 300 300 600 400", width=1280, height=720)
    assert isinstance(drag, Command)

    async def _run():
        v_paint = await gate.assess(drag, _frame(), "Task: Draw a 3D chess board in MS Paint", app="mspaint.exe")
        assert v_paint.action == "allow" and v_paint.fast is True and v_paint.backend == "canvas fast path"
        assert dec.calls == 0

        v_risky_task = await gate.assess(drag, _frame(), "Task: Delete files in Explorer after drawing", app=None)
        assert v_risky_task.fast is False and dec.calls == 1

        v_unknown = await gate.assess(drag, _frame(), "Task: Organize browser tabs", app="chrome.exe")
        assert v_unknown.fast is False and dec.calls == 2

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. Smart Vision-Last Bypass, Loop Breaker, Double-Click Feedback, Adaptive Turns
# ---------------------------------------------------------------------------


class _ManyElements:
    def __init__(self) -> None:
        self.elements = {
            i: {"id": i, "role": "AXButton", "title": f"Btn{i}", "x": i * 20, "y": 10, "w": 18, "h": 18}
            for i in range(1, 20)
        }
        self.table = ""
        self.truncated = False

    def __len__(self) -> int:
        return len(self.elements)

    def lines(self, space: str, limit: int = 150, actionable_only: bool = False) -> list[str]:
        return [f"#{i} button \"Btn{i}\"" for i in range(1, 20)]


class _StaticElements:
    async def wait_for(self, seq: int, w: int, h: int, timeout: float = 0.2):
        return _ManyElements()


def test_vision_last_bypassed_for_canvas_tasks():
    ring = FrameRing()
    ring.push(_frame(1))
    prov = ScriptedProvider(['wait 10\n', 'done "checked"\n'])
    exec_ = FakeExec(ring)
    brain = Brain(
        provider=prov,
        decider=None,
        ring=ring,
        executor=exec_,
        clock=SessionClock(),
        tasks=TaskStore(),
        gate=SafetyGate(mode="off"),
        elements=_StaticElements(),
        config=BrainConfig(dry_run=False, vision_last=True, max_turns=3, verify_done=False, early_done_threshold=None),
    )
    res = asyncio.run(brain.run("Draw a 3D chess board in MS Paint"))
    assert res.error is None, res.error
    assert prov.seen_images[0] == 1
    assert prov.seen_images[1] == 1  # NOT skipped despite 19 UIA elements!


def test_intra_turn_click_loop_breaker():
    ring = FrameRing()
    ring.push(_frame(1))
    burst = "".join(["click 537 78\n"] * 12) + 'done "ok"\n'
    prov = ScriptedProvider([burst])
    exec_ = FakeExec(ring)
    brain = Brain(
        provider=prov,
        decider=None,
        ring=ring,
        executor=exec_,
        clock=SessionClock(),
        tasks=TaskStore(),
        gate=SafetyGate(mode="off"),
        config=BrainConfig(dry_run=False, max_turns=2, verify_done=False, early_done_threshold=None),
    )
    asyncio.run(brain.run("Click the toolbar button"))
    clicks = [c for c in exec_.cmds if c.verb == "click"]
    assert len(clicks) == 2
    assert any("Blocked repeated clicks" in m for m in prov.seen_messages)


def test_double_click_escalation_feedback_on_no_change_click():
    ring = FrameRing()
    ring.push(_frame(1))
    prov = ScriptedProvider(['click 120 200\n', 'done "ok"\n'])
    exec_ = FakeExec(ring, bump_on=set())
    brain = Brain(
        provider=prov,
        decider=None,
        ring=ring,
        executor=exec_,
        clock=SessionClock(),
        tasks=TaskStore(),
        gate=SafetyGate(mode="off"),
        config=BrainConfig(dry_run=False, max_turns=2, app_response_timeout_s=0.05, verify_done=False, early_done_threshold=None),
    )
    asyncio.run(brain.run("Open the folder icon on desktop"))
    assert any("double X Y" in m for m in prov.seen_messages)


def test_adaptive_turn_budget_extends_on_progress():
    ring = FrameRing()
    ring.push(_frame(1))
    prov = ScriptedProvider(
        [
            'click 100 100\n',
            'click 200 200\n',
            'done "finished on extended turn"\n',
        ]
    )
    exec_ = FakeExec(ring, bump_on={"click"})
    brain = Brain(
        provider=prov,
        decider=None,
        ring=ring,
        executor=exec_,
        clock=SessionClock(),
        tasks=TaskStore(),
        gate=SafetyGate(mode="off"),
        config=BrainConfig(
            dry_run=False,
            max_turns=2,
            adaptive_turns=True,
            adaptive_max_turns=8,
            app_response_timeout_s=0.05,
            verify_done=False,
            early_done_threshold=None,
        ),
    )
    res = asyncio.run(brain.run("Multi step workflow"))
    assert res.status == "done" and res.turns == 3


# ---------------------------------------------------------------------------
# 4. Dual-Brain SmartRouterProvider
# ---------------------------------------------------------------------------


def test_smart_router_classification_and_transient_failover(monkeypatch):
    assert classify_task_complexity("Click Chrome") == "fast"
    assert classify_task_complexity("Draw a 3D chess board in MS Paint") == "deep"
    assert classify_task_complexity("Open Notepad and then write a story in Hindi") == "deep"

    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key")
    built = get_provider("smart:gemini", Config())
    assert isinstance(built, SmartRouterProvider)
    assert built.select_for_task("Click YouTube search") == "fast"
    assert built.name == "gemini:gemini-3.5-flash-lite"
    assert built.select_for_task("Draw a 3D chess board in Paint") == "deep"
    assert built.name == "gemini:gemini-helium"

    # Failover from deep 429 -> fast seamlessly within the same turn
    deep_err = ErrorProvider("HTTP 429 RESOURCE_EXHAUSTED quota exceeded")
    fast_ok = ScriptedProvider(['click 640 360\n'], name="gemini:gemini-3.5-flash-lite")
    router = SmartRouterProvider(deep=deep_err, fast=fast_ok)
    router.select_for_task("Draw a 3D chess board")

    async def _run():
        out = "".join([ch async for ch in router.stream([Message("user", "go")])])
        assert "click 640 360" in out
        assert router.mode == "fast"

    asyncio.run(_run())
