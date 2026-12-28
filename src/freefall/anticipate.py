"""Predictive Visual Anticipation (zero-GPU, deterministic + adaptive settle).

Instead of burning GPU cycles on a world model, predicts each command's
expected UI transition (`expects_change`, `prefetch_dom`, bounded settle budget)
and adapts settle windows using rolling observed reaction latencies per verb.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from .commands import Command


@dataclass(frozen=True)
class PredictedEffect:
    verb: str
    expects_change: bool
    prefetch_dom: bool
    settle_budget_s: float
    hint: str = ""


_NON_VISUAL = frozenset({"move", "say", "note", "task", "wait", "see"})
_NAV_VERBS = frozenset({"open", "cdp_navigate"})
_DOM_REFRESH_VERBS = frozenset({"open", "cdp_navigate", "cdp_click", "cdp_type", "press"})


def predict_effect(cmd: Command, *, base_timeout_s: float = 0.6) -> PredictedEffect:
    """Predict expected screen transition right as a command is dispatched."""
    verb = cmd.verb
    base = max(0.08, float(base_timeout_s))
    if verb in _NON_VISUAL:
        return PredictedEffect(verb, expects_change=False, prefetch_dom=False, settle_budget_s=0.0)
    if verb in _NAV_VERBS:
        return PredictedEffect(
            verb,
            expects_change=True,
            prefetch_dom=True,
            settle_budget_s=min(base, 0.9),
            hint="navigation",
        )
    if verb in ("render_art", "make_artifact"):
        return PredictedEffect(verb, expects_change=True, prefetch_dom=False, settle_budget_s=min(base, 0.5))
    if verb in ("click", "double", "el_press", "click_text", "cdp_click"):
        return PredictedEffect(
            verb,
            expects_change=True,
            prefetch_dom=(verb in _DOM_REFRESH_VERBS),
            settle_budget_s=min(base, 0.45),
        )
    if verb in ("type", "el_type", "cdp_type"):
        return PredictedEffect(verb, expects_change=True, prefetch_dom=(verb == "cdp_type"), settle_budget_s=min(base, 0.25))
    if verb == "scroll":
        return PredictedEffect(verb, expects_change=True, prefetch_dom=False, settle_budget_s=min(base, 0.22))
    return PredictedEffect(verb, expects_change=True, prefetch_dom=(verb in _DOM_REFRESH_VERBS), settle_budget_s=base)


class Anticipator:
    """Tracks rolling prediction accuracy & reaction times to trim idle settle waits."""

    def __init__(self, window: int = 24) -> None:
        self._window = max(4, int(window))
        self._latencies: dict[str, deque[float]] = {}
        self.predictions = 0
        self.hits = 0
        self.misses = 0

    def adaptive_timeout(self, cmd: Command, base_timeout_s: float) -> float:
        """Compute bounded settle timeout using rolling observed verb reaction time."""
        pred = predict_effect(cmd, base_timeout_s=base_timeout_s)
        if not pred.expects_change:
            return 0.0
        hist = self._latencies.get(cmd.verb)
        if not hist or len(hist) < 3:
            return pred.settle_budget_s
        ordered = sorted(hist)
        p75 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.75))]
        # Keep tight safety floor (0.12s) and never exceed predicted ceiling.
        return max(0.12, min(pred.settle_budget_s, p75 * 1.45 + 0.05))

    def record_outcome(self, cmd: Command, *, changed: bool, settle_s: float) -> bool:
        """Record whether the observed screen matched expectation; True on hit."""
        pred = predict_effect(cmd)
        self.predictions += 1
        hit = (changed == pred.expects_change) or not pred.expects_change
        if hit:
            self.hits += 1
        else:
            self.misses += 1
        if changed and settle_s >= 0.0:
            q = self._latencies.setdefault(cmd.verb, deque(maxlen=self._window))
            q.append(min(5.0, float(settle_s)))
        return hit

    @property
    def hit_rate(self) -> float:
        return (self.hits / self.predictions) if self.predictions else 1.0

    def stats(self) -> dict[str, float | int]:
        return {
            "predictions": self.predictions,
            "hits": self.hits,
            "misses": self.misses,
            "hit_rate": round(self.hit_rate, 3),
        }
