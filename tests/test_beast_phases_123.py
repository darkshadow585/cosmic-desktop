"""Comprehensive unit & integration tests for Beast-Level Phases 1, 2, and 3:
- Phase 1: Tool-First Hybrid Brain (`local_tools.py`, `mcp_client.py`, `tool` verb)
- Phase 2: Hierarchical Planner, Checkpoints & Semantic Verifier (`brain/planner.py`)
- Phase 3: 2-Stage Zoom-and-Crop Grounding (`grounding/zoom_crop.py`, `zoom_click`, Colab GTA1/GUI-Actor)
"""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from freefall.act.executor import ExecResult
from freefall.brain.loop import Brain, BrainConfig
from freefall.brain.planner import (
    HIERARCHICAL_MAX_TURNS,
    HierarchicalPlan,
    decompose_heuristic,
    decompose_with_provider,
    semantic_check_stage,
    should_decompose,
)
from freefall.capture.ring import Frame
from freefall.clock import SessionClock
from freefall.commands import Command, LineParser, parse_line
from freefall.grounding.zoom_crop import (
    crop_zoom_region,
    parse_point_from_text,
    refine_point_two_stage,
    should_auto_zoom,
)
from freefall.local_tools import LocalToolRunner, safe_eval_math
from freefall.mcp_client import McpClientManager, McpServerSpec, load_mcp_config
from freefall.safety.gate import SafetyGate, Verdict
from freefall.safety.killswitch import KillSwitch


# ------------------------------------------------------------------ helpers
def _make_jpeg(width: int = 1280, height: int = 720, color=(20, 30, 50)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _make_frame(width: int = 1280, height: int = 720, seq: int = 1) -> Frame:
    return Frame(seq=seq, t=0.1 * seq, jpeg=_make_jpeg(width, height), width=width, height=height)


class _FakeRing:
    def __init__(self, frame: Frame):
        self._frame = frame
        self.changes = 0

    def latest(self, n: int = 1):
        return [self._frame]

    def newest(self):
        return self._frame

    async def wait_first(self, timeout: float = 5):
        return self._frame

    async def wait_change_after(self, t: float, timeout: float, client_t=None):
        return None

    async def wait_for(self, predicate, timeout: float, poll=None):
        return self._frame


class _FakeExecutor:
    def __init__(self):
        self.killswitch = KillSwitch()
        self.held = SimpleNamespace(describe=lambda: "")
        self.executed: list[Command] = []

    async def execute(self, cmd: Command, frame: Frame | None) -> ExecResult:
        self.executed.append(cmd)
        return ExecResult(command=cmd, events=[], error=None)

    def release_all(self):
        return []


def _make_gate() -> SafetyGate:
    return SafetyGate(decider=None, confirm=lambda *_a, **_kw: True)


class _ScriptProvider:
    name = "fake:script"
    coordinate_space = "pixels"

    def __init__(self, replies: list[str]):
        self._replies = list(replies)
        self.calls = 0

    async def stream(self, messages, *, max_tokens: int = 600, **kwargs):
        idx = min(self.calls, len(self._replies) - 1)
        self.calls += 1
        yield self._replies[idx]


# ==================================================================== PHASE 1
def test_phase1_safe_eval_math_and_injection_guard():
    assert safe_eval_math("12 * 12 + 6") == 150
    assert safe_eval_math("round(sqrt(81) + 2^3, 2)") == 17.0
    assert safe_eval_math("mean([10, 20, 30])") == 20
    with pytest.raises(ValueError):
        safe_eval_math("__import__('os').system('echo hi')")
    with pytest.raises(ValueError):
        safe_eval_math("2 ** 10000")


def test_phase1_local_tools_fs_docs_and_security(tmp_path: Path):
    docs = tmp_path / "Documents"
    docs.mkdir()
    downloads = tmp_path / "Downloads"
    downloads.mkdir()

    # Create sample CSV, HTML, DOCX, XLSX
    (downloads / "sales.csv").write_text("item,qty,price\nPen,10,5\nBook,4,25\n", encoding="utf-8")
    (docs / "page.html").write_text("<html><body><h1>Hello</h1><p>World &amp; Freefall</p></body></html>", encoding="utf-8")

    docx_path = docs / "note.docx"
    with zipfile.ZipFile(docx_path, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>Phase 1 DOCX verified</w:t></w:r></w:p></w:body></w:document>",
        )

    xlsx_path = docs / "sheet.xlsx"
    with zipfile.ZipFile(xlsx_path, "w") as zf:
        zf.writestr(
            "xl/sharedStrings.xml",
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<si><t>Revenue</t></si><si><t>Total</t></si></sst>",
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="1"><c t="s"><v>0</v></c><c><v>420</v></c></row>'
            "</sheetData></worksheet>",
        )

    runner = LocalToolRunner(home=tmp_path, local_only=True)

    r_list = asyncio.run(runner.run("fs.list", {"path": "Downloads"}))
    assert r_list.ok and any(it["name"] == "sales.csv" for it in r_list.data["items"])

    r_csv = asyncio.run(runner.run("doc.csv_summary", {"path": "Downloads/sales.csv"}))
    assert r_csv.ok and r_csv.data["rows"] == 2 and r_csv.data["numeric"]["price"]["sum"] == 30.0

    r_docx = asyncio.run(runner.run("doc.extract_text", {"path": "Documents/note.docx"}))
    assert r_docx.ok and "Phase 1 DOCX verified" in r_docx.data["text"]

    r_xlsx = asyncio.run(runner.run("doc.extract_text", {"path": "Documents/sheet.xlsx"}))
    assert r_xlsx.ok and "Revenue | 420" in r_xlsx.data["text"]

    r_html = asyncio.run(runner.run("doc.extract_text", {"path": "Documents/page.html"}))
    assert r_html.ok and "World & Freefall" in r_html.data["text"]

    # Safe write + automatic .bak on overwrite
    r_w1 = asyncio.run(runner.run("fs.write", {"path": "Documents/report.md", "content": "v1"}))
    assert r_w1.ok and r_w1.mutated
    r_w2 = asyncio.run(runner.run("fs.write", {"path": "Documents/report.md", "content": "v2"}))
    assert r_w2.ok and r_w2.data["backup"] is not None
    assert (docs / "report.bak.md").read_text(encoding="utf-8") == "v1"

    r_search = asyncio.run(runner.run("fs.search", {"path": "Documents", "query": "v2"}))
    assert r_search.ok and any(h["file"] == "report.md" for h in r_search.data["hits"])

    # Security boundaries: block outside roots, sensitive files, executable writes, local_only web fetch
    r_outside = asyncio.run(runner.run("fs.read", {"path": "C:\\Windows\\System32\\drivers\\etc\\hosts"}))
    assert not r_outside.ok and "outside safe" in r_outside.summary.lower()

    r_env = asyncio.run(runner.run("fs.write", {"path": "Documents/.env", "content": "SECRET=1"}))
    assert not r_env.ok and "sensitive" in r_env.summary.lower()

    r_exe = asyncio.run(runner.run("fs.write", {"path": "Documents/bad.ps1", "content": "echo 1"}))
    assert not r_exe.ok and "blocked" in r_exe.summary.lower()

    r_web = asyncio.run(runner.run("web.fetch", {"url": "https://example.com"}))
    assert not r_web.ok and "local_only" in r_web.summary.lower()


def test_phase1_mcp_config_and_local_only_policy(tmp_path: Path):
    cfg = tmp_path / "mcp_servers.json"
    cfg.write_text(
        json.dumps(
            {
                "servers": {
                    "remote_api": {"transport": "http", "url": "https://mcp.example.com/mcp"},
                    "local_srv": {"transport": "http", "url": "http://127.0.0.1:8766/mcp"},
                    "disabled_srv": {"transport": "stdio", "command": "echo", "enabled": False},
                }
            }
        ),
        encoding="utf-8",
    )
    loaded = load_mcp_config(cfg)
    assert set(loaded) == {"remote_api", "local_srv"}

    mgr = McpClientManager(config_path=cfg, local_only=True)
    res = asyncio.run(mgr.call_tool("remote_api", "search", {}))
    assert not res["ok"] and "local_only" in res["error"]

    res_missing = asyncio.run(mgr.call_tool("unknown_srv", "ping", {}))
    assert not res_missing["ok"] and "not configured" in res_missing["error"]


def test_phase1_command_parser_and_brain_tool_run(tmp_path: Path):
    cmd = parse_line('tool "calc.eval" "25 * 4"', width=1280, height=720)
    assert isinstance(cmd, Command) and cmd.verb == "tool" and cmd.args["name"] == "calc.eval"

    cmd_no_arg = parse_line('tool "mcp.list"', width=1280, height=720)
    assert isinstance(cmd_no_arg, Command) and cmd_no_arg.args["arg"] == "{}"

    prov = _ScriptProvider(
        [
            'tool "calc.eval" "25 * 4"',
            'answer "The result is 100."\ndone "Calculated 25 * 4 = 100"',
        ]
    )
    exe = _FakeExecutor()
    brain = Brain(
        provider=prov,
        decider=None,
        ring=_FakeRing(_make_frame()),
        executor=exe,
        gate=_make_gate(),
        clock=SessionClock(),
        config=BrainConfig(dry_run=False, verify_done=True, max_turns=4),
        local_tools=LocalToolRunner(home=tmp_path, local_only=True),
    )
    res = asyncio.run(brain.run("Calculate 25 * 4"))
    assert res.status == "done"
    assert res.verified_p == 1.0
    gui_clicks = [c for c in exe.executed if c.verb in ("click", "double", "type", "press")]
    assert gui_clicks == []  # 0 GUI clicks needed!


# ==================================================================== PHASE 2
def test_phase2_hierarchical_planner_and_checkpoints():
    assert not should_decompose("Open Chrome")
    assert should_decompose("Read sales.csv from Downloads and then summarize totals and save report.md")
    assert should_decompose("Downloads se CSV padho aur fir summary banao aur report save karo")

    plan = decompose_heuristic("Open Downloads and then read sales.csv and finally write summary.md")
    assert len(plan.stages) == 3
    assert plan.active_stage is not None and plan.active_stage.id == 1
    assert "Plan Checkpoints:" in plan.format_for_context()

    # Semantic verifier advances Stage 1 on open
    ok, note = semantic_check_stage(
        plan.active_stage,
        turn_verbs={"open"},
        confirmed=['open "Downloads" (ok)'],
        feedback=[],
    )
    assert ok and note
    nxt = plan.advance_stage(note, turn=1)
    assert nxt is not None and nxt.id == 2

    # Stage pivot keeps completed stage 1 intact and retries stage 2
    can_retry, hint = plan.pivot_active_stage("button unresponsive")
    assert can_retry and "Stage 2/3" in hint
    assert plan.stages[0].status == "done"
    assert plan.active_stage.attempts == 2

    # Exhausting stage 2 marks failed
    can_retry2, _ = plan.pivot_active_stage("still stuck")
    assert not can_retry2 and plan.stages[1].status == "failed"

    # Budget extension works cleanly up to HIERARCHICAL_MAX_TURNS
    ext = plan.extend_budget(18)
    assert ext == 24 and ext <= HIERARCHICAL_MAX_TURNS


def test_phase2_decompose_with_provider_and_brain_integration(tmp_path: Path):
    plan_prov = _ScriptProvider(
        ['[{"title":"Read CSV","cue":"tool output received"},{"title":"Write summary","cue":"file created"}]']
    )
    plan = asyncio.run(decompose_with_provider(plan_prov, "Read CSV and write summary"))
    assert len(plan.stages) == 2 and plan.stages[0].title == "Read CSV"

    # Full Brain multi-stage run logs plan_created & plan_checkpoint
    events: list[tuple[str, dict]] = []
    docs = tmp_path / "Documents"
    docs.mkdir()
    (docs / "data.txt").write_text("alpha 42", encoding="utf-8")

    prov = _ScriptProvider(
        [
            'tool "fs.read" "{\\"path\\":\\"Documents/data.txt\\"}"',
            'tool "fs.write" "{\\"path\\":\\"Documents/out.txt\\",\\"content\\":\\"done 42\\"}"\ndone "Read and wrote summary"',
        ]
    )
    brain = Brain(
        provider=prov,
        decider=None,
        ring=_FakeRing(_make_frame()),
        executor=_FakeExecutor(),
        gate=_make_gate(),
        clock=SessionClock(),
        config=BrainConfig(dry_run=False, verify_done=True, max_turns=5),
        local_tools=LocalToolRunner(home=tmp_path, local_only=True),
    )
    orig_log = brain._log

    def _capture_log(type_, **fields):
        events.append((type_, fields))
        orig_log(type_, **fields)

    brain._log = _capture_log
    res = asyncio.run(brain.run("Read Documents/data.txt and then write Documents/out.txt"))
    assert res.status == "done"
    assert any(t == "plan_created" for t, _ in events)
    assert any(t == "plan_checkpoint" for t, _ in events)
    assert (docs / "out.txt").read_text(encoding="utf-8") == "done 42"


# ==================================================================== PHASE 3
def test_phase3_zoom_crop_geometry_and_multi_model_parsers():
    frame = _make_frame(1920, 1080)
    zc = crop_zoom_region(frame, 960, 540, crop_ratio=0.30, upscale=2.0)
    assert zc.crop_w > 0 and zc.crop_h > 0
    assert zc.out_w >= zc.crop_w

    # Center of zoomed crop maps right back to (960, 540) within 1 px in BOTH spaces
    fx, fy = zc.map_to_full_frame(zc.out_w / 2.0, zc.out_h / 2.0, space="pixels")
    assert abs(fx - 960) <= 1 and abs(fy - 540) <= 1

    nx, ny = zc.map_to_full_frame(500, 500, space="norm1000")
    assert abs(nx - 960) <= 1 and abs(ny - 540) <= 1

    # Multi-model parser formats (Gemini, UI-TARS, GTA1, GUI-Actor, bbox)
    assert parse_point_from_text("312 198") == (312.0, 198.0)
    assert parse_point_from_text("click(start_box='(420, 260)')") == (420.0, 260.0)
    assert parse_point_from_text("<point>510 490</point>") == (510.0, 490.0)
    assert parse_point_from_text("target box [100, 200, 300, 400]") == (200.0, 300.0)

    # Auto-zoom trigger rules
    assert should_auto_zoom(verb="zoom_click", x=100, y=100, frame=frame, active_elements=())
    assert should_auto_zoom(
        verb="click", x=400, y=300, frame=frame, active_elements=(), app_name="blender.exe", task="Click extrude"
    )
    assert not should_auto_zoom(
        verb="click",
        x=405,
        y=305,
        frame=frame,
        active_elements=({"n": 1, "x": 390, "y": 290, "w": 40, "h": 30},),
        app_name="blender.exe",
        task="Click extrude",
    )


def test_phase3_zoom_click_parser_and_brain_refinement():
    lp = LineParser(width=1920, height=1080, space="norm1000")
    parsed = lp.feed('zoom_click 500 500 "Extrude icon"\n')
    assert len(parsed) == 1 and isinstance(parsed[0], Command)
    assert parsed[0].verb == "zoom_click"
    assert abs(parsed[0].args["x"] - 960) <= 2 and abs(parsed[0].args["y"] - 540) <= 2

    # End-to-end 2-stage refinement inside Brain
    frame = _make_frame(1280, 720)
    prov = _ScriptProvider(
        [
            'zoom_click 640 360 "Tiny render button"',
            "420 260",  # Stage-2 zoomed crop response
            'done "Clicked refined icon"',
        ]
    )
    exe = _FakeExecutor()
    brain = Brain(
        provider=prov,
        decider=None,
        ring=_FakeRing(frame),
        executor=exe,
        gate=_make_gate(),
        clock=SessionClock(),
        config=BrainConfig(dry_run=False, verify_done=False, max_turns=3),
    )
    res = asyncio.run(brain.run("Click tiny render button in Blender"))
    assert res.status == "done"
    clicks = [c for c in exe.executed if c.verb == "click"]
    assert len(clicks) == 1
    assert (clicks[0].args["x"], clicks[0].args["y"]) != (640, 360)


def test_phase3_colab_notebook_has_gta1_and_gui_actor_presets():
    nb_path = Path(__file__).resolve().parents[1] / "colab" / "freefall_colab_gpu.ipynb"
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    src = "\n".join("".join(c.get("source", [])) for c in nb["cells"])
    assert "gta1_l4" in src and "HelloKKMe/GTA1-7B" in src
    assert "gui_actor_l4" in src and "microsoft/GUI-Actor-7B-Qwen2.5-VL" in src
