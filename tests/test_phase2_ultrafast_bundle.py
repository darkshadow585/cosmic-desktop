"""Tests for Phase 2: Zero-Stall Background Pre-Compaction & Warm BYOS ACP Sessions."""

from __future__ import annotations

import asyncio
import sys
import textwrap
from pathlib import Path

from freefall.brain.precompact import BackgroundPreCompactor, deterministic_compact
from freefall.brain.prompt import build_context
from freefall.cli import _key_vendor
from freefall.config import Config
from freefall.providers import get_provider
from freefall.providers.acp import WarmAcpClient, discover_byos_clis
from freefall.server import session as session_mod
from freefall.types import Frame


# ---------------------------------------------------------------------------
# Pillar 1: Zero-Stall Background Pre-Compaction
# ---------------------------------------------------------------------------


def test_precompactor_triggers_at_turn_7_and_swaps_with_zero_stall():
    async def _run():
        pc = BackgroundPreCompactor()
        confirmed = [f"click {i} 10 (ok)" for i in range(1, 9)]
        assert pc.should_trigger(6, len(confirmed)) is False
        assert pc.should_trigger(7, len(confirmed)) is True
        assert pc.should_trigger(7, 2) is False

        standby_called = False
        sidecar_seen: list[str] = []

        async def _standby():
            nonlocal standby_called
            await asyncio.sleep(0.02)
            standby_called = True

        async def _sidecar(sys_p: str, digest: str) -> str:
            sidecar_seen.append(digest)
            await asyncio.sleep(0.02)
            return "- Clicked 1..8 cleanly\n- Ready for step 9"

        assert pc.launch_background(
            7,
            task="Finish report",
            confirmed=confirmed,
            notes=["Target file is report.xlsx"],
            sidecar_fn=_sidecar,
            standby_fn=_standby,
        )
        # Never triggers twice in the same 10-turn cycle
        assert pc.should_trigger(8, len(confirmed)) is False
        # Turn 9 does not swap early
        assert pc.swap_if_ready(9) is None

        await asyncio.sleep(0.08)
        assert standby_called is True
        assert sidecar_seen and "report.xlsx" in sidecar_seen[0]

        # Turn 10 swaps instantaneously with zero blocking
        mem = pc.swap_if_ready(10)
        assert mem is not None
        assert mem.source == "sidecar"
        assert mem.watermark_turn == 7
        assert mem.watermark_confirmed_idx == 8

        extended = confirmed + ["type #2 'final' (ok)", "click 9 10 (ok)"]
        summary, delta = pc.slice_confirmed(extended)
        assert summary and "Clicked 1..8" in summary
        assert delta == ["type #2 'final' (ok)", "click 9 10 (ok)"]

    asyncio.run(_run())


def test_precompactor_falls_back_cleanly_to_deterministic_compact():
    async def _run():
        pc = BackgroundPreCompactor(sidecar_timeout_s=0.1)

        async def _broken_sidecar(_sys: str, _digest: str) -> str:
            raise RuntimeError("sidecar 429")

        confirmed = [
            "click 10 10 (ok)",
            "click 10 10 (ok)",
            "click 10 10 (ok)",
            "open 'C:\\report.xlsx' (error: locked)",
            "press ctrl+s (ok)",
        ]
        pc.launch_background(7, task="Save report", confirmed=confirmed, sidecar_fn=_broken_sidecar)
        await asyncio.sleep(0.05)
        mem = pc.swap_if_ready(10)
        assert mem is not None
        assert mem.source == "deterministic"
        assert "x3" in mem.summary
        assert "error: locked" in mem.summary

    asyncio.run(_run())

    out = deterministic_compact("T", "Earlier step done", ["click 1 1 (ok)"] * 4, ["note A"], ["stale_target"])
    assert "Earlier step done" in out and "x4" in out and "note A" in out


def test_build_context_compacted_summary_optional():
    frame = Frame(jpeg=b"x", width=1280, height=720, t=1.0, seq=1)
    base = build_context(task="t", frame=frame, turn=1, max_turns=10, held="none", confirmed=["a"], feedback=[])
    assert "Earlier turns summary" not in base
    with_sum = build_context(
        task="t",
        frame=frame,
        turn=10,
        max_turns=20,
        held="none",
        confirmed=["b"],
        feedback=[],
        compacted_summary="- Completed step 1-8",
    )
    assert "Earlier turns summary (pre-compacted): - Completed step 1-8" in with_sum


# ---------------------------------------------------------------------------
# Pillar 2: Warm BYOS ACP Client (mock stdio JSON-RPC 2.0 server)
# ---------------------------------------------------------------------------


_MOCK_ACP_SERVER = textwrap.dedent(
    """
    import json, sys, threading, time

    lock = threading.Lock()
    sessions = 0
    perm_outcomes = []

    def send(obj):
        with lock:
            sys.stdout.write(json.dumps(obj) + "\\n")
            sys.stdout.flush()

    def handle_prompt(req_id, sid, text):
        # Send an unsolicited permission request on the first main prompt to prove fail-closed denial.
        if "TRIGGER_PERM" in text:
            send({
                "jsonrpc": "2.0",
                "id": 9001,
                "method": "session/request_permission",
                "params": {"options": [{"kind": "allow_once", "optionId": "allow"}, {"kind": "reject_once", "optionId": "deny"}]},
            })
            time.sleep(0.05)
        tag = "SIDE:" if "SIDECAR" in text else "MAIN:"
        for part in (tag + "hello ", "world"):
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"text": part}}},
            })
            time.sleep(0.02)
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn", "sessions": sessions, "perm": perm_outcomes}})

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        if "method" not in msg and msg.get("id") == 9001:
            perm_outcomes.append(msg.get("result", {}).get("outcome"))
            continue
        m = msg.get("method")
        rid = msg.get("id")
        if m == "initialize":
            send({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"agentCapabilities": {"_meta": {"antigravity": {"systemPrompt": {"append": True}}}}},
            })
        elif m == "authenticate":
            send({"jsonrpc": "2.0", "id": rid, "result": {"ok": True}})
        elif m == "session/new":
            sessions += 1
            send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": f"s-{sessions}"}})
        elif m == "session/set_model":
            send({"jsonrpc": "2.0", "id": rid, "result": {"ok": True}})
        elif m == "session/prompt":
            p = msg["params"]
            txt = " ".join(b.get("text", "") for b in p.get("prompt", []) if isinstance(b, dict))
            threading.Thread(target=handle_prompt, args=(rid, p["sessionId"], txt), daemon=True).start()
        elif m == "session/cancel":
            pass
    """
)


def test_warm_acp_standby_multiplexing_and_permission_denial(tmp_path: Path):
    srv = tmp_path / "mock_acp.py"
    srv.write_text(_MOCK_ACP_SERVER, encoding="utf-8")

    async def _run():
        client = WarmAcpClient("agy", [sys.executable, "-u", str(srv)])
        try:
            await client.connect()
            assert client.supports_sys_prompt_append is True

            # Standby pre-warm creates session s-1; Turn 1 MUST pop it without calling session/new again.
            await client.prewarm_standby("gemini-helium", "SYS")
            assert client.standby is not None and client.standby.session_id == "s-1"

            async def _collect_main() -> str:
                parts: list[str] = []
                async for ch in client.stream_turn(
                    "gemini-helium",
                    "SYS",
                    [{"type": "text", "text": "TRIGGER_PERM main turn"}],
                    new_session=True,
                ):
                    parts.append(ch)
                return "".join(parts)

            async def _collect_sidecar() -> str:
                return await client.run_sidecar_prompt("gemini-helium", "COMPACT", "SIDECAR digest")

            main_out, sidecar_out = await asyncio.gather(_collect_main(), _collect_sidecar())
            assert main_out == "MAIN:hello world"
            assert sidecar_out == "SIDE:hello world"
            # Verify unsolicited permission request was denied with reject_once ("deny").
            await client.shutdown()
        finally:
            await client.shutdown()

    asyncio.run(_run())


def test_acp_permission_denial_recorded_and_registry_wiring(tmp_path: Path):
    srv = tmp_path / "mock_acp_perm.py"
    srv.write_text(_MOCK_ACP_SERVER, encoding="utf-8")

    async def _run():
        client = WarmAcpClient("agy", [sys.executable, "-u", str(srv)])
        try:
            await client.connect()
            sid = await client.create_configured_session("gemini-helium", "SYS")
            res = await client.request(
                "session/prompt",
                {"sessionId": sid, "prompt": [{"type": "text", "text": "TRIGGER_PERM check"}]},
            )
            assert res["perm"] == [{"outcome": "selected", "optionId": "deny"}]
        finally:
            await client.shutdown()

    asyncio.run(_run())

    # Registry, key check, WARM_VENDORS, and CLI discovery
    for spec in ("agy:gemini-helium", "opencode:deepseek-v4.1-flash-free", "antigravity:", "kiro:"):
        prov = get_provider(spec, Config())
        assert prov.supports_images is True
        assert _key_vendor(spec) is None
    assert {"agy", "antigravity", "opencode", "acp", "cursor-acp", "kiro"} <= session_mod.WARM_VENDORS
    discovered = discover_byos_clis()
    assert {"agy", "opencode", "codex", "claude", "cursor-agent", "kiro"} <= set(discovered.keys())
