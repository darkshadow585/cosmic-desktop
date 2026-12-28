"""MCP Client Registry & Bridge for Freefall (Phase 1).

Lets Freefall's Brain discover and call tools exposed by user-configured external
Model Context Protocol (MCP) servers (stdio or Streamable HTTP / SSE) using the
installed `mcp` Python SDK.

Configuration path (first existing wins):
  1. `FREEFALL_MCP_CONFIG` environment variable
  2. `<data_dir>/mcp_servers.json` (e.g. `%LOCALAPPDATA%\\Freefall\\mcp_servers.json`)

Schema:
{
  "servers": {
    "github": {
      "transport": "stdio",
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-github"],
      "env": {}
    },
    "docs": {
      "transport": "http",
      "url": "http://127.0.0.1:8766/mcp"
    }
  }
}

Security invariants:
- Never connects to unconfigured servers.
- Rejects non-localhost HTTP servers when `local_only=True`.
- Redacts every tool result via `freefall.redact.redact()` and caps payload size.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .redact import redact

__all__ = [
    "McpServerSpec",
    "McpToolInfo",
    "McpClientManager",
    "MCP_CATALOG",
    "load_mcp_config",
    "default_mcp_config_path",
    "save_mcp_server",
    "set_mcp_server_enabled",
    "remove_mcp_server",
    "list_mcp_catalog_status",
]

import re as _re

MCP_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "id": "filesystem",
        "name": "Local Files",
        "description": "Browse & edit files across Documents via MCP",
        "transport": "stdio",
        "command": "npx",
        "args": ("-y", "@modelcontextprotocol/server-filesystem", "<USER_DOCS>"),
        "token_env": "",
    },
    {
        "id": "github",
        "name": "GitHub",
        "description": "Issues, pull requests, repos & code search",
        "transport": "stdio",
        "command": "npx",
        "args": ("-y", "@modelcontextprotocol/server-github"),
        "token_env": "GITHUB_PERSONAL_ACCESS_TOKEN",
    },
    {
        "id": "playwright",
        "name": "Playwright Browser",
        "description": "Headless browser automation & scraping",
        "transport": "stdio",
        "command": "npx",
        "args": ("-y", "@playwright/mcp@latest"),
        "token_env": "",
    },
    {
        "id": "memory",
        "name": "Knowledge Memory",
        "description": "Persistent entity-relation knowledge graph",
        "transport": "stdio",
        "command": "npx",
        "args": ("-y", "@modelcontextprotocol/server-memory"),
        "token_env": "",
    },
    {
        "id": "tavily",
        "name": "Tavily Web Search",
        "description": "Live AI web search & page extraction",
        "transport": "stdio",
        "command": "npx",
        "args": ("-y", "tavily-mcp@latest"),
        "token_env": "TAVILY_API_KEY",
    },
)

_SAFE_MCP_NAME_RE = _re.compile(r"^[A-Za-z0-9_-]{2,32}$")
_ENV_PLACEHOLDER_RE = _re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_SECRET_LIKE_KEY_RE = _re.compile(r"(?:token|key|secret|password|auth)", _re.IGNORECASE)
_ESSENTIAL_STDIO_VARS = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "COMSPEC",
    "APPDATA",
    "LOCALAPPDATA",
    "USERPROFILE",
    "HOME",
    "TEMP",
    "TMP",
    "NODE_PATH",
)

MAX_TOOL_RESULT_CHARS = 8000
DEFAULT_CONNECT_TIMEOUT_S = 8.0
DEFAULT_CALL_TIMEOUT_S = 15.0


def default_mcp_config_path() -> Path:
    env_p = os.environ.get("FREEFALL_MCP_CONFIG", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        return Path(local_app) / "Freefall" / "mcp_servers.json"
    return Path.home() / ".freefall" / "mcp_servers.json"


@dataclass(frozen=True)
class McpServerSpec:
    name: str
    transport: str = "stdio"  # "stdio" | "http" | "sse"
    command: str = ""
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    enabled: bool = True


@dataclass(frozen=True)
class McpToolInfo:
    server: str
    name: str
    description: str
    input_schema: dict[str, Any] = field(default_factory=dict)


def _is_loopback_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


def load_mcp_config(path: Path | None = None) -> dict[str, McpServerSpec]:
    """Load configured MCP servers from JSON. Returns empty dict if missing."""
    cfg_path = path or default_mcp_config_path()
    if not cfg_path.is_file():
        return {}
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}
    servers_obj = raw.get("servers") or raw.get("mcpServers") or {}
    if not isinstance(servers_obj, dict):
        return {}
    out: dict[str, McpServerSpec] = {}
    for name, entry in servers_obj.items():
        if not isinstance(name, str) or not isinstance(entry, dict):
            continue
        clean_name = name.strip()
        if not clean_name or entry.get("enabled") is False:
            continue
        url = str(entry.get("url") or "").strip()
        command = str(entry.get("command") or "").strip()
        transport = str(entry.get("transport") or ("http" if url else "stdio")).strip().lower()
        if transport not in {"stdio", "http", "sse"}:
            continue
        if transport == "stdio" and not command:
            continue
        if transport in {"http", "sse"} and not url.lower().startswith(("http://", "https://")):
            continue
        raw_args = entry.get("args") or []
        args = tuple(str(a) for a in raw_args) if isinstance(raw_args, list) else ()
        raw_env = entry.get("env") or {}
        env = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, dict) else {}
        raw_headers = entry.get("headers") or {}
        headers = {str(k): str(v) for k, v in raw_headers.items()} if isinstance(raw_headers, dict) else {}
        out[clean_name] = McpServerSpec(
            name=clean_name,
            transport=transport,
            command=command,
            args=args,
            env=env,
            url=url,
            headers=headers,
            enabled=True,
        )
    return out


def _read_raw_mcp_doc(cfg_path: Path) -> dict[str, Any]:
    if not cfg_path.is_file():
        return {"servers": {}}
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return {"servers": {}}
    if not isinstance(raw, dict):
        return {"servers": {}}
    servers = raw.get("servers")
    if not isinstance(servers, dict):
        alt = raw.get("mcpServers")
        servers = dict(alt) if isinstance(alt, dict) else {}
    return {"servers": dict(servers)}


def _write_raw_mcp_doc(cfg_path: Path, doc: dict[str, Any]) -> None:
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cfg_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8", newline="\n")
    tmp.replace(cfg_path)


def _catalog_entry(server_id: str) -> dict[str, Any] | None:
    target = server_id.strip().lower()
    for item in MCP_CATALOG:
        if item["id"] == target:
            return item
    return None


def _sanitize_env_placeholders(raw_env: Any) -> dict[str, str]:
    """Allow only `${VAR}` placeholders in mcp_servers.json; never persist raw secrets."""
    if not isinstance(raw_env, dict):
        return {}
    clean: dict[str, str] = {}
    for k, v in raw_env.items():
        key = str(k).strip()
        val = str(v).strip()
        if not key or not val:
            continue
        if _ENV_PLACEHOLDER_RE.match(val):
            clean[key] = val
        elif not _SECRET_LIKE_KEY_RE.search(key) and not val.startswith(("sk-", "ghp_", "gho_", "tvly-", "AIza")):
            clean[key] = val
    return clean


def save_mcp_server(name: str, entry: dict[str, Any], *, path: Path | None = None) -> dict[str, Any]:
    """Save or update one MCP server entry atomically in UTF-8 (no BOM), stripping raw secrets."""
    clean_name = str(name or "").strip()
    if not _SAFE_MCP_NAME_RE.match(clean_name):
        raise ValueError(f"Invalid MCP server name {name!r} (use 2-32 letters, digits, '-' or '_')")
    if not isinstance(entry, dict):
        raise ValueError("MCP server entry must be a dict")
    url = str(entry.get("url") or "").strip()
    command = str(entry.get("command") or "").strip()
    transport = str(entry.get("transport") or ("http" if url else "stdio")).strip().lower()
    if transport not in {"stdio", "http", "sse"}:
        raise ValueError(f"Unsupported MCP transport {transport!r}")
    if transport == "stdio" and not command:
        raise ValueError("stdio MCP server requires a non-empty command")
    if transport in {"http", "sse"}:
        if not url.lower().startswith(("http://", "https://")):
            raise ValueError("HTTP/SSE MCP server URL must start with https:// or loopback http://")
        parsed = urlparse(url)
        if parsed.username or parsed.password:
            raise ValueError("MCP server URL must not contain embedded credentials")
        if url.lower().startswith("http://") and not _is_loopback_url(url):
            raise ValueError("Remote MCP server URL must use https:// (http:// is allowed on localhost only)")

    stored: dict[str, Any] = {
        "transport": transport,
        "enabled": bool(entry.get("enabled", True)),
    }
    if transport == "stdio":
        raw_args = entry.get("args") or []
        stored["command"] = command
        stored["args"] = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
        clean_env = _sanitize_env_placeholders(entry.get("env"))
        if clean_env:
            stored["env"] = clean_env
    else:
        stored["url"] = url
        clean_headers = _sanitize_env_placeholders(entry.get("headers"))
        if clean_headers:
            stored["headers"] = clean_headers

    cfg_path = path or default_mcp_config_path()
    doc = _read_raw_mcp_doc(cfg_path)
    doc["servers"][clean_name] = stored
    _write_raw_mcp_doc(cfg_path, doc)
    return stored


def set_mcp_server_enabled(name: str, enabled: bool, *, path: Path | None = None) -> bool:
    """Toggle an existing server or instantiate a curated MCP_CATALOG preset without writing secrets."""
    clean_name = str(name or "").strip()
    if not clean_name:
        return False
    cfg_path = path or default_mcp_config_path()
    doc = _read_raw_mcp_doc(cfg_path)
    servers = doc["servers"]
    if clean_name in servers and isinstance(servers[clean_name], dict):
        servers[clean_name]["enabled"] = bool(enabled)
        _write_raw_mcp_doc(cfg_path, doc)
        return True
    preset = _catalog_entry(clean_name)
    if preset is None:
        return False
    docs_dir = str(Path.home() / "Documents")
    args = [docs_dir if a == "<USER_DOCS>" else a for a in preset["args"]]
    servers[preset["id"]] = {
        "transport": preset["transport"],
        "command": preset["command"],
        "args": args,
        "env": {},
        "enabled": bool(enabled),
    }
    _write_raw_mcp_doc(cfg_path, doc)
    return True


def remove_mcp_server(name: str, *, path: Path | None = None) -> bool:
    """Remove an MCP server from mcp_servers.json if present."""
    clean_name = str(name or "").strip()
    cfg_path = path or default_mcp_config_path()
    if not cfg_path.is_file():
        return False
    doc = _read_raw_mcp_doc(cfg_path)
    if clean_name not in doc["servers"]:
        return False
    del doc["servers"][clean_name]
    _write_raw_mcp_doc(cfg_path, doc)
    return True


def list_mcp_catalog_status(*, path: Path | None = None) -> list[dict[str, Any]]:
    """Return status rows for curated presets plus any custom servers (never leaks secret values)."""
    cfg_path = path or default_mcp_config_path()
    raw_servers = _read_raw_mcp_doc(cfg_path).get("servers", {})
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for preset in MCP_CATALOG:
        pid = preset["id"]
        seen.add(pid)
        entry = raw_servers.get(pid)
        configured = isinstance(entry, dict)
        enabled = bool(entry.get("enabled", True)) if configured else False
        token_env = str(preset.get("token_env") or "")
        out.append(
            {
                "id": pid,
                "name": preset["name"],
                "description": preset["description"],
                "transport": preset["transport"],
                "enabled": enabled,
                "configured": configured,
                "token_env": token_env,
                "has_token": bool(os.environ.get(token_env, "").strip()) if token_env else False,
                "url": "",
            }
        )
    for name, entry in sorted(raw_servers.items()):
        if name in seen or not isinstance(entry, dict):
            continue
        url = str(entry.get("url") or "").strip()
        transport = str(entry.get("transport") or ("http" if url else "stdio")).strip().lower()
        out.append(
            {
                "id": name,
                "name": name,
                "description": url if url else f"Custom {transport} server",
                "transport": transport,
                "enabled": bool(entry.get("enabled", True)),
                "configured": True,
                "token_env": "",
                "has_token": False,
                "url": url,
            }
        )
    return out


def build_stdio_env(spec: McpServerSpec) -> dict[str, str]:
    """Build a minimal scoped environment for a stdio MCP subprocess."""
    env: dict[str, str] = {}
    for var in _ESSENTIAL_STDIO_VARS:
        val = os.environ.get(var)
        if val:
            env[var] = val
    for k, v in spec.env.items():
        m = _ENV_PLACEHOLDER_RE.match(v.strip())
        if m:
            resolved = os.environ.get(m.group(1), "")
            if resolved:
                env[k] = resolved
        elif v.startswith("$") and len(v) > 1 and v[1:].replace("_", "").isalnum():
            resolved = os.environ.get(v[1:], "")
            if resolved:
                env[k] = resolved
        elif v:
            env[k] = v
    preset = _catalog_entry(spec.name)
    if preset and preset.get("token_env"):
        tok_var = str(preset["token_env"])
        tok_val = os.environ.get(tok_var, "")
        if tok_val:
            env[tok_var] = tok_val
    return env


def _format_mcp_content(result: Any) -> str:
    """Convert an MCP CallToolResult into a concise, redacted text string."""
    parts: list[str] = []
    content = getattr(result, "content", None)
    if isinstance(content, list):
        for item in content:
            text = getattr(item, "text", None)
            if text is not None:
                parts.append(str(text))
            elif isinstance(item, dict) and "text" in item:
                parts.append(str(item["text"]))
            else:
                parts.append(str(item))
    elif content is not None:
        parts.append(str(content))
    else:
        parts.append(str(result))
    joined = "\n".join(p for p in parts if p).strip() or "(empty response)"
    cleaned = redact(joined)
    if len(cleaned) > MAX_TOOL_RESULT_CHARS:
        cleaned = cleaned[:MAX_TOOL_RESULT_CHARS] + "\n...[truncated]"
    return cleaned


class McpClientManager:
    """Stateless-session MCP client wrapper with tool caching and safety guards."""

    def __init__(
        self,
        *,
        config_path: Path | None = None,
        local_only: bool = False,
        servers: dict[str, McpServerSpec] | None = None,
    ) -> None:
        self._config_path = config_path
        self.local_only = local_only
        self._override_servers = servers
        self._tool_cache: dict[str, list[McpToolInfo]] = {}

    def servers(self) -> dict[str, McpServerSpec]:
        if self._override_servers is not None:
            return dict(self._override_servers)
        return load_mcp_config(self._config_path)

    def _check_policy(self, spec: McpServerSpec) -> str | None:
        if self.local_only and spec.transport in {"http", "sse"} and not _is_loopback_url(spec.url):
            return f"MCP server {spec.name!r} uses remote URL while local_only is enabled"
        return None

    async def _run_session(self, spec: McpServerSpec, fn, *, timeout_s: float) -> Any:
        if err := self._check_policy(spec):
            raise PermissionError(err)
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def _execute() -> Any:
            if spec.transport == "stdio":
                merged_env = build_stdio_env(spec)
                params = StdioServerParameters(
                    command=spec.command,
                    args=list(spec.args),
                    env=merged_env,
                )
                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        return await fn(session)
            if spec.transport == "http":
                from mcp.client.streamable_http import streamablehttp_client

                async with streamablehttp_client(spec.url, headers=spec.headers or None) as streams:
                    read, write = streams[0], streams[1]
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        return await fn(session)
            # SSE fallback
            from mcp.client.sse import sse_client

            async with sse_client(spec.url, headers=spec.headers or None) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    return await fn(session)

        async with asyncio.timeout(timeout_s):
            return await _execute()

    async def list_tools(
        self,
        server_name: str | None = None,
        *,
        refresh: bool = False,
        timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
    ) -> dict[str, Any]:
        configured = self.servers()
        if not configured:
            return {
                "ok": True,
                "servers": [],
                "tools": [],
                "note": f"No MCP servers configured. Add servers to {self._config_path or default_mcp_config_path()}",
            }
        targets = (
            {server_name: configured[server_name]}
            if server_name and server_name in configured
            else configured
        )
        if server_name and server_name not in configured:
            return {
                "ok": False,
                "error": f"Unknown MCP server {server_name!r}. Configured: {', '.join(sorted(configured))}",
            }
        all_tools: list[dict[str, Any]] = []
        errors: dict[str, str] = {}
        for name, spec in targets.items():
            if not refresh and name in self._tool_cache:
                for t in self._tool_cache[name]:
                    all_tools.append({"server": t.server, "name": t.name, "description": t.description})
                continue
            try:
                resp = await self._run_session(spec, lambda s: s.list_tools(), timeout_s=timeout_s)
                found: list[McpToolInfo] = []
                for t in getattr(resp, "tools", []) or []:
                    info = McpToolInfo(
                        server=name,
                        name=str(getattr(t, "name", "")),
                        description=str(getattr(t, "description", "") or "")[:180],
                        input_schema=dict(getattr(t, "inputSchema", {}) or {}),
                    )
                    found.append(info)
                    all_tools.append({"server": info.server, "name": info.name, "description": info.description})
                self._tool_cache[name] = found
            except Exception as exc:
                errors[name] = redact(f"{type(exc).__name__}: {exc}")[:180]
        return {
            "ok": not errors or bool(all_tools),
            "servers": sorted(configured),
            "tools": all_tools,
            "errors": errors,
        }

    async def call_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout_s: float = DEFAULT_CALL_TIMEOUT_S,
    ) -> dict[str, Any]:
        configured = self.servers()
        spec = configured.get(server_name)
        if spec is None:
            avail = ", ".join(sorted(configured)) or "none"
            return {"ok": False, "error": f"MCP server {server_name!r} is not configured (available: {avail})"}
        if not tool_name or not tool_name.strip():
            return {"ok": False, "error": "MCP tool name must not be empty"}
        args = arguments if isinstance(arguments, dict) else {}
        try:
            res = await self._run_session(
                spec,
                lambda s: s.call_tool(tool_name.strip(), args),
                timeout_s=timeout_s,
            )
            is_err = bool(getattr(res, "isError", False))
            return {
                "ok": not is_err,
                "server": server_name,
                "tool": tool_name.strip(),
                "output": _format_mcp_content(res),
            }
        except Exception as exc:
            return {
                "ok": False,
                "server": server_name,
                "tool": tool_name.strip(),
                "error": redact(f"{type(exc).__name__}: {exc}")[:220],
            }
