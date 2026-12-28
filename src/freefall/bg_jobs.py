"""Tier 2C — True Parallel Background Multi-Tasking Engine for Freefall.

Runs up to 3 isolated background local-tool / analysis / report jobs concurrently
without blocking the foreground GUI operator or live voice session.

Also provides a headless CLI entry point (`python -m freefall.bg_jobs`) used by
the native Windows UI worker pool for `Shift+Enter` parallel tasks and due
scheduled automations.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .redact import redact

__all__ = [
    "MAX_CONCURRENT_JOBS",
    "MAX_HISTORY",
    "BackgroundJob",
    "BackgroundJobRunner",
    "parse_tool_spec",
    "run_headless_prompt",
]

MAX_CONCURRENT_JOBS = 3
MAX_HISTORY = 24
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_PURE_MATH_RE = re.compile(r"^[\d\s+\-*/().^%,]+$")
_BG_ALLOWED_TOOLS = (
    "fs.list",
    "fs.read",
    "fs.write",
    "fs.search",
    "doc.extract_text",
    "doc.csv_summary",
    "doc.create_xlsx",
    "doc.create_pdf",
    "calc.eval",
    "web.fetch",
    "os.clipboard_read",
    "os.clipboard_write",
    "os.image_convert",
    "mcp.list",
    "mcp.call",
    "memory.search",
    "memory.save",
    "schedule.list",
    "schedule.add",
)


@dataclass
class BackgroundJob:
    id: str
    label: str
    tool: str = ""
    args: dict[str, Any] | str | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)
    status: str = "queued"  # "queued" | "running" | "done" | "error" | "cancelled"
    created_at: float = field(default_factory=time.time)
    started_at: float = 0.0
    finished_at: float = 0.0
    summary: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    error: str = ""

    def elapsed_s(self) -> float:
        base = self.started_at or self.created_at
        end = self.finished_at or time.time()
        return round(max(0.0, end - base), 2)

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "tool": self.tool or ("pipeline" if self.steps else ""),
            "status": self.status,
            "elapsed_s": self.elapsed_s(),
            "summary": redact(self.summary or self.error)[:180],
        }

    def to_detail_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "tool": self.tool or ("pipeline" if self.steps else ""),
            "status": self.status,
            "elapsed_s": self.elapsed_s(),
            "summary": redact(self.summary)[:4000],
            "error": redact(self.error)[:400],
            "data": self.data,
        }


class BackgroundJobRunner:
    """Concurrent asyncio job pool backed by a `LocalToolRunner`."""

    def __init__(self, tool_runner: Any, *, max_concurrent: int = MAX_CONCURRENT_JOBS) -> None:
        self._runner = tool_runner
        self._max_concurrent = max(1, int(max_concurrent))
        self._sem = asyncio.Semaphore(self._max_concurrent)
        self._jobs: dict[str, BackgroundJob] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._order: list[str] = []

    def _validate_tool_name(self, name: str) -> str:
        clean = (name or "").strip().lower()
        if not clean:
            raise ValueError("background job requires a non-empty tool name")
        if clean.startswith("bg."):
            raise ValueError("bg.* tools cannot be nested inside background jobs")
        return clean

    def _active_count(self) -> int:
        return sum(1 for j in self._jobs.values() if j.status in {"queued", "running"})

    def _trim_history(self) -> None:
        finished = [jid for jid in self._order if self._jobs[jid].status in {"done", "error", "cancelled"}]
        while len(finished) > MAX_HISTORY:
            drop_id = finished.pop(0)
            self._jobs.pop(drop_id, None)
            self._tasks.pop(drop_id, None)
            if drop_id in self._order:
                self._order.remove(drop_id)

    def start(
        self,
        *,
        tool: str = "",
        args: dict[str, Any] | str | None = None,
        steps: list[dict[str, Any]] | None = None,
        label: str = "",
    ) -> BackgroundJob:
        if self._active_count() >= self._max_concurrent * 2:
            raise RuntimeError(f"background queue full (max {self._max_concurrent * 2} active/queued jobs)")

        norm_steps: list[dict[str, Any]] = []
        clean_tool = ""
        if steps:
            if not isinstance(steps, list):
                raise ValueError("steps must be a list of {'tool': ..., 'args': ...} dicts")
            for st in steps:
                if not isinstance(st, dict):
                    raise ValueError("each background step must be a dict")
                s_tool = self._validate_tool_name(str(st.get("tool") or ""))
                norm_steps.append({"tool": s_tool, "args": st.get("args")})
            job_label = redact((label or f"pipeline ({len(norm_steps)} steps)").strip())[:90]
        else:
            clean_tool = self._validate_tool_name(tool)
            job_label = redact((label or clean_tool).strip())[:90]

        jid = uuid.uuid4().hex[:8]
        job = BackgroundJob(
            id=jid,
            label=job_label,
            tool=clean_tool,
            args=args,
            steps=norm_steps,
            status="queued",
        )
        self._jobs[jid] = job
        self._order.append(jid)
        task = asyncio.create_task(self._execute(job), name=f"freefall-bg-{jid}")
        self._tasks[jid] = task
        return job

    async def _execute(self, job: BackgroundJob) -> None:
        try:
            async with self._sem:
                if job.status == "cancelled":
                    return
                job.status = "running"
                job.started_at = time.time()
                if job.steps:
                    summaries: list[str] = []
                    step_results: list[dict[str, Any]] = []
                    all_ok = True
                    for idx, st in enumerate(job.steps, 1):
                        res = await self._runner.run(st["tool"], st.get("args"))
                        summaries.append(f"[{idx}] {redact(res.summary)[:260]}")
                        step_results.append({"tool": res.tool, "ok": res.ok, "ms": res.ms})
                        if not res.ok:
                            all_ok = False
                            job.error = redact(res.summary)[:400]
                            break
                    job.summary = "\n".join(summaries)
                    job.data = {"steps": step_results, "ok": all_ok}
                    job.status = "done" if all_ok else "error"
                else:
                    res = await self._runner.run(job.tool, job.args)
                    job.summary = redact(res.summary)[:4000]
                    job.data = dict(res.data) if isinstance(res.data, dict) else {"value": res.data}
                    if res.ok:
                        job.status = "done"
                    else:
                        job.status = "error"
                        job.error = redact(res.summary)[:400]
        except asyncio.CancelledError:
            job.status = "cancelled"
            job.error = "Cancelled"
        except Exception as exc:
            job.status = "error"
            job.error = redact(f"{type(exc).__name__}: {exc}")[:400]
        finally:
            if not job.finished_at:
                job.finished_at = time.time()
            self._trim_history()

    def list_jobs(self) -> list[dict[str, Any]]:
        return [self._jobs[jid].to_summary_dict() for jid in reversed(self._order) if jid in self._jobs]

    async def get_result(self, job_id: str, *, wait_s: float = 0.0) -> dict[str, Any] | None:
        clean_id = (job_id or "").strip()
        job = self._jobs.get(clean_id)
        if job is None:
            return None
        task = self._tasks.get(clean_id)
        if wait_s > 0.0 and task is not None and not task.done():
            clamped = min(10.0, max(0.0, float(wait_s)))
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=clamped)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
        return job.to_detail_dict()

    def cancel(self, job_id: str) -> bool:
        clean_id = (job_id or "").strip()
        job = self._jobs.get(clean_id)
        task = self._tasks.get(clean_id)
        if job is None or job.status in {"done", "error", "cancelled"}:
            return False
        job.status = "cancelled"
        job.error = "Cancelled"
        job.finished_at = time.time()
        if task is not None and not task.done():
            task.cancel()
        return True

    async def wait_all(self, timeout_s: float = 30.0) -> None:
        pending = [t for t in self._tasks.values() if not t.done()]
        if pending:
            await asyncio.wait(pending, timeout=timeout_s)


def parse_tool_spec(spec: str) -> tuple[str, str] | None:
    """Parse `tool:<name>:<arg_or_json>` into `(name, arg)`, else return None."""
    text = (spec or "").strip()
    if not text.lower().startswith("tool:"):
        return None
    rest = text[5:].strip()
    if ":" in rest:
        name, raw_arg = rest.split(":", 1)
        return name.strip(), raw_arg.strip()
    return rest.strip(), ""


def _parse_json_obj(raw: str) -> dict[str, Any] | None:
    text = (raw or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if m:
            try:
                obj = json.loads(m.group(0))
                return obj if isinstance(obj, dict) else None
            except json.JSONDecodeError:
                return None
        return None


async def _call_headless_llm(messages: list[dict[str, str]]) -> str:
    import httpx

    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    openrouter_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    system_msg = messages[0]["content"] if messages and messages[0]["role"] == "system" else ""
    turns = messages[1:] if system_msg else messages

    async with httpx.AsyncClient(timeout=25.0) as client:
        if gemini_key:
            contents = [
                {
                    "role": "model" if m["role"] == "assistant" else "user",
                    "parts": [{"text": m["content"]}],
                }
                for m in turns
            ]
            payload: dict[str, Any] = {
                "contents": contents,
                "generationConfig": {"temperature": 0.2, "maxOutputTokens": 900},
            }
            if system_msg:
                payload["systemInstruction"] = {"parts": [{"text": system_msg}]}
            url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"gemini-3.5-flash-lite:generateContent?key={gemini_key}"
            )
            resp = await client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()
            cands = data.get("candidates") or []
            if cands:
                parts = (cands[0].get("content") or {}).get("parts") or []
                return "".join(str(p.get("text") or "") for p in parts)
        if openrouter_key:
            resp = await client.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={"Authorization": f"Bearer {openrouter_key}"},
                json={
                    "model": "deepseek/deepseek-v4.1-flash-1214",
                    "messages": messages,
                    "temperature": 0.2,
                    "max_tokens": 900,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            choices = data.get("choices") or []
            if choices:
                return str((choices[0].get("message") or {}).get("content") or "")
    raise RuntimeError("No GEMINI_API_KEY or OPENROUTER_API_KEY available for headless background prompt")


async def run_headless_prompt(prompt: str, *, tool_runner: Any = None) -> tuple[bool, str]:
    """Execute a background prompt using safe local tools + optional headless LLM loop."""
    from .local_tools import LocalToolRunner

    runner = tool_runner or LocalToolRunner()
    text = (prompt or "").strip()
    if not text:
        return False, "Empty background task"

    # Deterministic local fast paths (0 ms LLM overhead)
    tool_spec = parse_tool_spec(text)
    if tool_spec is not None:
        t_name, t_arg = tool_spec
        if t_name.lower().startswith("bg."):
            return False, "bg.* tools cannot be nested inside background jobs"
        res = await runner.run(t_name, t_arg)
        return res.ok, redact(res.summary)[:1200]

    low = text.lower()
    if _PURE_MATH_RE.match(text) and any(op in text for op in "+-*/^%"):
        res = await runner.run("calc.eval", text)
        return res.ok, redact(res.summary)[:600]

    if re.fullmatch(r"(?:list|show)\s+(?:files\s+in\s+)?(downloads|desktop|documents)(?:\s+folder)?", low):
        folder = re.search(r"(downloads|desktop|documents)", low).group(1).title()  # type: ignore[union-attr]
        res = await runner.run("fs.list", {"path": folder})
        return res.ok, redact(res.summary)[:1200]

    urls = _URL_RE.findall(text)
    if len(urls) == 1 and any(k in low for k in ("fetch ", "read ", "open url")) and len(text.split()) <= 8:
        res = await runner.run("web.fetch", {"url": urls[0]})
        return res.ok, redact(res.summary)[:1200]

    if not (os.environ.get("GEMINI_API_KEY", "").strip() or os.environ.get("OPENROUTER_API_KEY", "").strip()):
        return False, "Configure Gemini or OpenRouter API key to run AI background tasks (or use tool:...)"

    sys_prompt = (
        "You are Freefall's headless background worker. You have NO screen/GUI; solve the task "
        "using safe local tools or answer directly. Reply ONLY with one compact JSON object:\n"
        '- To call a tool: {"tool": "<name>", "args": {...}}\n'
        '- To finish: {"answer": "<concise helpful result>"}\n'
        f"Available tools: {', '.join(_BG_ALLOWED_TOOLS)}."
    )
    messages: list[dict[str, str]] = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": text},
    ]
    for _ in range(3):
        raw = await _call_headless_llm(messages)
        obj = _parse_json_obj(raw)
        if obj is None:
            return True, redact(raw.strip())[:1200]
        if "answer" in obj:
            return True, redact(str(obj["answer"]).strip())[:1200]
        t_name = str(obj.get("tool") or "").strip().lower()
        if t_name and t_name in _BG_ALLOWED_TOOLS:
            res = await runner.run(t_name, obj.get("args") or {})
            messages.append({"role": "assistant", "content": json.dumps(obj, ensure_ascii=False)})
            messages.append(
                {
                    "role": "user",
                    "content": f"Tool result ({res.tool}, ok={res.ok}):\n{redact(res.summary)[:2600]}",
                }
            )
            continue
        return True, redact(raw.strip())[:1200]
    return True, "Completed background steps"


def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Freefall headless background job runner")
    parser.add_argument("--run-tool", default="")
    parser.add_argument("--args", default="")
    parser.add_argument("--run-spec", default="")
    ns = parser.parse_args(argv)

    t0 = time.monotonic()
    try:
        from .local_tools import LocalToolRunner

        runner = LocalToolRunner()
        if ns.run_tool:
            res = asyncio.run(runner.run(ns.run_tool, ns.args))
            out = {
                "ok": res.ok,
                "summary": redact(res.summary)[:1600],
                "data": res.data,
                "ms": round((time.monotonic() - t0) * 1000, 1),
            }
        else:
            ok, summary = asyncio.run(run_headless_prompt(ns.run_spec, tool_runner=runner))
            out = {
                "ok": ok,
                "summary": redact(summary)[:1600],
                "ms": round((time.monotonic() - t0) * 1000, 1),
            }
    except Exception as exc:
        out = {
            "ok": False,
            "summary": redact(f"{type(exc).__name__}: {exc}")[:400],
            "ms": round((time.monotonic() - t0) * 1000, 1),
        }
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())
