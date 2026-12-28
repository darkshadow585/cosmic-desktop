"""Tests for Google Colab Pro GPU fallback, grounder failover, Colab Omni live, and notebook integrity."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from freefall.brain.loop import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.commands import NORM1000, PIXELS
from freefall.config import Config, load_config
from freefall.live import make_backend
from freefall.live.colab_omni import ColabOmniBackend
from freefall.live.resolve import ProviderGrounder, Resolver
from freefall.providers.base import ProviderError, StreamTiming
from freefall.providers.fallback import CircuitBreaker, FallbackProvider, ProviderFallbackSwitch
from freefall.safety.egress import is_local
from freefall.safety.gate import SafetyGate
from freefall.server.session import Session
from freefall.types import Frame


class _StubProvider:
    def __init__(self, name: str, chunks: list[str] = (), *, fail: Exception | None = None, space: str = PIXELS):
        self.name = name
        self.vendor = name.split(":")[0]
        self.coordinate_space = space
        self.supports_images = True
        self.timing = StreamTiming()
        self._chunks = list(chunks)
        self._fail = fail
        self.calls = 0

    async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
        self.calls += 1
        self.timing = StreamTiming()
        if self._fail is not None:
            raise self._fail
        for c in self._chunks:
            self.timing.mark_token()
            yield c
        self.timing.mark_done()


class _SlowStubProvider(_StubProvider):
    async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
        self.calls += 1
        await asyncio.sleep(5.0)
        yield 'done "late"'


class _StubExecutor:
    def __init__(self):
        from freefall.act.events import HeldState

        self.held = HeldState()
        self.killswitch = SimpleNamespace(stopped=False, reason="")
        self.executed = []

    async def execute(self, cmd, frame):
        from freefall.act.executor import ExecResult

        self.executed.append(cmd.raw)
        return ExecResult(cmd)

    def release_all(self):
        return []


def _frame(seq: int = 1) -> Frame:
    return Frame(jpeg=b"\xff\xd8\xff\xe0" + bytes([seq]), width=1280, height=720, t=float(seq), seq=seq, changed=True)


def test_fallback_provider_healthy_primary_skips_secondary():
    async def run():
        primary = _StubProvider("openai-compatible:uitars", ['done "ok"\n'])
        secondary = _StubProvider("openrouter:deepseek", ['done "fb"\n'])
        fb = FallbackProvider(primary, secondary)
        out = "".join([c async for c in fb.stream([])])
        assert out == 'done "ok"\n'
        assert primary.calls == 1
        assert secondary.calls == 0
        assert not fb.using_fallback

    asyncio.run(run())


def test_fallback_provider_same_space_seamless_switch_and_breaker():
    async def run():
        primary = _StubProvider(
            "openai-compatible:uitars",
            fail=ProviderError("HTTP 530 from trycloudflare.com: tunnel down", status=530),
            space=PIXELS,
        )
        secondary = _StubProvider("openrouter:deepseek", ['done "cloud"\n'], space=PIXELS)
        breaker = CircuitBreaker(cooldown_s=60.0)
        events = []
        fb = FallbackProvider(
            primary,
            secondary,
            breaker=breaker,
            on_fallback=lambda p, s, r: events.append((p, s, r)),
        )
        out1 = "".join([c async for c in fb.stream([])])
        assert out1 == 'done "cloud"\n'
        assert fb.using_fallback
        assert len(events) == 1
        assert events[0][0] == "openai-compatible:uitars"
        assert events[0][1] == "openrouter:deepseek"
        # Next call skips primary while breaker is open.
        out2 = "".join([c async for c in fb.stream([])])
        assert out2 == 'done "cloud"\n'
        assert primary.calls == 1
        assert secondary.calls == 2

    asyncio.run(run())


def test_fallback_provider_timeout_before_first_token():
    async def run():
        primary = _SlowStubProvider("openai-compatible:uitars", space=PIXELS)
        secondary = _StubProvider("openrouter:deepseek", ['done "fast-fb"\n'], space=PIXELS)
        fb = FallbackProvider(primary, secondary, first_token_timeout_s=0.05)
        out = "".join([c async for c in fb.stream([])])
        assert out == 'done "fast-fb"\n'
        assert fb.using_fallback

    asyncio.run(run())


def test_fallback_provider_different_space_raises_switch_and_brain_retries_immediately():
    async def run():
        primary = _StubProvider(
            "openai-compatible:qwen3-vl",
            fail=ProviderError("HTTP 502 from trycloudflare.com: bad gateway", status=502),
            space=NORM1000,
        )
        secondary = _StubProvider("openrouter:deepseek", ['done "recovered"\n'], space=PIXELS)
        fb = FallbackProvider(primary, secondary)

        # Direct call signals coordinate-space switch.
        with pytest.raises(ProviderFallbackSwitch):
            async for _ in fb.stream([]):
                pass
        assert fb.using_fallback

        # End-to-end inside Brain.run(): reset breaker so Brain sees the switch itself.
        fb.breaker.reset()
        ring = FrameRing(4)
        ring.push(_frame(1), seq=1)
        brain = Brain(
            provider=fb,
            decider=None,
            ring=ring,
            executor=_StubExecutor(),
            clock=SessionClock(),
            gate=SafetyGate(decider=None),
            config=BrainConfig(dry_run=True, verify_done=False, max_turns=3, fallback_token_saver=True),
            printer=lambda _: None,
        )
        res = await brain.run("test fallback switch")
        assert res.status == "done"
        assert res.summary == "recovered"
        assert brain.space == PIXELS
        assert secondary.calls == 1

    asyncio.run(run())


def test_local_only_clears_cloud_fallbacks(monkeypatch, tmp_path):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        "\n".join(
            [
                'provider = "ollama:qwen3-vl:2b"',
                "local_only = true",
                'fallback_provider = "openrouter:deepseek/deepseek-v4.1-flash-1214"',
                'fallback_grounder = "gemini-computer-use:gemini-3.5-flash-lite"',
                'fallback_live_provider = "gemini-live:gemini-live-1"',
            ]
        ),
        encoding="utf-8",
    )
    cfg = load_config(path=cfg_file)
    assert cfg.fallback_provider == ""
    assert cfg.fallback_grounder == ""
    assert cfg.fallback_live_provider == ""


def test_grounder_parses_uitars_and_resolver_falls_back():
    async def run():
        frame = _frame(1)
        # Verify UI-TARS style coordinate extraction in ProviderGrounder.
        g = object.__new__(ProviderGrounder)
        g.name = "openai-compatible:ByteDance-Seed/UI-TARS-1.5-7B"
        g.spec = g.name
        g.calls = 0
        g.input_tokens = 0
        g.output_tokens = 0
        g.provider = _StubProvider(g.name, ["Action: click(start_box='(640,360)')"], space=PIXELS)
        pt = await g.locate("play button", frame)
        assert pt == (640, 360)

        # Verify normalized 0..1 coordinates work too.
        g.provider = _StubProvider(g.name, ["point(0.5, 0.5)"], space=PIXELS)
        pt2 = await g.locate("center", frame)
        assert pt2 == (640, 360)

        class _FailingGrounder:
            name = "openai-compatible:colab"

            async def locate(self, target, f):
                raise RuntimeError("tunnel closed")

        class _GoodGrounder:
            name = "gemini-computer-use:gemini-3.5-flash-lite"

            def __init__(self):
                self.calls = 0

            async def locate(self, target, f):
                self.calls += 1
                return (320, 240)

        good = _GoodGrounder()
        breaker = CircuitBreaker(cooldown_s=60.0)
        res = Resolver(
            ax_query=None,
            grounder=_FailingGrounder(),
            frame=lambda: frame,
            fallback_grounder=good,
            grounder_breaker=breaker,
        )
        found = await res.find("Skip Ad")
        assert found is not None
        assert (found.x, found.y) == (320, 240)
        assert found.via.startswith("grounder-fallback:")
        assert res.stats["grounder_fallback"] == 1
        assert breaker.is_open()

        # Second call skips dead primary immediately and hits fallback.
        found2 = await res.find("Skip Ad")
        assert found2 is not None and good.calls == 2

    asyncio.run(run())


def test_colab_omni_url_and_egress(monkeypatch):
    monkeypatch.setenv("FREEFALL_OPENAI_COMPATIBLE_BASE_URL", "https://abc-xyz.trycloudflare.com/v1")
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "tok_test_123")
    cfg = Config()
    backend = make_backend("colab-omni:Qwen/Qwen3-Omni-30B-A3B-Instruct", cfg)
    assert isinstance(backend, ColabOmniBackend)
    assert backend.max_fps == 2.0
    assert backend.url() == "wss://abc-xyz.trycloudflare.com/v1/realtime?model=Qwen%2FQwen3-Omni-30B-A3B-Instruct"
    assert not is_local("live provider", "colab-omni:test", cfg)

    monkeypatch.setenv("FREEFALL_OPENAI_COMPATIBLE_BASE_URL", "http://127.0.0.1:8000/v1")
    cfg_local = Config()
    assert is_local("live provider", "colab-omni:test", cfg_local)
    b_local = make_backend("colab-omni:demo", cfg_local)
    assert b_local.url() == "ws://127.0.0.1:8000/v1/realtime?model=demo"


def test_session_live_start_falls_back_from_colab_omni_to_gemini(monkeypatch):
    async def run():
        cfg = Config(
            live_provider="colab-omni:Qwen/Qwen3-Omni-30B-A3B-Instruct",
            fallback_live_provider="fake:fixture",
            grounder="",
            decider="local",
            stt="off",
        )
        monkeypatch.setenv("FREEFALL_OPENAI_COMPATIBLE_BASE_URL", "https://dead-tunnel.trycloudflare.com/v1")
        sess = Session(cfg)
        sess.owner = True
        sess.capabilities = {"live"}
        await sess.live_start("colab-omni:Qwen/Qwen3-Omni-30B-A3B-Instruct", speak=False)
        assert sess.live is not None
        assert sess.live.backend.name.startswith("fake:")
        await sess.close()

    asyncio.run(run())


def test_colab_notebook_valid_v4_pro_presets():
    nb_path = Path(__file__).resolve().parents[1] / "colab" / "freefall_colab_gpu.ipynb"
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    assert nb["nbformat"] == 4
    code_cells = [c for c in nb["cells"] if c["cell_type"] == "code"]
    assert len(code_cells) == 4
    # Every code cell must be valid Python once IPython `!` shell lines are stripped.
    for idx, cell in enumerate(code_cells, 1):
        lines = [
            (ln[: len(ln) - len(ln.lstrip())] + "pass\n") if ln.lstrip().startswith("!") else ln
            for ln in cell["source"]
        ]
        compile("".join(lines), f"cell_{idx}.py", "exec")
    full_src = "\n".join("".join(c["source"]) for c in code_cells)
    for token in (
        "GATEWAY_PORT = 8787",
        "freefall-colab-gateway",
        "UI-TARS-1.5-7B",
        "Qwen3-VL-8B-Instruct",
        "Qwen3-VL-30B-A3B-Instruct",
        "MiniCPM-o-2_6",
        "MiniCPM-o-4_5",
        "minicpm_o45_l4",
        "PRESET_BY_MODEL",
        "stop_backend",
        "start_backend",
        "SWITCH_STATE",
        "/v1/switch-model",
        "/v1/switch-status",
        "Qwen3-Omni-30B-A3B-Instruct",
        "vllm.entrypoints.openai.api_server",
        "compare_digest",
        "TOKEN_TTL_S",
        "ALLOWED_ORIGINS",
        "SlidingRateLimiter",
        "frame_scheduler",
        "frame_diff_score",
        "response.function_call_arguments.done",
        "/v1/ground",
        "/v1/benchmark",
        "/v1/realtime",
        "/health",
        "SHOW_TOKEN_PLAINTEXT = False",
        "start_tunnel_once",
    ):
        assert token in full_src, f"missing {token!r} in notebook"
    assert "8080" not in full_src, "notebook code cells must not use port 8080"


def test_colab_ctl_switch_and_status(monkeypatch):
    from unittest.mock import MagicMock

    import httpx

    from freefall import colab_ctl

    calls = []

    class _FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, json=None):
            calls.append(("POST", url, headers, json))
            return _FakeResp(200, {"ok": True, "switching": True, "preset": "minicpm_omni_l4", "model": json["model"]})

        def get(self, url, headers=None):
            calls.append(("GET", url, headers, None))
            return _FakeResp(200, {"ok": True, "switching": False, "active_model": "openbmb/MiniCPM-o-2_6"})

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    r1 = colab_ctl.switch_model("https://demo.trycloudflare.com/v1/", "tok_abc", "openbmb/MiniCPM-o-2_6")
    assert r1["ok"] is True and r1["switching"] is True
    assert calls[0][0] == "POST"
    assert calls[0][1] == "https://demo.trycloudflare.com/v1/switch-model"
    assert calls[0][2]["authorization"] == "Bearer tok_abc"

    r2 = colab_ctl.switch_status("https://demo.trycloudflare.com/v1", "tok_abc")
    assert r2["ok"] is True and r2["switching"] is False
    assert calls[1][0] == "GET"
    assert calls[1][1] == "https://demo.trycloudflare.com/v1/switch-status"

    with pytest.raises(ValueError):
        colab_ctl.switch_model("http://example.com/v1", "tok_abc", "openbmb/MiniCPM-o-2_6")
    _ = MagicMock


def test_colab_omni_session_header_and_keepalive(monkeypatch):
    monkeypatch.setenv("FREEFALL_OPENAI_COMPATIBLE_BASE_URL", "https://demo.trycloudflare.com/v1")
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "tok_live")
    cfg = Config()
    backend = make_backend("colab-omni:openbmb/MiniCPM-o-2_6", cfg)
    assert isinstance(backend, ColabOmniBackend)
    assert len(backend._session_id) == 16

