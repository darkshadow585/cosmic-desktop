"""Dual-Brain Smart Task Router: Helium (Deep) + Gemini 3.5 Flash Lite (Fast).

Routes creative, 3D, drawing, code, writing, and multi-step reasoning tasks to
`deep` (`gemini:gemini-helium`) and routine fast desktop clicks/navigation to
`fast` (`gemini:gemini-3.5-flash-lite`, ~1.5 s with high RPM). If `deep` hits
a free-tier `429` / `503` / `UNAVAILABLE` / `quota` error before emitting any
token, automatically retries once on `fast` within the same turn.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any, AsyncIterator, Sequence

from ..config import Config
from ..edge_router import EdgeComputeRouter
from .base import Frame, Message, Provider, ProviderError, StreamTiming, ToolSpec

DEFAULT_DEEP_SPEC = "gemini:gemini-helium"
DEFAULT_FAST_SPEC = "gemini:gemini-3.5-flash-lite"
DEEP_FIRST_TOKEN_TIMEOUT_S = 2.5

_DEEP_KEYWORDS = (
    "draw",
    "paint",
    "3d",
    "design",
    "chess",
    "diagram",
    "flowchart",
    "chart",
    "poster",
    "logo",
    "sketch",
    "illustrat",
    "render",
    "develop",
    "code",
    "html",
    "script",
    "python",
    "story",
    "essay",
    "article",
    "analyz",
    "debug",
    "banao",
    "likho",
    "samjhao",
    "banaiye",
)
_TRANSIENT_ERR_RE = re.compile(r"\b(?:429|503|UNAVAILABLE|RESOURCE_EXHAUSTED|quota|high demand)\b", re.I)


def classify_task_complexity(task: str) -> str:
    """Return 'deep' only for genuinely creative/coding/writing tasks; route routine
    desktop clicks, navigation, settings, explorer, calculator, and form workflows to 'fast'
    to avoid the 2.5s deep-model first-token timeout penalty (<1 ms)."""
    text = (task or "").strip()
    if not text:
        return "fast"
    low = text.lower()
    if any(kw in low for kw in _DEEP_KEYWORDS):
        # Factual lookup queries ("who designed Rust") should stay on fast.
        if re.search(r"\bwho\b.*\bdesigned\b", low) and not any(
            kw in low for kw in _DEEP_KEYWORDS if kw != "design"
        ):
            return "fast"
        return "deep"
    return "fast"


class SmartRouterProvider:
    """Routes each task between a deep planner (`deep`) and fast clicker (`fast`)."""

    def __init__(self, deep: Provider, fast: Provider, *, router: EdgeComputeRouter | None = None) -> None:
        self.deep = deep
        self.fast = fast
        self._active: Provider = fast
        self.mode: str = "fast"
        self.router = router or EdgeComputeRouter(cooldown_s=180.0)
        self.router.lane("deep", is_local=False)
        self.router.lane("fast", is_local=False)

    def select_for_task(self, task: str) -> str:
        want = classify_task_complexity(task)
        candidates = ["deep", "fast"] if want == "deep" else ["fast", "deep"]
        picked = self.router.choose(candidates, prefer=want)
        chosen = picked if picked in ("deep", "fast") else want
        self.mode = chosen
        self._active = self.deep if chosen == "deep" else self.fast
        return chosen

    def escalate_deep(self) -> bool:
        """Promote the active lane to `deep` for recovery/strategy-pivot turns."""
        if self._active is self.deep:
            return False
        picked = self.router.choose(["deep", "fast"], prefer="deep")
        if picked != "deep":
            return False
        self.mode = "deep"
        self._active = self.deep
        return True

    def restore_fast(self) -> bool:
        """Drop back to the `fast` lane after a single escalated recovery turn."""
        if self._active is self.fast:
            return False
        picked = self.router.choose(["fast", "deep"], prefer="fast")
        if picked != "fast":
            return False
        self.mode = "fast"
        self._active = self.fast
        return True

    @property
    def active(self) -> Provider:
        return self._active

    @property
    def name(self) -> str:
        return self._active.name

    @property
    def vendor(self) -> str:
        return getattr(self._active, "vendor", "gemini")

    @property
    def coordinate_space(self) -> str:
        return getattr(self._active, "coordinate_space", "norm1000")

    @property
    def supports_images(self) -> bool:
        return bool(getattr(self._active, "supports_images", True))

    @property
    def timing(self) -> StreamTiming | None:
        return getattr(self._active, "timing", None)

    @timing.setter
    def timing(self, value: StreamTiming | None) -> None:
        try:
            setattr(self._active, "timing", value)
        except AttributeError:
            pass

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        active = self._active
        lane_name = "deep" if active is self.deep else "fast"
        t0 = time.monotonic()
        yielded = False
        try:
            it = active.stream(messages, images=images, tools=tools, max_tokens=max_tokens).__aiter__()
            if active is self.deep:
                try:
                    first = await asyncio.wait_for(it.__anext__(), timeout=DEEP_FIRST_TOKEN_TIMEOUT_S)
                except StopAsyncIteration:
                    return
                except TimeoutError as exc:
                    aclose = getattr(it, "aclose", None)
                    if callable(aclose):
                        try:
                            await aclose()
                        except Exception:
                            pass
                    raise ProviderError(f"429 timeout: deep planner exceeded {DEEP_FIRST_TOKEN_TIMEOUT_S:.0f}s first-token budget") from exc
                self.router.record_ok(lane_name, (time.monotonic() - t0) * 1000.0)
                yielded = True
                yield first
            async for chunk in it:
                if not yielded:
                    self.router.record_ok(lane_name, (time.monotonic() - t0) * 1000.0)
                yielded = True
                yield chunk
            return
        except ProviderError as exc:
            transient = bool(_TRANSIENT_ERR_RE.search(str(exc)))
            self.router.record_err(lane_name, transient=transient)
            if active is self.deep and not yielded and transient:
                self.mode = "fast"
                self._active = self.fast
                t1 = time.monotonic()
                first_ok = False
                try:
                    async for chunk in self.fast.stream(messages, images=images, tools=tools, max_tokens=max_tokens):
                        if not first_ok:
                            self.router.record_ok("fast", (time.monotonic() - t1) * 1000.0)
                            first_ok = True
                        yield chunk
                    return
                except ProviderError as fb_exc:
                    self.router.record_err("fast", transient=bool(_TRANSIENT_ERR_RE.search(str(fb_exc))))
                    raise
            raise


def create(model: str, config: Config) -> SmartRouterProvider:
    from . import get_provider

    raw = (model or "").strip()
    if "|" in raw:
        deep_spec, fast_spec = [part.strip() for part in raw.split("|", 1)]
        deep_spec = deep_spec or DEFAULT_DEEP_SPEC
        fast_spec = fast_spec or DEFAULT_FAST_SPEC
    else:
        deep_spec, fast_spec = DEFAULT_DEEP_SPEC, DEFAULT_FAST_SPEC
    deep = get_provider(deep_spec, config)
    fast = get_provider(fast_spec, config)
    return SmartRouterProvider(deep=deep, fast=fast)
