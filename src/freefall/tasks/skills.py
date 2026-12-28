"""Executable Skill Compiler: compile safe multi-step task graphs into SQLite
for zero-token parameterized replay with strict safety gating.

Never stores secrets, password fields, raw pixel clicks, destructive shortcuts,
or risky targets (send/delete/pay/submit/quit). Every replayed command still
runs through SafetyGate and session mode checks.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..commands import MAX_OPEN_CHARS, MAX_TYPE_CHARS, Command, command_element, element_dialog, element_name, quote
from ..decide.local import readings, risky
from ..elements import ACTIONABLE
from ..open_links import link_error
from ..redact import redact
from ..safety.gate import SENSITIVE_FIELD, fast_name_ok

SKILLS_FILE = "skills.sqlite"
MAX_SKILL_STEPS = 20
MAX_SKILLS = 256
MAX_PARAMS = 2
ALLOWED_KINDS = frozenset(
    {"open", "click_text", "wait_for", "press", "type", "wait", "cdp_navigate", "cdp_click", "cdp_type"}
)
_SAFE_SINGLE_KEYS = frozenset({"return", "enter", "tab", "escape", "space", "down", "up", "left", "right"})
_SAFE_COMBOS = frozenset(
    {
        ("control", "l"),
        ("control", "f"),
        ("control", "t"),
        ("cmd", "l"),
        ("cmd", "f"),
        ("cmd", "t"),
    }
)
_POLITE_PREFIX = re.compile(
    r"^(?:please\s+|hey\s+(?:freefall|skydive)[,\s]+|(?:freefall|skydive)[,\s]+|ok(?:ay)?[,\s]+|"
    r"अरे\s+|ओके\s+|जरा\s+|प्लीज\s+|can you\s+|could you\s+)+",
    re.I,
)
_SLOT_RE = re.compile(r"\{q([0-9]+)\}")

SKILLS_SCHEMA = """
CREATE TABLE IF NOT EXISTS skills (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  intent_key TEXT NOT NULL,
  raw_request TEXT NOT NULL,
  platform TEXT NOT NULL DEFAULT '',
  app TEXT NOT NULL DEFAULT '',
  steps_json TEXT NOT NULL,
  param_count INTEGER NOT NULL DEFAULT 0,
  hits INTEGER NOT NULL DEFAULT 0,
  failures INTEGER NOT NULL DEFAULT 0,
  created REAL NOT NULL,
  last_used REAL NOT NULL,
  UNIQUE(intent_key, platform, app)
);
CREATE INDEX IF NOT EXISTS skills_lookup ON skills(platform, app, param_count);
"""


def normalize_request(text: str) -> str:
    """Normalize a user request into a stable lookup key."""
    if not isinstance(text, str):
        return ""
    s = _POLITE_PREFIX.sub("", text.strip())
    s = s.rstrip(".!? ").strip()
    return " ".join(s.split()).casefold()


def _is_safe_text(text: str, limit: int) -> bool:
    return (
        isinstance(text, str)
        and 0 < len(text) <= limit
        and bool(text.strip())
        and text.isprintable()
        and "\n" not in text
        and "\r" not in text
        and redact(text) == text
    )


def _is_sensitive(text: str) -> bool:
    return any(SENSITIVE_FIELD.search(r) for r in readings(text))


def _substitute(template: str, params: dict[str, str]) -> str:
    return _SLOT_RE.sub(lambda m: params.get(f"q{m.group(1)}", m.group(0)), template)


@dataclass(frozen=True)
class SkillStep:
    kind: str
    target: str = ""
    value: str = ""
    role: str = ""

    def to_dict(self) -> dict[str, str]:
        out = {"kind": self.kind}
        if self.target:
            out["target"] = self.target
        if self.value:
            out["value"] = self.value
        if self.role:
            out["role"] = self.role
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SkillStep:
        if not isinstance(data, dict):
            raise ValueError("skill step must be an object")
        kind = data.get("kind")
        if kind not in ALLOWED_KINDS:
            raise ValueError(f"unsupported skill step kind {kind!r}")
        target = str(data.get("target") or "")
        value = str(data.get("value") or "")
        role = str(data.get("role") or "")
        if target and (len(target) > MAX_OPEN_CHARS or not target.isprintable() or redact(target) != target):
            raise ValueError("invalid skill step target")
        if value and (len(value) > MAX_TYPE_CHARS or not value.isprintable() or redact(value) != value):
            raise ValueError("invalid skill step value")
        if role and (len(role) > 64 or not role.isprintable()):
            raise ValueError("invalid skill step role")
        return cls(kind=kind, target=target, value=value, role=role)

    def render(self, params: dict[str, str] | None = None) -> str:
        p = params or {}
        target = _substitute(self.target, p)
        value = _substitute(self.value, p)
        if self.kind == "open":
            return f"open {quote(target)}"
        if self.kind == "click_text":
            return f"click_text {quote(target)}"
        if self.kind == "wait_for":
            ms = value if value.isdigit() else "4000"
            return f"wait_for {quote(target)} {ms}"
        if self.kind == "wait":
            ms = value if value.isdigit() else "300"
            return f"wait {ms}"
        if self.kind == "press":
            return f"press {target}"
        if self.kind == "type":
            return f"type {quote(value)}"
        if self.kind == "cdp_navigate":
            return f"cdp_navigate {quote(target)}"
        if self.kind == "cdp_click":
            return f"cdp_click {quote(target)}"
        if self.kind == "cdp_type":
            return f"cdp_type {quote(target)} {quote(value)}"
        raise ValueError(f"cannot render skill step kind {self.kind!r}")


@dataclass(frozen=True)
class CompiledSkill:
    intent_key: str
    raw_request: str
    platform: str
    app: str
    steps: tuple[SkillStep, ...]
    param_count: int = 0


@dataclass(frozen=True)
class Skill:
    id: int
    intent_key: str
    raw_request: str
    platform: str
    app: str
    steps: tuple[SkillStep, ...]
    param_count: int
    hits: int
    failures: int
    last_used: float


class SkillRecorder:
    """Observes acknowledged commands during a run and compiles a portable skill graph."""

    def __init__(self, request: str, *, platform: str = "", app: str = "") -> None:
        self.raw_request = " ".join((request or "").split())
        self.platform = (platform or "").strip().lower()
        self.app = (app or "").strip().lower()
        self._template_key = normalize_request(self.raw_request)
        self._params: list[str] = []
        self.steps: list[SkillStep] = []
        self.eligible = (
            bool(self._template_key)
            and _is_safe_text(self.raw_request, 400)
            and not _is_sensitive(self.raw_request)
        )

    def _parameterize(self, text: str) -> str:
        clean = " ".join(text.strip().split())
        needle = clean.casefold()
        if not 2 <= len(needle) <= 60 or len(self._params) >= MAX_PARAMS:
            return text
        if needle in self._params:
            idx = self._params.index(needle)
            return f"{{q{idx}}}"
        pat = re.compile(rf"(?<!\w){re.escape(needle)}(?!\w)", re.I)
        m = pat.search(self._template_key)
        if not m:
            return text
        idx = len(self._params)
        slot = f"{{q{idx}}}"
        self._params.append(needle)
        self._template_key = self._template_key[: m.start()] + slot + self._template_key[m.end() :]
        return slot

    def _safe_target_name(self, name: str) -> bool:
        return bool(name) and _is_safe_text(name, MAX_OPEN_CHARS) and not risky(name)

    def _record_type_text(self, text: str) -> str | None:
        if not _is_safe_text(text, 120) or _is_sensitive(text):
            self.eligible = False
            return None
        return self._parameterize(text)

    def record(self, cmd: Command, *, hit: dict | None = None) -> None:
        if not self.eligible:
            return
        if len(self.steps) >= MAX_SKILL_STEPS:
            self.eligible = False
            return
        v = cmd.verb
        if v == "open":
            target = str(cmd.args.get("text") or "")
            if not _is_safe_text(target, MAX_OPEN_CHARS) or link_error(target) is not None:
                self.eligible = False
                return
            self.steps.append(SkillStep("open", target=target))
            return
        if v == "wait_for":
            label = str(cmd.args.get("label") or "")
            ms = int(cmd.args.get("ms") or 4000)
            if not _is_safe_text(label, 80):
                self.eligible = False
                return
            self.steps.append(SkillStep("wait_for", target=label, value=str(ms)))
            return
        if v == "wait":
            ms = int(cmd.args.get("ms") or 0)
            self.steps.append(SkillStep("wait", value=str(max(0, min(ms, 10_000)))))
            return
        if v == "click_text":
            label = str(cmd.args.get("label") or "")
            if not self._safe_target_name(label):
                self.eligible = False
                return
            self.steps.append(SkillStep("click_text", target=label))
            return
        if v == "el_press":
            el = command_element(cmd)
            name = element_name(el) if el else ""
            if not el or element_dialog(el) or not self._safe_target_name(name):
                self.eligible = False
                return
            self.steps.append(SkillStep("click_text", target=name, role=str(el.get("role") or "")))
            return
        if v == "click":
            if (
                cmd.args.get("button") != "left"
                or cmd.args.get("count") != 1
                or not isinstance(hit, dict)
                or hit.get("role") not in ACTIONABLE
                or element_dialog(hit)
            ):
                self.eligible = False
                return
            name = element_name(hit)
            if not self._safe_target_name(name):
                self.eligible = False
                return
            self.steps.append(SkillStep("click_text", target=name, role=str(hit.get("role") or "")))
            return
        if v == "press":
            keys = tuple(str(k).lower() for k in (cmd.args.get("keys") or ()))
            if len(keys) == 1 and keys[0] in _SAFE_SINGLE_KEYS:
                self.steps.append(SkillStep("press", target=keys[0]))
                return
            if len(keys) == 2 and keys in _SAFE_COMBOS:
                self.steps.append(SkillStep("press", target="+".join(keys)))
                return
            self.eligible = False
            return
        if v == "el_type":
            el = command_element(cmd)
            name = element_name(el) if el else ""
            if not el or element_dialog(el) or not name or not (fast_name_ok(name) or "search" in name.casefold()):
                self.eligible = False
                return
            val = self._record_type_text(str(cmd.args.get("text") or ""))
            if val is None:
                return
            if len(self.steps) + 2 > MAX_SKILL_STEPS:
                self.eligible = False
                return
            self.steps.append(SkillStep("click_text", target=name, role=str(el.get("role") or "")))
            self.steps.append(SkillStep("type", value=val))
            return
        if v == "type":
            val = self._record_type_text(str(cmd.args.get("text") or ""))
            if val is None:
                return
            self.steps.append(SkillStep("type", value=val))
            return
        if v == "cdp_navigate":
            url = str(cmd.args.get("url") or "")
            if (
                not _is_safe_text(url, MAX_OPEN_CHARS)
                or not url.lower().startswith(("http://", "https://"))
                or link_error(url) is not None
            ):
                self.eligible = False
                return
            self.steps.append(SkillStep("cdp_navigate", target=url))
            return
        if v == "cdp_click":
            target = str(cmd.args.get("target") or "")
            if not self._safe_target_name(target):
                self.eligible = False
                return
            self.steps.append(SkillStep("cdp_click", target=target))
            return
        if v == "cdp_type":
            target = str(cmd.args.get("target") or "")
            if not self._safe_target_name(target):
                self.eligible = False
                return
            val = self._record_type_text(str(cmd.args.get("text") or ""))
            if val is None:
                return
            self.steps.append(SkillStep("cdp_type", target=target, value=val))
            return
        # Any other mutating verb (drag, scroll, double, hold, copy, etc.) disqualifies compilation.
        self.eligible = False

    def compile(self) -> CompiledSkill | None:
        if not self.eligible or len(self.steps) < 2 or not self._template_key:
            return None
        return CompiledSkill(
            intent_key=self._template_key,
            raw_request=self.raw_request,
            platform=self.platform,
            app=self.app,
            steps=tuple(self.steps),
            param_count=len(self._params),
        )


def _compile_template_regex(intent_key: str) -> re.Pattern[str] | None:
    parts: list[str] = []
    pos = 0
    seen: set[str] = set()
    for m in _SLOT_RE.finditer(intent_key):
        parts.append(re.escape(intent_key[pos : m.start()]))
        name = f"q{m.group(1)}"
        if name in seen:
            return None
        seen.add(name)
        parts.append(rf"(?P<{name}>.+?)")
        pos = m.end()
    parts.append(re.escape(intent_key[pos:]))
    if not seen:
        return None
    return re.compile("^" + "".join(parts) + "$", re.I)


class SkillStore:
    """SQLite-backed store of compiled, parameterized executable skills."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        in_memory = self.path == ":memory:"
        if not in_memory:
            Path(self.path).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path)
        if not in_memory:
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SKILLS_SCHEMA)

    def close(self) -> None:
        self.db.close()

    def _row_to_skill(self, row: tuple) -> Skill | None:
        try:
            raw_steps = json.loads(row[5])
            steps = tuple(SkillStep.from_dict(s) for s in raw_steps)
        except Exception:
            return None
        return Skill(
            id=int(row[0]),
            intent_key=str(row[1]),
            raw_request=str(row[2]),
            platform=str(row[3]),
            app=str(row[4]),
            steps=steps,
            param_count=int(row[6]),
            hits=int(row[7]),
            failures=int(row[8]),
            last_used=float(row[10]),
        )

    def save(self, compiled: CompiledSkill) -> int:
        now = time.time()
        steps_json = json.dumps([s.to_dict() for s in compiled.steps], ensure_ascii=False)
        with self.db:
            self.db.execute(
                """
                INSERT INTO skills (intent_key, raw_request, platform, app, steps_json, param_count, hits, failures, created, last_used)
                VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
                ON CONFLICT(intent_key, platform, app) DO UPDATE SET
                  raw_request = excluded.raw_request,
                  steps_json = excluded.steps_json,
                  param_count = excluded.param_count,
                  failures = 0,
                  last_used = excluded.last_used
                """,
                (
                    compiled.intent_key,
                    compiled.raw_request,
                    compiled.platform,
                    compiled.app,
                    steps_json,
                    compiled.param_count,
                    now,
                    now,
                ),
            )
            row = self.db.execute(
                "SELECT id FROM skills WHERE intent_key=? AND platform=? AND app=?",
                (compiled.intent_key, compiled.platform, compiled.app),
            ).fetchone()
            # Keep store bounded: drop oldest lowest-hit entries past MAX_SKILLS.
            self.db.execute(
                """
                DELETE FROM skills WHERE id NOT IN (
                  SELECT id FROM skills ORDER BY hits DESC, last_used DESC LIMIT ?
                )
                """,
                (MAX_SKILLS,),
            )
        return int(row[0])

    def match(self, request: str, *, platform: str = "", app: str = "") -> tuple[Skill, dict[str, str]] | None:
        norm = normalize_request(request)
        if not norm or _is_sensitive(request) or redact(request) != request:
            return None
        plat = (platform or "").strip().lower()
        cur_app = (app or "").strip().lower()
        rows = self.db.execute(
            """
            SELECT id, intent_key, raw_request, platform, app, steps_json, param_count, hits, failures, created, last_used
            FROM skills
            WHERE (platform = '' OR platform = ?)
              AND NOT (failures >= 3 AND failures > hits)
            """,
            (plat,),
        ).fetchall()
        exact_best: tuple[tuple[int, int, float], Skill] | None = None
        tmpl_best: tuple[tuple[int, int, int, float], Skill, dict[str, str]] | None = None
        for row in rows:
            skill = self._row_to_skill(row)
            if skill is None:
                continue
            app_match = 1 if (cur_app and skill.app == cur_app) else 0
            if skill.app and cur_app and skill.app != cur_app:
                continue
            if skill.param_count == 0:
                if skill.intent_key == norm:
                    score = (app_match, skill.hits, skill.last_used)
                    if exact_best is None or score > exact_best[0]:
                        exact_best = (score, skill)
            else:
                rx = _compile_template_regex(skill.intent_key)
                if rx is None:
                    continue
                m = rx.match(norm)
                if not m:
                    continue
                params = {k: v.strip() for k, v in m.groupdict().items()}
                if not all(
                    _is_safe_text(v, 80) and not _is_sensitive(v) for v in params.values()
                ):
                    continue
                literal_len = len(_SLOT_RE.sub("", skill.intent_key))
                score = (literal_len, app_match, skill.hits, skill.last_used)
                if tmpl_best is None or score > tmpl_best[0]:
                    tmpl_best = (score, skill, params)
        if exact_best is not None:
            return exact_best[1], {}
        if tmpl_best is not None:
            return tmpl_best[1], tmpl_best[2]
        return None

    def heal_step(self, skill_id: int, step_index: int, new_step: SkillStep) -> bool:
        """Persist a self-healed step (0-based index) back into SQLite for future 0-token runs."""
        row = self.db.execute(
            "SELECT steps_json FROM skills WHERE id = ?",
            (skill_id,),
        ).fetchone()
        if row is None:
            return False
        try:
            raw_steps = json.loads(row[0])
        except Exception:
            return False
        if not isinstance(raw_steps, list) or not (0 <= step_index < len(raw_steps)):
            return False
        raw_steps[step_index] = new_step.to_dict()
        with self.db:
            self.db.execute(
                "UPDATE skills SET steps_json = ?, last_used = ? WHERE id = ?",
                (json.dumps(raw_steps, ensure_ascii=False), time.time(), skill_id),
            )
        return True

    def record_outcome(self, skill_id: int, *, ok: bool) -> None:
        now = time.time()
        with self.db:
            if ok:
                self.db.execute(
                    "UPDATE skills SET hits = hits + 1, last_used = ? WHERE id = ?",
                    (now, skill_id),
                )
            else:
                self.db.execute(
                    "UPDATE skills SET failures = failures + 1, last_used = ? WHERE id = ?",
                    (now, skill_id),
                )

    def list(self, limit: int = 50) -> list[Skill]:
        rows = self.db.execute(
            """
            SELECT id, intent_key, raw_request, platform, app, steps_json, param_count, hits, failures, created, last_used
            FROM skills
            ORDER BY hits DESC, last_used DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        out = []
        for r in rows:
            s = self._row_to_skill(r)
            if s is not None:
                out.append(s)
        return out

    def delete(self, skill_id: int) -> bool:
        with self.db:
            cur = self.db.execute("DELETE FROM skills WHERE id = ?", (skill_id,))
        return cur.rowcount > 0

    def clear(self) -> None:
        with self.db:
            self.db.execute("DELETE FROM skills")
