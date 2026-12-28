"""Zero-stall background pre-compaction for long Cosmic tasks.

Ported from BUADive's `harness.rs` watermarked pre-compactor:
- Triggers at 70% of each 10-turn window (turns 7, 17, 27, ...) in a
  non-blocking background task while the main agent keeps acting.
- Optionally pre-warms a standby provider session concurrently so Turn 10
  rollover skips session setup latency.
- At Turn 10, swaps in `[Earlier turns summary]` + only the verbatim delta
  commands recorded after the watermark in 0 ms (never blocking if the
  background sidecar hasn't finished yet).
- Falls back cleanly to a <1 ms deterministic local distiller when no sidecar
  is available or when the sidecar fails/times out.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Sequence

ROLLOVER_INTERVAL = 10
PRECOMPACT_TRIGGER_OFFSET = 7
MAX_SUMMARY_CHARS = 900
MAX_DIGEST_CHARS = 2400
SIDECAR_TIMEOUT_S = 12.0

COMPACTION_SYSTEM_PROMPT = (
    "Compress the task progress below into 3-5 crisp plain-text bullet points "
    "(<=100 words, NO markdown code fences, NO JSON). Preserve exact filenames, "
    "URLs, window titles, numeric results, targets, and blockers."
)


@dataclass(frozen=True)
class CompactedMemory:
    summary: str
    watermark_turn: int
    watermark_confirmed_idx: int
    elapsed_ms: int
    source: str  # "sidecar" | "deterministic"


def build_precompaction_input(
    task: str,
    prev_summary: str | None,
    confirmed_slice: Sequence[str],
    notes: Sequence[str] = (),
    feedback: Sequence[str] = (),
) -> str:
    """Build a bounded plain-text digest for sidecar compaction ("" when empty)."""
    if not confirmed_slice and not notes and not feedback:
        return ""
    parts: list[str] = []
    if task:
        parts.append(f"Task: {task[:260]}")
    if prev_summary:
        parts.append(f"Prior summary:\n{prev_summary[:400]}")
    if confirmed_slice:
        cmds = "\n".join(f"- {c[:160]}" for c in confirmed_slice[-30:])
        parts.append(f"Actions completed since watermark:\n{cmds}")
    if notes:
        ns = "\n".join(f"- {n[:160]}" for n in notes[-10:])
        parts.append(f"Notes:\n{ns}")
    if feedback:
        fs = "\n".join(f"- {f[:160]}" for f in feedback[-6:])
        parts.append(f"Recent feedback:\n{fs}")
    return "\n\n".join(parts)[:MAX_DIGEST_CHARS]


def _collapse_consecutive(items: Sequence[str]) -> list[str]:
    out: list[str] = []
    prev: str | None = None
    count = 0
    for raw in items:
        s = " ".join(str(raw).split())
        if not s:
            continue
        if s == prev:
            count += 1
            continue
        if prev is not None:
            out.append(f"{prev} (x{count})" if count > 1 else prev)
        prev = s
        count = 1
    if prev is not None:
        out.append(f"{prev} (x{count})" if count > 1 else prev)
    return out


def deterministic_compact(
    task: str,
    prev_summary: str | None,
    confirmed_slice: Sequence[str],
    notes: Sequence[str] = (),
    feedback: Sequence[str] = (),
) -> str:
    """Zero-latency (<1 ms) local distiller used when sidecar is absent or fails."""
    lines: list[str] = []
    if prev_summary:
        trimmed = " ".join(prev_summary.split())[:260]
        if trimmed:
            lines.append(f"Earlier: {trimmed}")
    collapsed = _collapse_consecutive(confirmed_slice)
    if collapsed:
        # Keep the earliest milestone, highest-signal failures/errors, and newest actions.
        picked: list[str] = []
        seen: set[str] = set()
        for c in collapsed:
            low = c.lower()
            if "error" in low or "failed" in low or "denied" in low:
                short = c[:130]
                if short not in seen:
                    picked.append(short)
                    seen.add(short)
        for c in collapsed[:3] + collapsed[-6:]:
            short = c[:130]
            if short not in seen:
                picked.append(short)
                seen.add(short)
        lines.append("Done: " + "; ".join(picked[:10]))
        if len(collapsed) > 10:
            freq = Counter(c.split(" (", 1)[0] for c in collapsed)
            top = ", ".join(f"{k[:40]} x{v}" for k, v in freq.most_common(3) if v > 1)
            if top:
                lines.append(f"Repeated: {top}")
    if notes:
        lines.append("Notes: " + "; ".join(" ".join(str(n).split())[:100] for n in notes[-4:]))
    if feedback:
        errs = [
            " ".join(str(f).split())[:120]
            for f in feedback[-4:]
            if any(k in str(f).lower() for k in ("error", "failed", "blocked", "halted", "stale"))
        ]
        if errs:
            lines.append("Issues: " + "; ".join(errs[:2]))
    if not lines and task:
        lines.append(f"Task: {task[:180]}")
    out = " | ".join(lines)
    if len(out) > MAX_SUMMARY_CHARS:
        out = out[: MAX_SUMMARY_CHARS - 3].rstrip() + "..."
    return out


class BackgroundPreCompactor:
    """Schedules non-blocking context pre-compaction at 70% of each 10-turn cycle."""

    def __init__(
        self,
        *,
        rollover_interval: int = ROLLOVER_INTERVAL,
        trigger_offset: int = PRECOMPACT_TRIGGER_OFFSET,
        sidecar_timeout_s: float = SIDECAR_TIMEOUT_S,
    ) -> None:
        self.rollover_interval = max(3, int(rollover_interval))
        self.trigger_offset = max(1, min(self.rollover_interval - 1, int(trigger_offset)))
        self.sidecar_timeout_s = max(0.05, float(sidecar_timeout_s))
        self.active: CompactedMemory | None = None
        self._pending: CompactedMemory | None = None
        self._task: asyncio.Task | None = None
        self._triggered_cycle: int = -1

    def reset(self) -> None:
        self.cancel()
        self.active = None
        self._pending = None
        self._triggered_cycle = -1

    def cancel(self) -> None:
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()

    def should_trigger(self, turn: int, confirmed_len: int) -> bool:
        if turn < self.trigger_offset or confirmed_len < 4:
            return False
        pos = turn % self.rollover_interval
        if pos == 0 or pos < self.trigger_offset:
            return False
        cycle = (turn - 1) // self.rollover_interval
        return cycle > self._triggered_cycle

    def should_swap(self, turn: int) -> bool:
        if self._pending is None or turn < self.rollover_interval:
            return False
        return (turn % self.rollover_interval == 0) or (turn > self._pending.watermark_turn + 2)

    def launch_background(
        self,
        turn: int,
        *,
        task: str,
        confirmed: Sequence[str],
        notes: Sequence[str] = (),
        feedback: Sequence[str] = (),
        sidecar_fn: Callable[[str, str], Awaitable[str]] | None = None,
        standby_fn: Callable[[], Awaitable[Any]] | None = None,
    ) -> bool:
        """Spawn non-blocking pre-compaction + optional standby pre-warm (0 ms stall)."""
        cycle = (turn - 1) // self.rollover_interval
        if cycle <= self._triggered_cycle:
            return False
        self._triggered_cycle = cycle

        watermark_idx = len(confirmed)
        prev_summary = self.active.summary if self.active is not None else None
        base_idx = self.active.watermark_confirmed_idx if self.active is not None else 0
        delta_slice = list(confirmed[base_idx:watermark_idx])
        notes_copy = list(notes)
        feedback_copy = list(feedback)
        digest = build_precompaction_input(task, prev_summary, delta_slice, notes_copy, feedback_copy)
        if not digest and standby_fn is None:
            return False

        self.cancel()

        async def _run_compaction() -> tuple[str, str]:
            if not digest:
                return "", "deterministic"
            if sidecar_fn is not None:
                try:
                    raw = await asyncio.wait_for(
                        sidecar_fn(COMPACTION_SYSTEM_PROMPT, digest),
                        timeout=self.sidecar_timeout_s,
                    )
                    cleaned = " ".join(str(raw or "").split())
                    if cleaned:
                        return cleaned[:MAX_SUMMARY_CHARS], "sidecar"
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
            return deterministic_compact(task, prev_summary, delta_slice, notes_copy, feedback_copy), "deterministic"

        async def _run_standby() -> None:
            if standby_fn is not None:
                await standby_fn()

        async def _job() -> None:
            t0 = time.monotonic()
            results = await asyncio.gather(_run_compaction(), _run_standby(), return_exceptions=True)
            comp_res = results[0]
            if isinstance(comp_res, BaseException):
                if isinstance(comp_res, asyncio.CancelledError):
                    raise comp_res
                summary = deterministic_compact(task, prev_summary, delta_slice, notes_copy, feedback_copy)
                source = "deterministic"
            else:
                summary, source = comp_res
            elapsed_ms = int(round((time.monotonic() - t0) * 1000.0))
            if summary:
                self._pending = CompactedMemory(
                    summary=summary,
                    watermark_turn=turn,
                    watermark_confirmed_idx=watermark_idx,
                    elapsed_ms=elapsed_ms,
                    source=source,
                )

        self._task = asyncio.get_running_loop().create_task(_job())
        return True

    def swap_if_ready(self, turn: int) -> CompactedMemory | None:
        """Promote finished background summary into `active` in 0 ms (never blocks)."""
        if self._pending is None or not self.should_swap(turn):
            return None
        ready = self._pending
        self._pending = None
        self.active = ready
        return ready

    def slice_confirmed(self, confirmed: Sequence[str]) -> tuple[str | None, list[str]]:
        """Return `(active_summary, verbatim_delta_after_watermark)`."""
        if self.active is None:
            return None, list(confirmed)
        idx = max(0, min(len(confirmed), self.active.watermark_confirmed_idx))
        return self.active.summary, list(confirmed[idx:])
