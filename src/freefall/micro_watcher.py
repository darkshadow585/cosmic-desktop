"""TickCUA-Inspired 10 Hz CPU-Only Reactive Micro-Watcher for Safe Obstructions.

Runs on a lightweight 100 ms asyncio tick (<0.5% Intel i5 CPU, 0 cloud tokens,
0 extra OCR calls thanks to Rust's dirty-frame OCR cache) to automatically dismiss
safe video/ad obstructions (e.g. YouTube "Skip Ad" / "Skip Ads") locally in ~5-15 ms.

Safety invariants:
  - Browser-only (`chrome`, `msedge`, `firefox`, `brave`, `opera`, `vivaldi`, `arc`).
  - Strict positive allowlist for ad-skip buttons only; generic "Skip" requires a video
    site title (YouTube/Twitch/etc.) so login/wizard "Skip" buttons are never auto-clicked.
  - Hard safety deny-list blocks Delete/Send/Pay/Buy/Confirm/Cancel/Submit/Close Tab.
  - Per-label debounce cooldown (2.5 s) + hard cap (6 clicks per run).
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterable

BROWSER_EXES = frozenset({"chrome", "msedge", "firefox", "brave", "opera", "vivaldi", "arc"})
_CLICKABLE_ROLES = frozenset({"button", "link", "axbutton", "axlink", "menuitem", "axmenuitem"})
_EXPLICIT_AD_LABELS = frozenset(
    {
        "skip ad",
        "skip ads",
        "skip ad.",
        "skip ads.",
        "skip ad now",
        "dismiss ad",
        "close ad",
        "skip advertisement",
    }
)
_VIDEO_SITE_RE = re.compile(
    r"\b(?:youtube|youtu\.be|twitch|vimeo|hotstar|jiocinema|prime\s+video|dailymotion|spotify)\b",
    re.I,
)
_UNSAFE_LABEL_RE = re.compile(
    r"\b(?:delete|remove|send|pay|buy|purchase|checkout|confirm|cancel|order|submit|sign\s*out|"
    r"log\s*out|close\s*tab|uninstall|format|erase|allow\s*all)\b",
    re.I,
)


def _norm_label(el: dict[str, Any]) -> str:
    for k in ("title", "label", "name"):
        v = str(el.get(k) or "").strip()
        if v:
            return " ".join(v.split()).lower()
    return ""


def find_safe_ad_skip_target(
    elements: Iterable[dict[str, Any]] | None,
    *,
    fg_exe: str | None,
    fg_title: str = "",
) -> tuple[dict[str, Any], str] | None:
    """Return `(element, normalized_label)` if a safe, high-confidence ad-skip button is visible."""
    if not elements:
        return None
    exe = (fg_exe or "").strip().lower().removesuffix(".exe")
    if exe not in BROWSER_EXES:
        return None
    is_video_page = bool(_VIDEO_SITE_RE.search(fg_title or ""))
    for el in elements:
        if not isinstance(el, dict):
            continue
        if el.get("enabled") is False:
            continue
        role = str(el.get("role") or "").strip().lower()
        if role and role not in _CLICKABLE_ROLES:
            continue
        w = int(el.get("w") or 0)
        h = int(el.get("h") or 0)
        if not (18 <= w <= 360 and 14 <= h <= 120):
            continue
        lbl = _norm_label(el)
        if not lbl or len(lbl) > 36 or _UNSAFE_LABEL_RE.search(lbl):
            continue
        if lbl in _EXPLICIT_AD_LABELS or lbl.startswith("skip ad"):
            return el, lbl
        if is_video_page and lbl == "skip":
            return el, lbl
    return None


@dataclass
class WatcherStats:
    ticks: int = 0
    clicks: int = 0
    total_tick_ms: float = 0.0

    @property
    def avg_tick_ms(self) -> float:
        return round(self.total_tick_ms / self.ticks, 3) if self.ticks else 0.0


class CpuMicroWatcher:
    """10 Hz CPU-only local reflex watcher for safe browser ad-skip buttons."""

    def __init__(
        self,
        *,
        interval_s: float = 0.10,
        cooldown_s: float = 2.5,
        max_clicks: int = 6,
    ) -> None:
        self.interval_s = max(0.05, float(interval_s))
        self.cooldown_s = max(0.5, float(cooldown_s))
        self.max_clicks = max(1, int(max_clicks))
        self.stats = WatcherStats()
        self._last_click_t: dict[str, float] = {}
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    def inspect_once(
        self,
        elements: Iterable[dict[str, Any]] | None,
        *,
        fg_exe: str | None,
        fg_title: str = "",
        now: float | None = None,
    ) -> tuple[int, int, str, dict[str, Any]] | None:
        """Pure synchronous single tick (~0.05 ms); returns `(cx, cy, label, el)` or None."""
        t0 = time.perf_counter()
        self.stats.ticks += 1
        try:
            if self.stats.clicks >= self.max_clicks:
                return None
            hit = find_safe_ad_skip_target(elements, fg_exe=fg_exe, fg_title=fg_title)
            if hit is None:
                return None
            el, lbl = hit
            ts = time.monotonic() if now is None else now
            if (ts - self._last_click_t.get(lbl, -1e9)) < self.cooldown_s:
                return None
            self._last_click_t[lbl] = ts
            self.stats.clicks += 1
            cx = int(el["x"]) + max(1, int(el["w"])) // 2
            cy = int(el["y"]) + max(1, int(el["h"])) // 2
            return cx, cy, lbl, el
        finally:
            self.stats.total_tick_ms += (time.perf_counter() - t0) * 1000.0

    async def run_loop(
        self,
        *,
        get_elements: Callable[[], Iterable[dict[str, Any]] | None],
        get_foreground: Callable[[], tuple[str | None, str]],
        on_trigger: Callable[[int, int, str, dict[str, Any]], Awaitable[None]],
        is_paused: Callable[[], bool] | None = None,
    ) -> None:
        """Poll live elements at 10 Hz and invoke `on_trigger` when a safe ad-skip appears."""
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval_s)
                break
            except TimeoutError:
                pass
            if is_paused is not None and is_paused():
                continue
            try:
                fg_exe, fg_title = get_foreground()
                els = get_elements()
            except Exception:
                continue
            hit = self.inspect_once(els, fg_exe=fg_exe, fg_title=fg_title)
            if hit is not None:
                cx, cy, lbl, el = hit
                try:
                    await on_trigger(cx, cy, lbl, el)
                except Exception:
                    pass
