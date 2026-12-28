"""Phase 5 — Searchable Episodic Memory (SQLite FTS5) for Freefall.

Stores concise, redacted summaries of completed tasks, created artifacts, and
used apps in `%LOCALAPPDATA%\\Freefall\\episodic_memory.sqlite` so Freefall
can recall relevant past context in < 2 ms when the user references earlier work
("update that runner game we built", "where did we save the sales report?").
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .redact import redact

__all__ = [
    "Episode",
    "EpisodicMemoryStore",
    "default_memory_db_path",
]

MAX_EPISODES = 1000
_TOKEN_RE = re.compile(r"[a-zA-Z0-9_\u0900-\u097F]{2,}")


def default_memory_db_path() -> Path:
    env_p = os.environ.get("FREEFALL_MEMORY_DB", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        return Path(local_app) / "Freefall" / "episodic_memory.sqlite"
    return Path.home() / ".freefall" / "episodic_memory.sqlite"


@dataclass(frozen=True)
class Episode:
    id: int
    task: str
    summary: str
    status: str
    app: str
    artifacts: tuple[str, ...]
    created_at: float
    score: float = 0.0

    def as_hint(self) -> str:
        art = f" [files: {', '.join(self.artifacts[:2])}]" if self.artifacts else ""
        app = f" ({self.app})" if self.app else ""
        return f"Past run #{self.id}{app}: {self.task[:80]} -> {self.summary[:120]}{art}"


class EpisodicMemoryStore:
    """Fast SQLite FTS5 episodic memory with automatic LIKE fallback."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_memory_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._has_fts = False
        self._init_schema()

    def _init_schema(self) -> None:
        cur = self._conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS episodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task TEXT NOT NULL,
                summary TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'done',
                app TEXT NOT NULL DEFAULT '',
                artifacts_json TEXT NOT NULL DEFAULT '[]',
                created_at REAL NOT NULL
            )
            """
        )
        try:
            cur.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts
                USING fts5(task, summary, app, artifacts, content='episodes', content_rowid='id')
                """
            )
            self._has_fts = True
        except sqlite3.OperationalError:
            self._has_fts = False
        self._conn.commit()

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass

    def record(
        self,
        *,
        task: str,
        summary: str,
        status: str = "done",
        app: str = "",
        artifacts: list[str] | tuple[str, ...] = (),
        created_at: float | None = None,
    ) -> int:
        clean_task = redact((task or "").strip())[:300]
        clean_summary = redact((summary or "").strip())[:400]
        clean_app = redact((app or "").strip())[:80]
        clean_arts = [redact(str(a).strip())[:240] for a in artifacts if str(a).strip()][:8]
        if not clean_task:
            raise ValueError("episode task must not be empty")
        ts = time.time() if created_at is None else float(created_at)
        cur = self._conn.cursor()
        cur.execute(
            "INSERT INTO episodes (task, summary, status, app, artifacts_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (clean_task, clean_summary, status[:32], clean_app, json.dumps(clean_arts, ensure_ascii=False), ts),
        )
        rowid = int(cur.lastrowid)
        if self._has_fts:
            cur.execute(
                "INSERT INTO episodes_fts (rowid, task, summary, app, artifacts) VALUES (?, ?, ?, ?, ?)",
                (rowid, clean_task, clean_summary, clean_app, " ".join(clean_arts)),
            )
        # Keep table bounded cleanly
        cur.execute("SELECT COUNT(*) FROM episodes")
        count = int(cur.fetchone()[0])
        if count > MAX_EPISODES:
            cur.execute(
                "DELETE FROM episodes WHERE id IN (SELECT id FROM episodes ORDER BY created_at ASC LIMIT ?)",
                (count - MAX_EPISODES,),
            )
            if self._has_fts:
                cur.execute("INSERT INTO episodes_fts(episodes_fts) VALUES('rebuild')")
        self._conn.commit()
        return rowid

    def _row_to_episode(self, row: sqlite3.Row, score: float = 0.0) -> Episode:
        try:
            arts = tuple(json.loads(row["artifacts_json"] or "[]"))
        except Exception:
            arts = ()
        return Episode(
            id=int(row["id"]),
            task=str(row["task"]),
            summary=str(row["summary"]),
            status=str(row["status"]),
            app=str(row["app"]),
            artifacts=arts,
            created_at=float(row["created_at"]),
            score=score,
        )

    def recall(self, query: str, *, limit: int = 3) -> list[Episode]:
        tokens = _TOKEN_RE.findall((query or "").lower())
        if not tokens:
            return []
        lim = max(1, min(10, int(limit)))
        cur = self._conn.cursor()
        if self._has_fts:
            fts_q = " OR ".join(f'"{t}"*' for t in dict.fromkeys(tokens[:8]))
            try:
                rows = cur.execute(
                    """
                    SELECT e.*, bm25(episodes_fts) AS rank
                    FROM episodes_fts
                    JOIN episodes e ON e.id = episodes_fts.rowid
                    WHERE episodes_fts MATCH ?
                    ORDER BY rank ASC, e.created_at DESC
                    LIMIT ?
                    """,
                    (fts_q, lim),
                ).fetchall()
                if rows:
                    return [self._row_to_episode(r, score=round(-float(r["rank"]), 3)) for r in rows]
            except sqlite3.OperationalError:
                pass
        # Fallback substring match
        clauses = " OR ".join(["(lower(task) LIKE ? OR lower(summary) LIKE ? OR lower(artifacts_json) LIKE ?)"] * min(5, len(tokens)))
        params: list[Any] = []
        for t in tokens[:5]:
            pat = f"%{t}%"
            params.extend([pat, pat, pat])
        params.append(lim)
        rows = cur.execute(
            f"SELECT * FROM episodes WHERE {clauses} ORDER BY created_at DESC LIMIT ?",
            params,
        ).fetchall()
        return [self._row_to_episode(r, score=1.0) for r in rows]

    def recent(self, *, limit: int = 10) -> list[Episode]:
        rows = self._conn.execute(
            "SELECT * FROM episodes ORDER BY created_at DESC LIMIT ?",
            (max(1, min(50, int(limit))),),
        ).fetchall()
        return [self._row_to_episode(r) for r in rows]
