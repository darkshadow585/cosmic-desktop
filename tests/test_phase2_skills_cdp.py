"""Tests for Phase 2 of the Semantic-First Zero-Vision Stack:
- Parsing & rejecting `cdp_click`, `cdp_type`, `cdp_navigate`
- SafetyGate checks, risky DOM floor, and `cdp_type` text rules
- Executable Skill Compiler (`SkillRecorder`, `SkillStore` SQLite persistence,
  `{q0}` parameterization, safety rejections, failure demotion)
- End-to-end `Session` compile -> 0-token replay -> `stale_target` planner handoff
- Real loopback WebSocket fake CDP server with `CdpBridge` & `YouTubeAdSkipWatcher`
- Instant `"skip ad"` / `"ad hatao"` matching and dispatch
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import brain_host
import pytest
from websockets.asyncio.server import serve as ws_serve

from freefall import datadir, instant
from freefall.cdp import (
    CdpBridge,
    YouTubeAdSkipWatcher,
    discover_cdp_endpoints,
    is_loopback_cdp_url,
    read_devtools_active_port,
)
from freefall.commands import Command, Rejected, parse_line
from freefall.config import Config
from freefall.decide.base import Answer
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.server.session import HEADER, Session
from freefall.tasks.skills import SKILLS_FILE, SkillRecorder, SkillStore
from test_protocol_spec import client_says, errors, jpeg
from test_routine_steps import table


class _LowRiskDecider:
    name = "fake-low"

    async def decide(self, questions, *, text="", images=()):
        return [Answer(name=q.name, kind=q.kind, score=0.05) for q in questions]


class _SkillApp:
    def __init__(self, tmp_path: Path, *, reply_seq: list[dict] | None = None, cdp_bridge: bool = False):
        self.events: list[dict] = []
        self.sent: list[dict] = []
        self.commands: list[dict] = []
        self.reply_seq = list(reply_seq or [])
        self.session = Session(
            Config(
                provider="fake:demo",
                decider="fake",
                data_dir=str(tmp_path),
                runs_dir=str(tmp_path / "logs"),
                log_sessions=True,
                app_response_timeout_s=0.1,
                skill_cache=True,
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
            reply = self.reply_seq.pop(0) if self.reply_seq else {"ok": True}
            await self.receive("computer.command.results", results=[dict(cmd_id=cmd["cmd_id"], at=0.5, **reply)])
            if str(reply.get("error") or "").startswith("stale_target"):
                self.frame()
        elif event["type"] == "confirm.request":
            await self.receive("confirm.reply", confirm_id=data["confirm_id"], approved=True)

    def frame(self, *elements):
        seq = self.session.ring.seq + 1
        self.session.clock.t0_mono -= 0.05
        self.session.media(HEADER.pack(1, 0.1, seq) + jpeg())
        if elements:
            self.session.elements.put(table(*elements, seq=seq))

    async def ask(self, text: str):
        await self.receive("input.text.append", text=text)
        await asyncio.wait_for(self.session.job, timeout=4)
        return [e["data"] for e in self.events if e["type"] == "task.updated"][-1]


def test_parse_cdp_commands_and_reject_unsafe_urls():
    click = parse_line('cdp_click "Skip Ad"')
    assert isinstance(click, Command) and click.verb == "cdp_click" and click.args == {"target": "Skip Ad"}
    assert isinstance(parse_line('cdp_click "css:#skip-btn"'), Command)
    assert isinstance(parse_line('cdp_click ""'), Rejected)
    assert isinstance(parse_line('cdp_click "Skip" extra'), Rejected)
    assert parse_line("Cdp_click the button please") is None

    typ = parse_line('cdp_type "Search" "kesariya"')
    assert isinstance(typ, Command) and typ.verb == "cdp_type" and typ.args == {"target": "Search", "text": "kesariya"}
    assert isinstance(parse_line('cdp_type "Search"'), Rejected)
    assert isinstance(parse_line('cdp_type "Search" ""'), Rejected)
    assert isinstance(parse_line('cdp_type "Search" "hi" extra'), Rejected)

    nav = parse_line('cdp_navigate "https://www.youtube.com/watch?v=abc"')
    assert isinstance(nav, Command) and nav.verb == "cdp_navigate"
    assert isinstance(parse_line('cdp_navigate "javascript:alert(1)"'), Rejected)
    assert isinstance(parse_line('cdp_navigate "file:///C:/Windows/win.ini"'), Rejected)
    assert isinstance(parse_line('cdp_navigate "ftp://example.com"'), Rejected)


def test_safety_gate_checks_cdp_verbs_and_floors_risky_dom_targets(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "windows")
    gate = SafetyGate(decider=_LowRiskDecider(), platform="windows")

    nav = parse_line('cdp_navigate "https://example.com"')
    assert isinstance(nav, Command) and gate.needs_risk_check(nav) is True and gate.fast_allow(nav) is None

    risky_click = parse_line('cdp_click "Delete account"')
    assert isinstance(risky_click, Command) and gate.needs_risk_check(risky_click) is True
    v = asyncio.run(gate.assess(risky_click, frame=None, context="tidy"))
    assert v.action == "confirm" and "Delete account" in v.reason

    shell_type = parse_line('cdp_type "Terminal" "rm -rf /"')
    assert isinstance(shell_type, Command)
    v2 = asyncio.run(gate.assess(shell_type, frame=None, context="run"))
    assert v2.action == "deny"


def test_skill_recorder_and_store_parameterize_persist_and_demote(tmp_path):
    db_path = tmp_path / SKILLS_FILE
    rec = SkillRecorder("youtube par kesariya song chalao", platform="windows", app="chrome")
    rec.record(parse_line('open "https://www.youtube.com"'))
    rec.record(parse_line('wait_for "Search" 3000'))
    rec.record(parse_line('cdp_type "Search" "kesariya"'))
    rec.record(parse_line('press return'))
    compiled = rec.compile()
    assert compiled is not None
    assert compiled.intent_key == "youtube par {q0} song chalao"
    assert compiled.param_count == 1

    store = SkillStore(db_path)
    sid = store.save(compiled)
    store.close()

    # Re-open SQLite file to verify persistence & doctor store health check.
    store_items = datadir.stores(tmp_path)
    assert any(st.name == SKILLS_FILE and not st.problem for st in store_items)

    store2 = SkillStore(db_path)
    try:
        hit = store2.match("Please youtube par tum hi ho song chalao", platform="windows", app="chrome")
        assert hit is not None
        skill, params = hit
        assert skill.id == sid and params == {"q0": "tum hi ho"}
        assert skill.steps[2].render(params) == 'cdp_type "Search" "tum hi ho"'

        # Secret/password query never matches or saves.
        assert store2.match("youtube par my password song chalao", platform="windows", app="chrome") is None
        bad_secret = SkillRecorder("login password abc", platform="windows", app="chrome")
        assert bad_secret.eligible is False

        # Risky target disqualifies compilation.
        bad_risk = SkillRecorder("clean inbox", platform="windows", app="chrome")
        bad_risk.record(parse_line('open "Mail"'))
        bad_risk.record(parse_line('click_text "Delete"'))
        assert bad_risk.compile() is None

        # Raw pixel click without named UIA element disqualifies compilation.
        bad_px = SkillRecorder("click random spot", platform="windows", app="chrome")
        bad_px.record(parse_line('open "App"'))
        bad_px.record(parse_line("click 100 200"))
        assert bad_px.compile() is None

        # Demote after 3 consecutive failures with 0 hits.
        for _ in range(3):
            store2.record_outcome(sid, ok=False)
        assert store2.match("youtube par tum hi ho song chalao", platform="windows", app="chrome") is None
    finally:
        store2.close()


def test_session_compiles_replays_zero_tokens_and_hands_off_on_stale_target(tmp_path, monkeypatch):
    brain_host.as_brain_host(monkeypatch, "windows")

    async def run():
        monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: FakeDecider({"step_done": 1.0}))
        planner = FakeProvider(script=['open "https://www.youtube.com"\nclick_text "Search"\ndone "opened"\n'])
        monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

        first = _SkillApp(tmp_path)
        try:
            await first.session.create(
                dict(
                    mode="dry-run",
                    modes=["dry-run", "drive"],
                    drive_consent=True,
                    platform="windows",
                    capabilities=["screen"],
                )
            )
            first.frame()
            done = await first.ask("open youtube and search")
            assert done["state"] == "done"
            assert len(planner.calls) == 1
        finally:
            await first.session.close()

        # Second session must replay with zero planner calls.
        def forbid_planner(*_args):
            pytest.fail("0-token skill replay must not build or call a planner")

        monkeypatch.setattr("freefall.server.session.get_provider", forbid_planner)
        second = _SkillApp(tmp_path)
        try:
            await second.session.create(
                dict(
                    mode="dry-run",
                    modes=["dry-run", "drive"],
                    drive_consent=True,
                    platform="windows",
                    capabilities=["screen"],
                )
            )
            second.frame()
            done2 = await second.ask("open youtube and search")
            assert done2["state"] == "done"
            assert [c["line"] for c in second.commands] == [
                'open "https://www.youtube.com"',
                'click_text "Search"',
            ]
        finally:
            await second.session.close()

        # Third session: stale_target on step 2 hands off cleanly to the planner.
        fallback_planner = FakeProvider(script=['done "recovered"\n'])
        monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: fallback_planner)
        third = _SkillApp(
            tmp_path,
            reply_seq=[
                {"ok": True},
                {"ok": False, "error": "stale_target: missing"},
            ],
        )
        try:
            await third.session.create(
                dict(
                    mode="dry-run",
                    modes=["dry-run", "drive"],
                    drive_consent=True,
                    platform="windows",
                    capabilities=["screen"],
                )
            )
            third.frame()
            done3 = await third.ask("open youtube and search")
            assert done3["state"] == "done"
            assert len(fallback_planner.calls) == 1
        finally:
            await third.session.close()

    asyncio.run(run())


def test_cdp_loopback_guard_and_active_port_parser(tmp_path):
    assert is_loopback_cdp_url("http://127.0.0.1:9222") is True
    assert is_loopback_cdp_url("ws://localhost:57247/devtools/browser/abc") is True
    assert is_loopback_cdp_url("http://example.com:9222") is False
    assert is_loopback_cdp_url("ws://192.168.1.5:9222/devtools/browser/abc") is False
    assert is_loopback_cdp_url("file:///tmp/x") is False

    port_file = tmp_path / "DevToolsActivePort"
    port_file.write_text("57247\n/devtools/browser/test-id\n", encoding="utf-8")
    assert read_devtools_active_port(port_file) == "ws://127.0.0.1:57247/devtools/browser/test-id"
    eps = discover_cdp_endpoints(active_port_paths=[port_file])
    assert "ws://127.0.0.1:57247/devtools/browser/test-id" in eps

    with pytest.raises(ValueError, match="loopback"):
        CdpBridge("ws://evil.example.com:9222/devtools/browser/x")

    bad_file = tmp_path / "bad"
    bad_file.write_text("99999\n/not-devtools\n", encoding="utf-8")
    assert read_devtools_active_port(bad_file) is None


def test_cdp_bridge_operations_and_ad_skip_watcher():
    async def run():
        seen_evals: list[str] = []
        navigated: list[str] = []
        ad_state = {"present": True}

        async def handler(ws):
            async for raw in ws:
                msg = json.loads(raw)
                mid = msg["id"]
                method = msg["method"]
                params = msg.get("params") or {}
                if method == "Target.getTargets":
                    result = {
                        "targetInfos": [
                            {
                                "targetId": "page1",
                                "type": "page",
                                "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                            }
                        ]
                    }
                elif method == "Target.attachToTarget":
                    result = {"sessionId": "sid1"}
                elif method == "Runtime.evaluate":
                    expr = params.get("expression", "")
                    seen_evals.append(expr)
                    if ".ytp-skip-ad-button" in expr:
                        val = {"action": "skip_button", "selector": "ytp-skip-ad-button"} if ad_state["present"] else None
                        ad_state["present"] = False
                        result = {"result": {"value": val}}
                    elif "input:not([type=\"password\"])" in expr and "selector: css" in expr:
                        result = {
                            "result": {
                                "value": [{"tag": "button", "role": "button", "text": "Play", "selector": "#play"}]
                            }
                        }
                    elif "scrollIntoView" in expr and "value =" in expr:
                        result = {"result": {"value": {"ok": True, "tag": "input"}}}
                    else:
                        result = {"result": {"value": {"ok": True, "tag": "button", "text": "Play"}}}
                elif method == "Page.navigate":
                    navigated.append(params["url"])
                    result = {"frameId": "f1"}
                else:
                    result = {}
                await ws.send(json.dumps({"id": mid, "result": result}))

        async with ws_serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            bridge = CdpBridge(f"ws://127.0.0.1:{port}/devtools/browser/test")
            try:
                snap = await bridge.dom_snapshot()
                assert snap == [{"tag": "button", "role": "button", "text": "Play", "selector": "#play"}]
                click_res = await bridge.click_element("Play")
                assert click_res["ok"] is True
                type_res = await bridge.type_text("Search", "lo-fi")
                assert type_res["ok"] is True
                nav_res = await bridge.navigate("https://example.com")
                assert nav_res["ok"] is True and navigated == ["https://example.com"]

                # Watcher stays idle when can_act() returns False (dry-run).
                watcher = YouTubeAdSkipWatcher(
                    bridge, can_act=lambda: False, active_interval_s=0.05, idle_interval_s=0.05
                )
                watcher.start()
                await asyncio.sleep(0.12)
                assert watcher.ads_skipped == 0
                await watcher.stop()

                # Watcher skips ad automatically with 0 tokens when can_act() is True.
                skipped_events: list[dict] = []
                watcher2 = YouTubeAdSkipWatcher(
                    bridge,
                    can_act=lambda: True,
                    active_interval_s=0.05,
                    idle_interval_s=0.05,
                    on_skip=skipped_events.append,
                )
                watcher2.start()
                await asyncio.sleep(0.15)
                await watcher2.stop()
                assert watcher2.ads_skipped == 1
                assert skipped_events[0]["action"] == "skip_button"
            finally:
                await bridge.close()

    asyncio.run(run())


def test_instant_skip_ad_matches_english_and_hinglish():
    for phrase in ("skip ad", "skip the ads", "ad hatao", "ad skip karo", "ऐड हटाओ"):
        it = instant.match(phrase, platform="windows", app="chrome")
        assert it is not None and it.kind == "skip_ad", phrase
        assert instant.plan(it, 1280, 720, None) == ['click_text "Skip"']
