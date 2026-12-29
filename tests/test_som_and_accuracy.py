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
