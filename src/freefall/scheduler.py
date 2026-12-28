"""Phase 4 — Proactive Local Scheduler / Automations Engine for Freefall.

Stores recurring (interval or daily HH:MM) and one-shot local automations in
`%LOCALAPPDATA%\\Freefall\\schedules.json` (UTF-8 without BOM).

Security & reliability:
- Never stores secrets (all titles/prompts pass through `redact()`).
- Automatically pauses any job that fails `max_errors` times in a row.
- Supports safe inspection and execution via `LocalToolRunner` (`schedule.*`)
  and an optional async background runner loop.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable

from .redact import redact

__all__ = [
    "ScheduledJob",
    "ScheduleStore",
    "compute_next_run",
    "default_schedule_path",
]

_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
MAX_JOBS = 64


def default_schedule_path() -> Path:
    env_p = os.environ.get("FREEFALL_SCHEDULES_PATH", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        return Path(local_app) / "Freefall" / "schedules.json"
    return Path.home() / ".freefall" / "schedules.json"


@dataclass
class ScheduledJob:
    id: str
    name: str
    action: str  # natural-language task OR "tool:<name>:<json>"
    kind: str = "interval"  # "interval" | "daily" | "once"
    every_minutes: int = 0
    daily_hhmm: str = ""
    run_at: float = 0.0
    enabled: bool = True
    created_at: float = field(default_factory=time.time)
    last_run_at: float = 0.0
    next_run_at: float = 0.0
    run_count: int = 0
    error_streak: int = 0
    max_errors: int = 3
    last_status: str = ""


def compute_next_run(job: ScheduledJob, *, now: float | None = None) -> float:
    """Compute the next UNIX timestamp when `job` should run."""
    t_now = time.time() if now is None else float(now)
    if job.kind == "once":
        return job.run_at if job.run_at > 0 else t_now + 60.0
    if job.kind == "daily":
        m = _HHMM_RE.match((job.daily_hhmm or "").strip())
        if not m:
            raise ValueError(f"daily_hhmm must be HH:MM (24-hour), got {job.daily_hhmm!r}")
        hh, mm = int(m.group(1)), int(m.group(2))
        dt_now = datetime.fromtimestamp(t_now)
        candidate = dt_now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if candidate.timestamp() <= t_now + 1.0:
            candidate += timedelta(days=1)
        return candidate.timestamp()
    mins = max(1, int(job.every_minutes or 60))
    return t_now + mins * 60.0


class ScheduleStore:
    """Persistent JSON store + evaluator for Freefall scheduled automations."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_schedule_path()

    def _load_raw(self) -> list[ScheduledJob]:
        if not self.path.is_file():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except Exception:
            return []
        if not isinstance(raw, list):
            return []
        out: list[ScheduledJob] = []
        for item in raw:
            if not isinstance(item, dict) or not item.get("id") or not item.get("action"):
                continue
            try:
                out.append(ScheduledJob(**{k: v for k, v in item.items() if k in ScheduledJob.__dataclass_fields__}))
            except TypeError:
                continue
        return out

    def _save_raw(self, jobs: list[ScheduledJob]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps([asdict(j) for j in jobs], indent=2, ensure_ascii=False),
            encoding="utf-8",
            newline="\n",
        )
        tmp.replace(self.path)

    def list_jobs(self) -> list[ScheduledJob]:
        return self._load_raw()

    def add(
        self,
        *,
        name: str,
        action: str,
        every_minutes: int = 0,
        daily_hhmm: str = "",
        run_in_minutes: int = 0,
        now: float | None = None,
    ) -> ScheduledJob:
        clean_name = redact(name.strip())[:80]
        clean_action = redact(action.strip())[:320]
        if not clean_name or not clean_action:
            raise ValueError("schedule requires non-empty name and action")
        jobs = self._load_raw()
        if len(jobs) >= MAX_JOBS:
            raise ValueError(f"maximum {MAX_JOBS} schedules reached")

        t_now = time.time() if now is None else float(now)
        if daily_hhmm.strip():
            kind = "daily"
            job = ScheduledJob(
                id=uuid.uuid4().hex[:8],
                name=clean_name,
                action=clean_action,
                kind=kind,
                daily_hhmm=daily_hhmm.strip(),
                created_at=t_now,
            )
        elif run_in_minutes > 0:
            kind = "once"
            job = ScheduledJob(
                id=uuid.uuid4().hex[:8],
                name=clean_name,
                action=clean_action,
                kind=kind,
                run_at=t_now + int(run_in_minutes) * 60.0,
                created_at=t_now,
            )
        else:
            mins = int(every_minutes or 60)
            if mins < 1 or mins > 10_080:
                raise ValueError("every_minutes must be between 1 and 10080 (7 days)")
            job = ScheduledJob(
                id=uuid.uuid4().hex[:8],
                name=clean_name,
                action=clean_action,
                kind="interval",
                every_minutes=mins,
                created_at=t_now,
            )
        job.next_run_at = compute_next_run(job, now=t_now)
        jobs.append(job)
        self._save_raw(jobs)
        return job

    def remove(self, job_id: str) -> bool:
        jobs = self._load_raw()
        kept = [j for j in jobs if j.id != job_id.strip()]
        if len(kept) == len(jobs):
            return False
        self._save_raw(kept)
        return True

    def toggle(self, job_id: str, enabled: bool | None = None, *, now: float | None = None) -> ScheduledJob | None:
        jobs = self._load_raw()
        target = None
        for j in jobs:
            if j.id == job_id.strip():
                j.enabled = (not j.enabled) if enabled is None else bool(enabled)
                if j.enabled:
                    j.error_streak = 0
                    j.next_run_at = compute_next_run(j, now=now)
                target = j
                break
        if target is not None:
            self._save_raw(jobs)
        return target

    def due_jobs(self, *, now: float | None = None) -> list[ScheduledJob]:
        t_now = time.time() if now is None else float(now)
        return [j for j in self._load_raw() if j.enabled and j.next_run_at > 0 and j.next_run_at <= t_now]

    def record_run(self, job_id: str, *, ok: bool, status: str = "", now: float | None = None) -> ScheduledJob | None:
        t_now = time.time() if now is None else float(now)
        jobs = self._load_raw()
        target = None
        for j in jobs:
            if j.id == job_id.strip():
                j.last_run_at = t_now
                j.run_count += 1
                j.last_status = redact(status)[:160] or ("ok" if ok else "error")
                if ok:
                    j.error_streak = 0
                else:
                    j.error_streak += 1
                    if j.error_streak >= j.max_errors:
                        j.enabled = False
                if j.kind == "once":
                    j.enabled = False
                    j.next_run_at = 0.0
                elif j.enabled:
                    j.next_run_at = compute_next_run(j, now=t_now)
                target = j
                break
        if target is not None:
            self._save_raw(jobs)
        return target

    async def run_due(
        self,
        runner: Callable[[ScheduledJob], Awaitable[tuple[bool, str]]],
        *,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for job in self.due_jobs(now=now):
            try:
                ok, note = await runner(job)
            except Exception as exc:
                ok, note = False, f"{type(exc).__name__}: {exc}"
            updated = self.record_run(job.id, ok=ok, status=note, now=now)
            results.append(
                {
                    "id": job.id,
                    "name": job.name,
                    "ok": ok,
                    "status": updated.last_status if updated else note,
                    "enabled": updated.enabled if updated else False,
                }
            )
        return results
