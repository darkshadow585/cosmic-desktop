"""Phase 1 — Tool-First Hybrid Brain: Safe Local OS, File, Document, Math & MCP Tools.

Allows Freefall's Brain to solve file inspection, CSV/DOCX/XLSX/text extraction,
safe report writing, math calculations, read-only web fetches, and external MCP
tool calls directly in milliseconds instead of clicking blindly through GUI apps.

Security boundaries:
- Strict safe-root path jail: only user workspace roots (Desktop, Downloads,
  Documents, Pictures, Music, Videos, and explicit extra_roots for tests).
- Strictly refuses sensitive paths/files (.env, .ssh, .aws, ui_prefs.json,
  cookies/credentials, C:\\Windows, Program Files) and executable writes
  (.exe, .ps1, .bat, .cmd, .vbs, .dll, .msi, .scr).
- All text outputs pass through `freefall.redact.redact()`.
- `web.fetch` honors `local_only=True` and SSRF private-IP checks.
"""

from __future__ import annotations

import ast
import asyncio
import csv
import html
import io
import json
import math
import operator
import os
import re
import shutil
import statistics
import subprocess
import textwrap
import time
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as _xml_escape

import httpx

from .bg_jobs import BackgroundJobRunner
from .mcp_client import McpClientManager
from .memory_store import EpisodicMemoryStore
from .onboarding import onboarding_status
from .open_links import link_error
from .redact import redact
from .scheduler import ScheduleStore

__all__ = [
    "ToolResult",
    "LocalToolRunner",
    "LOCAL_TOOL_NAMES",
    "safe_eval_math",
]

LOCAL_TOOL_NAMES: tuple[str, ...] = (
    "fs.list",
    "fs.read",
    "fs.write",
    "fs.mkdir",
    "fs.search",
    "doc.extract_text",
    "doc.csv_summary",
    "calc.eval",
    "web.fetch",
    "mcp.list",
    "mcp.call",
    "schedule.list",
    "schedule.add",
    "schedule.remove",
    "schedule.toggle",
    "memory.search",
    "memory.save",
    "onboarding.status",
    "os.windows",
    "os.window",
    "os.media",
    "os.clipboard_read",
    "os.clipboard_write",
    "os.open_app",
    "doc.create_xlsx",
    "doc.create_pdf",
    "os.image_convert",
    "bg.start",
    "bg.list",
    "bg.result",
    "bg.cancel",
)

_MEDIA_VKS: dict[str, int] = {
    "play_pause": 0xB3,
    "next": 0xB0,
    "prev": 0xB1,
    "stop": 0xB2,
    "mute": 0xAD,
    "volume_up": 0xAF,
    "volume_down": 0xAE,
}
_PROTECTED_WINDOW_CLASSES = frozenset({"Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW"})
_ALLOWED_APPS: dict[str, list[str]] = {
    "notepad": ["notepad.exe"],
    "calc": ["calc.exe"],
    "calculator": ["calc.exe"],
    "mspaint": ["mspaint.exe"],
    "paint": ["mspaint.exe"],
    "explorer": ["explorer.exe"],
    "taskmgr": ["taskmgr.exe"],
    "task manager": ["taskmgr.exe"],
    "settings": ["cmd.exe", "/c", "start", "", "ms-settings:"],
    "mouse settings": ["cmd.exe", "/c", "start", "", "ms-settings:easeofaccess-mousepointer"],
    "mouse pointer": ["cmd.exe", "/c", "start", "", "ms-settings:easeofaccess-mousepointer"],
    "mouse pointer and touch": ["cmd.exe", "/c", "start", "", "ms-settings:easeofaccess-mousepointer"],
    "display settings": ["cmd.exe", "/c", "start", "", "ms-settings:display"],
    "sound settings": ["cmd.exe", "/c", "start", "", "ms-settings:sound"],
    "bluetooth settings": ["cmd.exe", "/c", "start", "", "ms-settings:bluetooth"],
    "wifi settings": ["cmd.exe", "/c", "start", "", "ms-settings:network-wifi"],
    "network settings": ["cmd.exe", "/c", "start", "", "ms-settings:network-wifi"],
    "personalization settings": ["cmd.exe", "/c", "start", "", "ms-settings:personalization"],
    "apps settings": ["cmd.exe", "/c", "start", "", "ms-settings:appsfeatures"],
    "microphone settings": ["cmd.exe", "/c", "start", "", "ms-settings:privacy-microphone"],
    "windows update": ["cmd.exe", "/c", "start", "", "ms-settings:windowsupdate"],
    "snippingtool": ["snippingtool.exe"],
    "chrome": ["cmd.exe", "/c", "start", "", "chrome"],
    "edge": ["cmd.exe", "/c", "start", "", "msedge"],
    "msedge": ["cmd.exe", "/c", "start", "", "msedge"],
    "code": ["cmd.exe", "/c", "start", "", "code"],
    "vscode": ["cmd.exe", "/c", "start", "", "code"],
    "wt": ["wt.exe"],
    "terminal": ["wt.exe"],
    "cmd": ["cmd.exe"],
    "powershell": ["powershell.exe"],
}
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp"})

MAX_READ_CHARS = 18_000
MAX_WRITE_CHARS = 250_000
MAX_LIST_ITEMS = 80
MAX_SEARCH_HITS = 40
MAX_WEB_CHARS = 10_000

_BLOCKED_WRITE_EXTS = frozenset(
    {
        ".exe", ".dll", ".sys", ".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".js",
        ".jse", ".wsf", ".msi", ".msix", ".scr", ".com", ".pif", ".reg", ".lnk",
    }
)
_SENSITIVE_NAME_RE = re.compile(
    r"(?:^|[\\/])(?:\.env(?:\..+)?|id_rsa.*|id_ed25519.*|ui_prefs\.json|credentials\.json|"
    r"token\.json|secrets?\.(?:json|ya?ml|toml|txt)|\.git-credentials|cookies(?:\.sqlite)?)$",
    re.IGNORECASE,
)
_SENSITIVE_DIR_PARTS = frozenset({".ssh", ".aws", ".gnupg", ".kube", "appdata"})
_SAFE_SUBDIRS = ("Desktop", "Downloads", "Documents", "Pictures", "Music", "Videos")

_SHORTCUT_ALIASES = {
    "desktop": "Desktop",
    "downloads": "Downloads",
    "documents": "Documents",
    "docs": "Documents",
    "pictures": "Pictures",
    "music": "Music",
    "videos": "Videos",
    "freefall": os.path.join("Documents", "Freefall"),
}


@dataclass(frozen=True)
class ToolResult:
    tool: str
    ok: bool
    summary: str
    data: dict[str, Any]
    ms: float
    mutated: bool = False


# ------------------------------------------------------------------ safe math
_BIN_OPS: dict[type, Any] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS: dict[type, Any] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}
_SAFE_FUNCS: dict[str, Any] = {
    "abs": abs,
    "round": round,
    "min": min,
    "max": max,
    "sum": sum,
    "sqrt": math.sqrt,
    "ceil": math.ceil,
    "floor": math.floor,
    "log": math.log,
    "log10": math.log10,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "pow": pow,
    "mean": statistics.mean,
    "median": statistics.median,
}
_SAFE_CONSTS: dict[str, float] = {"pi": math.pi, "e": math.e}


def safe_eval_math(expression: str) -> float | int:
    """Evaluate a pure arithmetic/math expression via AST (zero code execution)."""
    expr = expression.strip()
    if not expr or len(expr) > 240:
        raise ValueError("expression must be 1-240 characters")
    # Support common `20% of 500` or `^` power notation cleanly
    expr = expr.replace("^", "**")
    tree = ast.parse(expr, mode="eval")

    def _eval(node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return node.value
        if isinstance(node, ast.Name):
            key = node.id.lower()
            if key in _SAFE_CONSTS:
                return _SAFE_CONSTS[key]
            raise ValueError(f"unsupported symbol: {node.id}")
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
            return _UNARY_OPS[type(node.op)](_eval(node.operand))
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
            left = _eval(node.left)
            right = _eval(node.right)
            if isinstance(node.op, ast.Pow) and abs(right) > 1000:
                raise ValueError("exponent too large")
            return _BIN_OPS[type(node.op)](left, right)
        if isinstance(node, ast.List):
            return [_eval(elt) for elt in node.elts]
        if isinstance(node, ast.Tuple):
            return tuple(_eval(elt) for elt in node.elts)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            fn = _SAFE_FUNCS.get(node.func.id.lower())
            if fn is None or node.keywords:
                raise ValueError(f"unsupported function: {node.func.id}")
            args = [_eval(a) for a in node.args]
            return fn(*args)
        raise ValueError(f"unsupported expression syntax: {type(node).__name__}")

    val = _eval(tree)
    if not isinstance(val, (int, float)):
        raise ValueError("expression did not evaluate to a number")
    return val


# --------------------------------------------------------------- doc parsers
def _extract_docx(path: Path) -> str:
    with zipfile.ZipFile(path, "r") as zf:
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    paragraphs: list[str] = []
    for p in root.iter():
        if p.tag.endswith("}p"):
            chunks = [el.text for el in p.iter() if el.tag.endswith("}t") and el.text]
            if chunks:
                paragraphs.append("".join(chunks))
    return "\n".join(paragraphs)


def _extract_xlsx(path: Path, max_rows: int = 80) -> str:
    with zipfile.ZipFile(path, "r") as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in sroot.iter():
                if si.tag.endswith("}si"):
                    shared.append("".join(t.text or "" for t in si.iter() if t.tag.endswith("}t")))
        sheets = sorted(n for n in zf.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n))
        if not sheets:
            return "(workbook has no sheets)"
        sroot = ET.fromstring(zf.read(sheets[0]))
        lines: list[str] = []
        for row in sroot.iter():
            if not row.tag.endswith("}row"):
                continue
            vals: list[str] = []
            for c in row:
                if not c.tag.endswith("}c"):
                    continue
                ctype = c.attrib.get("t", "")
                v_el = next((ch for ch in c if ch.tag.endswith("}v")), None)
                if ctype == "inlineStr":
                    vals.append("".join(t.text or "" for t in c.iter() if t.tag.endswith("}t")))
                elif v_el is None or v_el.text is None:
                    vals.append("")
                elif ctype == "s":
                    idx = int(v_el.text)
                    vals.append(shared[idx] if 0 <= idx < len(shared) else v_el.text)
                else:
                    vals.append(v_el.text)
            if any(v.strip() for v in vals):
                lines.append(" | ".join(vals))
                if len(lines) >= max_rows:
                    break
        return "\n".join(lines)


def _extract_pdf(path: Path) -> str:
    try:
        import pypdf  # type: ignore

        reader = pypdf.PdfReader(str(path))
        return "\n\n".join((page.extract_text() or "") for page in reader.pages[:25]).strip()
    except ImportError:
        pass
    try:
        import fitz  # type: ignore

        doc = fitz.open(str(path))
        try:
            return "\n\n".join(doc[i].get_text("text") for i in range(min(25, len(doc)))).strip()
        finally:
            doc.close()
    except ImportError:
        pass
    # Lightweight printable text fallback for uncompressed PDF streams
    raw = path.read_bytes()[:400_000]
    found = re.findall(rb"\(([^()\\]{3,160})\)", raw)
    if found:
        return " ".join(b.decode("latin-1", errors="ignore") for b in found[:400])
    raise RuntimeError("PDF extraction requires pypdf or pymupdf (neither installed in .venv)")


def _strip_html(raw: str) -> str:
    cleaned = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", raw, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


# --------------------------------------------------------------- main runner
class LocalToolRunner:
    """Safe, fast local tool dispatcher for Freefall's Tool-First Hybrid Brain."""

    def __init__(
        self,
        *,
        home: Path | None = None,
        extra_roots: tuple[Path, ...] = (),
        local_only: bool = False,
        mcp_manager: McpClientManager | None = None,
        schedule_store: ScheduleStore | None = None,
        memory_store: EpisodicMemoryStore | None = None,
        bg_runner: BackgroundJobRunner | None = None,
    ) -> None:
        self.home = (home or Path.home()).resolve()
        self.safe_roots: tuple[Path, ...] = tuple(
            r.resolve()
            for r in (
                *(self.home / sub for sub in _SAFE_SUBDIRS),
                *extra_roots,
            )
        )
        self.local_only = local_only
        self.mcp = mcp_manager or McpClientManager(local_only=local_only)
        self.schedules = schedule_store or ScheduleStore()
        self.memory = memory_store
        self.bg_jobs = bg_runner or BackgroundJobRunner(self)

    def resolve_safe_path(self, raw_path: str, *, for_write: bool = False) -> Path:
        text = str(raw_path or "").strip().strip('"').strip("'")
        if not text:
            raise ValueError("path must not be empty")
        alias = _SHORTCUT_ALIASES.get(text.lower())
        if alias:
            candidate = (self.home / alias).resolve()
        else:
            p = Path(text).expanduser()
            if not p.is_absolute():
                # Relative shortcuts like "Downloads/report.csv" or "report.txt"
                first = p.parts[0].lower() if p.parts else ""
                if first in _SHORTCUT_ALIASES:
                    candidate = (self.home / _SHORTCUT_ALIASES[first] / Path(*p.parts[1:])).resolve()
                else:
                    candidate = (self.home / "Documents" / "Freefall" / p).resolve()
            else:
                candidate = p.resolve()

        # Check path is strictly inside an allowed root
        matched_root: Path | None = None
        for root in self.safe_roots:
            try:
                candidate.relative_to(root)
                matched_root = root
                break
            except ValueError:
                continue
        if matched_root is None:
            roots_hint = ", ".join(r.name for r in self.safe_roots[:6])
            raise PermissionError(f"path {candidate} is outside safe user folders ({roots_hint})")

        # Block sensitive directories and credential files inside the matched root
        rel_parts = {part.lower() for part in candidate.relative_to(matched_root).parts}
        if rel_parts & _SENSITIVE_DIR_PARTS or _SENSITIVE_NAME_RE.search(str(candidate)):
            raise PermissionError(f"access to sensitive path {candidate.name!r} is blocked")

        if for_write and candidate.suffix.lower() in _BLOCKED_WRITE_EXTS:
            raise PermissionError(f"writing executable/script file {candidate.suffix!r} is blocked")
        return candidate

    def _parse_args(self, raw_arg: str | dict[str, Any] | None) -> dict[str, Any]:
        if raw_arg is None:
            return {}
        if isinstance(raw_arg, dict):
            return dict(raw_arg)
        text = str(raw_arg).strip()
        if not text:
            return {}
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
        return {"value": text}

    async def run(self, name: str, raw_arg: str | dict[str, Any] | None = None) -> ToolResult:
        t0 = time.monotonic()
        tool = (name or "").strip().lower()
        args = self._parse_args(raw_arg)
        try:
            if tool == "fs.list":
                data = await asyncio.to_thread(self._fs_list, args)
                items = data["items"]
                summary = f"fs.list({data['path']}): {data['total']} items -> " + ", ".join(
                    f"{it['name']}{'/' if it['dir'] else ''}" for it in items[:20]
                )
                return ToolResult(tool, True, redact(summary), data, round((time.monotonic() - t0) * 1000, 1))

            if tool == "fs.read":
                data = await asyncio.to_thread(self._fs_read, args)
                summary = f"fs.read({data['path']}, {data['chars']} chars):\n{data['text']}"
                return ToolResult(tool, True, summary, data, round((time.monotonic() - t0) * 1000, 1))

            if tool == "fs.write":
                data = await asyncio.to_thread(self._fs_write, args)
                summary = f"fs.write -> {data['path']} ({data['bytes']} bytes)"
                if data.get("backup"):
                    summary += f" [backup: {Path(data['backup']).name}]"
                return ToolResult(tool, True, summary, data, round((time.monotonic() - t0) * 1000, 1), mutated=True)

            if tool == "fs.mkdir":
                data = await asyncio.to_thread(self._fs_mkdir, args)
                summary = f"fs.mkdir -> {data['path']} ({'created' if data['created'] else 'exists'})"
                return ToolResult(tool, True, summary, data, round((time.monotonic() - t0) * 1000, 1), mutated=True)

            if tool == "fs.search":
                data = await asyncio.to_thread(self._fs_search, args)
                hits = data["hits"]
                preview = "; ".join(f"{h['file']}:{h['line']} {h['snippet']}" for h in hits[:10])
                summary = f"fs.search({data['query']!r} in {data['path']}): {len(hits)} matches -> {preview or 'none'}"
                return ToolResult(tool, True, redact(summary), data, round((time.monotonic() - t0) * 1000, 1))

            if tool == "doc.extract_text":
                data = await asyncio.to_thread(self._doc_extract, args)
                summary = f"doc.extract_text({data['path']}, {data['kind']}, {data['chars']} chars):\n{data['text']}"
                return ToolResult(tool, True, summary, data, round((time.monotonic() - t0) * 1000, 1))

            if tool == "doc.csv_summary":
                data = await asyncio.to_thread(self._doc_csv_summary, args)
                summary = (
                    f"doc.csv_summary({data['path']}): {data['rows']} rows, cols={data['columns']}; "
                    f"numeric={json.dumps(data['numeric'], ensure_ascii=False)}"
                )
                return ToolResult(tool, True, redact(summary), data, round((time.monotonic() - t0) * 1000, 1))

            if tool == "calc.eval":
                expr = str(args.get("expression") or args.get("expr") or args.get("value") or "").strip()
                val = safe_eval_math(expr)
                data = {"expression": expr, "result": val}
                return ToolResult(tool, True, f"calc.eval({expr}) = {val}", data, round((time.monotonic() - t0) * 1000, 1))

            if tool == "web.fetch":
                data = await self._web_fetch(args)
                summary = f"web.fetch({data['url']}, HTTP {data['status']}):\n{data['text']}"
                return ToolResult(tool, True, summary, data, round((time.monotonic() - t0) * 1000, 1))

            if tool == "mcp.list":
                server = str(args.get("server") or args.get("value") or "").strip() or None
                data = await self.mcp.list_tools(server, refresh=bool(args.get("refresh")))
                if data.get("ok"):
                    tool_names = [f"{t['server']}.{t['name']}" for t in data.get("tools", [])[:25]]
                    summary = (
                        f"mcp.list: servers={data.get('servers', [])}, tools={tool_names}"
                        if tool_names
                        else str(data.get("note") or "mcp.list: no tools discovered")
                    )
                else:
                    summary = f"mcp.list error: {data.get('error', 'failed')}"
                return ToolResult(tool, bool(data.get("ok")), redact(summary), data, round((time.monotonic() - t0) * 1000, 1))

            if tool == "mcp.call":
                server = str(args.get("server") or "").strip()
                mcp_tool = str(args.get("tool") or args.get("name") or "").strip()
                tool_args = args.get("arguments") or args.get("args") or {}
                data = await self.mcp.call_tool(server, mcp_tool, tool_args)
                ok = bool(data.get("ok"))
                summary = (
                    f"mcp.call({server}.{mcp_tool}):\n{data.get('output', '')}"
                    if ok
                    else f"mcp.call({server}.{mcp_tool}) failed: {data.get('error') or data.get('output', '')}"
                )
                return ToolResult(tool, ok, summary, data, round((time.monotonic() - t0) * 1000, 1), mutated=ok)

            if tool == "schedule.list":
                jobs = [
                    {
                        "id": j.id,
                        "name": j.name,
                        "kind": j.kind,
                        "action": j.action,
                        "enabled": j.enabled,
                        "every_minutes": j.every_minutes,
                        "daily_hhmm": j.daily_hhmm,
                        "run_count": j.run_count,
                    }
                    for j in self.schedules.list_jobs()
                ]
                summary = (
                    f"schedule.list: {len(jobs)} jobs -> " + ", ".join(f"{j['id']}:{j['name']}" for j in jobs[:10])
                    if jobs
                    else "schedule.list: no scheduled automations"
                )
                return ToolResult(tool, True, summary, {"jobs": jobs}, round((time.monotonic() - t0) * 1000, 1))

            if tool == "schedule.add":
                job = self.schedules.add(
                    name=str(args.get("name") or args.get("title") or "Automation"),
                    action=str(args.get("action") or args.get("task") or args.get("value") or ""),
                    every_minutes=int(args.get("every_minutes") or 0),
                    daily_hhmm=str(args.get("daily_hhmm") or ""),
                    run_in_minutes=int(args.get("run_in_minutes") or 0),
                )
                return ToolResult(
                    tool,
                    True,
                    f"schedule.add -> #{job.id} {job.name!r} ({job.kind})",
                    {"id": job.id, "name": job.name, "kind": job.kind, "next_run_at": job.next_run_at},
                    round((time.monotonic() - t0) * 1000, 1),
                    mutated=True,
                )

            if tool == "schedule.remove":
                jid = str(args.get("id") or args.get("value") or "").strip()
                ok = self.schedules.remove(jid)
                return ToolResult(
                    tool,
                    ok,
                    f"schedule.remove({jid}): {'removed' if ok else 'not found'}",
                    {"id": jid, "removed": ok},
                    round((time.monotonic() - t0) * 1000, 1),
                    mutated=ok,
                )

            if tool == "schedule.toggle":
                jid = str(args.get("id") or args.get("value") or "").strip()
                en = args.get("enabled")
                job = self.schedules.toggle(jid, enabled=(None if en is None else bool(en)))
                ok = job is not None
                return ToolResult(
                    tool,
                    ok,
                    f"schedule.toggle({jid}): {'enabled=' + str(job.enabled) if job else 'not found'}",
                    {"id": jid, "enabled": job.enabled if job else False},
                    round((time.monotonic() - t0) * 1000, 1),
                    mutated=ok,
                )

            if tool == "memory.search":
                store = self.memory or EpisodicMemoryStore()
                query = str(args.get("query") or args.get("value") or "").strip()
                eps = store.recall(query, limit=int(args.get("limit") or 4))
                summary = (
                    "\n".join(e.as_hint() for e in eps) if eps else f"memory.search({query!r}): no matching past episodes"
                )
                return ToolResult(
                    tool,
                    True,
                    summary,
                    {"episodes": [e.as_hint() for e in eps]},
                    round((time.monotonic() - t0) * 1000, 1),
                )

            if tool == "memory.save":
                store = self.memory or EpisodicMemoryStore()
                eid = store.record(
                    task=str(args.get("task") or args.get("title") or args.get("value") or "User note"),
                    summary=str(args.get("summary") or args.get("note") or args.get("value") or ""),
                    app=str(args.get("app") or ""),
                )
                return ToolResult(
                    tool,
                    True,
                    f"memory.save -> episode #{eid}",
                    {"id": eid},
                    round((time.monotonic() - t0) * 1000, 1),
                    mutated=True,
                )

            if tool == "onboarding.status":
                st = onboarding_status()
                summary = f"onboarding.status: needs_setup={st['needs_setup']}, providers={st['providers']}"
                return ToolResult(tool, True, summary, st, round((time.monotonic() - t0) * 1000, 1))

            if tool == "os.windows":
                data = await asyncio.to_thread(self._os_windows)
                wins = data["windows"]
                summary = f"os.windows: {len(wins)} open -> " + ", ".join(w["title"][:32] for w in wins[:12])
                return ToolResult(tool, True, redact(summary), data, round((time.monotonic() - t0) * 1000, 1))

            if tool == "os.window":
                data = await asyncio.to_thread(self._os_window, args)
                summary = f"os.window({data['action']} {data['title']!r}): ok"
                return ToolResult(tool, True, redact(summary), data, round((time.monotonic() - t0) * 1000, 1), mutated=True)

            if tool == "os.media":
                data = await asyncio.to_thread(self._os_media, args)
                summary = f"os.media({data['action']} x{data['steps']}): ok"
                return ToolResult(tool, True, summary, data, round((time.monotonic() - t0) * 1000, 1), mutated=True)

            if tool == "os.clipboard_read":
                data = await asyncio.to_thread(self._os_clipboard_read)
                summary = f"os.clipboard_read({data['chars']} chars):\n{data['text']}"
                return ToolResult(tool, True, summary, data, round((time.monotonic() - t0) * 1000, 1))

            if tool == "os.clipboard_write":
                data = await asyncio.to_thread(self._os_clipboard_write, args)
                summary = f"os.clipboard_write: copied {data['chars']} chars"
                return ToolResult(tool, True, summary, data, round((time.monotonic() - t0) * 1000, 1), mutated=True)

            if tool == "os.open_app":
                data = await asyncio.to_thread(self._os_open_app, args)
                summary = f"os.open_app({data['app']!r}): launched"
                return ToolResult(tool, True, summary, data, round((time.monotonic() - t0) * 1000, 1), mutated=True)

            if tool == "doc.create_xlsx":
                data = await asyncio.to_thread(self._doc_create_xlsx, args)
                summary = f"doc.create_xlsx -> {data['path']} ({data['rows']} rows, {data['bytes']} bytes)"
                return ToolResult(tool, True, summary, data, round((time.monotonic() - t0) * 1000, 1), mutated=True)

            if tool == "doc.create_pdf":
                data = await asyncio.to_thread(self._doc_create_pdf, args)
                summary = f"doc.create_pdf -> {data['path']} ({data['pages']} page(s), {data['bytes']} bytes)"
                return ToolResult(tool, True, summary, data, round((time.monotonic() - t0) * 1000, 1), mutated=True)

            if tool == "os.image_convert":
                data = await asyncio.to_thread(self._os_image_convert, args)
                summary = (
                    f"os.image_convert -> {data['output']} "
                    f"({data['orig_size']} -> {data['new_size']}, {data['bytes']} bytes)"
                )
                return ToolResult(tool, True, summary, data, round((time.monotonic() - t0) * 1000, 1), mutated=True)

            if tool == "bg.start":
                job = self.bg_jobs.start(
                    tool=str(args.get("tool") or args.get("name") or ""),
                    args=args.get("args") if "args" in args else args.get("arguments"),
                    steps=args.get("steps"),
                    label=str(args.get("label") or ""),
                )
                return ToolResult(
                    tool,
                    True,
                    f"bg.start -> job #{job.id} ({job.label}) queued",
                    {"id": job.id, "label": job.label, "status": job.status},
                    round((time.monotonic() - t0) * 1000, 1),
                    mutated=True,
                )

            if tool == "bg.list":
                jobs = self.bg_jobs.list_jobs()
                summary = (
                    f"bg.list: {len(jobs)} jobs -> " + ", ".join(f"{j['id']}:{j['status']}" for j in jobs[:10])
                    if jobs
                    else "bg.list: no background jobs"
                )
                return ToolResult(tool, True, summary, {"jobs": jobs}, round((time.monotonic() - t0) * 1000, 1))

            if tool == "bg.result":
                jid = str(args.get("id") or args.get("value") or "").strip()
                wait_s = min(10.0, max(0.0, float(args.get("wait_s") or 0.0)))
                res_dict = await self.bg_jobs.get_result(jid, wait_s=wait_s)
                if res_dict is None:
                    return ToolResult(tool, False, f"bg.result({jid}): not found", {"id": jid}, round((time.monotonic() - t0) * 1000, 1))
                summary = f"bg.result({jid}, {res_dict['status']}): {res_dict.get('summary') or res_dict.get('error')}"
                return ToolResult(
                    tool,
                    res_dict["status"] != "error",
                    redact(summary)[:1200],
                    res_dict,
                    round((time.monotonic() - t0) * 1000, 1),
                )

            if tool == "bg.cancel":
                jid = str(args.get("id") or args.get("value") or "").strip()
                ok = self.bg_jobs.cancel(jid)
                return ToolResult(
                    tool,
                    ok,
                    f"bg.cancel({jid}): {'cancelled' if ok else 'not running'}",
                    {"id": jid, "cancelled": ok},
                    round((time.monotonic() - t0) * 1000, 1),
                    mutated=ok,
                )

            return ToolResult(
                tool,
                False,
                f"Unknown tool {tool!r}. Available: {', '.join(LOCAL_TOOL_NAMES)}",
                {"available": list(LOCAL_TOOL_NAMES)},
                round((time.monotonic() - t0) * 1000, 1),
            )
        except Exception as exc:
            err = redact(f"{type(exc).__name__}: {exc}")[:240]
            return ToolResult(tool, False, f"{tool} error: {err}", {"error": err}, round((time.monotonic() - t0) * 1000, 1))

    # ------------------------------------------------------------ tool impls
    def _fs_list(self, args: dict[str, Any]) -> dict[str, Any]:
        raw = str(args.get("path") or args.get("value") or "Downloads")
        target = self.resolve_safe_path(raw)
        if not target.exists():
            raise FileNotFoundError(f"directory not found: {target}")
        if not target.is_dir():
            raise NotADirectoryError(f"not a directory: {target}")
        pattern = str(args.get("glob") or "*").strip() or "*"
        limit = max(1, min(MAX_LIST_ITEMS, int(args.get("limit") or 50)))
        entries = sorted(target.glob(pattern), key=lambda p: (not p.is_dir(), p.name.lower()))
        items = []
        for p in entries[:limit]:
            try:
                size = p.stat().st_size if p.is_file() else 0
            except OSError:
                size = 0
            items.append({"name": p.name, "dir": p.is_dir(), "bytes": size, "ext": p.suffix.lower()})
        return {"path": str(target), "total": len(entries), "items": items}

    def _fs_read(self, args: dict[str, Any]) -> dict[str, Any]:
        raw = str(args.get("path") or args.get("value") or "")
        target = self.resolve_safe_path(raw)
        if not target.is_file():
            raise FileNotFoundError(f"file not found: {target}")
        max_chars = max(200, min(MAX_READ_CHARS, int(args.get("max_chars") or 6000)))
        text = target.read_text(encoding="utf-8", errors="replace")
        truncated = len(text) > max_chars
        out = redact(text[:max_chars])
        if truncated:
            out += "\n...[truncated]"
        return {"path": str(target), "chars": len(text), "truncated": truncated, "text": out}

    def _fs_write(self, args: dict[str, Any]) -> dict[str, Any]:
        raw = str(args.get("path") or "")
        content = str(args.get("content") if "content" in args else args.get("text") or "")
        if not raw:
            raise ValueError('fs.write requires {"path": "...", "content": "..."}')
        if len(content) > MAX_WRITE_CHARS:
            raise ValueError(f"content exceeds {MAX_WRITE_CHARS} chars")
        target = self.resolve_safe_path(raw, for_write=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        backup_path: str | None = None
        if target.exists() and target.is_file():
            bak = target.with_name(f"{target.stem}.bak{target.suffix}")
            shutil.copy2(target, bak)
            backup_path = str(bak)
        mode = "a" if args.get("append") else "w"
        with target.open(mode, encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        return {"path": str(target), "bytes": target.stat().st_size, "backup": backup_path}

    def _fs_mkdir(self, args: dict[str, Any]) -> dict[str, Any]:
        raw = str(args.get("path") or args.get("value") or "").strip()
        if not raw:
            raise ValueError('fs.mkdir requires {"path": "..."}')
        target = self.resolve_safe_path(raw)
        created = not target.exists()
        target.mkdir(parents=True, exist_ok=True)
        return {"path": str(target), "created": created}

    def _fs_search(self, args: dict[str, Any]) -> dict[str, Any]:
        raw = str(args.get("path") or "Documents")
        query = str(args.get("query") or args.get("value") or "").strip()
        if not query:
            raise ValueError('fs.search requires {"path": "...", "query": "..."}')
        target = self.resolve_safe_path(raw)
        if not target.is_dir():
            raise NotADirectoryError(f"not a directory: {target}")
        pattern = str(args.get("glob") or "*").strip() or "*"
        rx = re.compile(re.escape(query), re.IGNORECASE)
        hits: list[dict[str, Any]] = []
        scanned = 0
        for p in target.rglob(pattern):
            if not p.is_file() or scanned >= 250 or len(hits) >= MAX_SEARCH_HITS:
                break
            if p.suffix.lower() not in {".txt", ".md", ".csv", ".json", ".py", ".html", ".log", ".yaml", ".yml", ".xml"}:
                continue
            if _SENSITIVE_NAME_RE.search(str(p)):
                continue
            try:
                if p.stat().st_size > 1_000_000:
                    continue
                scanned += 1
                for lineno, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                    if rx.search(line):
                        hits.append(
                            {
                                "file": str(p.relative_to(target)),
                                "line": lineno,
                                "snippet": line.strip()[:140],
                            }
                        )
                        if len(hits) >= MAX_SEARCH_HITS:
                            break
            except OSError:
                continue
        return {"path": str(target), "query": query, "scanned": scanned, "hits": hits}

    def _doc_extract(self, args: dict[str, Any]) -> dict[str, Any]:
        raw = str(args.get("path") or args.get("value") or "")
        target = self.resolve_safe_path(raw)
        if not target.is_file():
            raise FileNotFoundError(f"file not found: {target}")
        ext = target.suffix.lower()
        if ext == ".docx":
            kind, text = "docx", _extract_docx(target)
        elif ext == ".xlsx":
            kind, text = "xlsx", _extract_xlsx(target)
        elif ext == ".pdf":
            kind, text = "pdf", _extract_pdf(target)
        elif ext in {".html", ".htm"}:
            kind, text = "html", _strip_html(target.read_text(encoding="utf-8", errors="replace"))
        else:
            kind, text = ext.lstrip(".") or "text", target.read_text(encoding="utf-8", errors="replace")
        max_chars = max(200, min(MAX_READ_CHARS, int(args.get("max_chars") or 8000)))
        out = redact(text[:max_chars])
        if len(text) > max_chars:
            out += "\n...[truncated]"
        return {"path": str(target), "kind": kind, "chars": len(text), "text": out}

    def _doc_csv_summary(self, args: dict[str, Any]) -> dict[str, Any]:
        raw = str(args.get("path") or args.get("value") or "")
        target = self.resolve_safe_path(raw)
        if not target.is_file():
            raise FileNotFoundError(f"file not found: {target}")
        text = target.read_text(encoding="utf-8-sig", errors="replace")
        reader = csv.DictReader(io.StringIO(text))
        cols = list(reader.fieldnames or [])
        num_buckets: dict[str, list[float]] = {c: [] for c in cols}
        sample_rows: list[dict[str, str]] = []
        row_count = 0
        for row in reader:
            row_count += 1
            if len(sample_rows) < 5:
                sample_rows.append({k: str(v or "")[:60] for k, v in row.items()})
            for c in cols:
                v = str(row.get(c) or "").strip().replace(",", "").lstrip("$₹€")
                if v:
                    try:
                        num_buckets[c].append(float(v))
                    except ValueError:
                        pass
        numeric = {
            c: {
                "count": len(vals),
                "sum": round(sum(vals), 4),
                "mean": round(statistics.mean(vals), 4),
                "min": min(vals),
                "max": max(vals),
            }
            for c, vals in num_buckets.items()
            if vals and len(vals) >= max(1, row_count // 2)
        }
        return {
            "path": str(target),
            "rows": row_count,
            "columns": cols,
            "numeric": numeric,
            "sample": sample_rows,
        }

    async def _web_fetch(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.local_only:
            raise PermissionError("web.fetch is disabled in local_only mode")
        url = str(args.get("url") or args.get("value") or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            raise ValueError("web.fetch accepts http:// or https:// URLs only")
        if err := link_error(url):
            raise PermissionError(err)
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            resp = await client.get(url, headers={"User-Agent": "Freefall-Agent/0.3"})
        ctype = resp.headers.get("content-type", "").lower()
        body = resp.text
        text = _strip_html(body) if "html" in ctype else body.strip()
        cleaned = redact(text[:MAX_WEB_CHARS])
        if len(text) > MAX_WEB_CHARS:
            cleaned += "\n...[truncated]"
        return {"url": str(resp.url), "status": resp.status_code, "text": cleaned}

    # ------------------------------------------------------------ Tier 1 power tools
    def _os_windows(self) -> dict[str, Any]:
        import win32con
        import win32gui

        items: list[dict[str, Any]] = []

        def _cb(hwnd: int, _extra: Any) -> bool:
            if len(items) >= 40 or not win32gui.IsWindowVisible(hwnd):
                return True
            title = (win32gui.GetWindowText(hwnd) or "").strip()
            if not title:
                return True
            rect = win32gui.GetWindowRect(hwnd)
            if rect[2] - rect[0] < 40 or rect[3] - rect[1] < 30:
                return True
            placement = win32gui.GetWindowPlacement(hwnd)
            show_cmd = placement[1]
            items.append(
                {
                    "hwnd": hwnd,
                    "title": redact(title)[:100],
                    "rect": list(rect),
                    "minimized": show_cmd == win32con.SW_SHOWMINIMIZED,
                    "maximized": show_cmd == win32con.SW_SHOWMAXIMIZED,
                }
            )
            return True

        win32gui.EnumWindows(_cb, None)
        return {"windows": items}

    def _os_window(self, args: dict[str, Any]) -> dict[str, Any]:
        import win32con
        import win32gui

        query = str(args.get("title") or args.get("window") or args.get("value") or "").strip().lower()
        action = str(args.get("action") or "focus").strip().lower()
        if not query:
            raise ValueError('os.window requires {"title": "...", "action": "focus|maximize|minimize|restore|snap_left|snap_right|close"}')
        if action not in {"focus", "maximize", "minimize", "restore", "snap_left", "snap_right", "close"}:
            raise ValueError(f"unsupported window action: {action!r}")

        matches: list[tuple[int, str, str]] = []

        def _cb(hwnd: int, _extra: Any) -> bool:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = (win32gui.GetWindowText(hwnd) or "").strip()
            if title and query in title.lower():
                cls = win32gui.GetClassName(hwnd)
                matches.append((hwnd, title, cls))
            return True

        win32gui.EnumWindows(_cb, None)
        if not matches:
            raise LookupError(f"no visible window matching {query!r}")
        _browser_markers = ("microsoft\u200b edge", "microsoft edge", "google chrome", "mozilla firefox", "brave")
        query_wants_browser = any(b in query for b in ("edge", "chrome", "firefox", "brave", "http", "youtube", "support"))

        def _rank_window(item: tuple[int, str, str]) -> tuple[int, int]:
            _h, ttl, _c = item
            tl = ttl.lower()
            is_browser = any(m in tl for m in _browser_markers)
            # Prefer exact title or app-suffix ("*file.txt - Notepad") over a browser tab
            # whose title merely mentions the word (e.g. "Help in Notepad | Microsoft Edge").
            if tl == query:
                tier = 0
            elif tl.endswith(f" - {query}") or tl.endswith(f" \u2014 {query}"):
                tier = 1
            elif not is_browser or query_wants_browser:
                tier = 2
            else:
                tier = 3
            return (tier, len(tl))

        matches.sort(key=_rank_window)
        hwnd, title, cls = matches[0]
        if action == "close" and cls in _PROTECTED_WINDOW_CLASSES:
            raise PermissionError(f"refused to close protected OS shell class: {cls}")

        if action == "focus":
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            win32gui.SetForegroundWindow(hwnd)
        elif action == "maximize":
            win32gui.ShowWindow(hwnd, win32con.SW_MAXIMIZE)
        elif action == "minimize":
            win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
        elif action == "restore":
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        elif action in {"snap_left", "snap_right"}:
            import ctypes
            from ctypes import wintypes

            work = wintypes.RECT()
            ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(work), 0)
            ww = max(400, work.right - work.left)
            wh = max(300, work.bottom - work.top)
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            half = ww // 2
            x = work.left if action == "snap_left" else work.left + half
            win32gui.MoveWindow(hwnd, x, work.top, half, wh, True)
        elif action == "close":
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        return {"hwnd": hwnd, "title": redact(title), "action": action}

    def _os_media(self, args: dict[str, Any]) -> dict[str, Any]:
        import ctypes

        action = str(args.get("action") or args.get("value") or "").strip().lower()
        if action not in _MEDIA_VKS:
            raise ValueError(f"unsupported media action {action!r}; valid: {', '.join(sorted(_MEDIA_VKS))}")
        default_steps = 3 if action in {"volume_up", "volume_down"} else 1
        steps = max(1, min(20, int(args.get("steps") or default_steps)))
        vk = _MEDIA_VKS[action]
        for _ in range(steps):
            ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
            ctypes.windll.user32.keybd_event(vk, 0, 2, 0)
        return {"action": action, "steps": steps}

    def _os_clipboard_read(self) -> dict[str, Any]:
        import win32clipboard
        import win32con

        win32clipboard.OpenClipboard()
        try:
            raw = ""
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                val = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
                raw = str(val or "")
        finally:
            win32clipboard.CloseClipboard()
        cleaned = redact(raw[:MAX_READ_CHARS])
        if len(raw) > MAX_READ_CHARS:
            cleaned += "\n...[truncated]"
        return {"chars": len(raw), "text": cleaned}

    def _os_clipboard_write(self, args: dict[str, Any]) -> dict[str, Any]:
        import win32clipboard
        import win32con

        text = str(args.get("text") if "text" in args else (args.get("value") or ""))
        if len(text) > 100_000:
            raise ValueError("clipboard text exceeds 100,000 chars")
        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
        finally:
            win32clipboard.CloseClipboard()
        return {"chars": len(text)}

    def _os_open_app(self, args: dict[str, Any]) -> dict[str, Any]:
        raw = str(args.get("app") or args.get("name") or args.get("path") or args.get("value") or "").strip().lower()
        app = os.path.basename(raw.replace("\\", "/")).removesuffix(".exe").strip()
        if app not in _ALLOWED_APPS:
            raise PermissionError(f"app {app!r} is not in the safe allowlist: {', '.join(sorted(_ALLOWED_APPS))}")
        cmd = _ALLOWED_APPS[app]
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"app": app, "cmd": cmd[0]}

    def _doc_create_xlsx(self, args: dict[str, Any]) -> dict[str, Any]:
        raw = str(args.get("path") or "").strip()
        if not raw:
            raise ValueError('doc.create_xlsx requires {"path": "...xlsx", "headers": [...], "rows": [[...]]}')
        if not raw.lower().endswith(".xlsx"):
            raw += ".xlsx"
        target = self.resolve_safe_path(raw, for_write=True)
        sheet_name = re.sub(r"[\[\]:*?/\\]", "_", str(args.get("sheet") or "Sheet1")).strip()[:31] or "Sheet1"
        headers = list(args.get("headers") or [])
        rows = list(args.get("rows") or [])
        if not headers and not rows:
            raise ValueError("doc.create_xlsx requires headers or rows")

        def _col_letters(idx: int) -> str:
            res = ""
            n = idx + 1
            while n > 0:
                n, rem = divmod(n - 1, 26)
                res = chr(65 + rem) + res
            return res

        def _cell_xml(r_idx: int, c_idx: int, val: Any, is_header: bool = False) -> str:
            ref = f"{_col_letters(c_idx)}{r_idx}"
            if not is_header and isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                return f'<c r="{ref}" t="n"><v>{val}</v></c>'
            txt = _xml_escape(str("" if val is None else val))
            style = ' s="1"' if is_header else ""
            return f'<c r="{ref}" t="inlineStr"{style}><is><t xml:space="preserve">{txt}</t></is></c>'

        xml_rows: list[str] = []
        row_num = 1
        if headers:
            cells = "".join(_cell_xml(row_num, ci, h, is_header=True) for ci, h in enumerate(headers))
            xml_rows.append(f'<row r="{row_num}">{cells}</row>')
            row_num += 1
        for r in rows[:2000]:
            vals = list(r) if isinstance(r, (list, tuple)) else [r]
            cells = "".join(_cell_xml(row_num, ci, v) for ci, v in enumerate(vals))
            xml_rows.append(f'<row r="{row_num}">{cells}</row>')
            row_num += 1

        sheet_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{"".join(xml_rows)}</sheetData>'
            "</worksheet>"
        )
        styles_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
            '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
            '<fills count="2"><fill><patternFill patternType="none"/></fill>'
            '<fill><patternFill patternType="gray125"/></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
            "</styleSheet>"
        )
        wb_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets><sheet name="{_xml_escape(sheet_name)}" sheetId="1" r:id="rId1"/></sheets>'
            "</workbook>"
        )
        wb_rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            "</Relationships>"
        )
        root_rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>"
        )
        ctypes_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            "</Types>"
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and target.is_file():
            shutil.copy2(target, target.with_name(f"{target.stem}.bak{target.suffix}"))
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", ctypes_xml)
            zf.writestr("_rels/.rels", root_rels)
            zf.writestr("xl/workbook.xml", wb_xml)
            zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
            zf.writestr("xl/styles.xml", styles_xml)
            zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
        return {"path": str(target), "rows": len(rows), "columns": len(headers), "bytes": target.stat().st_size}

    def _doc_create_pdf(self, args: dict[str, Any]) -> dict[str, Any]:
        raw = str(args.get("path") or "").strip()
        if not raw:
            raise ValueError('doc.create_pdf requires {"path": "...pdf", "title": "...", "content": "..."}')
        if not raw.lower().endswith(".pdf"):
            raw += ".pdf"
        target = self.resolve_safe_path(raw, for_write=True)
        title = str(args.get("title") or "").strip()
        subtitle = str(args.get("subtitle") or "").strip()
        raw_lines = args.get("lines")
        if isinstance(raw_lines, list):
            source_lines = [str(x) for x in raw_lines]
        else:
            source_lines = str(args.get("content") or args.get("text") or "").splitlines()
        if not title and not source_lines:
            raise ValueError("doc.create_pdf requires title, lines, or content")

        def _pdf_esc(s: str) -> str:
            ascii_s = s.encode("latin-1", "replace").decode("latin-1")
            return ascii_s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

        wrapped: list[str] = []
        for ln in source_lines:
            if not ln.strip():
                wrapped.append("")
            else:
                wrapped.extend(textwrap.wrap(ln, width=86, break_long_words=True) or [""])

        lines_per_page = 46
        pages: list[list[str]] = [wrapped[i : i + lines_per_page] for i in range(0, max(1, len(wrapped)), lines_per_page)]
        objects: list[bytes] = []

        def _add_obj(body: bytes) -> int:
            objects.append(body)
            return len(objects)

        catalog_id = _add_obj(b"")  # placeholder 1
        pages_id = _add_obj(b"")  # placeholder 2
        font_reg_id = _add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
        font_bold_id = _add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")

        page_ids: list[int] = []
        for p_idx, p_lines in enumerate(pages):
            cmds: list[str] = []
            y = 752
            if p_idx == 0 and title:
                cmds.append(f"BT /F2 18 Tf 50 {y} Td ({_pdf_esc(title)}) Tj ET")
                y -= 24
                if subtitle:
                    cmds.append(f"BT /F1 11 Tf 50 {y} Td ({_pdf_esc(subtitle)}) Tj ET")
                    y -= 20
                cmds.append(f"50 {y + 6} m 562 {y + 6} l S")
                y -= 14
            for ln in p_lines:
                if y < 52:
                    break
                if ln:
                    cmds.append(f"BT /F1 10.5 Tf 50 {y} Td ({_pdf_esc(ln)}) Tj ET")
                y -= 14
            cmds.append(f"BT /F1 8.5 Tf 50 28 Td (Page {p_idx + 1} of {len(pages)}) Tj ET")
            stream = "\n".join(cmds).encode("latin-1", "replace")
            content_id = _add_obj(f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream")
            page_id = _add_obj(
                f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 792] "
                f"/Resources << /Font << /F1 {font_reg_id} 0 R /F2 {font_bold_id} 0 R >> >> "
                f"/Contents {content_id} 0 R >>".encode("ascii")
            )
            page_ids.append(page_id)

        kids = " ".join(f"{pid} 0 R" for pid in page_ids)
        objects[catalog_id - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii")
        objects[pages_id - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")

        buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets: list[int] = [0]
        for idx, obj in enumerate(objects, 1):
            offsets.append(len(buf))
            buf.extend(f"{idx} 0 obj\n".encode("ascii"))
            buf.extend(obj)
            buf.extend(b"\nendobj\n")
        xref_pos = len(buf)
        buf.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
        for off in offsets[1:]:
            buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
        buf.extend(f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))

        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and target.is_file():
            shutil.copy2(target, target.with_name(f"{target.stem}.bak{target.suffix}"))
        target.write_bytes(bytes(buf))
        return {"path": str(target), "pages": len(pages), "bytes": target.stat().st_size}

    def _os_image_convert(self, args: dict[str, Any]) -> dict[str, Any]:
        from PIL import Image

        raw_in = str(args.get("path") or "").strip()
        if not raw_in:
            raise ValueError('os.image_convert requires {"path": "...", "output": "..."}')
        src = self.resolve_safe_path(raw_in)
        if not src.is_file() or src.suffix.lower() not in _IMAGE_EXTS:
            raise ValueError(f"unsupported or missing image: {src}")
        raw_out = str(args.get("output") or "").strip()
        if not raw_out:
            raw_out = str(src.with_name(f"{src.stem}_converted{src.suffix}"))
        dst = self.resolve_safe_path(raw_out, for_write=True)
        if dst.suffix.lower() not in _IMAGE_EXTS:
            raise ValueError(f"unsupported output image format: {dst.suffix}")

        max_w = max(0, min(8000, int(args.get("max_width") or 0)))
        max_h = max(0, min(8000, int(args.get("max_height") or 0)))
        quality = max(20, min(98, int(args.get("quality") or 88)))

        with Image.open(src) as img:
            orig_size = img.size
            out_img = img.copy()
        if max_w or max_h:
            bound_w = max_w or out_img.width
            bound_h = max_h or out_img.height
            out_img.thumbnail((bound_w, bound_h), Image.Resampling.LANCZOS)
        ext = dst.suffix.lower()
        if ext in {".jpg", ".jpeg", ".bmp"} and out_img.mode not in {"RGB", "L"}:
            out_img = out_img.convert("RGB")
        dst.parent.mkdir(parents=True, exist_ok=True)
        save_kwargs: dict[str, Any] = {}
        if ext in {".jpg", ".jpeg", ".webp"}:
            save_kwargs["quality"] = quality
        out_img.save(dst, **save_kwargs)
        return {
            "path": str(src),
            "output": str(dst),
            "orig_size": f"{orig_size[0]}x{orig_size[1]}",
            "new_size": f"{out_img.width}x{out_img.height}",
            "bytes": dst.stat().st_size,
        }
