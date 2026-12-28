"""Tests for the 5 safe i5-optimized system upgrades:
1. Wait-free reusable frame scratch (tested in Rust frame::tests + perf_bench)
2. Predictive Visual Anticipation (`anticipate.py`)
3. Discrete Action Grid & Self-Snapping Target Quantizer (`quantize.py`)
4. Unified Audio-Visual Context Fuser (`fusion.py`)
5. Latency/Health-Aware Edge <-> Cloud Compute Router (`edge_router.py` + `SmartRouterProvider`)
"""

from __future__ import annotations

import asyncio
from typing import AsyncIterator, Sequence

from freefall.anticipate import Anticipator, predict_effect
from freefall.commands import parse_line
from freefall.edge_router import EdgeComputeRouter
from freefall.fusion import fuse_audio_visual_context, has_deictic_reference
from freefall.providers.base import Frame, Message, ProviderError, StreamTiming, ToolSpec
from freefall.providers.smart import SmartRouterProvider
from freefall.quantize import dequantize_tile, quantize_point, snap_to_element


def test_anticipator_predicts_and_adapts_settle_timeout():
    ant = Anticipator(window=10)
    cmd_click = parse_line("click 100 100")
    cmd_move = parse_line("move 200 200")
    cmd_open = parse_line('open "Notepad"')

    assert predict_effect(cmd_move).expects_change is False
    assert ant.adaptive_timeout(cmd_move, 0.8) == 0.0
    assert predict_effect(cmd_open).prefetch_dom is True
    assert ant.adaptive_timeout(cmd_click, 0.8) == 0.45

    # After 4 fast observed reactions (50 ms), settle timeout shrinks tightly from 450 ms -> ~122 ms!
    for _ in range(4):
        assert ant.record_outcome(cmd_click, changed=True, settle_s=0.05) is True
    tight = ant.adaptive_timeout(cmd_click, 0.8)
    assert 0.12 <= tight <= 0.15, tight
    assert ant.hit_rate == 1.0

    # Unexpected zero change registers a miss without crashing.
    assert ant.record_outcome(cmd_click, changed=False, settle_s=0.12) is False
    assert ant.stats()["misses"] == 1


def test_quantize_grid_and_self_snapping_clicks():
    tile = quantize_point(640, 360, 1280, 720)
    assert tile == "G10_06"
    assert dequantize_tile(tile, 1280, 720) == (672, 390)
    assert dequantize_tile("BAD", 1280, 720) is None

    elements = [
        {"role": "button", "name": "Close", "x": 1240, "y": 10, "w": 28, "h": 24},
        {"role": "group", "name": "Canvas", "x": 0, "y": 0, "w": 1280, "h": 720},
    ]
    # Slightly off-center click 6px left of tiny Close button snaps straight to center (1254, 22).
    res = snap_to_element(1234, 22, 1280, 720, elements)
    assert res.snapped is True
    assert (res.x, res.y) == (1254, 22)
    assert res.label == "Close"

    # Click far away inside the giant canvas stays untouched.
    canvas_click = snap_to_element(500, 400, 1280, 720, elements)
    assert canvas_click.snapped is False
    assert (canvas_click.x, canvas_click.y) == (500, 400)


def test_audio_visual_fusion_resolves_deictic_and_redacts_secrets():
    assert has_deictic_reference("ye band karo") is True
    assert has_deictic_reference("click here") is True
    assert has_deictic_reference("open calculator") is False

    secret = "sk-proj-" + "A1B2C3D4" * 4
    fused = fuse_audio_visual_context(
        speech="isko click karo",
        cursor_px=(1250, 22),
        fg_exe="chrome",
        fg_title=f"Key {secret} - Google Chrome",
        elements=[{"role": "button", "name": "Skip Ad", "x": 1200, "y": 10, "w": 90, "h": 30}],
        active_url="https://www.youtube.com/watch?v=abc",
        tile="G19_00",
    )
    assert fused.deictic is True
    assert "Skip Ad" in fused.pointer_element
    assert "app=chrome" in fused.summary
    assert "ref=deictic" in fused.summary
    assert secret not in fused.summary


def test_edge_compute_router_latency_cooldown_and_local_only_invariant():
    router = EdgeComputeRouter(cooldown_s=30.0)
    router.lane("local_edge", is_local=True)
    router.lane("colab", is_local=False)
    router.lane("cloud_fast", is_local=False)

    # Local-only NEVER picks cloud even when cloud is faster!
    router.record_ok("cloud_fast", 25.0, is_local=False, now=1.0)
    router.record_ok("local_edge", 180.0, is_local=True, now=1.0)
    assert router.choose(["cloud_fast", "local_edge"], prefer="fast", local_only=True, now=2.0) == "local_edge"
    assert router.choose(["cloud_fast"], prefer="fast", local_only=True, now=2.0) is None

    # Fastest healthy lane wins when cloud is allowed.
    assert router.choose(["local_edge", "cloud_fast"], prefer="fast", now=2.0) == "cloud_fast"

    # Transient failure puts cloud_fast in cooldown -> automatic failover to local_edge.
    router.record_err("cloud_fast", transient=True, now=3.0)
    assert router.choose(["cloud_fast", "local_edge"], prefer="fast", now=10.0) == "local_edge"
    # After cooldown expires, cloud_fast becomes eligible again.
    assert router.choose(["cloud_fast", "local_edge"], prefer="fast", now=40.0) == "cloud_fast"


class _StubProvider:
    coordinate_space = "norm1000"
    supports_images = True
    vendor = "gemini"

    def __init__(self, name: str, err: str = "") -> None:
        self.name = name
        self.err = err
        self.calls = 0
        self.timing = StreamTiming()

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        self.calls += 1
        if self.err:
            raise ProviderError(self.err)
        self.timing = StreamTiming()
        self.timing.mark_token()
        yield 'done "ok"\n'
        self.timing.mark_done()


def test_smart_router_cools_down_deep_after_429_for_subsequent_turns():
    async def run():
        deep = _StubProvider("gemini:gemini-helium", err="HTTP 429 RESOURCE_EXHAUSTED")
        fast = _StubProvider("gemini:gemini-3.5-flash-lite")
        sr = SmartRouterProvider(deep=deep, fast=fast)

        # Turn 1: deep throws 429 -> fails over to fast in same turn and puts deep on cooldown.
        assert sr.select_for_task("draw a 3d chessboard") == "deep"
        out = [c async for c in sr.stream([Message("user", "draw")])]
        assert out == ['done "ok"\n']
        assert deep.calls == 1 and fast.calls == 1

        # Turn 2: router sees deep is in cooldown -> skips straight to fast (0 wasted 429 calls!).
        assert sr.select_for_task("design a complex 3d house") == "fast"
        out2 = [c async for c in sr.stream([Message("user", "design")])]
        assert out2 == ['done "ok"\n']
        assert deep.calls == 1 and fast.calls == 2

    asyncio.run(run())
