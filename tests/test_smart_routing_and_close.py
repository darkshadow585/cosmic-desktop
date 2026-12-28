"""Tests for Smart Browser/CDP Routing, Partial-Speech Noise Filter, and Safe Explicit Close."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import brain_host
import pytest

from freefall.commands import Command, parse_line
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.prewarm import PreWarmState, PreWarmTarget, extract_prewarm_target
from freefall.providers.fake import FakeProvider
from freefall.routing import (
    ForegroundInfo,
    classify_close_request,
    close_target_matches,
    has_unsaved_indicator,
    is_safe_explicit_close,
    should_use_cdp,
)
from freefall.server.dispatch import WireGate
from freefall.server.session import HEADER, Session
from test_protocol_spec import client_says, errors, jpeg


class _FakeCdp:
    def __init__(self, *, connected: bool = False, auto_launch: bool = True, fg: bool = True, pages=None):
        self.connected = connected
        self.auto_launch = auto_launch
        self.include_default_profiles = False
        self._fg = fg
        self.pages = list(pages or [])
        self.navigated: list[str] = []
        self.closed: list[str] = []
        self.browser_pid = 2222

    def is_foreground_browser(self, *, foreground_pid: int | None = None) -> bool:
        return self._fg if foreground_pid is None else (foreground_pid == self.browser_pid)

    async def connect(self):
        return self.connected

    async def list_pages(self):
        return list(self.pages)

    async def dom_snapshot(self, limit=25):
        return []

    async def navigate(self, url: str, **kwargs):
        self.navigated.append(url)
        return {"ok": True, "url": url}

    async def close_page(self, target_id: str):
        self.closed.append(target_id)
        self.pages = [p for p in self.pages if p.get("targetId") != target_id]
        return True

    async def close(self):
        pass


class _TestApp:
    def __init__(self, tmp_path: Path, *, cdp=None, confirmations: bool = False, fg: ForegroundInfo | None = None):
        self.events: list[dict] = []
        self.sent: list[dict] = []
        self.commands: list[dict] = []
        self.confirms: list[dict] = []
        self.confirmations = confirmations
        self.session = Session(
            Config(
                provider="gemini:gemini-2.5-flash",
                decider="fake",
                data_dir=str(tmp_path),
                runs_dir=str(tmp_path / "logs"),
                log_sessions=False,
                app_response_timeout_s=0.1,
                prewarm=True,
                cdp_bridge=cdp is not None,
                drive_allowed=True,
            ),
            self,
        )
        self.session.cdp = cdp
        self.session._read_fg = lambda: fg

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
            self.confirms.append(data)
            await self.receive("confirm.reply", confirm_id=data["confirm_id"], approved=False)

    def frame(self):
        seq = self.session.ring.seq + 1
        self.session.clock.t0_mono -= 0.05
        self.session.media(HEADER.pack(1, 0.1, seq) + jpeg())

    async def create(self, mode: str = "drive"):
        if not self.confirmations:
            self.session.owner = True
        await self.session.create(
            dict(
                mode=mode,
                modes=["dry-run", "drive", "background", "guide"],
                drive_consent=(mode == "drive"),
                confirmations=self.confirmations,
                platform="windows",
                capabilities=["screen"],
            )
        )
        self.frame()


def test_should_use_cdp_prevents_double_browser():
    # Disconnected CDP in Drive mode must NOT auto-launch a second Chrome for normal web tasks.
    disc = _FakeCdp(connected=False, auto_launch=True)
    assert should_use_cdp(disc, "youtube par gaana chala do", mode="drive") is False
    assert should_use_cdp(disc, "open chatgpt", mode="drive", frontmost_app="chrome") is False
    # Explicit CDP / ad-free / background mode DO opt in.
    assert should_use_cdp(disc, "ad-free youtube chalao", mode="drive") is True
    assert should_use_cdp(disc, "cdp mein chatgpt kholo", mode="drive") is True
    assert should_use_cdp(disc, "open youtube", mode="background") is True

    # Connected CDP in background while user sits in personal Chrome (PID 1111 != 2222) stays in personal Chrome.
    conn = _FakeCdp(connected=True, auto_launch=True, fg=False)
    assert should_use_cdp(conn, "youtube kholo", mode="drive", frontmost_app="chrome", foreground_pid=1111) is False
    # When CDP browser itself is foreground (PID 2222), use CDP.
    assert should_use_cdp(conn, "youtube kholo", mode="drive", frontmost_app="chrome", foreground_pid=2222) is True
    # Right after pre-warming personal Chrome, never launch CDP too.
    assert should_use_cdp(conn, "chatgpt kholo", mode="drive", personal_browser_warmed=True) is False


def test_prewarm_rejects_casual_speech_and_bare_browser_partial():
    # Bare prepositions ("terminal mein", "chrome mein") with no action verb must NOT launch apps.
    assert extract_prewarm_target("mere terminal mein error aa raha hai") is None
    assert extract_prewarm_target("chrome mein thoda slow lag raha hai") is None
    assert extract_prewarm_target("youtube par koi dikkat hai") is None
    # Mid-speech partial mode skips bare Chrome/Edge so "Chrome... ChatGPT" never opens two browsers.
    assert extract_prewarm_target("open chrome", allow_generic_browser_app=False) is None
    assert extract_prewarm_target("open chrome and chatgpt", allow_generic_browser_app=False).target == "https://chatgpt.com"
    assert extract_prewarm_target("open chrome", allow_generic_browser_app=True).target == "Chrome"
    # PreWarmState tracks recently warmed personal browser.
    pw = PreWarmState()
    pw.mark(PreWarmTarget("app", "Chrome", "Chrome", app_names=("chrome",)))
    assert pw.personal_browser_warmed() is True


def test_close_classification_unsaved_guard_and_target_match():
    assert classify_close_request("close notepad").kind == "app"
    assert classify_close_request("Notepad band karo").target == "notepad"
    assert classify_close_request("tab band karo").kind == "tab"
    assert classify_close_request("youtube band karo").target == "youtube"
    assert classify_close_request("don't close chrome") is None
    assert classify_close_request("chrome mat band karo") is None
    assert classify_close_request("delete account and close") is None

    # Unsaved markers protect work in editors and titled windows.
    assert has_unsaved_indicator("notepad", "*notes.txt - Notepad") is True
    assert has_unsaved_indicator("mspaint", "Untitled - Paint") is True
    assert has_unsaved_indicator("code", "● main.py - Visual Studio Code") is True
    assert has_unsaved_indicator("notepad", "notes.txt - Notepad") is False
    assert has_unsaved_indicator("chrome", "Untitled - Google Chrome") is False

    # Safe explicit close rejects wrong app, logout combo, unsaved files, and unasked closes.
    ok, _ = is_safe_explicit_close("notepad band karo", {"option", "f4"}, exe="notepad", title="notes.txt - Notepad")
    assert ok is True
    ok_wrong, _ = is_safe_explicit_close("notepad band karo", {"option", "f4"}, exe="chrome", title="Google - Chrome")
    assert ok_wrong is False
    ok_dirty, _ = is_safe_explicit_close("notepad band karo", {"option", "f4"}, exe="notepad", title="*notes.txt - Notepad")
    assert ok_dirty is False
    ok_logout, _ = is_safe_explicit_close("close chrome", {"control", "shift", "q"}, exe="chrome", title="Google")
    assert ok_logout is False
    ok_unasked, _ = is_safe_explicit_close("open google", {"option", "f4"}, exe="chrome", title="Google")
    assert ok_unasked is False
    # Never auto-close Freefall itself via generic "band karo".
    assert close_target_matches(classify_close_request("band karo"), "freefall-ui", "Freefall") is False


def test_instant_open_uses_single_browser_and_explicit_close_skips_popup_when_safe(tmp_path, monkeypatch):
    brain_host.as_brain_host(monkeypatch, "windows")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: FakeDecider({"risk": 0, "step_done": 1.0}))
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: FakeProvider(script=['done "ok"\n']))

    async def run():
        # 1. Disconnected CDP + "open youtube" -> normal `open`, zero cdp_navigate!
        cdp_disc = _FakeCdp(connected=False, auto_launch=True)
        app = _TestApp(tmp_path / "open", cdp=cdp_disc, confirmations=False, fg=ForegroundInfo(1111, "explorer", ""))
        try:
            await app.create("drive")
            await app.receive("input.text.append", text="open youtube")
            await asyncio.wait_for(app.session.job, timeout=4)
            assert cdp_disc.navigated == []
            assert [c["line"] for c in app.commands] == ['open "youtube"']
        finally:
            await app.session.close()

        # 2. Explicit "notepad band karo" with clean Notepad + confirmations=False -> instant Alt+F4, NO Allow popup!
        app2 = _TestApp(tmp_path / "close_clean", confirmations=False, fg=ForegroundInfo(3333, "notepad", "notes.txt - Notepad"))
        try:
            await app2.create("drive")
            await app2.receive("input.text.append", text="notepad band karo")
            await asyncio.wait_for(app2.session.job, timeout=4)
            assert app2.confirms == []
            assert [c["line"] for c in app2.commands] == ["press alt+f4"]
        finally:
            await app2.session.close()

        # 3. Unsaved "*notes.txt - Notepad" -> NOT instant-allowed; model close still ASKS Allow!
        monkeypatch.setattr(
            "freefall.server.session.get_provider",
            lambda *_: FakeProvider(script=['press alt+f4\ndone "closed"\n']),
        )
        app3 = _TestApp(tmp_path / "close_dirty", confirmations=False, fg=ForegroundInfo(3333, "notepad", "*notes.txt - Notepad"))
        try:
            await app3.create("drive")
            await app3.receive("input.text.append", text="notepad band karo")
            await asyncio.wait_for(app3.session.job, timeout=4)
            assert len(app3.confirms) == 1
            assert app3.commands == []
        finally:
            await app3.session.close()

        # 4. Connected CDP "youtube band karo" closes only the YouTube tab via CDP Target.closeTarget!
        cdp_yt = _FakeCdp(
            connected=True,
            auto_launch=True,
            fg=True,
            pages=[
                {"targetId": "tab-yt", "url": "https://www.youtube.com/watch?v=123"},
                {"targetId": "tab-gh", "url": "https://github.com"},
            ],
        )
        app4 = _TestApp(tmp_path / "close_yt", cdp=cdp_yt, confirmations=False, fg=ForegroundInfo(2222, "chrome", "YouTube - Google Chrome"))
        try:
            await app4.create("drive")
            await app4.receive("input.text.append", text="youtube band karo")
            await asyncio.wait_for(app4.session.job, timeout=4)
            assert cdp_yt.closed == ["tab-yt"]
            assert app4.confirms == []
            assert app4.commands == []
        finally:
            await app4.session.close()

    asyncio.run(run())


def test_wire_sink_downgrades_unwanted_cdp_navigate_to_open(tmp_path, monkeypatch):
    brain_host.as_brain_host(monkeypatch, "windows")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: FakeDecider({"risk": 0, "step_done": 1.0}))
    monkeypatch.setattr(
        "freefall.server.session.get_provider",
        lambda *_: FakeProvider(script=['cdp_navigate "https://www.youtube.com"\ndone "ok"\n']),
    )

    async def run():
        cdp_disc = _FakeCdp(connected=False, auto_launch=True)
        app = _TestApp(tmp_path / "downgrade", cdp=cdp_disc, confirmations=False, fg=ForegroundInfo(1111, "chrome", "New Tab - Google Chrome"))
        try:
            await app.create("drive")
            await app.receive("input.text.append", text="youtube par gana chalao")
            await asyncio.wait_for(app.session.job, timeout=4)
            assert cdp_disc.navigated == []
            assert any(c["line"] == 'open "https://www.youtube.com"' for c in app.commands)
        finally:
            await app.session.close()

    asyncio.run(run())


def test_live_explicit_close_honors_recent_user_speech(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "windows")
    s = Session(Config(decider="fake"))
    try:
        s.local = False
        s.platform = "windows"
        s.confirmations = False
        s.last_user_speech = ("close chrome", s.clock.now())
        s._read_fg = lambda: ForegroundInfo(1111, "chrome", "YouTube - Google Chrome")
        g = WireGate(s, FakeDecider({"risk": 0}))
        cmd = parse_line("press alt+f4")
        v = g.ordered_verdict(cmd, g.rule_check(cmd))
        assert v.action == "allow" and "explicit user close" in v.reason

        # Model trying alt+f4 with NO user close request still asks!
        s.last_user_speech = ("play a song", s.clock.now())
        v2 = g.ordered_verdict(cmd, g.rule_check(cmd))
        assert v2.action == "confirm"
    finally:
        s.tasks.close()
