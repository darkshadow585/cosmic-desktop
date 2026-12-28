"""Episodic Workflow Distiller & Zero-Token Predictive Intent Hints.

Records successful `(app, intent_signature) -> winning_verbs` locally in JSON
(never storing typed text, URLs with secrets, or raw coordinates) and emits
ultra-fast (< 0.1 ms, 0 LLM token) workflow hints for repeated apps/tasks.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from .redact import redact

DISTILL_FILE = "workflow_hints.json"
MAX_ENTRIES = 128

_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "in",
        "on",
        "to",
        "for",
        "and",
        "with",
        "my",
        "please",
        "me",
        "kar",
        "do",
        "karo",
        "ek",
        "par",
        "ko",
        "hai",
    }
)


def intent_signature(task: str) -> str:
    """Compact deterministic intent key from a task description."""
    tokens = [
        t
        for t in re.findall(r"[a-z0-9]+", (task or "").lower())
        if len(t) >= 2 and t not in _STOPWORDS
    ]
    return " ".join(tokens[:6])


def builtin_intent_hint(app_name: str | None, task: str, *, cdp_connected: bool = False) -> str | None:
    """Instant app/task-specific hint distilled from verified Windows workflows."""
    low = f"{app_name or ''} {task or ''}".lower()
    if any(k in low for k in ("mspaint", "paint", "chess", "solar system", "sunset", "3d scene")):
        return (
            'Fastest path: call render_art "<preset or json:{...}>" to generate HD 2x art '
            "and auto-paste with Ctrl+V in 1 turn instead of slow mouse drags."
        )
    if any(k in low for k in ("youtube", "google", "github", "browser", "chrome", "edge")):
        if cdp_connected:
            return (
                "Fastest path: CDP Browser DOM is already connected — prefer cdp_navigate / cdp_click / cdp_type "
                "(5 ms) instead of calling open on a second browser."
            )
        return (
            "Browser rule: use the user's existing browser with open \"https://...\" or keyboard shortcuts "
            "(ctrl+l, ctrl+t). Do NOT launch a second CDP browser."
        )
    if any(k in low for k in ("desktop icon", "file explorer", "folder", "recycle bin")):
        return 'Fastest path: use double X Y to open Windows desktop/Explorer items, or open "Name" directly.'
    return None


class WorkflowDistiller:
    """Lightweight JSON-backed episodic workflow memory (0 external deps)."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.entries: dict[str, dict[str, Any]] = {}
        if path is not None:
            self._load()

    def _load(self) -> None:
        if self.path is None or not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.entries = {
                    str(k)[:120]: v
                    for k, v in raw.items()
                    if isinstance(v, dict) and isinstance(v.get("verbs"), list)
                }
        except (OSError, ValueError):
            self.entries = {}

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if len(self.entries) > MAX_ENTRIES:
                ordered = sorted(
                    self.entries.items(),
                    key=lambda kv: (kv[1].get("wins", 0), kv[1].get("ts", 0.0)),
                    reverse=True,
                )[:MAX_ENTRIES]
                self.entries = dict(ordered)
            self.path.write_text(json.dumps(self.entries, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def record_success(self, task: str, app: str | None, verbs: list[str]) -> None:
        """Distill a winning verb sequence (no typed text, no coords, no secrets)."""
        sig = intent_signature(task)
        safe_verbs = [v for v in verbs if v and v.isascii() and v.replace("_", "").isalpha()][:10]
        if not sig or not safe_verbs:
            return
        app_key = redact((app or "").strip().lower())[:48]
        key = f"{app_key}|{sig}"
        prev = self.entries.get(key)
        wins = int(prev.get("wins", 0)) + 1 if prev else 1
        self.entries[key] = {
            "verbs": safe_verbs,
            "wins": wins,
            "ts": round(time.time(), 1),
        }
        self._save()

    def hint_for(self, task: str, app: str | None = None, *, cdp_connected: bool = False) -> str | None:
        """Return a concise distilled hint (episodic first, then builtin)."""
        sig = intent_signature(task)
        app_key = (app or "").strip().lower()[:48]
        entry = self.entries.get(f"{app_key}|{sig}") or self.entries.get(f"|{sig}")
        if entry and entry.get("wins", 0) >= 1 and entry.get("verbs"):
            seq = " -> ".join(entry["verbs"][:6])
            return f"Distilled workflow ({entry['wins']}x succeeded): {seq}."
        return builtin_intent_hint(app, task, cdp_connected=cdp_connected)
