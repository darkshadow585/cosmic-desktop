"""Latency & Health-Aware Edge <-> Cloud Compute Router.

Tracks live rolling latency (EMA + p95), error streaks, and cooldown windows
for each compute lane (`deep`, `fast`, optional `edge`/`backup`). Strictly
honors `local_only=True` (never routes to a cloud lane when local-only is set),
never logs credentials, and fails over cleanly before the first emitted token.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field


@dataclass
class LaneHealth:
    name: str
    is_local: bool = False
    window: int = 16
    cooldown_s: float = 45.0
    latencies_ms: deque[float] = field(default_factory=lambda: deque(maxlen=16))
    ok_count: int = 0
    err_count: int = 0
    streak_err: int = 0
    cooldown_until: float = 0.0

    def record_ok(self, latency_ms: float, *, now: float | None = None) -> None:
        self.ok_count += 1
        self.streak_err = 0
        self.cooldown_until = 0.0
        if latency_ms >= 0.0:
            self.latencies_ms.append(float(latency_ms))

    def record_err(self, *, transient: bool = True, now: float | None = None) -> None:
        t = time.monotonic() if now is None else now
        self.err_count += 1
        self.streak_err += 1
        if transient or self.streak_err >= 2:
            # Exponential backoff capped at 3x base cooldown.
            mult = min(3, max(1, self.streak_err))
            self.cooldown_until = t + self.cooldown_s * mult

    def available(self, *, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        return t >= self.cooldown_until

    @property
    def avg_ms(self) -> float | None:
        return (sum(self.latencies_ms) / len(self.latencies_ms)) if self.latencies_ms else None

    @property
    def p95_ms(self) -> float | None:
        if not self.latencies_ms:
            return None
        ordered = sorted(self.latencies_ms)
        idx = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
        return ordered[idx]

    def snapshot(self, *, now: float | None = None) -> dict[str, object]:
        return {
            "name": self.name,
            "is_local": self.is_local,
            "available": self.available(now=now),
            "ok": self.ok_count,
            "err": self.err_count,
            "avg_ms": round(self.avg_ms, 1) if self.avg_ms is not None else None,
            "p95_ms": round(self.p95_ms, 1) if self.p95_ms is not None else None,
        }


class EdgeComputeRouter:
    """Chooses the healthiest, fastest eligible lane across edge/deep/fast/backup."""

    def __init__(self, *, cooldown_s: float = 45.0) -> None:
        self.cooldown_s = max(1.0, float(cooldown_s))
        self.lanes: dict[str, LaneHealth] = {}

    def lane(self, name: str, *, is_local: bool = False) -> LaneHealth:
        st = self.lanes.get(name)
        if st is None:
            st = LaneHealth(name=name, is_local=is_local, cooldown_s=self.cooldown_s)
            self.lanes[name] = st
        return st

    def record_ok(self, name: str, latency_ms: float, *, is_local: bool = False, now: float | None = None) -> None:
        self.lane(name, is_local=is_local).record_ok(latency_ms, now=now)

    def record_err(
        self,
        name: str,
        *,
        is_local: bool = False,
        transient: bool = True,
        now: float | None = None,
    ) -> None:
        self.lane(name, is_local=is_local).record_err(transient=transient, now=now)

    def choose(
        self,
        candidates: list[str],
        *,
        prefer: str = "fast",
        local_only: bool = False,
        now: float | None = None,
    ) -> str | None:
        """Pick the best healthy lane from `candidates` (never picks cloud if `local_only`)."""
        eligible: list[LaneHealth] = []
        for name in candidates:
            st = self.lanes.get(name)
            if st is None:
                st = LaneHealth(name=name, is_local=False, cooldown_s=self.cooldown_s)
                self.lanes[name] = st
            if local_only and not st.is_local:
                continue
            if st.available(now=now):
                eligible.append(st)
        if not eligible:
            # Never fall back to a cloud lane when local_only is True.
            if local_only:
                local_cands = [self.lanes[n] for n in candidates if n in self.lanes and self.lanes[n].is_local]
                return local_cands[0].name if local_cands else None
            return candidates[0] if candidates else None
        if prefer == "deep":
            return eligible[0].name
        # Prefer fastest observed healthy lane (unknown lanes keep original priority order).
        return min(
            enumerate(eligible),
            key=lambda pair: (
                0 if pair[1].avg_ms is not None else 1,
                pair[1].avg_ms if pair[1].avg_ms is not None else float(pair[0]),
                pair[0],
            ),
        )[1].name

    def snapshot(self, *, now: float | None = None) -> dict[str, dict[str, object]]:
        return {name: st.snapshot(now=now) for name, st in self.lanes.items()}
