"""Comprehensive tests for Phase 1 Ultra-Fast Speed Bundle (Cosmic / Freefall)."""

from __future__ import annotations

import asyncio
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from freefall import instant
from freefall.brain.model_profile import EscalationTracker, ModelPromptProfile
from freefall.brain.prompt import build_context, system_prompt
from freefall.commands import parse_line
from freefall.edge_router import EdgeComputeRouter
from freefall.elements import ElementTable
from freefall.prewarm import AdaptiveWordSteerer, extract_prewarm_target
from freefall.providers.smart import SmartRouterProvider
from freefall.settle_guard import (
    detect_mid_batch_surprise,
    has_browser_downloads_popup,
    has_meaningful_ui_change,
    is_clock_like_text,
    is_download_or_popup_trigger,
    is_quick_click_pair,
)
from freefall.som import NumberOverlayStore, parse_number_command, select_som_badges, stamp_set_of_mark
from freefall.types import Frame


def _make_jpeg(w: int = 320, h: int = 180, color: tuple[int, int, int] = (30, 40, 60)) -> bytes:
    img = Image.new("RGB", (w, h), color)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _make_table(els: dict[int, dict], *, table_id: str = "t1", w: int = 320, h: int = 180) -> ElementTable:
    return ElementTable(table=table_id, frame_seq=1, width=w, height=h, elements=els)


# ---------------------------------------------------------------------------
# Pillar 1: Mid-sentence early launch, ASR hesitation normalization & switch
# ---------------------------------------------------------------------------


def test_prewarm_asr_hesitations_and_trailing_clause():
    tgt = extract_prewarm_target("uh, can you open? youtube and search rust ownership")
    assert tgt is not None
    assert tgt.domain == "youtube.com"
    assert tgt.has_trailing_clause is True
    assert "rust" in tgt.target.lower()

    tgt_docs = extract_prewarm_target("okay, open? docs and type notes")
    assert tgt_docs is not None
    assert tgt_docs.domain == "docs.google.com"
    assert tgt_docs.has_trailing_clause is True

    # Bare "docs" without launch verb must not falsely prewarm.
    assert extract_prewarm_target("create docs summary") is None
    assert extract_prewarm_target("check drive mode") is None


def test_adaptive_word_steerer_stride_early_2word_cancel_and_hold():
    s = AdaptiveWordSteerer(stride=3)
    assert s.on_partial("uh, can you ").kind == "prepare"
    assert s.on_partial("uh, can you ").kind == "none"

    s.reset()
    d2 = s.on_partial("open youtube ")
    assert d2.kind == "emit_partial"
    assert d2.word_count == 2
    assert d2.is_initial is True

    s.reset()
    assert s.on_partial("open youtube").kind == "none"
    d3 = s.on_partial("open youtube and")
    assert d3.kind == "emit_partial"
    assert d3.full == "open youtube and"
    assert d3.is_initial is True

    assert s.on_partial("open youtube and search").kind == "none"
    d6 = s.on_partial("open youtube and search rust tutorial")
    assert d6.kind == "emit_partial"
    assert d6.delta == "search rust tutorial"

    assert s.on_partial("okay, stop it").kind == "stop"
    assert s.on_partial("stop the music").kind != "stop"
    assert s.on_partial("don't stop").kind != "stop"
    assert s.on_partial("wait a sec").kind == "hold"


def test_instant_switch_target_matching_and_guardrails():
    assert instant.match("go back to whatsapp") == instant.Intent("switch_target", text="whatsapp")
    assert instant.match("switch to youtube") == instant.Intent("switch_target", text="youtube")
    assert instant.match("return to paint") == instant.Intent("switch_target", text="paint")
    assert instant.match("whatsapp par wapas jao") == instant.Intent("switch_target", text="whatsapp")
    assert instant.match("switch back to github tab") == instant.Intent("switch_target", text="github")

    # History back stays browser shortcut in browsers.
    assert instant.match("go back", app="chrome") == instant.Intent("press", keys=("alt", "left"))
    assert instant.match("go back to the previous page", app="chrome") is None
    # Guardrails: generic words and compound clauses never match switch_target.
    assert instant.match("go back to the inbox") is None
    assert instant.match("switch to youtube and search music") is None

    assert instant.plan(instant.Intent("switch_target", text="whatsapp"), 1280, 720) == [
        'open "https://web.whatsapp.com/"'
    ]
    assert instant.plan(instant.Intent("switch_target", text="notepad"), 1280, 720) == ['open "Notepad"']


def test_session_run_instant_switch_target_uses_cdp_tab_without_llm():
    from freefall.server.session import Session

    calls: list[str] = []

    class FakeCdp:
        connected = True

        async def list_pages(self):
            return [
                {"targetId": "tab-1", "url": "https://example.com/", "title": "Example"},
                {"targetId": "tab-wa", "url": "https://web.whatsapp.com/", "title": "WhatsApp"},
            ]

        async def bring_to_front(self, tid: str) -> bool:
            calls.append(tid)
            return True

    async def _run():
        sess = object.__new__(Session)
        sess.cfg = SimpleNamespace(max_seconds=10.0)
        sess.mode = "drive"
        sess.prewarm = SimpleNamespace(in_flight=None)
        sess.cdp = FakeCdp()
        sess.tasks = SimpleNamespace(note=lambda *a, **k: None, status=lambda *a, **k: None, done=lambda *a, **k: None)
        sess.stopped = set()
        sess.asked = set()
        sess.held = set()
        sess.current = 1
        sess.telemetry = None
        sess.job = None
        sess.emitted = []
        sess.clock = SimpleNamespace(now=lambda: 1.0)
        sess._last_finished = None

        async def _emit(kind, **payload):
            sess.emitted.append((kind, payload))

        async def _pub():
            return None

        async def _label(value, *, force=False):
            return None

        async def _crashed(task, exc):
            raise exc

        sess.emit = _emit
        sess.publish_tasks = _pub
        sess.label = _label
        sess.task_crashed = _crashed
        t = SimpleNamespace(id=1, title="go back to whatsapp")
        await sess.run_instant(t, instant.Intent("switch_target", text="whatsapp"))
        return calls

    assert asyncio.run(_run()) == ["tab-wa"]


# ---------------------------------------------------------------------------
# Pillar 2: Direct-pixel Set-of-Mark (#N) & zero-LLM "Show numbers" / "Click N"
# ---------------------------------------------------------------------------


def test_stamp_set_of_mark_valid_jpeg_and_graceful_dummy_fallback():
    tbl = _make_table(
        {
            1: {"role": "AXStaticText", "title": "Header", "x": 5, "y": 5, "w": 60, "h": 20},
            2: {"role": "AXButton", "title": "Save", "x": 20, "y": 40, "w": 60, "h": 28, "enabled": True},
            3: {"role": "AXSecureTextField", "title": "Password", "x": 100, "y": 40, "w": 90, "h": 28},
            4: {"role": "AXButton", "title": "Cancel", "x": 210, "y": 40, "w": 70, "h": 28, "enabled": True},
        }
    )
    badges = select_som_badges(tbl)
    assert [b.element_n for b in badges] == [2, 4]  # skips passive text & password field

    jpeg = _make_jpeg(320, 180)
    raw_frame = Frame(jpeg=jpeg, width=320, height=180, t=1.0, seq=1)
    stamped, kept = stamp_set_of_mark(raw_frame, tbl)
    assert len(kept) == 2
    assert stamped.jpeg != raw_frame.jpeg
    # Verify output is valid JPEG matching frame dimensions.
    out_img = Image.open(BytesIO(stamped.jpeg))
    assert out_img.size == (320, 180)

    # Dummy JPEG degrades gracefully without raising.
    dummy = Frame(jpeg=b"not-a-jpeg", width=320, height=180, t=1.0, seq=2)
    same, empty = stamp_set_of_mark(dummy, tbl)
    assert same is dummy
    assert empty == []

    # Capped strictly at 48 badges.
    many = {
        i: {"role": "AXButton", "title": f"Btn {i}", "x": (i % 8) * 35 + 2, "y": (i // 8) * 20 + 2, "w": 30, "h": 16}
        for i in range(1, 70)
    }
    assert len(select_som_badges(_make_table(many))) == 48


def test_parse_number_commands_and_overlay_ttl_store():
    assert parse_number_command("Show numbers.").kind == "show"
    assert parse_number_command("numbers dikhao").kind == "show"
    assert parse_number_command("hide numbers", overlay_active=True).kind == "hide"
    assert parse_number_command("Click number 7") == parse_number_command("click #7")
    assert parse_number_command("Click number twenty-three").number == 23
    assert parse_number_command("number 7 click karo").number == 7
    assert parse_number_command("click seven", overlay_active=True).number == 7
    assert parse_number_command("click number 0", overlay_active=True).kind == "invalid"
    assert parse_number_command("click number 99", overlay_active=True).kind == "invalid"
    assert parse_number_command("click Save", overlay_active=False) is None

    tbl = _make_table({5: {"role": "AXButton", "title": "Submit", "x": 10, "y": 10, "w": 60, "h": 30}})
    badge = select_som_badges(tbl)[0]
    store = NumberOverlayStore(ttl_s=20.0)
    store.set([badge], "tbl-5", now=100.0)
    assert store.is_active(now=119.0) is True
    assert store.resolve(1, now=119.0) == ("tbl-5", badge)
    assert store.is_active(now=121.0) is False
    assert store.resolve(1, now=121.0) is None


# ---------------------------------------------------------------------------
# Pillar 3: Clock-ignored settle, Downloads/modal batch guard & quick clicks
# ---------------------------------------------------------------------------


def test_clock_filter_and_meaningful_ui_change():
    for clk in ("12:34", "12:34:56", "1:05 PM", "04:19 / 12:00", "00:01"):
        assert is_clock_like_text(clk) is True
    for real in ("Save", "Meeting at 3:00", "213x62", "Display is 42", "Error 404"):
        assert is_clock_like_text(real) is False

    base = _make_table(
        {
            1: {"role": "AXStaticText", "title": "01:23", "x": 10, "y": 10, "w": 40, "h": 15},
            2: {"role": "AXButton", "title": "Pause", "x": 60, "y": 10, "w": 50, "h": 25},
        }
    )
    tick = _make_table(
        {
            1: {"role": "AXStaticText", "title": "01:24", "x": 10, "y": 10, "w": 40, "h": 15},
            2: {"role": "AXButton", "title": "Pause", "x": 60, "y": 10, "w": 50, "h": 25},
        }
    )
    changed = _make_table(
        {
            1: {"role": "AXStaticText", "title": "01:24", "x": 10, "y": 10, "w": 40, "h": 15},
            2: {"role": "AXButton", "title": "Play", "x": 60, "y": 10, "w": 50, "h": 25},
        }
    )
    assert has_meaningful_ui_change(base, tick) is False
    assert has_meaningful_ui_change(base, changed) is True


def test_mid_batch_downloads_popup_dialog_and_quick_click_pairs():
    base = _make_table(
        {
            1: {"role": "AXButton", "title": "Tab 1", "x": 10, "y": 10, "w": 50, "h": 25},
            2: {"role": "AXButton", "title": "Tab 2", "x": 70, "y": 10, "w": 50, "h": 25},
            3: {"role": "AXButton", "title": "Download PDF", "x": 130, "y": 10, "w": 90, "h": 25},
        }
    )
    dl_popup = _make_table(
        {
            1: {"role": "AXButton", "title": "Recent download history", "x": 200, "y": 40, "w": 100, "h": 25},
        }
    )
    dlg_popup = _make_table(
        {
            1: {"role": "AXButton", "title": "OK", "layer": "dialog", "x": 120, "y": 80, "w": 60, "h": 25},
        }
    )
    menu_popup = _make_table(
        {
            1: {"role": "AXMenuItem", "title": "Option A", "layer": "menu", "x": 120, "y": 80, "w": 80, "h": 25},
        }
    )
    p1 = parse_line("press #1", width=320, height=180, elements=base)
    p2 = parse_line("press #2", width=320, height=180, elements=base)
    p3 = parse_line("press #3", width=320, height=180, elements=base)

    assert is_quick_click_pair(p1, p2, base, "notepad.exe") is True
    assert is_download_or_popup_trigger(p3, base, "chrome.exe") is True
    assert is_quick_click_pair(p2, p3, base, "chrome.exe") is False

    assert has_browser_downloads_popup(dl_popup, "msedge.exe") is True
    assert detect_mid_batch_surprise(base, dl_popup, p3, "chrome.exe") is not None
    assert detect_mid_batch_surprise(base, dlg_popup, p1, "notepad.exe") is not None
    assert detect_mid_batch_surprise(base, menu_popup, p1, "notepad.exe") is not None
    assert detect_mid_batch_surprise(base, base, p1, "notepad.exe") is None


# ---------------------------------------------------------------------------
# Pillar 4: dt_ms stamping, cache-safe prompt profiles & 1-turn escalation
# ---------------------------------------------------------------------------


def test_model_prompt_profiles_preserve_byte_identical_cache_prefix():
    base = system_prompt("pixels", platform="windows", app_client=True)
    for model, fam in [
        ("gemini:gemini-3.5-flash-lite", "gemini_flash_lite"),
        ("gemini:gemini-helium", "gemini_helium"),
        ("deepseek:deepseek-v4.1-flash", "deepseek"),
        ("openai:gpt-6-luna", "gpt_luna"),
        ("anthropic:claude-haiku-5-5", "claude_haiku"),
        ("ollama:qwen3-vl-8b", "local_vlm"),
        ("custom-unknown-model", "standard"),
    ]:
        prof = ModelPromptProfile.for_model(model)
        assert prof.family == fam
        out = system_prompt("pixels", platform="windows", app_client=True, model_name=model)
        assert out.startswith(base), f"cache prefix drifted for {model}"

    # Default model_name="" keeps prompt strictly unchanged.
    assert system_prompt("pixels", platform="windows", app_client=True, model_name="") == base


def test_build_context_dt_ms_stamping():
    frame = Frame(jpeg=b"x", width=1280, height=720, t=2.0, seq=3)
    plain = build_context(task="test", frame=frame, turn=1, max_turns=6, held="none", confirmed=[], feedback=[])
    assert "dt=" not in plain
    stamped = build_context(
        task="test", frame=frame, turn=1, max_turns=6, held="none", confirmed=[], feedback=[], dt_ms=145
    )
    assert "dt=145ms since last action" in stamped


def test_escalation_tracker_and_smart_router_one_turn_recovery():
    class StubProv:
        def __init__(self, name: str):
            self.name = name
            self.vendor = "gemini"
            self.coordinate_space = "norm1000"
            self.supports_images = True
            self.timing = None

        async def stream(self, *a, **k):
            yield 'done "ok"\n'

    router = EdgeComputeRouter(cooldown_s=60.0)
    smart = SmartRouterProvider(StubProv("gemini:gemini-helium"), StubProv("gemini:gemini-3.5-flash-lite"), router=router)
    smart.select_for_task("click Save")
    assert smart.mode == "fast"

    tracker = EscalationTracker(max_escalations_per_run=2)
    assert tracker.consume_turn() == (False, False)
    assert tracker.record_stuck() is False
    assert tracker.record_stuck() is True

    # Next turn escalates ONCE to deep.
    do_esc, do_restore = tracker.consume_turn()
    assert (do_esc, do_restore) == (True, False)
    assert smart.escalate_deep() is True
    assert smart.mode == "deep"

    # Very next turn drops straight back to fast.
    do_esc, do_restore = tracker.consume_turn()
    assert (do_esc, do_restore) == (False, True)
    assert smart.restore_fast() is True
    assert smart.mode == "fast"

    # Progress resets stuck streak cleanly.
    tracker.record_stuck()
    tracker.record_progress()
    assert tracker.record_stuck() is False
