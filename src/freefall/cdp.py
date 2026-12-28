"""Chrome/Edge Direct CDP Bridge (loopback only) and zero-token YouTube Ad-Skipper.

Supports both explicit/legacy `--remote-debugging-port` HTTP endpoints
(`http://127.0.0.1:9222`, `:9223`) and Chromium's `DevToolsActivePort` file
(used by modern Chrome/Edge remote debugging toggles). Never connects to a
non-loopback host, never uses system proxies, and excludes password inputs
from DOM snapshots and actions.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from websockets.asyncio.client import connect as ws_connect

from .config import _is_loopback
from .open_links import link_error

DEFAULT_CDP_PORT = 9222
DEFAULT_ISOLATED_CDP_URL = f"http://127.0.0.1:{DEFAULT_CDP_PORT}"
_ALLOWED_SCHEMES = frozenset({"http", "https", "ws", "wss"})
_YOUTUBE_AD_URLS = ("youtube.com/watch", "youtube.com/shorts", "music.youtube.com")

_SKIP_BTN_SELECTORS = (
    ".ytp-skip-ad-button, "
    ".ytp-ad-skip-button, "
    ".ytp-ad-skip-button-modern, "
    ".ytp-ad-skip-button-slot button, "
    'button[class*="skip-ad"], '
    ".ytp-ad-overlay-close-button"
)

YOUTUBE_AD_SKIP_JS = f"""(() => {{
  const btns = document.querySelectorAll({json.dumps(_SKIP_BTN_SELECTORS)});
  for (const b of btns) {{
    if (b.offsetWidth > 0 && b.offsetHeight > 0 && !b.disabled) {{
      b.click();
      return {{ action: "skip_button", selector: b.className || b.tagName }};
    }}
  }}
  const ad = document.querySelector("#movie_player.ad-showing, #movie_player.ad-interrupting");
  const video = document.querySelector("#movie_player video, video");
  if (ad && video) {{
    if (typeof window.__ffPrevMuted === "undefined") {{
      window.__ffPrevMuted = Boolean(video.muted);
    }}
    video.muted = true;
    if (Number.isFinite(video.duration) && video.duration > 0 && video.currentTime < video.duration - 0.5) {{
      video.currentTime = video.duration;
      return {{ action: "fast_forward_muted" }};
    }}
    return {{ action: "muted_ad" }};
  }}
  if (video && typeof window.__ffPrevMuted !== "undefined") {{
    video.muted = window.__ffPrevMuted;
    delete window.__ffPrevMuted;
  }}
  return null;
}})()"""


def _dom_snapshot_js(limit: int) -> str:
    return f"""(() => {{
  const sel = 'button, a[href], input:not([type="password"]):not([type="hidden"]), textarea, select, [role="button"], [role="link"], [role="tab"], [role="menuitem"], [contenteditable="true"]';
  const out = [];
  const seen = new Set();
  for (const el of document.querySelectorAll(sel)) {{
    if (out.length >= {int(max(1, min(limit, 60)))}) break;
    const tag = (el.tagName || "").toLowerCase();
    const type = (el.getAttribute("type") || "").toLowerCase();
    if (type === "password" || type === "hidden") continue;
    if (el.disabled || el.getAttribute("aria-disabled") === "true") continue;
    if (el.offsetWidth === 0 || el.offsetHeight === 0) continue;
    const ac = (el.getAttribute("autocomplete") || "").toLowerCase();
    if (ac.includes("password") || ac.includes("cc-") || ac.includes("one-time-code")) continue;
    const nameAttr = (el.getAttribute("name") || "").toLowerCase();
    if (tag === "input" && (nameAttr.includes("pass") || nameAttr.includes("pwd") || nameAttr.includes("secret"))) continue;
    if (tag === "input" && el.closest("form") && el.closest("form").querySelector('input[type="password"]')) continue;
    const raw = (el.innerText || el.getAttribute("aria-label") || el.getAttribute("title") || el.getAttribute("placeholder") || el.value || "").replace(/\\s+/g, " ").trim();
    if (!raw) continue;
    const text = raw.slice(0, 60);
    const key = tag + "|" + text;
    if (seen.has(key)) continue;
    seen.add(key);
    const role = (el.getAttribute("role") || tag).toLowerCase();
    let css = "";
    if (el.id && /^[A-Za-z_][A-Za-z0-9_-]*$/.test(el.id)) {{
      css = "#" + el.id;
    }}
    out.push({{ tag, role, text, selector: css }});
  }}
  return out;
}})()"""


def _click_element_js(query: str) -> str:
    return f"""(() => {{
  const query = {json.dumps(query)};
  if (query.startsWith("css:")) {{
    const cssSel = query.slice(4).trim();
    if (!cssSel) return {{ ok: false, error: "empty css selector" }};
    let el = null;
    try {{ el = document.querySelector(cssSel); }} catch (e) {{ return {{ ok: false, error: "invalid css selector" }}; }}
    if (!el) return {{ ok: false, error: "selector not found" }};
    if ((el.getAttribute("type") || "").toLowerCase() === "password") {{
      return {{ ok: false, error: "refused password input" }};
    }}
    el.scrollIntoView({{ block: "center", inline: "center" }});
    el.click();
    const text = (el.innerText || el.getAttribute("aria-label") || el.getAttribute("title") || cssSel).replace(/\\s+/g, " ").trim().slice(0, 80);
    return {{ ok: true, tag: (el.tagName || "").toLowerCase(), text }};
  }}
  const q = query.trim().toLowerCase();
  const sel = 'button, a[href], input:not([type="password"]):not([type="hidden"]), [role="button"], [role="link"], [role="tab"], [role="menuitem"], summary, label';
  let best = null;
  let bestRank = 99;
  for (const el of document.querySelectorAll(sel)) {{
    if (el.disabled || el.getAttribute("aria-disabled") === "true") continue;
    if (el.offsetWidth === 0 || el.offsetHeight === 0) continue;
    if ((el.getAttribute("type") || "").toLowerCase() === "password") continue;
    const cands = [
      el.innerText,
      el.getAttribute("aria-label"),
      el.getAttribute("title"),
      el.getAttribute("placeholder"),
      el.value
    ].filter(Boolean).map(v => String(v).replace(/\\s+/g, " ").trim());
    for (const c of cands) {{
      const cl = c.toLowerCase();
      let rank = 99;
      if (cl === q) rank = 0;
      else if (cl.startsWith(q)) rank = 1;
      else if (cl.includes(q)) rank = 2;
      if (rank < bestRank) {{
        bestRank = rank;
        best = {{ el, text: c.slice(0, 80) }};
      }}
    }}
  }}
  if (!best) return {{ ok: false, error: "no matching element" }};
  best.el.scrollIntoView({{ block: "center", inline: "center" }});
  best.el.click();
  return {{ ok: true, tag: (best.el.tagName || "").toLowerCase(), text: best.text }};
}})()"""


def _type_text_js(query: str, text: str) -> str:
    return f"""(() => {{
  const query = {json.dumps(query)};
  const value = {json.dumps(text)};
  const isEditable = (el) => {{
    if (!el) return false;
    const tag = (el.tagName || "").toLowerCase();
    const type = (el.getAttribute("type") || "").toLowerCase();
    if (type === "password" || type === "hidden") return false;
    if (el.disabled || el.readOnly) return false;
    return tag === "input" || tag === "textarea" || el.isContentEditable;
  }};
  let target = null;
  if (query.startsWith("css:")) {{
    const cssSel = query.slice(4).trim();
    try {{
      const el = document.querySelector(cssSel);
      if (isEditable(el)) target = el;
    }} catch (e) {{
      return {{ ok: false, error: "invalid css selector" }};
    }}
  }} else {{
    const q = query.trim().toLowerCase();
    const sel = 'input:not([type="password"]):not([type="hidden"]), textarea, [contenteditable="true"], [contenteditable=""]';
    let bestRank = 99;
    for (const el of document.querySelectorAll(sel)) {{
      if (!isEditable(el)) continue;
      if (el.offsetWidth === 0 || el.offsetHeight === 0) continue;
      const cands = [
        el.getAttribute("aria-label"),
        el.getAttribute("placeholder"),
        el.getAttribute("title"),
        el.getAttribute("name"),
        el.id
      ].filter(Boolean).map(v => String(v).replace(/\\s+/g, " ").trim());
      for (const c of cands) {{
        const cl = c.toLowerCase();
        let rank = 99;
        if (cl === q) rank = 0;
        else if (cl.startsWith(q)) rank = 1;
        else if (cl.includes(q)) rank = 2;
        if (rank < bestRank) {{
          bestRank = rank;
          target = el;
        }}
      }}
    }}
  }}
  if (!target) return {{ ok: false, error: "no matching editable element" }};
  target.scrollIntoView({{ block: "center", inline: "center" }});
  target.focus();
  const tag = (target.tagName || "").toLowerCase();
  if (target.isContentEditable) {{
    target.textContent = value;
  }} else if (tag === "textarea") {{
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set;
    if (setter) setter.call(target, value); else target.value = value;
  }} else {{
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
    if (setter) setter.call(target, value); else target.value = value;
  }}
  target.dispatchEvent(new Event("input", {{ bubbles: true }}));
  target.dispatchEvent(new Event("change", {{ bubbles: true }}));
  return {{ ok: true, tag }};
}})()"""


def is_loopback_cdp_url(url: str) -> bool:
    """Allow only loopback http(s)/ws(s) DevTools endpoints."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    return parts.scheme.lower() in _ALLOWED_SCHEMES and _is_loopback(parts.hostname)


def read_devtools_active_port(path: Path) -> str | None:
    """Parse Chromium's `DevToolsActivePort` (line 1: port, line 2: /devtools/...)."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    if len(lines) < 2:
        return None
    port_raw = lines[0].strip()
    ws_path = lines[1].strip()
    if not port_raw.isdigit() or not ws_path.startswith("/devtools/"):
        return None
    port = int(port_raw)
    if not 1 <= port <= 65535:
        return None
    url = f"ws://127.0.0.1:{port}{ws_path}"
    return url if is_loopback_cdp_url(url) else None


def default_active_port_paths() -> list[Path]:
    paths: list[Path] = []
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            root = Path(local)
            paths.extend(
                [
                    root / "Google" / "Chrome" / "User Data" / "DevToolsActivePort",
                    root / "Microsoft" / "Edge" / "User Data" / "DevToolsActivePort",
                    root / "BraveSoftware" / "Brave-Browser" / "User Data" / "DevToolsActivePort",
                ]
            )
    elif sys.platform == "darwin":
        support = Path.home() / "Library" / "Application Support"
        paths.extend(
            [
                support / "Google" / "Chrome" / "DevToolsActivePort",
                support / "Microsoft Edge" / "DevToolsActivePort",
            ]
        )
    else:
        cfg = Path.home() / ".config"
        paths.extend(
            [
                cfg / "google-chrome" / "DevToolsActivePort",
                cfg / "chromium" / "DevToolsActivePort",
                cfg / "microsoft-edge" / "DevToolsActivePort",
            ]
        )
    return paths


def default_cdp_profile_dir() -> Path:
    """Dedicated isolated Chromium profile directory owned by Freefall."""
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        root = Path(local) if local else (Path.home() / "AppData" / "Local")
        return root / "Freefall" / "cdp-profile"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Freefall" / "cdp-profile"
    return Path.home() / ".local" / "share" / "freefall" / "cdp-profile"


def find_chromium_binary() -> Path | None:
    """Locate Chrome (preferred) or Edge/Chromium binary for isolated CDP launch."""
    candidates: list[Path] = []
    if sys.platform == "win32":
        for env_key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            val = os.environ.get(env_key)
            if val:
                candidates.append(Path(val) / "Google" / "Chrome" / "Application" / "chrome.exe")
        if which := shutil.which("chrome"):
            candidates.append(Path(which))
        for env_key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
            val = os.environ.get(env_key)
            if val:
                candidates.append(Path(val) / "Microsoft" / "Edge" / "Application" / "msedge.exe")
        if which := shutil.which("msedge"):
            candidates.append(Path(which))
    elif sys.platform == "darwin":
        candidates.extend(
            [
                Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
                Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
            ]
        )
    else:
        for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
            if which := shutil.which(name):
                candidates.append(Path(which))
    for p in candidates:
        if p.is_file():
            return p
    return None


def _windows_foreground_pid() -> int | None:
    """Return the PID owning the active foreground window on Windows, else None."""
    if sys.platform != "win32":
        return None
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value) if pid.value > 0 else None
    except Exception:
        return None


def discover_cdp_endpoints(
    explicit_url: str = "",
    active_port_paths: list[Path] | None = None,
    *,
    include_default_profiles: bool = False,
) -> list[str]:
    """Return loopback CDP endpoints to probe, deduplicated in priority order.

    By default, personal browser `DevToolsActivePort` files are NOT scanned so
    Freefall never triggers consent prompts on the user's personal Chrome profile.
    """
    if explicit_url and explicit_url.strip():
        clean = explicit_url.strip()
        if not is_loopback_cdp_url(clean):
            raise ValueError(f"CDP URL must be loopback http(s)/ws(s), got {clean!r}")
        return [clean]
    candidates = ["http://127.0.0.1:9222", "http://127.0.0.1:9223"]
    if active_port_paths is not None:
        port_paths = active_port_paths
    elif include_default_profiles:
        port_paths = default_active_port_paths()
    else:
        port_paths = []
    for p in port_paths:
        if ws_url := read_devtools_active_port(p):
            candidates.append(ws_url)
    seen: set[str] = set()
    out: list[str] = []
    for c in candidates:
        if c not in seen and is_loopback_cdp_url(c):
            seen.add(c)
            out.append(c)
    return out


class CdpBridge:
    """Async loopback WebSocket client for Chrome/Edge DevTools Protocol."""

    def __init__(
        self,
        explicit_url: str = "",
        *,
        retry_cooldown_s: float = 5.0,
        rpc_timeout_s: float = 1.5,
        active_port_paths: list[Path] | None = None,
        include_default_profiles: bool = False,
        profile_dir: Path | None = None,
        auto_launch: bool = True,
        browser_bin: Path | None = None,
    ) -> None:
        self.explicit_url = explicit_url.strip()
        if self.explicit_url and not is_loopback_cdp_url(self.explicit_url):
            raise ValueError(f"CDP URL must be loopback http(s)/ws(s), got {self.explicit_url!r}")
        self.retry_cooldown_s = max(0.2, float(retry_cooldown_s))
        self.rpc_timeout_s = max(0.2, float(rpc_timeout_s))
        self.active_port_paths = active_port_paths
        self.include_default_profiles = bool(include_default_profiles)
        self.profile_dir = Path(profile_dir) if profile_dir is not None else default_cdp_profile_dir()
        self.auto_launch = bool(auto_launch)
        self.browser_bin = Path(browser_bin) if browser_bin is not None else None
        parsed_port = None
        if self.explicit_url:
            with suppress(ValueError):
                parsed_port = urlsplit(self.explicit_url).port
        self._port = int(parsed_port) if parsed_port and 1 <= parsed_port <= 65535 else DEFAULT_CDP_PORT
        self.browser_pid: int | None = None
        self._launch_proc: subprocess.Popen[Any] | None = None
        self._ws: Any = None
        self._reader_task: asyncio.Task | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._sessions: dict[str, str] = {}
        self._next_id = 0
        self._connect_lock = asyncio.Lock()
        self._launch_lock = asyncio.Lock()
        self._fail_until = 0.0
        self.endpoint = ""

    @property
    def connected(self) -> bool:
        return self._ws is not None and self._reader_task is not None and not self._reader_task.done()

    async def _resolve_ws_url(self, endpoint: str) -> str | None:
        if not is_loopback_cdp_url(endpoint):
            return None
        scheme = urlsplit(endpoint).scheme.lower()
        if scheme in ("ws", "wss"):
            return endpoint
        url = endpoint.rstrip("/") + "/json/version"
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=0.8) as client:
                resp = await client.get(url)
                if resp.status_code != 200:
                    return None
                data = resp.json()
        except Exception:
            return None
        ws_url = data.get("webSocketDebuggerUrl") if isinstance(data, dict) else None
        if isinstance(ws_url, str) and is_loopback_cdp_url(ws_url):
            return ws_url
        return None

    async def _reader_loop(self, ws: Any) -> None:
        try:
            async for raw in ws:
                if not isinstance(raw, (str, bytes)):
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                msg_id = msg.get("id")
                if type(msg_id) is int:
                    fut = self._pending.pop(msg_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            self._fail_pending(RuntimeError("cdp_unavailable: connection closed"))
            self._sessions.clear()
            if self._ws is ws:
                self._ws = None

    def _fail_pending(self, exc: Exception) -> None:
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()

    async def connect(self) -> bool:
        async with self._connect_lock:
            if self.connected:
                return True
            if time.monotonic() < self._fail_until:
                return False
            endpoints = discover_cdp_endpoints(
                self.explicit_url,
                self.active_port_paths,
                include_default_profiles=self.include_default_profiles,
            )
            for ep in endpoints:
                ws_url = await self._resolve_ws_url(ep)
                if not ws_url:
                    continue
                try:
                    ws = await ws_connect(
                        ws_url,
                        proxy=None,
                        open_timeout=1.5,
                        close_timeout=1.0,
                        max_size=4 * 1024 * 1024,
                    )
                except Exception:
                    continue
                self._ws = ws
                self.endpoint = ws_url
                self._fail_until = 0.0
                self._sessions.clear()
                self._reader_task = asyncio.create_task(self._reader_loop(ws))
                await self._refresh_browser_pid()
                return True
            self._fail_until = time.monotonic() + self.retry_cooldown_s
            return False

    async def _refresh_browser_pid(self) -> None:
        with suppress(Exception):
            res = await self.send("SystemInfo.getProcessInfo", timeout=0.4)
            for info in res.get("processInfo") or []:
                if isinstance(info, dict) and info.get("type") == "browser":
                    pid = info.get("id")
                    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                        self.browser_pid = pid
                        return

    def is_foreground_browser(self, *, foreground_pid: int | None = None) -> bool:
        """True if the active foreground window belongs to this dedicated CDP browser."""
        if self.browser_pid is None:
            return True
        fg = foreground_pid if foreground_pid is not None else _windows_foreground_pid()
        if fg is None or fg <= 0:
            return True
        return fg == self.browser_pid

    async def ensure_browser(self, initial_url: str | None = None, *, background: bool = False) -> bool:
        """Connect to the isolated CDP browser, launching Freefall's profile if closed."""
        async with self._launch_lock:
            self._fail_until = 0.0
            if await self.connect():
                return True
            if not self.auto_launch or self.include_default_profiles:
                return False
            if self.explicit_url and urlsplit(self.explicit_url).scheme.lower() in ("ws", "wss"):
                return False
            exe = self.browser_bin or find_chromium_binary()
            if exe is None:
                return False
            try:
                self.profile_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                return False
            args = [
                str(exe),
                f"--remote-debugging-port={self._port}",
                f"--user-data-dir={self.profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-mode",
            ]
            if (
                isinstance(initial_url, str)
                and initial_url.strip().lower().startswith(("http://", "https://"))
                and link_error(initial_url.strip()) is None
            ):
                args.append(initial_url.strip())
            popen_kwargs: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = (
                    getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                )
                if background:
                    si = subprocess.STARTUPINFO()
                    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                    si.wShowWindow = 7  # SW_SHOWMINNOACTIVE: never steal focus
                    popen_kwargs["startupinfo"] = si
            try:
                proc = subprocess.Popen(args, **popen_kwargs)
            except OSError:
                return False
            self._launch_proc = proc
            if isinstance(proc.pid, int) and proc.pid > 0:
                self.browser_pid = proc.pid
            deadline = time.monotonic() + 3.5
            while time.monotonic() < deadline:
                self._fail_until = 0.0
                if await self.connect():
                    return True
                await asyncio.sleep(0.15)
            return False

    async def bring_to_front(self, target_id: str | None = None) -> bool:
        try:
            tid = target_id
            if not tid:
                page = await self.active_page()
                if not page:
                    return False
                tid = str(page.get("targetId") or "")
            if not tid:
                return False
            sid = await self.attach(tid)
            await self.send("Page.bringToFront", session_id=sid, timeout=0.6)
            return True
        except Exception:
            return False

    async def close(self) -> None:
        reader = self._reader_task
        ws = self._ws
        self._reader_task = None
        self._ws = None
        self._sessions.clear()
        if reader is not None and not reader.done():
            reader.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await reader
        if ws is not None:
            with suppress(Exception):
                await ws.close()
        self._fail_pending(RuntimeError("cdp_unavailable: connection closed"))

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if not self.connected and not await self.connect():
            raise RuntimeError("cdp_unavailable: no Chrome/Edge DevTools endpoint")
        ws = self._ws
        if ws is None:
            raise RuntimeError("cdp_unavailable: no Chrome/Edge DevTools endpoint")
        self._next_id += 1
        msg_id = self._next_id
        payload: dict[str, Any] = {"id": msg_id, "method": method}
        if params:
            payload["params"] = params
        if session_id:
            payload["sessionId"] = session_id
        fut = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = fut
        try:
            await ws.send(json.dumps(payload))
            async with asyncio.timeout(timeout or self.rpc_timeout_s):
                msg = await fut
        except TimeoutError as exc:
            self._pending.pop(msg_id, None)
            raise RuntimeError(f"cdp_unavailable: {method} timed out") from exc
        except RuntimeError:
            self._pending.pop(msg_id, None)
            raise
        except Exception as exc:
            self._pending.pop(msg_id, None)
            await self.close()
            raise RuntimeError(f"cdp_unavailable: connection lost ({type(exc).__name__})") from exc
        if "error" in msg:
            err = msg["error"]
            detail = err.get("message", err) if isinstance(err, dict) else err
            raise RuntimeError(f"cdp_error: {detail}")
        result = msg.get("result")
        return result if isinstance(result, dict) else {}

    async def list_pages(self) -> list[dict[str, Any]]:
        res = await self.send("Target.getTargets")
        infos = res.get("targetInfos") or []
        pages: list[dict[str, Any]] = []
        for t in infos:
            if not isinstance(t, dict) or t.get("type") != "page":
                continue
            url = str(t.get("url") or "")
            if url.startswith(("devtools://", "chrome-extension://")):
                continue
            pages.append(t)
        return pages

    async def active_page(self, url_contains: str = "") -> dict[str, Any] | None:
        pages = await self.list_pages()
        if not pages:
            return None
        if url_contains:
            needle = url_contains.lower()
            for p in pages:
                if needle in str(p.get("url") or "").lower():
                    return p
            return None
        for p in pages:
            url = str(p.get("url") or "").lower()
            if url.startswith(("http://", "https://")):
                return p
        return pages[0]

    async def attach(self, target_id: str) -> str:
        cached = self._sessions.get(target_id)
        if cached:
            return cached
        res = await self.send("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        sid = res.get("sessionId")
        if not isinstance(sid, str) or not sid:
            raise RuntimeError("cdp_error: missing sessionId from Target.attachToTarget")
        self._sessions[target_id] = sid
        return sid

    async def eval_js(self, target_id: str, expression: str, *, await_promise: bool = False) -> Any:
        for attempt in range(2):
            sid = await self.attach(target_id)
            try:
                res = await self.send(
                    "Runtime.evaluate",
                    {
                        "expression": expression,
                        "returnByValue": True,
                        "awaitPromise": await_promise,
                        "userGesture": True,
                    },
                    session_id=sid,
                )
            except RuntimeError as exc:
                if attempt == 0 and "cdp_error:" in str(exc):
                    self._sessions.pop(target_id, None)
                    continue
                raise
            exc_details = res.get("exceptionDetails")
            if exc_details:
                text = exc_details.get("text", "js exception") if isinstance(exc_details, dict) else "js exception"
                raise RuntimeError(f"cdp_error: {text}")
            val = res.get("result")
            return val.get("value") if isinstance(val, dict) else None
        return None

    async def dom_snapshot(self, target_id: str | None = None, limit: int = 25) -> list[dict[str, Any]]:
        try:
            tid = target_id
            if not tid:
                page = await self.active_page()
                if not page:
                    return []
                tid = str(page.get("targetId") or "")
            if not tid:
                return []
            value = await self.eval_js(tid, _dom_snapshot_js(limit))
            return value if isinstance(value, list) else []
        except Exception:
            return []

    async def click_element(self, query: str, *, target_id: str | None = None) -> dict[str, Any]:
        tid = target_id
        if not tid:
            page = await self.active_page()
            if not page:
                raise RuntimeError("cdp_not_found: no active browser page")
            tid = str(page.get("targetId") or "")
        out = await self.eval_js(tid, _click_element_js(query))
        if not isinstance(out, dict) or not out.get("ok"):
            err = out.get("error", "element not found") if isinstance(out, dict) else "element not found"
            raise RuntimeError(f"cdp_not_found: {err}")
        return out

    async def type_text(self, query: str, text: str, *, target_id: str | None = None) -> dict[str, Any]:
        tid = target_id
        if not tid:
            page = await self.active_page()
            if not page:
                raise RuntimeError("cdp_not_found: no active browser page")
            tid = str(page.get("targetId") or "")
        out = await self.eval_js(tid, _type_text_js(query, text))
        if not isinstance(out, dict) or not out.get("ok"):
            err = out.get("error", "editable element not found") if isinstance(out, dict) else "editable element not found"
            raise RuntimeError(f"cdp_not_found: {err}")
        return out

    async def navigate(
        self,
        url: str,
        *,
        target_id: str | None = None,
        ensure: bool = True,
        activate: bool = True,
    ) -> dict[str, Any]:
        clean = url.strip()
        if not clean.lower().startswith(("http://", "https://")) or link_error(clean) is not None:
            raise RuntimeError("bad_command: cdp_navigate accepts safe http(s) URLs only")
        if not self.connected and ensure and self.auto_launch:
            launched = await self.ensure_browser(initial_url=clean, background=not activate)
            if launched:
                want_host = (urlsplit(clean).hostname or "").lower()
                want_path = urlsplit(clean).path.rstrip("/")
                deadline = time.monotonic() + 0.8
                page = None
                while time.monotonic() < deadline:
                    with suppress(Exception):
                        page = await self.active_page()
                    if page is not None:
                        cur = str(page.get("url") or "")
                        cur_parts = urlsplit(cur)
                        if cur.startswith(clean) or (
                            want_host
                            and (cur_parts.hostname or "").lower() == want_host
                            and cur_parts.path.rstrip("/") == want_path
                        ):
                            tid = str(page.get("targetId") or "")
                            if activate:
                                await self.bring_to_front(tid)
                            return {"ok": True, "url": clean, "targetId": tid, "launched": True}
                    await asyncio.sleep(0.1)
                if page is not None:
                    tid = str(page.get("targetId") or "")
                    sid = await self.attach(tid)
                    await self.send("Page.navigate", {"url": clean}, session_id=sid)
                    if activate:
                        await self.bring_to_front(tid)
                    return {"ok": True, "url": clean, "targetId": tid, "launched": True}
        tid = target_id
        if not tid:
            page = await self.active_page()
            if page is None:
                res = await self.send("Target.createTarget", {"url": clean})
                new_tid = res.get("targetId")
                if activate and isinstance(new_tid, str) and new_tid:
                    await self.bring_to_front(new_tid)
                return {"ok": True, "url": clean, "targetId": new_tid}
            tid = str(page.get("targetId") or "")
        sid = await self.attach(tid)
        await self.send("Page.navigate", {"url": clean}, session_id=sid)
        if activate:
            await self.bring_to_front(tid)
        return {"ok": True, "url": clean, "targetId": tid}

    async def close_page(self, target_id: str) -> bool:
        """Close one CDP browser tab by targetId (safe: never quits the whole browser)."""
        if not target_id:
            return False
        res = await self.send("Target.closeTarget", {"targetId": target_id}, timeout=1.0)
        self._sessions.pop(target_id, None)
        return bool(res.get("success", True))

    async def skip_youtube_ads(self) -> dict[str, Any] | None:
        pages = await self.list_pages()
        for p in pages:
            url = str(p.get("url") or "")
            low = url.lower()
            if not any(pat in low for pat in _YOUTUBE_AD_URLS):
                continue
            tid = str(p.get("targetId") or "")
            if not tid:
                continue
            try:
                out = await self.eval_js(tid, YOUTUBE_AD_SKIP_JS)
            except Exception:
                continue
            if isinstance(out, dict) and out.get("action"):
                return {**out, "target_id": tid, "url": url[:200]}
        return None


class YouTubeAdSkipWatcher:
    """Zero-token background task that skips YouTube ads via CDP when allowed."""

    def __init__(
        self,
        bridge: CdpBridge,
        *,
        can_act: Callable[[], bool],
        active_interval_s: float = 1.5,
        idle_interval_s: float = 5.0,
        on_skip: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.bridge = bridge
        self.can_act = can_act
        self.active_interval_s = max(0.05, float(active_interval_s))
        self.idle_interval_s = max(0.05, float(idle_interval_s))
        self.on_skip = on_skip
        self.ads_skipped = 0
        self._task: asyncio.Task | None = None
        self._stopped = False

    def start(self) -> asyncio.Task:
        if self._task is None or self._task.done():
            self._stopped = False
            self._task = asyncio.create_task(self._run())
        return self._task

    async def stop(self) -> None:
        self._stopped = True
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task

    async def _run(self) -> None:
        while not self._stopped:
            try:
                if self.can_act() and (self.bridge.connected or await self.bridge.connect()):
                    info = await self.bridge.skip_youtube_ads()
                    if info:
                        self.ads_skipped += 1
                        if self.on_skip is not None:
                            with suppress(Exception):
                                self.on_skip(info)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            delay = self.active_interval_s if (self.bridge.connected and self.can_act()) else self.idle_interval_s
            await asyncio.sleep(delay)
