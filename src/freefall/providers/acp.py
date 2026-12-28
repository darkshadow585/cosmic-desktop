"""Persistent Warm BYOS Subscription CLI provider over JSON-RPC 2.0 ACP.

Ported from BUADive's `buadive-providers/src/acp.rs`:
- Connects to already-installed subscription CLIs (`agy acp`, `opencode acp`,
  `cursor-agent acp`, `kiro-cli acp`) with ZERO API key required.
- Keeps the subprocess, auth, and a pre-configured `StandbySession` warm so
  new tasks skip ~1.2 s of `session/new` + `session/set_model` setup.
- Multiplexes concurrent `session/update` notifications strictly by
  `params.sessionId` so background pre-compaction sidecar calls never mix
  tokens into the main turn stream.
- Fails closed on `session/request_permission`: ALWAYS rejects unsolicited
  native shell/file tool calls from the CLI so Cosmic's SafetyGate stays in
  full control.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Sequence

from ..config import Config
from .base import Frame, Message, ProviderError, StreamTiming, ToolSpec

ACP_VENDORS: dict[str, tuple[str, ...]] = {
    "agy": ("agy",),
    "antigravity": ("agy",),
    "opencode": ("opencode",),
    "acp": ("agy", "opencode"),
    "cursor-acp": ("cursor-agent", "agent"),
    "kiro": ("kiro-cli", "kiro"),
}

_DISCOVERY_CLIS: dict[str, tuple[str, ...]] = {
    "agy": ("agy",),
    "opencode": ("opencode",),
    "codex": ("codex",),
    "claude": ("claude",),
    "cursor-agent": ("cursor-agent",),
    "kiro": ("kiro-cli", "kiro"),
}

_INIT_TIMEOUT_S = 15.0
_SESSION_TIMEOUT_S = 20.0
_PROMPT_TIMEOUT_S = 60.0
_SIDECAR_TIMEOUT_S = 20.0


def discover_byos_clis() -> dict[str, str | None]:
    """Probe installed BYOS subscription CLIs in PATH without installing anything."""
    found: dict[str, str | None] = {}
    for label, candidates in _DISCOVERY_CLIS.items():
        path = None
        for exe in candidates:
            hit = shutil.which(exe)
            if hit:
                path = hit
                break
        found[label] = path
    return found


def resolve_acp_binary(vendor: str, override: str = "") -> str:
    """Resolve an ACP-capable CLI binary path or raise `ProviderError`."""
    if override:
        p = Path(override)
        if p.is_file():
            return str(p)
        raise ProviderError(f"ACP CLI binary override not found: {override}")
    candidates = ACP_VENDORS.get(vendor, (vendor,))
    for exe in candidates:
        hit = shutil.which(exe)
        if hit:
            return hit
    names = " / ".join(candidates)
    raise ProviderError(
        f"BYOS CLI for {vendor!r} ({names}) was not found in PATH. "
        f"Install and sign in to {candidates[0]}, or choose an API-key provider."
    )


@dataclass
class StandbySession:
    session_id: str
    model: str
    system_prompt: str


class WarmAcpClient:
    """Persistent async JSON-RPC 2.0 ACP client with standby pre-warming and session multiplexing."""

    def __init__(self, vendor: str, cmd: Sequence[str], *, cwd: Path | None = None) -> None:
        self.vendor = vendor
        self.cmd = list(cmd)
        self.cwd = cwd or (Path(tempfile.gettempdir()) / "cosmic-acp-cwd")
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task | None = None
        self._write_lock = asyncio.Lock()
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._session_streams: dict[str, asyncio.Queue[str | None]] = {}
        self.active_session_id: str | None = None
        self.standby: StandbySession | None = None
        self.supports_sys_prompt_append = False
        self._closed = False

    @property
    def is_alive(self) -> bool:
        return not self._closed and self._proc is not None and self._proc.returncode is None

    async def connect(self) -> None:
        if self.is_alive:
            return
        self.cwd.mkdir(parents=True, exist_ok=True)
        spawn_args = list(self.cmd)
        if sys.platform == "win32" and spawn_args and spawn_args[0].lower().endswith((".cmd", ".bat")):
            spawn_args = ["cmd.exe", "/c", *spawn_args]
        kwargs: dict[str, Any] = {
            "cwd": str(self.cwd),
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x0800_0000)
        try:
            self._proc = await asyncio.create_subprocess_exec(*spawn_args, **kwargs)
        except OSError as exc:
            raise ProviderError(f"failed to start ACP CLI {spawn_args[0]!r}: {exc}") from exc
        self._closed = False
        self._reader_task = asyncio.get_running_loop().create_task(self._reader_loop())
        await self.initialize()

    async def initialize(self) -> None:
        init = await self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}},
                "clientInfo": {"name": "Cosmic-Freefall", "title": "Cosmic-Freefall", "version": "1.0.0"},
            },
            timeout=_INIT_TIMEOUT_S,
        )
        if isinstance(init, dict):
            append_flag = (
                init.get("agentCapabilities", {})
                .get("_meta", {})
                .get("antigravity", {})
                .get("systemPrompt", {})
                .get("append", False)
            )
            self.supports_sys_prompt_append = bool(append_flag)
        if self.vendor in ("agy", "antigravity"):
            await self.request("authenticate", {"methodId": "oauth-personal"}, timeout=_INIT_TIMEOUT_S)

    async def _send_raw(self, payload: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise ProviderError("ACP process stdin unavailable")
        data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proc.stdin.write(data)
            await self._proc.stdin.drain()

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send_raw({"jsonrpc": "2.0", "method": method, "params": params})

    async def request(self, method: str, params: dict[str, Any], *, timeout: float = _SESSION_TIMEOUT_S) -> Any:
        if not self.is_alive:
            raise ProviderError("ACP process is not running")
        self._next_id += 1
        req_id = self._next_id
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            await self._send_raw({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError as exc:
            self._pending.pop(req_id, None)
            if method == "session/prompt" and self.active_session_id:
                with suppress(Exception):
                    await asyncio.wait_for(
                        self.notify("session/cancel", {"sessionId": self.active_session_id}),
                        timeout=0.4,
                    )
            raise ProviderError(f"ACP request {method!r} timed out after {timeout:.1f}s") from exc
        except Exception:
            self._pending.pop(req_id, None)
            raise

    async def _deny_permission(self, req_id: Any, params: dict[str, Any]) -> None:
        """Fail closed: always reject unsolicited native tool calls from ACP CLIs."""
        reject_id = None
        options = params.get("options")
        if isinstance(options, list):
            for opt in options:
                if isinstance(opt, dict) and opt.get("kind") == "reject_once":
                    reject_id = opt.get("optionId")
                    break
        if reject_id is not None:
            outcome = {"outcome": "selected", "optionId": reject_id}
        else:
            outcome = {"outcome": "cancelled"}
        with suppress(Exception):
            await self._send_raw({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": outcome}})

    async def _reader_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                line = await self._proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if not text.startswith("{"):
                    continue
                try:
                    msg = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue

                # Server -> client RPC request (deny native tool execution unconditionally).
                if "id" in msg and isinstance(msg.get("method"), str):
                    if msg["method"] == "session/request_permission":
                        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                        asyncio.get_running_loop().create_task(self._deny_permission(msg["id"], params))
                    else:
                        with suppress(Exception):
                            await self._send_raw(
                                {
                                    "jsonrpc": "2.0",
                                    "id": msg["id"],
                                    "error": {"code": -32601, "message": f"unsupported method: {msg['method']}"},
                                }
                            )
                    continue

                # JSON-RPC response to our outgoing request.
                if "id" in msg and msg["id"] in self._pending:
                    fut = self._pending.pop(msg["id"])
                    if fut.done():
                        continue
                    if "error" in msg and msg["error"] is not None:
                        err = msg["error"]
                        emsg = err.get("message", "ACP error") if isinstance(err, dict) else str(err)
                        fut.set_exception(ProviderError(str(emsg)))
                    else:
                        fut.set_result(msg.get("result"))
                    continue

                # Multiplexed session/update notification routed strictly by sessionId.
                if msg.get("method") == "session/update":
                    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                    upd = params.get("update") if isinstance(params.get("update"), dict) else params
                    sid = params.get("sessionId") or upd.get("sessionId") or self.active_session_id
                    if not isinstance(sid, str):
                        continue
                    q = self._session_streams.get(sid)
                    if q is None:
                        continue
                    kind = upd.get("sessionUpdate") or upd.get("type") or ""
                    content = upd.get("content") if isinstance(upd.get("content"), dict) else {}
                    chunk = content.get("text")
                    if kind == "agent_message_chunk" and isinstance(chunk, str) and chunk:
                        q.put_nowait(chunk)
        except asyncio.CancelledError:
            pass
        finally:
            self._fail_all_pending(ProviderError("ACP process exited"))

    def _fail_all_pending(self, exc: Exception) -> None:
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()
        for q in list(self._session_streams.values()):
            q.put_nowait(None)

    async def create_configured_session(self, model: str = "", system_prompt: str = "") -> str:
        params: dict[str, Any] = {"cwd": str(self.cwd), "mcpServers": []}
        if self.vendor in ("agy", "antigravity") and self.supports_sys_prompt_append and system_prompt:
            params["_meta"] = {"antigravity": {"systemPrompt": {"append": system_prompt}}}
        res = await self.request("session/new", params, timeout=_SESSION_TIMEOUT_S)
        sid = res.get("sessionId") if isinstance(res, dict) else None
        if not isinstance(sid, str) or not sid:
            raise ProviderError("ACP session/new returned no sessionId")
        if model:
            with suppress(ProviderError):
                await self.request(
                    "session/set_model",
                    {"sessionId": sid, "modelId": model},
                    timeout=10.0,
                )
        return sid

    async def prewarm_standby(self, model: str = "", system_prompt: str = "") -> None:
        if (
            self.standby is not None
            and self.standby.model == model
            and self.standby.system_prompt == system_prompt
        ):
            return
        sid = await self.create_configured_session(model, system_prompt)
        self.standby = StandbySession(session_id=sid, model=model, system_prompt=system_prompt)

    async def pop_or_create_session(self, model: str = "", system_prompt: str = "") -> str:
        if (
            self.standby is not None
            and self.standby.model == model
            and self.standby.system_prompt == system_prompt
        ):
            sid = self.standby.session_id
            self.standby = None
            return sid
        return await self.create_configured_session(model, system_prompt)

    async def cancel_active_turn(self) -> None:
        """Detach active session immediately (<1 ms) and cancel asynchronously."""
        prev_sid = self.active_session_id
        self.active_session_id = None
        if prev_sid:
            q = self._session_streams.pop(prev_sid, None)
            if q is not None:
                q.put_nowait(None)
            with suppress(Exception):
                asyncio.get_running_loop().create_task(
                    asyncio.wait_for(self.notify("session/cancel", {"sessionId": prev_sid}), timeout=0.25)
                )

    async def run_sidecar_prompt(self, model: str, system_prompt: str, prompt: str) -> str:
        """Run an isolated sidecar prompt on a separate `sessionId` (never touches main/standby)."""
        await self.connect()
        sid = await self.create_configured_session(model, system_prompt)
        body = prompt if self.supports_sys_prompt_append or not system_prompt else f"{system_prompt}\n\n{prompt}"
        q: asyncio.Queue[str | None] = asyncio.Queue()
        self._session_streams[sid] = q
        try:
            res = await self.request(
                "session/prompt",
                {"sessionId": sid, "prompt": [{"type": "text", "text": body}]},
                timeout=_SIDECAR_TIMEOUT_S,
            )
            chunks: list[str] = []
            while not q.empty():
                item = q.get_nowait()
                if item:
                    chunks.append(item)
            text = "".join(chunks).strip()
            if not text and isinstance(res, dict) and isinstance(res.get("text"), str):
                text = res["text"].strip()
            return text
        finally:
            self._session_streams.pop(sid, None)

    async def stream_turn(
        self,
        model: str,
        system_prompt: str,
        prompt_blocks: list[dict[str, Any]],
        *,
        new_session: bool = False,
        timeout: float = _PROMPT_TIMEOUT_S,
    ) -> AsyncIterator[str]:
        await self.connect()
        if new_session or not self.active_session_id:
            sid = await self.pop_or_create_session(model, system_prompt)
            self.active_session_id = sid
        else:
            sid = self.active_session_id

        q: asyncio.Queue[str | None] = asyncio.Queue()
        self._session_streams[sid] = q
        req_task = asyncio.get_running_loop().create_task(
            self.request(
                "session/prompt",
                {"sessionId": sid, "prompt": prompt_blocks},
                timeout=timeout,
            )
        )
        req_task.add_done_callback(lambda _t: q.put_nowait(None))
        emitted = False
        try:
            while True:
                item = await q.get()
                if item is None:
                    break
                emitted = True
                yield item
            res = await req_task
            if not emitted and isinstance(res, dict) and isinstance(res.get("text"), str) and res["text"]:
                yield res["text"]
        finally:
            self._session_streams.pop(sid, None)
            if not req_task.done():
                req_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await req_task

    async def shutdown(self) -> None:
        self._closed = True
        self.active_session_id = None
        self.standby = None
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._reader_task
        self._reader_task = None
        proc = self._proc
        self._proc = None
        if proc is not None and proc.returncode is None:
            with suppress(ProcessLookupError, OSError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.5)
            except TimeoutError:
                with suppress(ProcessLookupError, OSError):
                    proc.kill()
                with suppress(Exception):
                    await proc.wait()
        self._fail_all_pending(ProviderError("ACP client shut down"))


_POOL: dict[tuple[int, str, str], WarmAcpClient] = {}
_POOL_LOCKS: dict[tuple[int, str, str], asyncio.Lock] = {}


async def _get_pooled_client(vendor: str, binary: str) -> WarmAcpClient:
    loop_id = id(asyncio.get_running_loop())
    key = (loop_id, vendor, binary)
    lock = _POOL_LOCKS.setdefault(key, asyncio.Lock())
    async with lock:
        client = _POOL.get(key)
        if client is None or not client.is_alive:
            client = WarmAcpClient(vendor, [binary, "acp"])
            await client.connect()
            _POOL[key] = client
        return client


class AcpProvider:
    """Cosmic Provider adapter backed by a persistent warm BYOS ACP CLI process."""

    coordinate_space = "pixels"
    supports_images = True

    def __init__(self, model: str, config: Config | None = None, *, vendor: str = "agy", binary: str = "") -> None:
        self.vendor = vendor
        self.model = (model or "").strip()
        self.config = config
        self._binary_override = binary or os.environ.get(f"FREEFALL_{vendor.upper().replace('-', '_')}_BIN", "")
        self.name = f"{vendor}:{self.model or 'default'}"
        self.timing: StreamTiming | None = None

    async def _client(self) -> WarmAcpClient:
        binary = resolve_acp_binary(self.vendor, self._binary_override)
        return await _get_pooled_client(self.vendor, binary)

    async def warm(self) -> None:
        client = await self._client()
        await client.prewarm_standby(self.model, "")

    async def prewarm_standby(self, system_prompt: str = "") -> None:
        client = await self._client()
        await client.prewarm_standby(self.model, system_prompt)

    async def run_sidecar_prompt(self, system_prompt: str, prompt: str) -> str:
        client = await self._client()
        return await client.run_sidecar_prompt(self.model, system_prompt, prompt)

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        t0 = time.monotonic()
        timing = StreamTiming(request_start=t0)
        self.timing = timing

        sys_parts: list[str] = []
        user_parts: list[str] = []
        for m in messages:
            if m.role == "system":
                sys_parts.append(str(m.content))
            else:
                user_parts.append(str(m.content))
        system_prompt = "\n\n".join(sys_parts).strip()
        user_text = "\n\n".join(user_parts).strip()

        client = await self._client()
        if system_prompt and not client.supports_sys_prompt_append:
            full_text = f"{system_prompt}\n\n{user_text}" if user_text else system_prompt
        else:
            full_text = user_text
        blocks: list[dict[str, Any]] = []
        for f in images:
            if f.jpeg:
                blocks.append(
                    {
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "data": base64.b64encode(f.jpeg).decode("ascii"),
                    }
                )
        blocks.append({"type": "text", "text": full_text})

        async for chunk in client.stream_turn(self.model, system_prompt, blocks, new_session=True):
            if timing.first_token_at is None:
                timing.first_token_at = time.monotonic()
            yield chunk
        timing.done_at = time.monotonic()


def create(model: str, config: Config, *, vendor: str = "agy") -> AcpProvider:
    return AcpProvider(model=model, config=config, vendor=vendor)
