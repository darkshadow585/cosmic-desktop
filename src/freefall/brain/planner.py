"""Phase 2 — Hierarchical Planner, Sub-Task Checkpoints & Semantic Verifier.

Breaks complex multi-step user requests into 2-5 crisp ordered checkpoints so
Freefall can:
- Track exactly which sub-goal is active across long workflows (up to 36 turns).
- Grant checkpoint budget extensions (+6 turns on real stage completion) while
  keeping simple or stuck runs strictly bounded.
- Verify stage post-conditions deterministically (tool output, artifact created,
  URL navigated, app focused, text typed) before advancing.
- Re-plan ONLY the failing stage with a targeted pivot instead of aborting the
  entire multi-step workflow.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any

from ..providers.base import Message

__all__ = [
    "SubTask",
    "HierarchicalPlan",
    "HIERARCHICAL_MAX_TURNS",
    "should_decompose",
    "decompose_heuristic",
    "decompose_with_provider",
    "semantic_check_stage",
]

HIERARCHICAL_MAX_TURNS = 36

_CLAUSE_SPLIT_RE = re.compile(
    r"\s*(?:\b(?:and then|then|after that|next|finally|uske baad|aur phir|aur fir|phir|fir)\b|;|\n)\s*",
    re.IGNORECASE,
)
_AND_VERB_SPLIT_RE = re.compile(
    r"\s+\b(?:and|aur)\b\s+(?=(?:open|go|search|play|create|make|write|read|summarize|organize|move|send|save|copy|find|compare|check|click|type|calculate|close|kholo|banao|likho|bhejo|padho|dhundo|chala)\b)",
    re.IGNORECASE,
)
_ACTION_VERB_RE = re.compile(
    r"\b(?:open|search|play|create|make|write|read|summarize|organize|move|send|save|copy|find|compare|check|calculate|extract|export|download|upload|install|draw|build|kholo|banao|likho|bhejo|padho|dhundo|nikalo)\b",
    re.IGNORECASE,
)


@dataclass
class SubTask:
    id: int
    title: str
    goal: str
    expected_cue: str = ""
    status: str = "pending"  # pending | active | done | failed
    attempts: int = 0
    max_attempts: int = 2
    result_note: str = ""
    checkpoint_turn: int = 0


@dataclass
class HierarchicalPlan:
    goal: str
    stages: list[SubTask] = field(default_factory=list)
    active_index: int = 0
    total_extensions: int = 0
    max_extensions: int = 3

    def __post_init__(self) -> None:
        if self.stages and all(s.status == "pending" for s in self.stages):
            self.stages[0].status = "active"
            self.stages[0].attempts = 1

    @property
    def active_stage(self) -> SubTask | None:
        if 0 <= self.active_index < len(self.stages):
            return self.stages[self.active_index]
        return None

    @property
    def is_complete(self) -> bool:
        return bool(self.stages) and all(s.status == "done" for s in self.stages)

    def remaining_count(self) -> int:
        return sum(1 for s in self.stages if s.status != "done")

    def advance_stage(self, note: str = "", *, turn: int = 0) -> SubTask | None:
        cur = self.active_stage
        if cur is None:
            return None
        cur.status = "done"
        cur.result_note = note[:160]
        cur.checkpoint_turn = turn
        self.active_index += 1
        nxt = self.active_stage
        if nxt is not None:
            nxt.status = "active"
            nxt.attempts = max(1, nxt.attempts)
        return nxt

    def pivot_active_stage(self, reason: str) -> tuple[bool, str]:
        """Re-attempt ONLY the failing stage with a fresh strategy; returns (can_retry, hint)."""
        cur = self.active_stage
        if cur is None:
            return False, ""
        if cur.attempts < cur.max_attempts:
            cur.attempts += 1
            cur.result_note = f"retry after: {reason[:100]}"
            hint = (
                f"CHECKPOINT REPLAN (Stage {cur.id}/{len(self.stages)}: {cur.title!r}, "
                f"attempt {cur.attempts}/{cur.max_attempts}): Previous approach stalled ({reason}). "
                "Keep all completed stages intact and try a DIFFERENT method for ONLY this stage "
                "(e.g. local `tool`, keyboard shortcut, direct URL, or `zoom_click`)."
            )
            return True, hint
        cur.status = "failed"
        cur.result_note = reason[:160]
        return False, f"Stage {cur.id} ({cur.title}) exhausted {cur.max_attempts} attempts: {reason}"

    def extend_budget(self, effective_max_turns: int, *, cap: int = HIERARCHICAL_MAX_TURNS, step: int = 6) -> int:
        """Grant +step turns on genuine stage advancement up to cap."""
        if self.total_extensions >= self.max_extensions or effective_max_turns >= cap:
            return effective_max_turns
        self.total_extensions += 1
        return min(effective_max_turns + step, cap)

    def format_for_context(self) -> str:
        if not self.stages:
            return ""
        parts: list[str] = []
        for s in self.stages:
            mark = "✓" if s.status == "done" else ("→" if s.status == "active" else ("✗" if s.status == "failed" else " "))
            extra = f" (attempt {s.attempts}/{s.max_attempts})" if s.status == "active" else ""
            cue = f" [verify: {s.expected_cue}]" if s.status == "active" and s.expected_cue else ""
            parts.append(f"[{mark}] {s.id}. {s.title}{extra}{cue}")
        return "Plan Checkpoints: " + " | ".join(parts)

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "active_index": self.active_index,
            "complete": self.is_complete,
            "stages": [
                {
                    "id": s.id,
                    "title": s.title,
                    "status": s.status,
                    "attempts": s.attempts,
                    "checkpoint_turn": s.checkpoint_turn,
                    "result_note": s.result_note,
                }
                for s in self.stages
            ],
        }


def should_decompose(task: str) -> bool:
    """Return True only for genuinely multi-stage tasks (0 overhead on simple commands)."""
    text = (task or "").strip()
    if len(text) < 28:
        return False
    if _CLAUSE_SPLIT_RE.search(text):
        parts = [p.strip() for p in _CLAUSE_SPLIT_RE.split(text) if len(p.strip()) >= 6]
        if len(parts) >= 2:
            return True
    if _AND_VERB_SPLIT_RE.search(text):
        parts = [p.strip() for p in _AND_VERB_SPLIT_RE.split(text) if len(p.strip()) >= 6]
        if len(parts) >= 2:
            return True
    if len(text) >= 95 and len(_ACTION_VERB_RE.findall(text)) >= 2:
        return True
    return False


def _infer_cue(clause: str) -> str:
    low = clause.lower()
    if any(k in low for k in ("csv", "xlsx", "docx", "pdf", "read", "extract", "summary", "summarize", "padho")):
        return "tool output received"
    if any(k in low for k in ("create", "make", "write", "save", "export", "banao", "likho", ".html", ".txt", ".md")):
        return "file or artifact created"
    if any(k in low for k in ("youtube", "google", "http", "search", "website", "url", "browser", "chrome")):
        return "target page loaded"
    if any(k in low for k in ("open", "launch", "switch", "kholo")):
        return "target app or folder open"
    if any(k in low for k in ("calculate", "compute", "sum", "average", "math")):
        return "numeric result computed"
    return "visible screen progress"


def decompose_heuristic(task: str) -> HierarchicalPlan:
    """Zero-token deterministic clause splitter into 2-5 ordered checkpoints."""
    text = (task or "").strip()
    raw_clauses = _CLAUSE_SPLIT_RE.split(text)
    expanded: list[str] = []
    for c in raw_clauses:
        sub = _AND_VERB_SPLIT_RE.split(c)
        expanded.extend(s.strip(" ,.") for s in sub if len(s.strip(" ,.")) >= 5)
    if len(expanded) < 2:
        expanded = [text]
    stages = [
        SubTask(
            id=i + 1,
            title=clause[:72],
            goal=clause,
            expected_cue=_infer_cue(clause),
        )
        for i, clause in enumerate(expanded[:5])
    ]
    return HierarchicalPlan(goal=text, stages=stages)


async def decompose_with_provider(
    provider: Any,
    task: str,
    *,
    timeout_s: float = 3.5,
) -> HierarchicalPlan:
    """Ask the LLM for a crisp 2-5 stage JSON checkpoint plan, falling back to heuristic."""
    fallback = decompose_heuristic(task)
    if provider is None or not hasattr(provider, "stream"):
        return fallback
    prompt = (
        f"Break this Windows desktop task into 2 to 5 short sequential checkpoints.\n"
        f"Task: {task}\n"
        'Return ONLY compact JSON array: [{"title":"...","cue":"short verifiable condition"}]. No markdown.'
    )
    chunks: list[str] = []
    try:
        async with asyncio.timeout(timeout_s):
            async for ch in provider.stream(
                [
                    Message("system", "You are a concise task planner. Output valid JSON array only."),
                    Message("user", prompt),
                ],
                max_tokens=320,
            ):
                chunks.append(ch)
    except Exception:
        return fallback

    raw = "".join(chunks).strip()
    m = re.search(r"\[.*\]", raw, re.DOTALL)
    if not m:
        return fallback
    try:
        items = json.loads(m.group(0))
    except Exception:
        return fallback
    if not isinstance(items, list) or len(items) < 2:
        return fallback
    stages: list[SubTask] = []
    for i, item in enumerate(items[:5]):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()[:80]
        cue = str(item.get("cue") or "").strip()[:80]
        if title:
            stages.append(SubTask(id=len(stages) + 1, title=title, goal=title, expected_cue=cue or _infer_cue(title)))
    return HierarchicalPlan(goal=task, stages=stages) if len(stages) >= 2 else fallback


def semantic_check_stage(
    stage: SubTask,
    *,
    turn_verbs: set[str],
    confirmed: list[str],
    feedback: list[str],
    active_app: str = "",
) -> tuple[bool, str]:
    """Deterministic Semantic Post-Condition Verifier for an active sub-task."""
    cue = (stage.expected_cue or "").lower()
    goal_low = (stage.goal or "").lower()
    recent_conf = " | ".join(confirmed[-4:]).lower()
    recent_fb = " | ".join(feedback[-3:]).lower()

    if "tool" in turn_verbs and ("ok" in recent_conf or "error" not in recent_fb):
        if any(k in cue for k in ("tool", "numeric", "file", "artifact")):
            return True, "local tool completed stage cue"
    if {"make_artifact", "render_art"} & turn_verbs and "ok" in recent_conf:
        if any(k in cue for k in ("file", "artifact", "visible")):
            return True, "artifact created and opened"
    if {"cdp_navigate", "open"} & turn_verbs and "ok" in recent_conf:
        if any(k in cue for k in ("page", "app", "folder")):
            return True, "target app/page opened"
    if active_app and active_app.lower() in goal_low and "open" in turn_verbs:
        return True, f"focused {active_app}"
    if "type" in turn_verbs and any(k in goal_low for k in ("type", "write", "search", "enter", "likho")):
        if "refused" not in recent_conf and "error" not in recent_conf:
            return True, "text entered"
    return False, ""
