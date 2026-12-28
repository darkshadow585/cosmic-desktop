"""Comprehensive unit & integration tests for Beast-Level Phases 4, 5, and 6:
- Phase 4: Live Voice v2 (Smart VAD Noise Gate, idempotent live_stop, mid-task steering, Local Scheduler)
- Phase 5: Self-Healing Skills (`heal_step_against_screen` + `SkillStore.heal_step`) & FTS5 Episodic Memory
- Phase 6: First-Run API Key Onboarding (`onboarding.py`) & Desktop App MSI Installer (`FreefallDesktop.wxs`)
"""

from __future__ import annotations

import asyncio
import io
import json
import struct
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from freefall.act.executor import ExecResult
from freefall.brain.loop import Brain, BrainConfig
from freefall.capture.ring import Frame
from freefall.clock import SessionClock
from freefall.commands import Command
from freefall.elements import ElementTable
from freefall.live import TOOLS
from freefall.live.agent import LiveAgent
from freefall.live.base import PRICES
from freefall.local_tools import LocalToolRunner
from freefall.memory_store import EpisodicMemoryStore
from freefall.onboarding import onboarding_status, save_user_api_key
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.scheduler import ScheduleStore, compute_next_run
from freefall.server.skills import heal_step_against_screen
from freefall.tasks.skills import CompiledSkill, SkillStep, SkillStore


def _pcm16_tone(amplitude: int, samples: int = 480) -> bytes:
    return struct.pack(f"<{samples}h", *([amplitude] * samples))


# ==================================================================== PHASE 4
def test_phase4_live_tools_unchanged_and_38_live_priced():
    # Hard invariant: the 6 top-level live tool names stay untouched
    assert {t.name for t in TOOLS} == {"find", "act", "draw", "check", "say", "task"}
    assert "gemini-3.8-live" in PRICES


def test_phase4_live_vad_noise_gate_and_clean_stop():
    sent_audio: list[bytes] = []
    events: list[tuple[str, dict]] = []

    class _Clock:
        def __init__(self):
            self.t = 10.0

        def now(self):
            return self.t

    clock = _Clock()

    class _Backend:
        name = "gemini-live:gemini-3.8-live"
        model = "gemini-3.8-live"
        max_fps = 1.0
        full_duplex = False

        async def send_audio(self, pcm: bytes, rate: int):
            sent_audio.append(pcm)

        async def close(self):
            pass

    flushed = {"count": 0}
    tel = SimpleNamespace(
        event=lambda kind, **kw: events.append((kind, kw)),
        flush=lambda: flushed.__setitem__("count", flushed["count"] + 1),
    )
    session = SimpleNamespace(clock=clock, telemetry=tel, planning=None)
    resolver = SimpleNamespace(stats={})
    agent = LiveAgent(session, _Backend(), resolver, decider=None, speak=False)

    async def _run():
        pump = asyncio.create_task(agent._audio())
        # Loud speech chunk -> passes through and opens hangover
        agent.feed_audio(_pcm16_tone(5000))
        await asyncio.sleep(0.02)
        # Advance past 0.45s hangover, feed low ambient room hum -> dropped!
        clock.t += 1.0
        for _ in range(4):
            agent.feed_audio(_pcm16_tone(60))
        agent.feed_audio(None)
        await pump
        await agent.close()
        # Second close is idempotent: never logs live_stop twice
        await agent.close()

    asyncio.run(_run())
    assert len(sent_audio) == 5  # continuous audio clock preserved for server-side VAD
    assert any(b != 0 for b in sent_audio[0])  # loud speech passed unmodified
    assert all(all(b == 0 for b in chunk) for chunk in sent_audio[1:])  # ambient hum silenced
    assert agent._vad_dropped_chunks == 4
    stops = [e for e in events if e[0] == "live_stop"]
    assert len(stops) == 1
    assert flushed["count"] == 1


def test_phase4_live_mid_task_steering():
    interrupted: list[str] = []
    fake_brain = SimpleNamespace(
        feedback=[],
        hints=[],
        _force_vision=False,
        interrupt=lambda reason: interrupted.append(reason),
    )
    events: list[tuple[str, dict]] = []
    session = SimpleNamespace(
        clock=SessionClock(),
        telemetry=SimpleNamespace(event=lambda k, **kw: events.append((k, kw))),
        planning=fake_brain,
    )
    backend = SimpleNamespace(name="fake", model="gemini-3.8-live", max_fps=1.0)
    agent = LiveAgent(session, backend, SimpleNamespace(stats={}), decider=None)

    res = asyncio.run(agent.tool_task(op="steer", text="Skip the first video and play the second one"))
    assert res["ok"] and res["steered"]
    assert any("[LIVE USER STEERING]" in fb for fb in fake_brain.feedback)
    assert fake_brain._force_vision is True
    assert interrupted == ["needs_replan"]
    assert any(k == "live_steer" for k, _ in events)


def test_phase4_scheduler_and_local_tool_integration(tmp_path: Path):
    sched_path = tmp_path / "schedules.json"
    store = ScheduleStore(sched_path)

    base_t = 1_700_000_000.0
    j_int = store.add(name="Clean Downloads", action="Organize Downloads", every_minutes=30, now=base_t)
    j_daily = store.add(name="Morning Brief", action="Check calendar", daily_hhmm="09:00", now=base_t)
    j_once = store.add(name="One-shot", action="Ping", run_in_minutes=5, now=base_t)

    assert len(store.list_jobs()) == 3
    assert j_int.next_run_at == pytest.approx(base_t + 1800.0)
    assert j_daily.next_run_at > base_t
    assert j_once.next_run_at == pytest.approx(base_t + 300.0)

    # Due evaluation at t = base_t + 350 -> only j_once is due
    due = store.due_jobs(now=base_t + 350.0)
    assert [d.id for d in due] == [j_once.id]

    async def _exec(job):
        return True, f"ran {job.name}"

    ran = asyncio.run(store.run_due(_exec, now=base_t + 350.0))
    assert len(ran) == 1 and ran[0]["ok"] and ran[0]["enabled"] is False  # one-shot disables after run

    # Auto-pause after max_errors failures
    for i in range(3):
        updated = store.record_run(j_int.id, ok=False, status=f"err {i}", now=base_t + 2000.0 + i)
    assert updated is not None and updated.enabled is False and updated.error_streak == 3

    # LocalToolRunner schedule tools
    runner = LocalToolRunner(home=tmp_path, schedule_store=store, local_only=True)
    r_add = asyncio.run(runner.run("schedule.add", {"name": "Check notes", "action": "Read notes", "every_minutes": 15}))
    assert r_add.ok and r_add.mutated
    r_list = asyncio.run(runner.run("schedule.list"))
    assert r_list.ok and len(r_list.data["jobs"]) == 4
    r_rm = asyncio.run(runner.run("schedule.remove", {"id": r_add.data["id"]}))
    assert r_rm.ok and r_rm.data["removed"]


# ==================================================================== PHASE 5
def test_phase5_self_healing_skills_uia_and_cdp(tmp_path: Path):
    # UIA fuzzy healing: "Export" -> "Export file"
    table = SimpleNamespace(
        elements={
            1: {"n": 1, "role": "AXButton", "title": "Export file", "x": 100, "y": 40, "w": 90, "h": 28},
            2: {"n": 2, "role": "AXButton", "title": "Cancel", "x": 200, "y": 40, "w": 70, "h": 28},
        },
    )
    stale_uia = SkillStep(kind="click_text", target="Export")
    healed_uia = heal_step_against_screen(stale_uia, table)
    assert healed_uia is not None and healed_uia.target == "Export file"

    # CDP DOM fuzzy healing: "button#submit-btn" -> "button#submit-order"
    stale_cdp = SkillStep(kind="cdp_click", target="submit button")
    dom = [
        {"role": "button", "text": "Submit order", "selector": "button#submit-order"},
        {"role": "link", "text": "Privacy", "selector": "a.privacy"},
    ]
    healed_cdp = heal_step_against_screen(stale_cdp, None, dom_items=dom)
    assert healed_cdp is not None and healed_cdp.target == "button#submit-order"

    # Persistence in SkillStore SQLite
    store = SkillStore(tmp_path / "skills.sqlite")
    try:
        skill_id = store.save(
            CompiledSkill(
                intent_key="export the project",
                raw_request="export the project",
                platform="windows",
                app="Blender",
                steps=(stale_uia,),
                param_count=0,
            )
        )
        assert skill_id > 0
        assert store.heal_step(skill_id, 0, healed_uia) is True
        reloaded = store.list()[0]
        assert reloaded.steps[0].target == "Export file"
    finally:
        store.close()


def test_phase5_episodic_memory_fts_and_brain_recall(tmp_path: Path):
    mem = EpisodicMemoryStore(tmp_path / "episodic.sqlite")
    try:
        eid = mem.record(
            task="Build neon endless runner game in HTML",
            summary="Created playable endless_runner.html on Desktop",
            app="chrome.exe",
            artifacts=["C:\\Users\\user\\Desktop\\endless_runner.html"],
        )
        assert eid > 0
        hits = mem.recall("update the neon runner game")
        assert len(hits) == 1 and "endless_runner.html" in hits[0].as_hint()

        # Full Brain integration: recalls past episode into hints & records new episode on done
        img = Image.new("RGB", (640, 360), (15, 20, 30))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        frame = Frame(seq=1, t=0.1, jpeg=buf.getvalue(), width=640, height=360)

        class _Ring:
            changes = 0
            def latest(self, n=1): return [frame]
            def newest(self): return frame
            async def wait_first(self, timeout=5): return frame
            async def wait_change_after(self, t, timeout, client_t=None): return None
            async def wait_for(self, pred, timeout, poll=None): return frame

        class _Exec:
            killswitch = KillSwitch()
            held = SimpleNamespace(describe=lambda: "")
            async def execute(self, cmd: Command, f): return ExecResult(command=cmd, events=[], error=None)
            def release_all(self): return []

        class _Prov:
            name = "fake:mem"
            coordinate_space = "pixels"
            async def stream(self, messages, *, max_tokens=600, **kw):
                yield 'tool "calc.eval" "7 * 6"\ndone "Computed 42 for runner score"'

        events: list[str] = []
        brain = Brain(
            provider=_Prov(),
            decider=None,
            ring=_Ring(),
            executor=_Exec(),
            gate=SafetyGate(decider=None, confirm=lambda *a, **kw: True),
            clock=SessionClock(),
            config=BrainConfig(dry_run=False, verify_done=True, max_turns=3),
            local_tools=LocalToolRunner(home=tmp_path, local_only=True, memory_store=mem),
            episodic_memory=mem,
        )
        orig_log = brain._log
        brain._log = lambda t, **f: (events.append(t), orig_log(t, **f))
        res = asyncio.run(brain.run("Check runner score multiplier"))
        assert res.status == "done"
        assert "memory_recalled" in events
        assert len(mem.recent()) == 2
    finally:
        mem.close()


# ==================================================================== PHASE 6
def test_phase6_onboarding_api_key_writer_and_bom_free(tmp_path: Path, monkeypatch):
    env_file = tmp_path / ".env"
    for var in ("GEMINI_API_KEY", "OPENROUTER_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    st0 = onboarding_status(env_path=env_file, repo_env_path=tmp_path / "missing.env")
    assert st0["needs_setup"] is True
    assert st0["providers"]["gemini"] is False

    res = save_user_api_key("gemini", "AIzaTestKey123456789", env_path=env_file)
    assert res["ok"] and res["saved"]
    raw_bytes = env_file.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")  # UTF-8 without BOM
    assert b"GEMINI_API_KEY=AIzaTestKey123456789" in raw_bytes

    st1 = onboarding_status(env_path=env_file, repo_env_path=tmp_path / "missing.env")
    assert st1["needs_setup"] is False and st1["providers"]["gemini"] is True
    # Status output must NEVER expose the raw key
    assert "AIzaTestKey" not in json.dumps(st1)

    with pytest.raises(ValueError):
        save_user_api_key("unknown_vendor", "12345678", env_path=env_file)
    with pytest.raises(ValueError):
        save_user_api_key("gemini", "short", env_path=env_file)


def test_phase6_desktop_msi_wxs_and_builder_valid():
    pkg_dir = Path(__file__).resolve().parents[1] / "clients" / "windows" / "packaging"
    wxs = pkg_dir / "FreefallDesktop.wxs"
    ps1 = pkg_dir / "build-desktop-installer.ps1"
    assert wxs.is_file() and ps1.is_file()

    root = ET.fromstring(wxs.read_text(encoding="utf-8"))
    ns = "{http://wixtoolset.org/schemas/v4/wxs}"
    pkg = root.find(f"{ns}Package")
    assert pkg is not None and pkg.get("Name") == "Freefall Desktop"
    shortcuts = list(root.iter(f"{ns}Shortcut"))
    assert len(shortcuts) == 2
    assert all(sc.get("Target") == r"[INSTALLFOLDER]bin\freefall-ui.exe" for sc in shortcuts)
    assert "freefall-ui" in ps1.read_text(encoding="utf-8")
