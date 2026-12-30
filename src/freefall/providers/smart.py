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
DEFAULT_FAST_BACKUP_SPEC = "gemini:gemini-3-flash-preview"
DEFAULT_FAST_BACKUP_SPECS = (
    "gemini:gemini-3-flash-preview",
    "gemini:gemini-3.1-flash-lite",
    "gemini:gemini-3.1-flash-lite-preview",
)
DEEP_FIRST_TOKEN_TIMEOUT_S = 2.5
FAST_FIRST_TOKEN_TIMEOUT_S = 8.5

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

    def __init__(
        self,
        deep: Provider,
        fast: Provider,
        *,
        fast_backup: Provider | None = None,
        fast_backups: Sequence[Provider] = (),
        router: EdgeComputeRouter | None = None,
    ) -> None:
        self.deep = deep
        self.fast = fast
        self.fast_backup = fast_backup
        self._fast_chain: list[tuple[str, Provider]] = [("fast", fast)]
        seen_ids = {id(fast)}
        if fast_backup is not None and id(fast_backup) not in seen_ids:
            self._fast_chain.append(("fast_backup", fast_backup))
            seen_ids.add(id(fast_backup))
        idx = 2
        for extra in fast_backups:
            if extra is not None and id(extra) not in seen_ids:
                self._fast_chain.append((f"fast_backup_{idx}", extra))
                seen_ids.add(id(extra))
                idx += 1
        self._active: Provider = fast
        self.mode: str = "fast"
        self.router = router or EdgeComputeRouter(cooldown_s=180.0)
        self.router.lane("deep", is_local=False)
        for lane_name, _ in self._fast_chain:
            self.router.lane(lane_name, is_local=False)

    def _lane_for(self, prov: Provider) -> str:
        if prov is self.deep:
            return "deep"
        for name, p in self._fast_chain:
            if p is prov:
                return name
        return "fast"

    def _provider_for(self, name: str) -> Provider:
        if name == "deep":
            return self.deep
        for n, p in self._fast_chain:
            if n == name:
                return p
        return self.fast

    def set_next_media_resolution(self, res: str | None) -> None:
        """Forward a one-turn media resolution override (e.g. MEDIA_RESOLUTION_HIGH on miss) to all lanes."""
        for prov in (self.deep, *(p for _, p in self._fast_chain)):
            if prov is not None and hasattr(prov, "next_media_resolution"):
                prov.next_media_resolution = res

    def select_for_task(self, task: str) -> str:
        want = classify_task_complexity(task)
        fast_names = [n for n, _ in self._fast_chain]
        candidates = ["deep", *fast_names] if want == "deep" else [*fast_names, "deep"]
        picked = self.router.choose(candidates, prefer=want)
        if picked == "deep":
            self.mode = "deep"
            self._active = self.deep
            return "deep"
        self.mode = "fast"
        self._active = self._provider_for(picked)
        return "fast"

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

    async def _stream_with_ttft_budget(
        self,
        prov: Provider,
        lane_name: str,
        timeout_s: float | None,
        messages: list[Message],
        *,
        images: Sequence[Frame],
        tools: Sequence[ToolSpec],
        max_tokens: int,
    ) -> AsyncIterator[str]:
        t0 = time.monotonic()
        yielded = False
        it = prov.stream(messages, images=images, tools=tools, max_tokens=max_tokens).__aiter__()
        if timeout_s is not None:
            try:
                first = await asyncio.wait_for(it.__anext__(), timeout=timeout_s)
            except StopAsyncIteration:
                return
            except TimeoutError as exc:
                aclose = getattr(it, "aclose", None)
                if callable(aclose):
                    try:
                        await aclose()
                    except Exception:
                        pass
                raise ProviderError(
                    f"429 timeout: {lane_name} planner exceeded {timeout_s:.1f}s first-token budget"
                ) from exc
            self.router.record_ok(lane_name, (time.monotonic() - t0) * 1000.0)
            yielded = True
            yield first
        async for chunk in it:
            if not yielded:
                self.router.record_ok(lane_name, (time.monotonic() - t0) * 1000.0)
            yielded = True
            yield chunk

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        active = self._active
        lane_name = self._lane_for(active)
        # If the active fast lane is cooled down after a 429/stall, start directly on the
        # first healthy backup bucket so we never waste a round-trip on an exhausted quota.
        if active is not self.deep and len(self._fast_chain) > 1:
            fast_names = [n for n, _ in self._fast_chain]
            picked = self.router.choose(fast_names, prefer=lane_name)
            if picked != lane_name:
                active = self._provider_for(picked)
                self._active = active
                lane_name = picked
        if active is self.deep:
            fallbacks = list(self._fast_chain)
        else:
            fallbacks = [(n, p) for n, p in self._fast_chain if n != lane_name]
        timeout_s = DEEP_FIRST_TOKEN_TIMEOUT_S if active is self.deep else (
            FAST_FIRST_TOKEN_TIMEOUT_S if fallbacks else None
        )
        yielded = False
        try:
            async for chunk in self._stream_with_ttft_budget(
                active,
                lane_name,
                timeout_s,
                messages,
                images=images,
                tools=tools,
                max_tokens=max_tokens,
            ):
                yielded = True
                yield chunk
            return
        except ProviderError as exc:
            transient = bool(_TRANSIENT_ERR_RE.search(str(exc)))
            self.router.record_err(lane_name, transient=transient)
            if yielded or not transient:
                raise
            # Cascade across all remaining independent quota buckets on 429/503/stall!
            last_err: Exception = exc
            for idx, (fb_name, fb_prov) in enumerate(fallbacks):
                self.mode = "fast"
                self._active = fb_prov
                fb_timeout = FAST_FIRST_TOKEN_TIMEOUT_S if idx < len(fallbacks) - 1 else None
                try:
                    async for chunk in self._stream_with_ttft_budget(
                        fb_prov,
                        fb_name,
                        fb_timeout,
                        messages,
                        images=images,
                        tools=tools,
                        max_tokens=max_tokens,
                    ):
                        yield chunk
                    return
                except ProviderError as fb_exc:
                    self.router.record_err(fb_name, transient=bool(_TRANSIENT_ERR_RE.search(str(fb_exc))))
                    last_err = fb_exc
            raise last_err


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
    backups: list[Provider] = []
    for spec in DEFAULT_FAST_BACKUP_SPECS:
        if spec in (deep_spec, fast_spec):
            continue
        try:
            backups.append(get_provider(spec, config))
        except Exception:
            continue
    return SmartRouterProvider(
        deep=deep,
        fast=fast,
        fast_backup=backups[0] if backups else None,
        fast_backups=tuple(backups[1:]),
    )
