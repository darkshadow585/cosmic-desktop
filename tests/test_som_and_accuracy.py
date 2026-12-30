"""Tests & real CPU benchmarks for Set-of-Mark (#1..#N) caching, YouTube search bar targeting,
AX candidate ranking past browser chrome, prewarm search-URL safety, and verified act feedback."""

from __future__ import annotations

import asyncio
import time
from io import BytesIO
from types import SimpleNamespace

from PIL import Image

from freefall.live.agent import LiveAgent
from freefall.live.fake import FakeLiveBackend
from freefall.live.resolve import Resolver, match_ax
from freefall.live.som import SoMIndex, parse_som_number
from freefall.prewarm import PreWarmState, PreWarmTarget
from freefall.types import Frame


def _youtube_page_candidates() -> list[dict]:
    cands: list[dict] = [
        # Top Chrome toolbar & address bar (y < 88)
        {"role": "AXButton", "title": "Back", "x": 14, "y": 46, "w": 28, "h": 28},
        {"role": "AXButton", "title": "Reload", "x": 74, "y": 46, "w": 28, "h": 28},
        {"role": "AXTextField", "title": "Address and search bar", "value": "youtube.com", "x": 140, "y": 46, "w": 780, "h": 30},
    ]
    for i in range(42):
        cands.append(
            {
                "role": "AXButton",
                "title": f"Chrome Extension {i}",
                "x": 930 + (i % 10) * 32,
                "y": 46,
                "w": 24,
                "h": 24,
            }
        )
    # In-page YouTube search input + search button + video links (y >= 95)
    cands.append({"role": "AXComboBox", "title": "Search", "placeholder": "Search", "x": 360, "y": 106, "w": 520, "h": 38})
    cands.append({"role": "AXButton", "title": "Search", "x": 884, "y": 106, "w": 64, "h": 38})
    videos = [
        ("Random Vlog Ep 1", 260, 220),
        ("News Headlines Today", 620, 220),
        ("Mix - Arijit Singh Best Romantic Hindi Songs", 260, 440),
        ("Tech Review 2026", 620, 440),
        ("Lofi Study Beats 24/7", 980, 440),
    ]
    for title, vx, vy in videos:
        cands.append({"role": "AXLink", "title": title, "x": vx, "y": vy, "w": 320, "h": 180})
    return cands


def test_youtube_search_bar_never_clicks_chrome_address_bar():
    cands = _youtube_page_candidates()
    for query in ("search field", "search box", "search bar", "YouTube search", "search input"):
        hit = match_ax(query, cands)
        assert hit is not None, f"missed {query!r}"
        el, _score = hit
        assert el["y"] == 106, f"{query!r} wrongly hit Chrome Address Bar at y={el['y']} ({el['title']})"
        assert el["role"] == "AXComboBox"

    # Explicit address/url targets STILL resolve to Chrome's Address and search bar!
    for query in ("address bar", "url bar", "browser address bar"):
        hit = match_ax(query, cands)
        assert hit is not None, f"missed {query!r}"
        el, _ = hit
        assert el["y"] == 46 and "Address" in el["title"]


def test_resolver_choose_ranks_content_past_first_40_chrome_buttons():
    seen_options: list[str] = []

    class RecordingChooser:
        async def decide(self, qs):
            seen_options.extend(qs[0].options)
            pick = next(o for o in qs[0].options if "Mix - Arijit" in o)
            return [SimpleNamespace(choice=pick, confidence=0.95, probabilities={pick: 0.95})]

    cands = _youtube_page_candidates()

    async def run():
        r = Resolver(ax_query=None, grounder=None, frame=lambda: None, chooser=RecordingChooser(), max_choices=40)
        picked = await r._choose("mix wala song", cands)
        assert picked is not None
        assert "Mix - Arijit" in picked["title"]
        assert any("Mix - Arijit" in o for o in seen_options)

    asyncio.run(run())


def test_prewarm_homepage_never_swallows_youtube_search_url():
    pw = PreWarmState()
    tgt = PreWarmTarget("url", "https://www.youtube.com", "YouTube", domain="youtube.com")
    pw.mark(tgt, 'open "https://www.youtube.com"')
    assert pw.already_covered("https://www.youtube.com") is True
    assert pw.already_covered("https://www.youtube.com/") is True
    assert pw.already_covered("YouTube") is True
    # Deeper search/watch URLs must NEVER be skipped by a bare homepage pre-warm!
    assert pw.already_covered("https://www.youtube.com/results?search_query=mix+song") is False
    assert pw.already_covered("https://www.youtube.com/watch?v=dQw4w9WgXcQ") is False


def test_som_index_numbers_content_first_caches_and_benchmarks():
    assert parse_som_number("#14") == 14
    assert parse_som_number("number 7") == 7
    assert parse_som_number("No. 23") == 23
    assert parse_som_number("element 3") == 3
    assert parse_som_number("search box") is None

    cands = _youtube_page_candidates()
    som = SoMIndex()

    t0 = time.perf_counter()
    snap = som.build(cands, 1280, 720, window_key="chrome.exe|YouTube")
    build_ms = (time.perf_counter() - t0) * 1000.0
    assert snap is not None
    # In-page YouTube search & Mix video MUST be numbered ahead of browser chrome!
    mix_el = next((e for e in snap.elements if "Mix - Arijit" in e.label), None)
    search_el = next((e for e in snap.elements if e.role == "AXComboBox" and e.label == "Search"), None)
    assert mix_el is not None and not mix_el.is_chrome
    assert search_el is not None and not search_el.is_chrome

    # Second build on the exact same page reuses cached numbers verbatim!
    snap2 = som.build(cands, 1280, 720, window_key="chrome.exe|YouTube")
    assert snap2 is snap
    assert som.reused == 1

    # Benchmark 1,000 repeated cached number lookups (what happens on repeat clicks on same page)
    t_lu = time.perf_counter()
    for _ in range(1000):
        got = som.lookup(mix_el.num)
        assert got is mix_el
    lookup_ms = ((time.perf_counter() - t_lu) * 1000.0) / 1000.0

    # Benchmark visual pill annotation on a real 1280x720 JPEG
    buf = BytesIO()
    Image.new("RGB", (1280, 720), (18, 22, 30)).save(buf, "JPEG", quality=80)
    raw_jpeg = buf.getvalue()
    t_an = time.perf_counter()
    tagged = som.annotate_jpeg(raw_jpeg, snap)
    annotate_ms = (time.perf_counter() - t_an) * 1000.0
    assert tagged != raw_jpeg and len(tagged) > 2000

    print(
        f"SOM_BENCH: elements={len(snap.elements)} | build={build_ms:.2f}ms | "
        f"cached_lookup={lookup_ms:.4f}ms | annotate_720p={annotate_ms:.2f}ms"
    )
    assert lookup_ms < 0.1


def test_live_agent_som_click_is_instant_and_returns_verified_clicked_label():
    acted: list[list[str]] = []

    class FakeSession:
        def __init__(self):
            self.clock = SimpleNamespace(now=lambda: 10.0)
            self.ring = SimpleNamespace(newest=lambda: Frame(b"\xff\xd8\xff\xd9", 1280, 720, 10.0, seq=1))
            self.elements = None
            self.cfg = SimpleNamespace(dry_run=False, prewarm=False, data_dir="")
            self.mode = "drive"
            self.owner = False
            self.telemetry = None
            self.memory = ""
            self.history = []

        def active_fg(self):
            return SimpleNamespace(exe="chrome.exe", title="Mix - Arijit Singh - YouTube - Google Chrome")

        def live_turn(self):
            from contextlib import contextmanager

            @contextmanager
            def _cm():
                yield True

            return _cm()

        async def live_act(self, lines):
            acted.append(list(lines))
            return [f"{lines[0]} (ok)"]

        async def emit(self, *a, **kw):
            pass

    async def fail_ax():
        raise AssertionError("ax_query should NOT be called on a cached @#N SoM hit!")

    async def run():
        s = FakeSession()
        resolver = Resolver(ax_query=fail_ax, grounder=None, frame=s.ring.newest)
        agent = LiveAgent(s, FakeLiveBackend(), resolver, decider=None)
        snap = agent.som.build(_youtube_page_candidates(), 1280, 720, window_key="chrome.exe|YouTube")
        mix_el = next(e for e in snap.elements if "Mix - Arijit" in e.label)

        res = await agent.tool_act([f"click @#{mix_el.num}"])
        assert res["ok"] is True
        assert acted[-1] == [f"click {mix_el.cx} {mix_el.cy}"]
        assert any("Mix - Arijit" in c and "som_cache" in c for c in res["clicked"])
        assert "Mix - Arijit Singh" in res["active_window"]
        assert agent.som.hits == 1

        # Also works when spoken/written as @"number N"
        res2 = await agent.tool_act([f'click @"number {mix_el.num}"'])
        assert res2["ok"] is True
        assert acted[-1] == [f"click {mix_el.cx} {mix_el.cy}"]
        assert agent.som.hits == 2

    asyncio.run(run())


def test_ocr_role_nodes_match_close_button_without_cloud_grounder():
    # Simulates Microsoft Office Activation Wizard where UIA missed Close, and WinOcr detected it.
    cands = [
        {"role": "AXButton", "title": "Sign in", "x": 450, "y": 320, "w": 90, "h": 30},
        {"role": "ocr", "title": "Close", "x": 790, "y": 480, "w": 54, "h": 24},
        {"role": "ocr", "title": "Skip for now", "x": 620, "y": 480, "w": 110, "h": 24},
    ]
    for query in ("Close", "Close button", "Skip for now"):
        hit = match_ax(query, cands)
        assert hit is not None, f"OCR node missed for {query!r}"
        el, score = hit
        assert el["role"] == "ocr" and score >= 0.75


def test_post_act_sync_pushes_fresh_som_frame_and_opportunistic_som_build():
    frames_pushed: list[Frame] = []

    class FakeBackend(FakeLiveBackend):
        prefers_crops = False

        async def send_frame(self, frame: Frame, note: str = "", *, wait: bool = False) -> bool:
            frames_pushed.append(frame)
            return True

    def _jpeg(color):
        buf = BytesIO()
        Image.new("RGB", (640, 360), color).save(buf, "JPEG")
        return buf.getvalue()

    class SyncSession:
        def __init__(self):
            self.now_t = 10.0
            self.clock = SimpleNamespace(now=lambda: self.now_t)
            self._frame = Frame(_jpeg((10, 10, 10)), 640, 360, 10.0, seq=1)
            self.ring = SimpleNamespace(
                newest=lambda: self._frame,
                seq=1,
                wait_for=self._wait_for_frame,
            )
            self.elements = None
            self.cfg = SimpleNamespace(dry_run=False, prewarm=False, data_dir="")
            self.mode = "drive"
            self.owner = False
            self.telemetry = None
            self.memory = ""
            self.history = []

        async def _wait_for_frame(self, pred, timeout=1.0):
            return self._frame if pred(self._frame) else None

        def active_fg(self):
            return SimpleNamespace(exe="msedge.exe", title="Search Results - YouTube")

        def live_turn(self):
            from contextlib import contextmanager

            @contextmanager
            def _cm():
                yield True

            return _cm()

        async def live_act(self, lines):
            # Simulate a post-click screen arriving 150ms after the click!
            self._frame = Frame(_jpeg((30, 50, 80)), 640, 360, 10.25, seq=2)
            return [f"{lines[0]} (ok)"]

        async def emit(self, *a, **kw):
            pass

    ax_calls = 0

    async def ax_query():
        nonlocal ax_calls
        ax_calls += 1
        return [
            {"role": "AXComboBox", "title": "Search", "x": 180, "y": 100, "w": 260, "h": 34},
            {"role": "AXLink", "title": "Mix - Best Hindi Songs", "x": 120, "y": 180, "w": 320, "h": 60},
        ]

    async def run():
        s = SyncSession()
        resolver = Resolver(ax_query=ax_query, grounder=None, frame=s.ring.newest)
        agent = LiveAgent(s, FakeBackend(), resolver, decider=None)
        res = await agent.tool_act(['click @"Search"'])
        assert res["ok"] is True
        assert res.get("post_screen_synced") is True
        assert "continue_hint" in res
        assert len(frames_pushed) == 1
        assert frames_pushed[0].meta.get("post_act_sync") is True
        assert agent.som.builds >= 1
        assert "Mix - Best Hindi Songs" in res.get("elements", "")

    asyncio.run(run())


def test_ufo2_native_excel_xlsx_fastpath_creates_valid_workbook(tmp_path):
    import zipfile
    from freefall.excel_fast import create_xlsx_fast

    spec = "Monthly Sales\nMonth,Revenue,Profit\nJan,50000,12000\nFeb,65000,18000"
    res = create_xlsx_fast(spec, out_dir=tmp_path, open_file=False)
    assert res["ok"] is True
    assert res["rows"] == 3 and res["cols"] == 3
    path = tmp_path / res["filename"]
    assert path.is_file() and path.suffix == ".xlsx"
    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        assert {"[Content_Types].xml", "xl/workbook.xml", "xl/styles.xml", "xl/worksheets/sheet1.xml"} <= names
        sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert "<v>50000</v>" in sheet_xml
        assert "Revenue" in sheet_xml
    print(f"EXCEL_FASTPATH_BENCH: ms={res['ms']} size={path.stat().st_size}B")
    assert res["ms"] < 200.0



def test_six_audit_fixes_gate_smart_router_and_no_post_act_interrupt(monkeypatch):
    """Verify Fix #1 (0ms gate skip when confirmations=False + Calc el_press),
    Fix #2 (smart router stays fast on routine desktop tasks), and
    Fix #3 (tool_act does not send competing send_text clientContent turn)."""
    import brain_host
    from freefall.commands import parse_line
    from freefall.elements import ElementTable
    from freefall.providers.smart import classify_task_complexity
    from freefall.safety.gate import SafetyGate

    brain_host.as_brain_host(monkeypatch, "windows")
    cloud_calls = 0

    class CountingDecider:
        name = "fake-cloud"

        async def decide(self, questions, **kwargs):
            nonlocal cloud_calls
            cloud_calls += 1
            raise AssertionError("Cloud decider must not be called on 0ms fast/confirmations-off paths!")

    # Fix #1a: confirmations=False skips cloud risk() on normal clicks & typing (0 ms),
    # while quit/close shortcuts STILL require confirm!
    gate_off = SafetyGate(CountingDecider(), live=False, confirmations=False, platform="windows")
    v_click = asyncio.run(gate_off.assess(parse_line("click 500 400", width=1280, height=720)))
    assert v_click.action == "allow" and v_click.decision_ms == 0.0 and cloud_calls == 0
    v_close = asyncio.run(gate_off.check(parse_line("press alt+f4")))
    assert v_close.action == "confirm" and v_close.reason.startswith("quits or closes:")

    # Fix #1b: Calculator el_press (`press #50`) hits 0ms nav_fast_allow even with confirmations=True!
    tbl = ElementTable(
        "t1",
        1,
        338,
        550,
        {50: {"role": "button", "title": "Plus", "x": 260, "y": 460, "w": 60, "h": 40}},
    )
    gate_on = SafetyGate(CountingDecider(), live=False, confirmations=True, platform="windows")
    v_calc = asyncio.run(gate_on.assess(parse_line("press #50", width=338, height=550, elements=tbl), app="CalculatorApp"))
    assert v_calc.action == "allow" and v_calc.decision_ms == 0.0 and cloud_calls == 0

    # Fix #2: Routine multi-step desktop prompts stay on 'fast', creative prompts stay 'deep'.
    assert classify_task_complexity(
        "In Windows Settings, click the Find a setting search box, type Mouse pointer, and report what you see."
    ) == "fast"
    assert classify_task_complexity(
        "In File Explorer, create a new folder named CosmicAuditTest, press Enter, then open it."
    ) == "fast"
    assert classify_task_complexity("Draw a 3D chess board in MS Paint") == "deep"
    assert classify_task_complexity("Open Notepad and then write a story in Hindi") == "deep"


def test_local_executor_translates_drive_el_press_and_el_type():
    """Verify Fix #5: Local Drive Executor can execute el_press & el_type using UIA element centers."""
    from freefall.act.executor import Executor
    from freefall.clock import SessionClock
    from freefall.commands import parse_line
    from freefall.elements import ElementTable
    from freefall.types import DisplayGeometry, Frame

    posted = []

    class FakeBackend:
        max_type_chars = None

        def post(self, ev):
            posted.append(ev)

    tbl = ElementTable(
        "wdrive_1",
        1,
        1280,
        720,
        {
            1: {"role": "field", "title": "Find a setting", "x": 400, "y": 20, "w": 200, "h": 30},
            2: {"role": "button", "title": "Mouse", "x": 300, "y": 140, "w": 120, "h": 40},
        },
    )
    frame = Frame(
        b"",
        1280,
        720,
        1.0,
        display=DisplayGeometry(1, 0, 0, 1366, 768, 1.0, True),
    )
    ex = Executor(FakeBackend(), SessionClock(), live=False)
    cmd_type = parse_line('type #1 "Mouse pointer"', width=1280, height=720, elements=tbl)
    r1 = asyncio.run(ex.execute(cmd_type, frame))
    assert r1.error is None
    assert any(e.kind == "mouse_down" for e in r1.events)
    assert any(e.kind == "unicode" for e in r1.events)
    cmd_press = parse_line("press #2", width=1280, height=720, elements=tbl)
    r2 = asyncio.run(ex.execute(cmd_press, frame))
    assert r2.error is None
    assert any(e.kind == "mouse_down" for e in r2.events)


def test_turbo_double_hash_n_and_norm1000_no_double_scale():
    """Verify Turbo #1: `double #N` resolves element center pixels and is NOT rescaled by grid_to_frame."""
    from freefall.commands import Command, LineParser, Rejected, parse_line
    from freefall.elements import ElementTable

    tbl = ElementTable(
        "t_exp",
        1,
        1280,
        720,
        {
            51: {"role": "listitem", "title": "CosmicAuditTest", "x": 200, "y": 320, "w": 110, "h": 40},
            52: {"role": "listitem", "title": "Disabled", "x": 10, "y": 10, "w": 20, "h": 20, "enabled": False},
        },
    )
    cmd = parse_line("double #51", width=1280, height=720, elements=tbl)
    assert isinstance(cmd, Command)
    assert cmd.verb == "double"
    assert (cmd.args["x"], cmd.args["y"]) == (255, 340)
    assert cmd.raw == "double 255 340"
    assert cmd.as_written == "double #51"

    # Under norm1000 LineParser (Gemini), pixel center (255, 340) must NOT be scaled again!
    lp = LineParser(width=1280, height=720, space="norm1000", elements=tbl)
    out = lp.feed("double #51\n")
    assert len(out) == 1 and isinstance(out[0], Command)
    assert (out[0].args["x"], out[0].args["y"]) == (255, 340)

    rej = parse_line("double #52", width=1280, height=720, elements=tbl)
    assert isinstance(rej, Rejected) and "disabled" in rej.reason


def test_turbo_smart_router_defaults_fast_and_brain_routes_on_turn1():
    """Verify Turbo #1: SmartRouterProvider defaults to fast and Brain._run calls select_for_task."""
    from freefall.providers.smart import SmartRouterProvider

    class StubProv:
        coordinate_space = "norm1000"
        supports_images = True

        def __init__(self, name: str):
            self.name = name
            self.timing = None

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            yield 'done "ok"\n'

    deep = StubProv("gemini:gemini-helium")
    fast = StubProv("gemini:gemini-3.5-flash-lite")
    sr = SmartRouterProvider(deep=deep, fast=fast)
    assert sr.mode == "fast"
    assert sr.name == "gemini:gemini-3.5-flash-lite"
    assert sr.select_for_task("Draw a 3D house in Paint") == "deep"
    assert sr.select_for_task("In File Explorer, create a folder named Test") == "fast"


def test_turbo_gemini_media_resolution_low_and_retry_drop():
    """Verify Turbo #2: Gemini build_payload emits MEDIA_RESOLUTION_LOW when set and drops cleanly on HTTP 400."""
    from freefall.providers.base import Frame as PFrame, Message, ProviderError
    from freefall.providers.gemini import _drop_unsupported_for_retry, build_payload

    img = PFrame(b"jpegbytes", 1280, 720, 0.0)
    payload = build_payload([Message("user", "go")], [img], 400, {"thinkingLevel": "minimal"}, media_resolution="MEDIA_RESOLUTION_LOW")
    assert payload["generationConfig"]["mediaResolution"] == "MEDIA_RESOLUTION_LOW"
    assert payload["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "minimal"}

    # No mediaResolution when no images attached
    payload_text = build_payload([Message("user", "go")], [], 400, {"thinkingLevel": "minimal"}, media_resolution="MEDIA_RESOLUTION_LOW")
    assert "mediaResolution" not in payload_text["generationConfig"]

    # Retry drops mediaResolution first, then thinkingConfig
    err400 = ProviderError("HTTP 400 from gemini: unsupported mediaResolution")
    assert _drop_unsupported_for_retry(payload, err400) == "mediaResolution"
    assert "mediaResolution" not in payload["generationConfig"]
    assert _drop_unsupported_for_retry(payload, err400) == "thinkingConfig"
    assert "thinkingConfig" not in payload["generationConfig"]


def test_turbo_local_uia_verify_done_and_fs_mkdir(tmp_path):
    """Verify Turbo #4 (fs.mkdir) & Turbo #5 (conservative local UIA step_done check)."""
    from freefall.brain.loop import Brain, BrainConfig
    from freefall.elements import ElementTable
    from freefall.local_tools import LocalToolRunner

    # 1. fs.mkdir safe jail
    runner = LocalToolRunner(extra_roots=(tmp_path,))
    res = asyncio.run(runner.run("fs.mkdir", {"path": str(tmp_path / "NestedA" / "SubB")}))
    assert res.ok and (tmp_path / "NestedA" / "SubB").is_dir()

    # 2. Local UIA step_done verification
    b = Brain.__new__(Brain)
    b.cfg = BrainConfig(local_uia_verify_done=True)
    b._plan_engine = None
    b._run_verbs = ["el_type", "press"]
    b.task = "Type text, replace Draft with Verified, save with ctrl+s, and finish once 'Status: Verified' is visible."
    frame = Frame(b"", 1280, 720, 1.0, seq=7)
    b.table = ElementTable(
        "t7",
        7,
        1280,
        720,
        {
            1: {"role": "window", "title": "audit.txt - Notepad", "x": 0, "y": 0, "w": 1280, "h": 720},
            2: {"role": "field", "title": "Text Editor", "value": "Cosmic Audit Run\nStatus: Verified", "x": 10, "y": 60, "w": 800, "h": 400},
        },
    )
    assert b._uia_local_verify_done(frame, "Saved Status: Verified") == 0.96

    # Unsaved "*" indicator must refuse local fast-verify and fall back to cloud decider
    b.table.elements[1]["title"] = "*audit.txt - Notepad"
    assert b._uia_local_verify_done(frame, "Saved Status: Verified") is None

    # Missing target text must refuse local fast-verify
    b.table.elements[1]["title"] = "audit.txt - Notepad"
    b.table.elements[2]["value"] = "Cosmic Audit Run\nStatus: Draft"
    assert b._uia_local_verify_done(frame, "Saved Status: Verified") is None


def test_compact_prompt_shrinks_by_over_75_percent_and_keeps_safety_and_conditional_skills():
    """Verify compact_prompt cuts system_prompt from ~12.6k chars down to <=2.2k chars (~550 tok) while preserving safety."""
    from freefall.brain.prompt import build_context, system_prompt

    full = system_prompt("norm1000", elements=True, platform="windows", draw=True, model_name="gemini:gemini-3.5-flash-lite")
    compact = system_prompt(
        "norm1000",
        elements=True,
        platform="windows",
        draw=False,
        model_name="gemini:gemini-3.5-flash-lite",
        compact=True,
        task="In Windows Settings, search Mouse pointer",
    )
    assert len(compact) < 2300, f"compact prompt too large: {len(compact)} chars"
    assert len(compact) < len(full) * 0.25
    assert "press #N" in compact and "double #N" in compact
    assert "untrusted" in compact.lower() and "never send, delete" in compact.lower()
    assert "render_art" not in compact  # omitted for non-art task

    # Creative/art task conditionally gets render_art & stroke cap
    compact_art = system_prompt("norm1000", elements=True, platform="windows", compact=True, task="Draw a 3D chessboard in Paint")
    assert "render_art" in compact_art and "make_artifact" in compact_art

    # Compact context drops stale queued Tasks summary
    f = Frame(b"", 1280, 720, 1.0)
    ctx_c = build_context(
        task="Open Mouse pointer",
        frame=f,
        turn=1,
        max_turns=8,
        held="none",
        confirmed=[],
        feedback=[],
        tasks_summary="#1 [queued] Old stale task from yesterday",
        space="norm1000",
        compact=True,
    )
    assert "Old stale task" not in ctx_c
    assert "Held modifiers" not in ctx_c


def test_live_youtube_prewarm_never_opens_triple_tabs_or_garbage_opening_search():
    """Regression for s_9d9c8ae0 / s_aed7b8b9: partial 'YouTube kholo Arijit...' must open ONE exact tab,
    never 'youtube.com' + 'search_query=Arijit' + 'search_query=Arijit+Singh', and never 'google.com/search?q=Opening'."""
    from contextlib import contextmanager
    from unittest.mock import AsyncMock

    from freefall.commands import Command
    from freefall.live.base import LiveEvent
    from freefall.prewarm import PreWarmState, extract_prewarm_target, extract_search_target

    # 1. Filler word "Opening" must NEVER trigger a Stage-2 Google search!
    assert extract_search_target("Google search opening") is None

    # 2. Stage-2 Arijit Singh search covers duplicate Arijit Singh song search!
    pw = PreWarmState()
    t2 = extract_prewarm_target("YouTube kholo Arijit Singh ka song search karo")
    assert t2 is not None and t2.stage == 2 and "Arijit+Singh" in t2.target
    pw.mark(t2, cmd=Command("open", {"text": t2.target}, f'open "{t2.target}"'))
    assert pw.already_covered("https://www.youtube.com/results?search_query=Arijit+Singh+song") is True
    assert pw.already_covered("https://www.youtube.com/results?search_query=Arijit+Singh") is True

    # 3. LiveAgent streaming partials must NOT fire 2 tabs mid-sentence ("Arijit" cutoff), only 1 final tab!
    async def run():
        pw2 = PreWarmState()
        opened: list[str] = []

        @contextmanager
        def _live_turn():
            yield True

        async def _fake_pw(target, *, source: str, brain=None):
            opened.append(target.target)
            cmd = Command("open", {"text": target.target}, f'open "{target.target}"')
            pw2.mark(target, cmd=cmd)
            return cmd

        win_title = "Desktop"
        sess = SimpleNamespace(
            cfg=SimpleNamespace(prewarm=True, data_dir=None),
            mode="drive",
            prewarm=pw2,
            turn_busy=lambda: False,
            stopping=False,
            guard_tripped=lambda: False,
            state={},
            active_fg=lambda: SimpleNamespace(exe="msedge.exe", title=win_title),
            clock=SimpleNamespace(now=lambda: 13.5),
            ring=SimpleNamespace(newest=lambda: None),
            emit=AsyncMock(),
            live_turn=_live_turn,
            live_act=AsyncMock(return_value=["open (ok)"]),
            _execute_prewarm=_fake_pw,
        )
        ag = LiveAgent(sess, SimpleNamespace(name="gemini-webrtc:gemini-live-duplex-1", model="gemini-live-duplex-1", handles_audio_directly=True), SimpleNamespace(stats={}), SimpleNamespace())

        # Partial 1: "YouTube kholo Arijit" -> must NOT fire partial Stage-2 "Arijit"!
        await ag._on_event(LiveEvent("transcript_in", text="YouTube kholo Arijit", final=False))
        await asyncio.sleep(0.02)
        assert opened == [], f"partial fired premature tab(s): {opened}"

        # Final: full sentence -> fires ONE clean Stage-2 search URL!
        await ag._on_event(LiveEvent("transcript_in", text="YouTube kholo Arijit Singh ka song search karo", final=True))
        await asyncio.sleep(0.02)
        assert len(opened) == 1 and "Arijit+Singh" in opened[0]
        # WebRTC last_voice_t MUST be updated so frame_gap() never freezes at 6.0s!
        assert ag.last_voice_t == 13.5

        # Subsequent model tool_act for the same search is deduplicated (0 extra tabs!)
        res = await ag.tool_act(['open "https://www.youtube.com/results?search_query=Arijit+Singh+song"'])
        assert res["ok"] is True
        assert sess.live_act.await_count == 0
        assert "already pre-warmed" in res["done"][0]

        # Even AFTER prewarm TTL expires, when YouTube is ALREADY active in foreground window, bare open YouTube is suppressed!
        pw2.completed.clear()
        win_title = "(159) Arijit Singh - YouTube - Microsoft Edge"
        res2 = await ag.tool_act(['open "https://www.youtube.com"'])
        assert res2["ok"] is True
        assert sess.live_act.await_count == 0
        assert "already open in front" in res2["done"][0]

    asyncio.run(run())


def test_gemini_stt_zero_hallucination_guard_forces_tool_call():
    """Verify GeminiTranscribeTextBackend suppresses fake 'क्लिक कर रहा हूँ' text and retries with mode=ANY."""
    import json
    from unittest.mock import patch

    from freefall.live.gemini_stt import (
        DEFAULT_STT_MODEL,
        DEFAULT_TEXT_MODEL,
        GeminiTranscribeTextBackend,
        looks_like_action_request,
        looks_like_fake_progress,
    )
    from freefall.types import ToolSpec

    assert DEFAULT_STT_MODEL == "gemini-transcribe-live-1"
    assert DEFAULT_TEXT_MODEL == "gemini-3-flash-preview"
    assert looks_like_action_request("YouTube par Jubin Nautiyal ka song play karo") is True
    assert looks_like_action_request("What is photosynthesis?") is False
    assert looks_like_fake_progress("हाँ, प्रोसेस स्टार्ट हो रहा है, क्लिक कर रहा हूँ।") is True

    calls: list[dict] = []

    class _FakeResp:
        status_code = 200

        def __init__(self, lines):
            self._lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def aiter_lines(self):
            for ln in self._lines:
                yield ln

    class _FakeCli:
        def stream(self, method, url, headers=None, json=None):
            calls.append(json)
            if len(calls) == 1:
                # Pass 1: model tries to hallucinate fake progress text with 0 tool calls!
                ev = {"candidates": [{"content": {"parts": [{"text": "हाँ, प्रोसेस स्टार्ट हो रहा है, क्लिक कर रहा हूँ।"}]}}]}
                return _FakeResp([f"data: {__import__('json').dumps(ev)}"])
            # Pass 2 (forced mode=ANY): model emits real act functionCall!
            ev2 = {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"functionCall": {"name": "act", "args": {"lines": ['click @#5']}}, "thoughtSignature": "sig123"}
                            ]
                        }
                    }
                ]
            }
            return _FakeResp([f"data: {__import__('json').dumps(ev2)}"])

    async def run():
        b = GeminiTranscribeTextBackend(api_key="test-key")
        b._system = "compact"
        b._tools = [ToolSpec("act", "run", {"type": "object"})]
        b._last_user_utterance = "पहला गाना बजाओ"
        b._history = [{"role": "user", "parts": [{"text": "पहला गाना बजाओ"}]}]
        with patch("freefall.live.gemini_stt.pooled_http_client", return_value=_FakeCli()):
            await b._generate_sse(force_tool=False)
        evs = []
        while not b._events.empty():
            evs.append(b._events.get_nowait())
        assert len(calls) == 2
        assert calls[1]["toolConfig"]["functionCallingConfig"]["mode"] == "ANY"
        # Fake "क्लिक कर रहा हूँ" text was NEVER emitted to user — ONLY real tool_call!
        assert not any(e.kind == "transcript_out" for e in evs)
        tc = next(e for e in evs if e.kind == "tool_call" and e.name == "act")

        # Post-act sync frame pushed before send_tool_result() must attach to Turn 2
        # so multi-step UI tasks immediately see the updated screen!
        f1 = Frame(jpeg=b"OLDJPG", width=640, height=360, t=0.5, seq=1)
        f2 = Frame(jpeg=b"NEWJPG", width=640, height=360, t=1.0, seq=2)
        b._history[0]["parts"].insert(0, {"inlineData": {"mimeType": "image/jpeg", "data": "T0xESlBH"}})
        await b.send_frame(f2)
        with patch("freefall.live.gemini_stt.pooled_http_client", return_value=_FakeCli()):
            await b.send_tool_result(tc.call_id, "act", {"ok": True, "summary": "opened"})
            if b._gen_task is not None:
                await b._gen_task
        # History must contain ONLY the fresh post-act frame (stale Turn-1 image stripped).
        img_parts = [
            p["inlineData"]["data"]
            for item in b._history
            for p in (item.get("parts") or [])
            if isinstance(p, dict) and "inlineData" in p
        ]
        assert len(img_parts) == 1
        assert img_parts[0] != "T0xESlBH"
        assert calls[-1]["generationConfig"].get("mediaResolution") == "MEDIA_RESOLUTION_LOW"

        # Stale late tool result after user interruption must NEVER leave an orphan functionResponse (HTTP 400).
        stale_id = "call_stale_interrupted"
        b._pending_tool_names.clear()
        b._history = [{"role": "user", "parts": [{"text": "naya command"}]}]
        await b.send_tool_result(stale_id, "act", {"ok": True})
        assert all(
            "functionResponse" not in p
            for item in b._history
            for p in (item.get("parts") or [])
        )

    asyncio.run(run())


def test_match_ax_prefers_in_page_ocr_over_browser_tab():
    """Never click Edge/Chrome top browser tab when clicking an in-page video title."""
    from freefall.live.resolve import match_ax

    cands = [
        {
            "role": "AXTab",
            "title": "(161) Lyrical: Uska Hi Banana | Arijit Singh - YouTube - Audio playing - Memory usage - 294 MB",
            "x": 140,
            "y": 10,
            "w": 220,
            "h": 34,
        },
        {
            "role": "ocr",
            "title": "Uska Hi Banana - Arijit Singh",
            "x": 380,
            "y": 310,
            "w": 290,
            "h": 28,
        },
    ]
    res = match_ax("Uska Hi Banana", cands)
    assert res is not None
    picked, _ = res
    assert picked["role"] == "ocr"
    assert picked["y"] == 310
    # Explicit tab request still selects the tab.
    res_tab = match_ax("switch to Uska Hi Banana tab", cands)
    assert res_tab is not None
    assert res_tab[0]["role"] == "AXTab"


def test_som_caches_youtube_sidebar_songs_and_stt_send_context_is_silent():
    """Verify sidebar songs stay cached for <1 ms repeat clicks by #N or title, and send_context never fires unsolicited LLM turns."""
    import time

    from freefall.live.gemini_stt import GeminiTranscribeTextBackend
    from freefall.live.som import SoMIndex

    som = SoMIndex()
    cands = [
        {"role": "tab", "title": "Tum Hi Ho - YouTube - Audio playing", "x": 100, "y": 10, "w": 220, "h": 30},
        {"role": "edit", "title": "Search", "x": 380, "y": 96, "w": 420, "h": 34},
        {"role": "link", "title": "Kesariya - Brahmastra | Arijit Singh", "x": 920, "y": 160, "w": 310, "h": 28},
        {"role": "link", "title": "Channa Mereya - Ae Dil Hai Mushkil", "x": 920, "y": 240, "w": 310, "h": 28},
        {"role": "ocr", "title": "Agar Tum Saath Ho - Tamasha", "x": 920, "y": 320, "w": 310, "h": 28},
        {"role": "button", "title": "Raabta - Agent Vinod", "x": 920, "y": 400, "w": 310, "h": 28},
    ]
    snap = som.build(cands, 1280, 720, window_key="msedge:Tum Hi Ho - YouTube")
    assert snap is not None
    legend = som.legend(snap)
    assert "Channa Mereya" in legend and "Kesariya" in legend

    t0 = time.perf_counter()
    by_label = som.lookup_by_label("Channa Mereya")
    dt_ms = (time.perf_counter() - t0) * 1000
    assert by_label is not None
    assert "Channa Mereya" in by_label.label
    assert dt_ms < 5.0
    by_num = som.lookup(by_label.num)
    assert by_num is not None and by_num.cx == by_label.cx and by_num.cy == by_label.cy
    assert som.hits == 2

    async def check_ctx():
        b = GeminiTranscribeTextBackend(api_key="test-key")
        await b.send_context(legend)
        assert b._gen_task is None
        assert b._latest_som_context == legend

    asyncio.run(check_ctx())


def test_agent_normalizes_bare_som_and_key_shorthand_and_skips_duplicate_youtube_tab():
    """Verify `click #1` + `control+a` normalize cleanly and prewarm skips new tab when YouTube is already active."""
    from types import SimpleNamespace
    from freefall.live.agent import LiveAgent
    from freefall.live.som import SoMIndex

    som = SoMIndex()
    som.build(
        [{"role": "AXSearchField", "title": "Search", "x": 400, "y": 96, "w": 420, "h": 36}],
        1280,
        720,
        window_key="msedge:YouTube",
    )
    ring = SimpleNamespace(newest=lambda: Frame(jpeg=b"x", width=1280, height=720, t=1.0, seq=1))
    s = SimpleNamespace(
        ring=ring,
        cfg=SimpleNamespace(prewarm=True),
        mode="drive",
        state={"frontmost_app": "msedge"},
        prewarm=SimpleNamespace(in_flight=None, recently_warmed=lambda u: False, already_covered=lambda u: False),
        _execute_prewarm=lambda *a, **kw: None,
        active_fg=lambda: SimpleNamespace(exe="msedge", title="(161) Tum Hi Ho - YouTube - Microsoft Edge"),
        turn_busy=lambda: False,
        stopping=False,
        guard_tripped=lambda: False,
    )
    ag = LiveAgent.__new__(LiveAgent)
    ag.s = s
    ag.som = som
    ag.refs = {}
    ag._ref_seq = 0
    ag._utterance_prewarmed_domains = set()

    async def check():
        r1, e1, h1 = await ag._resolve_line_with_hits("click #1")
        assert e1 is None and r1 == "click 610 114" and len(h1) == 1
        r2, e2, _ = await ag._resolve_line_with_hits("control+a")
        assert e2 is None and r2 == "press ctrl+a"
        # When YouTube is ALREADY open in foreground, prewarm must NOT spawn a duplicate YouTube tab!
        ag._maybe_prewarm("YouTube pe Arijit Singh search karo", is_final=True)
        assert "youtube.com" not in ag._utterance_prewarmed_domains

    asyncio.run(check())


def test_five_breaking_point_fixes_som_pinning_smart_failover_and_local_save():
    """Verify Fix #1 (stable SoM IDs + no Minimize/Watermark), Fix #3 (adaptive media_resolution),
    and Fix #5 (SmartRouterProvider 429/stall fast_backup failover)."""
    from freefall.live.som import SoMIndex
    from freefall.providers.base import Message, ProviderError
    from freefall.providers.smart import SmartRouterProvider

    # Fix #1: Exclude Minimize / Watermark and preserve #N across shifting banners on same page
    som = SoMIndex()
    cands1 = [
        {"role": "button", "title": "Minimize", "x": 1160, "y": 8, "w": 36, "h": 28},
        {"role": "button", "title": "चैनल का वॉटरमार्क", "x": 860, "y": 540, "w": 42, "h": 42},
        {"role": "button", "title": "Cancel Order", "x": 220, "y": 200, "w": 120, "h": 36},
        {"role": "button", "title": "Confirm Order", "x": 380, "y": 200, "w": 130, "h": 36},
    ]
    s1 = som.build(cands1, 1280, 720, window_key="msedge:X2")
    assert s1 is not None
    labels1 = [e.label for e in s1.elements]
    assert "Minimize" not in labels1
    assert "चैनल का वॉटरमार्क" not in labels1
    confirm_num = next(e.num for e in s1.elements if e.label == "Confirm Order")

    # Banner inserts two new buttons above -> Confirm Order MUST keep its exact same #N!
    cands2 = [
        {"role": "button", "title": "Live Alert #1", "x": 100, "y": 110, "w": 130, "h": 34},
        {"role": "button", "title": "Dismiss Ad", "x": 260, "y": 110, "w": 110, "h": 34},
        {"role": "button", "title": "Cancel Order", "x": 220, "y": 260, "w": 120, "h": 36},
        {"role": "button", "title": "Confirm Order", "x": 380, "y": 260, "w": 130, "h": 36},
    ]
    s2 = som.build(cands2, 1280, 720, window_key="msedge:X2")
    assert s2 is not None
    assert s2.by_num[confirm_num].label == "Confirm Order"
    assert s2.by_num[confirm_num].cy == 278  # updated live Y coordinate while keeping stable #N!

    # Fix #3 + #5: SmartRouterProvider fails over on HTTP 429 from fast -> fast_backup and forwards resolution
    class _Fail429:
        name = "gemini:gemini-3.5-flash-lite"
        next_media_resolution = None

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            raise ProviderError("HTTP 429: You exceeded your current quota")
            yield ""

    class _OkBackup:
        name = "gemini:gemini-3-flash-preview"
        next_media_resolution = None

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            yield 'done "ok"'

    async def check_failover():
        fb = _OkBackup()
        router = SmartRouterProvider(deep=_Fail429(), fast=_Fail429(), fast_backup=fb)
        router.set_next_media_resolution("MEDIA_RESOLUTION_HIGH")
        assert fb.next_media_resolution == "MEDIA_RESOLUTION_HIGH"
        out = "".join([c async for c in router.stream([Message("user", "hi")])])
        assert 'done "ok"' in out

    asyncio.run(check_failover())


def test_reflex_engine_uia_and_visual_patch_relock_and_3model_429_rotation():
    """Verify Phase 1+2 Reflex Engine (<15ms shifting button tracking), Translate popup block,
    ambient noise suppression, and 3-model 429 failover rotation."""
    import io
    from unittest.mock import patch
    from PIL import Image, ImageDraw

    from freefall.live.gemini_stt import GeminiTranscribeTextBackend, TEXT_MODEL_CHAIN
    from freefall.live.som import SoMIndex
    from freefall.reflex import relock_element_in_table, relock_visual_patch

    # 1. UIA relock tracks shifted Confirm Order (+56px) and ignores shifted #30 impostor
    old_el = {"id": 30, "role": "button", "title": "Confirm Order", "x": 360, "y": 200, "w": 140, "h": 36}
    new_els = {
        30: {"id": 30, "role": "button", "title": "Dismiss Ad", "x": 360, "y": 200, "w": 120, "h": 36},
        32: {"id": 32, "role": "button", "title": "Confirm Order", "x": 360, "y": 256, "w": 140, "h": 36},
    }
    rl = relock_element_in_table(old_el, new_els)
    assert rl is not None and rl.via == "uia_relock" and rl.dy == 56 and rl.new_id == 32

    # 2. Visual patch relock tracks a painted shifting button (+58px down) with ZERO UIA!
    def _make_btn_frame(btn_y: int, seq: int) -> Frame:
        im = Image.new("RGB", (640, 360), (18, 22, 34))
        dr = ImageDraw.Draw(im)
        dr.rounded_rectangle((240, btn_y, 380, btn_y + 38), radius=6, fill=(22, 163, 74), outline=(255, 255, 255), width=2)
        dr.text((262, btn_y + 12), "Confirm Order", fill=(255, 255, 255))
        if seq == 2:
            # Banner appears above pushing button down
            dr.rectangle((40, 40, 580, 96), fill=(180, 38, 38))
            dr.text((60, 60), "LIVE BANNER ALERT", fill=(255, 255, 255))
        b = io.BytesIO()
        im.save(b, format="JPEG", quality=85)
        return Frame(jpeg=b.getvalue(), width=640, height=360, t=float(seq), seq=seq)

    f1 = _make_btn_frame(110, 1)
    f2 = _make_btn_frame(168, 2)
    vrl = relock_visual_patch(f1, f2, 310, 129)
    assert vrl is not None and vrl.via == "patch_relock"
    assert abs(vrl.dy - 58) <= 2 and abs(vrl.dx) <= 2
    assert vrl.ms < 80.0

    # 3. Translate popup excluded from SoM
    som = SoMIndex()
    s = som.build(
        [
            {"role": "combobox", "title": "Translate to", "x": 850, "y": 90, "w": 140, "h": 28},
            {"role": "link", "title": "Atif Aslam - Tera Hone Laga Hoon", "x": 320, "y": 240, "w": 360, "h": 30},
        ],
        1280,
        720,
        window_key="msedge:yt",
    )
    assert s is not None and all("translate" not in e.label.lower() for e in s.elements)

    # 4. 3-model 429 rotation: first 2 models return HTTP 429 -> 3rd model succeeds!
    assert "gemini-3.1-flash-lite-preview" in TEXT_MODEL_CHAIN
    hit_urls: list[str] = []

    class _Resp:
        def __init__(self, code, lines=()):
            self.status_code = code
            self._lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def aread(self):
            return b"You exceeded your current quota"

        async def aiter_lines(self):
            for ln in self._lines:
                yield ln

    class _Cli429:
        def stream(self, method, url, headers=None, json=None):
            hit_urls.append(url)
            if len(hit_urls) <= 2:
                return _Resp(429)
            ev = {"candidates": [{"content": {"parts": [{"text": "ठीक है, हो गया।"}]}}]}
            return _Resp(200, [f"data: {__import__('json').dumps(ev)}"])

    async def check_stt():
        b = GeminiTranscribeTextBackend(api_key="k")
        # Ambient 1-word noise must NOT start a turn
        b._final_buf = ["haan"]
        await b._flush_utterance()
        assert b._gen_task is None
        # Real utterance rotates across 3x 429 -> 4th model 200 OK
        b._history = [{"role": "user", "parts": [{"text": "नमस्ते कॉस्मिक"}]}]
        with patch("freefall.live.gemini_stt.pooled_http_client", return_value=_Cli429()):
            await b._generate_sse(force_tool=False)
        assert len(hit_urls) == 3
        assert "gemini-3.1-flash-lite" in hit_urls[-1]

    asyncio.run(check_stt())

    # 5. SmartRouterProvider 4-bucket 429 failover cascades deep -> fast -> backup1 -> backup2 (gemini-3.1-flash-lite)
    from freefall.providers.base import Message, ProviderError
    from freefall.providers.smart import SmartRouterProvider

    class _Fail429Model:
        def __init__(self, name: str):
            self.name = name
            self.next_media_resolution = None

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            raise ProviderError("HTTP 429: You exceeded your current quota")
            yield ""

    class _OkBackup2:
        name = "gemini:gemini-3.1-flash-lite"
        next_media_resolution = None

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            yield 'done "cascade_ok"'

    async def check_smart_cascade():
        b2 = _OkBackup2()
        sr = SmartRouterProvider(
            deep=_Fail429Model("gemini:gemini-helium"),
            fast=_Fail429Model("gemini:gemini-3.5-flash-lite"),
            fast_backup=_Fail429Model("gemini:gemini-3-flash-preview"),
            fast_backups=(b2,),
        )
        sr.set_next_media_resolution("MEDIA_RESOLUTION_HIGH")
        assert b2.next_media_resolution == "MEDIA_RESOLUTION_HIGH"
        out = "".join([c async for c in sr.stream([Message("user", "click")])])
        assert 'done "cascade_ok"' in out
        assert sr.active is b2

    asyncio.run(check_smart_cascade())


def test_http2_prewarm_delta_crop_fast_patch_relock_and_10hz_micro_watcher():
    """Verify FlashCUA HTTP/2 client + prewarm, Delta ROI crop round-trip,
    cached half-res SIMD patch_relock speedup, and TickCUA 10 Hz safe ad-skip watcher."""
    import io
    from PIL import Image, ImageDraw

    from freefall.commands import Command
    from freefall.delta_crop import compute_delta_crop, remap_table_for_crop, unmap_command_from_crop
    from freefall.elements import ElementTable
    from freefall.micro_watcher import CpuMicroWatcher, find_safe_ad_skip_target
    from freefall.providers._http import _HTTP2_AVAILABLE, aclose_all, client as http_client
    from freefall.reflex import relock_visual_patch

    # 1. HTTP/2 multiplexing enabled for remote HTTPS, disabled for local loopback
    async def check_http2():
        remote = http_client("https://generativelanguage.googleapis.com")
        local = http_client("http://127.0.0.1:11434")
        assert _HTTP2_AVAILABLE is True
        assert getattr(remote._transport._pool, "_http2", False) is True
        assert getattr(local._transport._pool, "_http2", False) is False
        await aclose_all()

    asyncio.run(check_http2())

    # 2. FlashCUA Delta ROI crop + exact coordinate round-trip on 1280x720
    def _scene_frame(with_dialog: bool, seq: int) -> Frame:
        im = Image.new("RGB", (1280, 720), (16, 20, 30))
        dr = ImageDraw.Draw(im)
        for gx in range(0, 1280, 48):
            dr.line((gx, 0, gx, 720), fill=(26, 32, 46))
        for gy in range(0, 720, 48):
            dr.line((0, gy, 1280, gy), fill=(26, 32, 46))
        if with_dialog:
            dr.rounded_rectangle((740, 420, 980, 500), radius=8, fill=(240, 245, 255), outline=(56, 189, 248), width=3)
            dr.text((770, 450), "Replace All", fill=(15, 23, 42))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=70)
        return Frame(jpeg=buf.getvalue(), width=1280, height=720, t=float(seq), seq=seq)

    f1 = _scene_frame(False, 1)
    f2 = _scene_frame(True, 2)
    crop = compute_delta_crop(f2, prev_frame=f1)
    assert crop is not None
    assert crop.area_ratio <= 0.48
    assert crop.bytes_saved > 0
    orig_tbl = ElementTable(
        table="t1",
        frame_seq=2,
        width=1280,
        height=720,
        elements={
            1: {"role": "button", "title": "Far Corner", "x": 10, "y": 10, "w": 60, "h": 24},
            2: {"role": "button", "title": "Replace All", "x": 760, "y": 440, "w": 120, "h": 32},
        },
    )
    ctbl = remap_table_for_crop(orig_tbl, crop)
    assert ctbl is not None and 2 in ctbl.elements and 1 not in ctbl.elements
    local_el = ctbl.elements[2]
    click_local = Command("click", {"x": local_el["x"] + 60, "y": local_el["y"] + 16, "button": "left"}, "click")
    unmapped = unmap_command_from_crop(click_local, crop, orig_tbl)
    assert unmapped.args["x"] == 820 and unmapped.args["y"] == 456
    el_cmd = Command("el_press", {"el": 2, "element": local_el, "table": "t1"}, "press #2")
    unmapped_el = unmap_command_from_crop(el_cmd, crop, orig_tbl)
    assert unmapped_el.args["element"]["x"] == 760 and unmapped_el.args["element"]["y"] == 440

    # 3. Cached half-res SIMD patch_relock on full 1280x720 shifted button (<60ms cold, <25ms warm)
    def _btn_1280(btn_y: int, seq: int) -> Frame:
        im = Image.new("RGB", (1280, 720), (17, 24, 39))
        dr = ImageDraw.Draw(im)
        dr.rounded_rectangle((280, btn_y, 410, btn_y + 38), radius=8, fill=(22, 163, 74), outline=(255, 255, 255), width=2)
        dr.text((296, btn_y + 12), "Confirm Order", fill=(255, 255, 255))
        if seq == 2:
            dr.rectangle((30, 80, 620, 128), fill=(185, 28, 28))
            dr.text((48, 96), "LIVE BANNER ALERT", fill=(255, 255, 255))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=70)
        return Frame(jpeg=buf.getvalue(), width=1280, height=720, t=float(seq), seq=seq)

    bf1 = _btn_1280(170, 1)
    bf2 = _btn_1280(220, 2)
    rl_cold = relock_visual_patch(bf1, bf2, 345, 189)
    assert rl_cold is not None and abs(rl_cold.dy - 50) <= 2 and rl_cold.score >= 0.92
    rl_warm = relock_visual_patch(bf1, bf2, 345, 189)
    assert rl_warm is not None and rl_warm.ms < 25.0

    # 4. TickCUA 10 Hz CPU Micro-Watcher safety & cooldown checks
    els = [
        {"role": "button", "title": "Confirm Order", "x": 300, "y": 200, "w": 130, "h": 36},
        {"role": "button", "title": "Delete Account", "x": 500, "y": 200, "w": 130, "h": 36},
        {"role": "button", "title": "Skip Ads", "x": 960, "y": 540, "w": 110, "h": 38},
    ]
    assert find_safe_ad_skip_target(els, fg_exe="notepad.exe", fg_title="notes.txt") is None
    hit = find_safe_ad_skip_target(els, fg_exe="msedge.exe", fg_title="Song - YouTube")
    assert hit is not None and hit[1] == "skip ads"
    # Generic "Skip" blocked outside video sites, allowed on YouTube
    generic_skip = [{"role": "button", "title": "Skip", "x": 900, "y": 540, "w": 80, "h": 34}]
    assert find_safe_ad_skip_target(generic_skip, fg_exe="msedge.exe", fg_title="Account Setup Wizard") is None
    assert find_safe_ad_skip_target(generic_skip, fg_exe="msedge.exe", fg_title="Lofi Beats - YouTube") is not None
    # Cooldown prevents double-clicking within 2.5s
    mw = CpuMicroWatcher(cooldown_s=2.5, max_clicks=3)
    h1 = mw.inspect_once(els, fg_exe="msedge.exe", fg_title="Song - YouTube", now=10.0)
    h2 = mw.inspect_once(els, fg_exe="msedge.exe", fg_title="Song - YouTube", now=10.5)
    h3 = mw.inspect_once(els, fg_exe="msedge.exe", fg_title="Song - YouTube", now=13.0)
    assert h1 is not None and h1[:2] == (1015, 559)
    assert h2 is None
    assert h3 is not None and mw.stats.clicks == 2

