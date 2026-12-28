"""Tests for the i5 performance, privacy, local-verifier, and workflow-distiller upgrades."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import AsyncIterator, Sequence

from freefall.brain.loop import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.commands import Command
from freefall.decide.base import Answer, Question
from freefall.distiller import WorkflowDistiller, builtin_intent_hint, intent_signature
from freefall.providers.base import Frame, Message, StreamTiming, ToolSpec
from freefall.redact import MARK, redact
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.tasks import TaskStore


def test_distiller_records_winning_verbs_and_never_stores_secrets(tmp_path: Path):
    path = tmp_path / "workflow_hints.json"
    d = WorkflowDistiller(path)
    assert intent_signature("Please draw a 3D sunset in Paint") == "draw 3d sunset paint"
    assert "render_art" in (builtin_intent_hint("mspaint.exe", "draw chessboard") or "")
    assert "second CDP browser" in (builtin_intent_hint("chrome.exe", "open youtube") or "")
    assert "cdp_" in (builtin_intent_hint("chrome.exe", "open youtube", cdp_connected=True) or "")
    assert "double" in (builtin_intent_hint("explorer.exe", "open desktop icon") or "")

    d.record_success("Draw a 3D chessboard in Paint", "mspaint.exe", ["open", "render_art", "sk-bad123", "123 456"])
    hint = d.hint_for("Draw a 3D chessboard in Paint", "mspaint.exe")
    assert hint is not None
    assert "1x succeeded" in hint
    assert "render_art" in hint
    assert "sk-bad123" not in hint
    assert "123 456" not in hint

    reloaded = WorkflowDistiller(path)
    reloaded.record_success("Draw a 3D chessboard in Paint", "mspaint.exe", ["open", "render_art"])
    assert "2x succeeded" in (reloaded.hint_for("Draw a 3D chessboard in Paint", "mspaint.exe") or "")


def test_redact_masks_github_aws_and_luhn_cards_but_keeps_non_luhn():
    gh_pat = "ghp_" + "A1b2C3d4E5" * 4
    gh_fine = "github_pat_" + "z9Y8x7W6" * 4
    aws_key = "AKIA" + "IOSFODNN7EXAMPLE"
    visa_valid = "4532 0151 1283 0366"
    order_id = "1234 5678 9012 3456"

    sample = f"token={gh_pat} fine={gh_fine} aws={aws_key} card={visa_valid} order={order_id}"
    out = redact(sample)
    assert gh_pat not in out
    assert gh_fine not in out
    assert aws_key not in out
    assert "4532" not in out
    assert "0366" not in out
    assert MARK in out
    assert order_id in out


class _ScriptedProvider:
    coordinate_space = "pixels"
    supports_images = True
    name = "fake:render-then-done"
    vendor = "fake"

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.timing = StreamTiming()

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        reply = self.replies.pop(0) if self.replies else 'done "ok"\n'
        self.timing = StreamTiming()
        self.timing.mark_token()
        yield reply
        self.timing.mark_done()


class _ExplodingDecider:
    name = "exploding"

    def __init__(self) -> None:
        self.calls = 0

    async def decide(self, questions: list[Question], *, text: str = "", images: Sequence[Frame] = ()):
        self.calls += 1
        raise AssertionError("Decision 2 cloud call should have been skipped by local_verifier")
        return [Answer(name=q.name, score=1) for q in questions]  # pragma: no cover


class _FakeExec:
    def __init__(self) -> None:
        self.cmds: list[Command] = []
        self.killswitch = KillSwitch()

        class _Held:
            def describe(self) -> str:
                return "none"

        self.held = _Held()

    async def execute(self, cmd: Command, frame: Frame):
        from freefall.act.executor import ExecResult

        self.cmds.append(cmd)
        return ExecResult(cmd, events=[], posted_t=frame.t + 0.01)

    def release_all(self):
        return []


def test_local_verifier_skips_cloud_decider_after_render_art(monkeypatch, tmp_path: Path):
    import freefall.art_sandbox as art_mod

    fake_png = tmp_path / "chess.png"
    fake_png.write_bytes(b"PNG")
    monkeypatch.setattr(
        art_mod,
        "render_art",
        lambda spec, **kw: {"kind": "chessboard", "path": str(fake_png), "clipboard": True},
    )

    ring = FrameRing()
    ring.push(Frame(jpeg=b"\xff\xd8\xff\xd9", width=1280, height=720, t=1.0, seq=1, changed=True))
    provider = _ScriptedProvider(['say "Making art"\nrender_art "chessboard"\n', 'say "Done"\ndone "Rendered chessboard"\n'])
    decider = _ExplodingDecider()
    exec_ = _FakeExec()
    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=exec_,
        clock=SessionClock(),
        tasks=TaskStore(),
        gate=SafetyGate(mode="off"),
        config=BrainConfig(verify_done=True, dry_run=False, max_turns=4, platform="windows", early_done_threshold=None),
    )

    result = asyncio.run(brain.run("Draw a 3D chessboard in Paint"))
    assert result.status == "done", result.error
    assert result.verified_p == 1.0
    assert decider.calls == 0
    assert "render_art" in brain._run_verbs
    assert any(c.verb == "press" for c in exec_.cmds)
