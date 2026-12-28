"""Tests for Level 2 upgrades:
1. Safe previewed local file organizer + undo manifest (`file_ops.py`)
2. Alternating navigation/path stuck-loop breaker (`loop.py`)
3. 0 ms local risk fast-allow for harmless Windows navigation (`gate.py`)
4. End-to-end Session preview + confirm + undo flow (`session.py`)
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import brain_host

from freefall.brain.loop import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.commands import parse_line
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.file_ops import (
    build_organize_plan,
    execute_organize_plan,
    match_file_op,
    peek_undo_count,
    undo_last_organize,
)
from freefall.providers.base import Frame, Message, StreamTiming, ToolSpec
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.server.session import HEADER, Session
from freefall.tasks import TaskStore
from test_protocol_spec import client_says, errors, jpeg


def test_file_ops_skips_shortcuts_and_exe_never_overwrites_and_undoes(tmp_path: Path):
    home = tmp_path / "home"
    desktop = home / "Desktop"
    downloads = home / "Downloads"
    data_dir = tmp_path / "data"
    desktop.mkdir(parents=True)
    downloads.mkdir(parents=True)

    (desktop / "photo.png").write_bytes(b"png1")
    (desktop / "Images").mkdir()
    (desktop / "Images" / "photo.png").write_bytes(b"existing")
    (desktop / "report.pdf").write_bytes(b"pdf")
    (desktop / "Chrome.lnk").write_bytes(b"shortcut")
    (desktop / "setup.exe").write_bytes(b"exe")
    (desktop / "desktop.ini").write_bytes(b"ini")

    intent = match_file_op("Organize files on the desktop and in standard folders according to their file type.")
    assert intent is not None and intent.kind == "organize"
    assert "Desktop" in intent.folders and "Downloads" in intent.folders
    assert match_file_op("don't organize desktop files") is None
    assert match_file_op("delete desktop files") is None
    assert match_file_op("undo organize").kind == "undo_organize"

    plan = build_organize_plan(("Desktop",), home=home)
    assert len(plan.moves) == 2
    assert plan.skipped == 3  # .lnk, .exe, .ini
    assert plan.counts_by_category == {"Images": 1, "PDFs": 1}
    assert not (desktop / "Images" / "photo_1.png").exists()

    moved, errs = execute_organize_plan(plan, data_dir=data_dir)
    assert moved == 2 and errs == []
    assert (desktop / "Images" / "photo.png").read_bytes() == b"existing"
    assert (desktop / "Images" / "photo_1.png").read_bytes() == b"png1"
    assert (desktop / "PDFs" / "report.pdf").read_bytes() == b"pdf"
    assert (desktop / "Chrome.lnk").is_file()
    assert (desktop / "setup.exe").is_file()
    assert peek_undo_count(data_dir) == 2

    reverted, uerrs = undo_last_organize(data_dir, home=home)
    assert reverted == 2 and uerrs == []
    assert (desktop / "photo.png").read_bytes() == b"png1"
    assert (desktop / "report.pdf").read_bytes() == b"pdf"
    assert peek_undo_count(data_dir) == 0


def test_nav_fast_allow_skips_cloud_decider_only_for_safe_windows_nav(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "windows")
    decider = FakeDecider({"risk": 0.03})
    gate = SafetyGate(decider, platform="windows", fast_path=True, mode="mutating")

    async def run():
        for safe_line in (
            'open "File Explorer"',
            'open "Notepad"',
            'open "Desktop"',
            'type "C:\\\\Users\\\\kuldeep\\\\Desktop"',
        ):
            cmd = parse_line(safe_line)
            v = await gate.assess(cmd, app="explorer.exe")
            assert v.action == "allow" and v.fast is True and v.backend == "nav fast path", (safe_line, v)
        assert decider.calls == []  # 0 ms, zero Decision 2 calls!

        # Unsafe/arbitrary targets MUST still hit rule_check or decider.
        unsafe_shell = parse_line('type "C:\\\\Users\\\\kuldeep\\\\Desktop; del /s /q C:\\\\"')
        assert (await gate.assess(unsafe_shell, app="explorer.exe")).action == "deny"

        arbitrary_click = parse_line("click 300 400")
        await gate.assess(arbitrary_click, app="explorer.exe")
        assert len(decider.calls) == 1

        # cdp_navigate still goes through decider (contract preserved).
        cdp_nav = parse_line('cdp_navigate "https://example.com"')
        await gate.assess(cdp_nav, app="chrome.exe")
        assert len(decider.calls) == 2

    asyncio.run(run())


class _AltLoopProvider:
    coordinate_space = "pixels"
    supports_images = True
    name = "fake:alt-loop"
    vendor = "fake"

    def __init__(self) -> None:
        self.calls = 0
        self.timing = StreamTiming()

    async def stream(self, messages: list[Message], *, images=(), tools=(), max_tokens: int = 800):
        self.calls += 1
        self.timing = StreamTiming()
        self.timing.mark_token()
        # Alternate `escape` prefix just like the real 5:12 PM 19-turn failure!
        if self.calls % 2 == 0:
            yield 'press escape\npress ctrl+l\ntype "C:\\\\Users\\\\kuldeep\\\\Desktop"\npress return\n'
        else:
            yield 'press ctrl+l\ntype "C:\\\\Users\\\\kuldeep\\\\Desktop"\npress return\n'
        self.timing.mark_done()


class _TwitchingExec:
    def __init__(self, ring: FrameRing) -> None:
        self.ring = ring
        self.seq = 1
        self.killswitch = KillSwitch()

        class _Held:
            def describe(self) -> str:
                return "none"

        self.held = _Held()

    async def execute(self, cmd, frame):
        from freefall.act.executor import ExecResult

        self.seq += 1
        # Simulate slight Explorer cursor/repaint twitch so `moved` is True every turn!
        self.ring.push(Frame(jpeg=b"\xff\xd8\xff\xd9", width=1280, height=720, t=float(self.seq), seq=self.seq, changed=True))
        return ExecResult(cmd, events=[], posted_t=frame.t + 0.01)

    def release_all(self):
        return []


def test_alternating_nav_loop_breaker_stops_at_turn_3():
    ring = FrameRing()
    ring.push(Frame(jpeg=b"\xff\xd8\xff\xd9", width=1280, height=720, t=1.0, seq=1, changed=True))
    prov = _AltLoopProvider()
    brain = Brain(
        provider=prov,
        decider=None,
        ring=ring,
        executor=_TwitchingExec(ring),
        clock=SessionClock(),
        tasks=TaskStore(),
        gate=SafetyGate(mode="off"),
        config=BrainConfig(dry_run=False, max_turns=12, verify_done=False, early_done_threshold=None),
    )
    res = asyncio.run(brain.run("Organize files on Desktop"))
    assert res.status == "stuck"
    assert "alternating stuck loop" in (res.error or "")
    assert prov.calls == 3


class _FileOpApp:
    def __init__(self, tmp_path: Path, approve: bool):
        self.events: list[dict] = []
        self.sent: list[dict] = []
        self.confirms: list[dict] = []
        self.approve = approve
        self.session = Session(
            Config(
                provider="smart:gemini",
                decider="fake",
                data_dir=str(tmp_path / "data"),
                log_sessions=False,
                drive_allowed=True,
            ),
            self,
        )
        self.session.owner = True

    async def receive(self, kind: str, **data):
        await client_says(self.session, kind, self.sent, **data)

    async def send(self, message: str):
        event = json.loads(message)
        self.events.append(event)
        assert not errors(event), f"protocol violation: {errors(event)}"
        if event["type"] == "confirm.request":
            self.confirms.append(event["data"])
            await self.receive("confirm.reply", confirm_id=event["data"]["confirm_id"], approved=self.approve)


def test_session_file_op_previews_and_requires_confirmation(tmp_path: Path, monkeypatch):
    brain_host.as_brain_host(monkeypatch, "windows")
    fake_home = tmp_path / "home"
    desktop = fake_home / "Desktop"
    desktop.mkdir(parents=True)
    (desktop / "pic.jpg").write_bytes(b"jpg")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    async def run():
        # Declining confirmation leaves all files untouched.
        app_no = _FileOpApp(tmp_path / "no", approve=False)
        try:
            await app_no.session.create(
                dict(mode="drive", modes=["dry-run", "drive"], drive_consent=True, platform="windows", capabilities=["screen"])
            )
            await app_no.receive("input.text.append", text="organize desktop files")
            await asyncio.wait_for(app_no.session.job, timeout=4)
            assert len(app_no.confirms) == 1
            assert (desktop / "pic.jpg").is_file()
        finally:
            await app_no.session.close()

        # Approving moves cleanly in 0 LLM turns.
        app_yes = _FileOpApp(tmp_path / "yes", approve=True)
        try:
            await app_yes.session.create(
                dict(mode="drive", modes=["dry-run", "drive"], drive_consent=True, platform="windows", capabilities=["screen"])
            )
            await app_yes.receive("input.text.append", text="organize desktop files")
            await asyncio.wait_for(app_yes.session.job, timeout=4)
            assert len(app_yes.confirms) == 1
            assert (desktop / "Images" / "pic.jpg").is_file()
        finally:
            await app_yes.session.close()

    asyncio.run(run())
