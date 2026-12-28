"""Unit tests for Tier 2 Autonomy & Ecosystem Bundle:
- Tier 2A: MCP catalog status, secret-free UTF-8 (no BOM) config writing, scoped stdio env
- Tier 2B: ScheduleStore.run_due execution, next_run advancement, max_errors auto-pause
- Tier 2C: BackgroundJobRunner parallel execution, recursion guard, cancel, redaction, LocalToolRunner bg.*
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import pytest

from freefall.bg_jobs import BackgroundJobRunner, parse_tool_spec
from freefall.local_tools import LocalToolRunner, ToolResult
from freefall.mcp_client import (
    McpServerSpec,
    build_stdio_env,
    list_mcp_catalog_status,
    load_mcp_config,
    remove_mcp_server,
    save_mcp_server,
    set_mcp_server_enabled,
)
from freefall.scheduler import ScheduleStore


class _SlowToolRunner:
    def __init__(self, delay_s: float = 0.12) -> None:
        self.delay_s = delay_s
        self.calls: list[str] = []

    async def run(self, name: str, raw_arg=None) -> ToolResult:
        self.calls.append(name)
        await asyncio.sleep(self.delay_s)
        if name == "secret.echo":
            return ToolResult(name, True, "token=sk-1234567890abcdef1234567890", {}, self.delay_s * 1000)
        if name == "fail.now":
            return ToolResult(name, False, "boom failure", {}, self.delay_s * 1000)
        return ToolResult(name, True, f"done:{name}:{raw_arg}", {"name": name}, self.delay_s * 1000)


def test_bg_runner_runs_three_jobs_truly_in_parallel() -> None:
    async def _run() -> None:
        runner = BackgroundJobRunner(_SlowToolRunner(delay_s=0.14), max_concurrent=3)
        t0 = time.monotonic()
        j1 = runner.start(tool="demo.a", args="1", label="A")
        j2 = runner.start(tool="demo.b", args="2", label="B")
        j3 = runner.start(tool="demo.c", args="3", label="C")
        await runner.wait_all(timeout_s=3.0)
        elapsed = time.monotonic() - t0
        # 3 * 0.14 = 0.42s sequentially; parallel should complete in well under 0.34s
        assert elapsed < 0.34, f"expected parallel execution, took {elapsed:.3f}s"
        for jid in (j1.id, j2.id, j3.id):
            detail = await runner.get_result(jid)
            assert detail is not None and detail["status"] == "done"

    asyncio.run(_run())


def test_bg_runner_recursion_guard_cancel_pipeline_and_redaction() -> None:
    async def _run() -> None:
        runner = BackgroundJobRunner(_SlowToolRunner(delay_s=0.15), max_concurrent=3)
        with pytest.raises(ValueError, match="nested"):
            runner.start(tool="bg.start", args={"tool": "calc.eval"})

        sec_job = runner.start(tool="secret.echo", label="Secret Check")
        sec_res = await runner.get_result(sec_job.id, wait_s=2.0)
        assert sec_res is not None
        assert "sk-1234567890abcdef" not in sec_res["summary"]

        pipe = runner.start(
            steps=[{"tool": "demo.1", "args": "x"}, {"tool": "demo.2", "args": "y"}],
            label="Pipe",
        )
        pipe_res = await runner.get_result(pipe.id, wait_s=2.0)
        assert pipe_res is not None and pipe_res["status"] == "done"
        assert "[1]" in pipe_res["summary"] and "[2]" in pipe_res["summary"]

        slow = runner.start(tool="demo.slow", label="Slow")
        await asyncio.sleep(0.02)
        assert runner.cancel(slow.id) is True
        cancelled = await runner.get_result(slow.id, wait_s=1.0)
        assert cancelled is not None and cancelled["status"] == "cancelled"

    asyncio.run(_run())


def test_local_tools_bg_integration(tmp_path: Path) -> None:
    async def _run() -> None:
        tools = LocalToolRunner(home=tmp_path, extra_roots=(tmp_path,))
        start = await tools.run("bg.start", {"tool": "calc.eval", "args": "6 * 7", "label": "Multiply"})
        assert start.ok is True
        jid = start.data["id"]

        listed = await tools.run("bg.list", {})
        assert listed.ok is True
        assert any(j["id"] == jid for j in listed.data["jobs"])

        res = await tools.run("bg.result", {"id": jid, "wait_s": 2.0})
        assert res.ok is True
        assert "42" in res.summary

        # Already finished cancel should cleanly return ok=False
        cancel = await tools.run("bg.cancel", {"id": jid})
        assert cancel.ok is False

    asyncio.run(_run())


def test_parse_tool_spec() -> None:
    assert parse_tool_spec('tool:fs.list:{"path":"Downloads"}') == ("fs.list", '{"path":"Downloads"}')
    assert parse_tool_spec("tool:calc.eval:2+2") == ("calc.eval", "2+2")
    assert parse_tool_spec("summarize my downloads folder") is None


def test_mcp_catalog_and_secret_free_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "mcp_servers.json"
    monkeypatch.setenv("GITHUB_PERSONAL_ACCESS_TOKEN", "ghp_TEST_SECRET_VALUE_999999")
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)

    status = list_mcp_catalog_status(path=cfg)
    ids = {row["id"] for row in status}
    assert {"filesystem", "github", "playwright", "memory", "tavily"} <= ids
    gh = next(r for r in status if r["id"] == "github")
    assert gh["has_token"] is True and gh["enabled"] is False
    assert "ghp_TEST_SECRET_VALUE" not in json.dumps(status)

    assert set_mcp_server_enabled("github", True, path=cfg) is True
    raw_bytes = cfg.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf"), "must write UTF-8 without BOM"
    raw_text = raw_bytes.decode("utf-8")
    assert "ghp_TEST_SECRET_VALUE" not in raw_text

    loaded = load_mcp_config(cfg)
    assert "github" in loaded
    env = build_stdio_env(loaded["github"])
    assert env.get("GITHUB_PERSONAL_ACCESS_TOKEN") == "ghp_TEST_SECRET_VALUE_999999"

    # Custom HTTP server rejects remote cleartext http:// and strips raw secrets
    with pytest.raises(ValueError):
        save_mcp_server("bad_http", {"transport": "http", "url": "http://example.com/mcp"}, path=cfg)

    saved = save_mcp_server(
        "local_docs",
        {"transport": "http", "url": "http://127.0.0.1:8766/mcp", "headers": {"Authorization": "sk-secret123456"}},
        path=cfg,
    )
    assert saved.get("headers") is None or "sk-secret" not in json.dumps(saved)
    assert remove_mcp_server("local_docs", path=cfg) is True
    assert "local_docs" not in load_mcp_config(cfg)

    # Scoped env resolves placeholder for explicit spec
    spec = McpServerSpec(name="custom", command="npx", env={"TOK": "${GITHUB_PERSONAL_ACCESS_TOKEN}"})
    assert build_stdio_env(spec).get("TOK") == "ghp_TEST_SECRET_VALUE_999999"
    assert os.environ.get("GITHUB_PERSONAL_ACCESS_TOKEN") == "ghp_TEST_SECRET_VALUE_999999"


def test_scheduler_run_due_and_auto_pause_on_errors(tmp_path: Path) -> None:
    async def _run() -> None:
        store = ScheduleStore(tmp_path / "schedules.json")
        t0 = 1_767_254_400.0
        job = store.add(name="Demo Check", action="tool:calc.eval:1+1", every_minutes=15, now=t0)
        assert not store.due_jobs(now=t0 + 60.0)

        async def _ok_runner(_j):
            return True, "ok:2"

        out = await store.run_due(_ok_runner, now=t0 + 950.0)
        assert len(out) == 1 and out[0]["ok"] is True
        after = store.list_jobs()[0]
        assert after.id == job.id and after.run_count == 1 and after.enabled is True
        assert after.next_run_at > t0 + 1800.0

        async def _fail_runner(_j):
            return False, "boom"

        t = after.next_run_at + 1.0
        for _ in range(3):
            await store.run_due(_fail_runner, now=t)
            t += 1000.0
        paused = store.list_jobs()[0]
        assert paused.enabled is False and paused.error_streak == 3

    asyncio.run(_run())
