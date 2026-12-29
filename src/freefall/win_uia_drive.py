"""Windows foreground UIA ElementStore for local `freefall run --live` Drive mode.

Spawns the installed Rust `freefall-windows.exe --uia-helper` out-of-process
(supervised by Win32 KillOnCloseJob) and queries the active foreground app's
accessibility tree (with `IsOffscreen` filtering and password stripping).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from .elements import ElementStore, ElementTable, parse_table

_CREATE_NO_WINDOW = 0x08000000


def find_windows_helper_exe() -> Path | None:
    """Locate `freefall-windows.exe` in the Cosmic install, repo target, or PATH."""
    candidates: list[Path] = []
    env_bin = os.environ.get("FREEFALL_WINDOWS_EXE", "").strip()
    if env_bin:
        candidates.append(Path(env_bin))
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        candidates.append(Path(local_app) / "Programs" / "Cosmic" / "freefall-windows.exe")
        candidates.append(Path(local_app) / "Programs" / "Freefall" / "freefall-windows.exe")
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / "clients" / "target" / "release" / "freefall-windows.exe"
        if cand.is_file():
            candidates.append(cand)
            break
    cargo_dir = os.environ.get("CARGO_TARGET_DIR", "").strip()
    if cargo_dir:
        candidates.append(Path(cargo_dir) / "release" / "freefall-windows.exe")
    candidates.append(Path(r"C:\ft\release\freefall-windows.exe"))
    for p in candidates:
        if p.is_file():
            return p
    return None


class WindowsDriveElementStore(ElementStore):
    """On-demand foreground UIA table reader for Windows Drive CLI runs."""

    def __init__(self, display_region: tuple[float, float, float, float], exe: Path | None = None) -> None:
        super().__init__()
        self._region = [float(v) for v in display_region]
        self._exe = exe or find_windows_helper_exe()
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()
        self._counter = 0
        self._closed = False
        self._last_seq = -1

    @property
    def available(self) -> bool:
        return sys.platform == "win32" and self._exe is not None and self._exe.is_file()

    def _ensure_proc(self) -> subprocess.Popen[str] | None:
        if self._closed or not self.available:
            return None
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        try:
            self._proc = subprocess.Popen(
                [str(self._exe), "--uia-helper"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=_CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            return self._proc
        except Exception:
            self._proc = None
            return None

    def _query_sync(self, seq: int, width: int, height: int) -> ElementTable | None:
        with self._lock:
            proc = self._ensure_proc()
            if proc is None or proc.stdin is None or proc.stdout is None:
                return self.for_frame(width, height)
            req = {
                "op": "snapshot_foreground",
                "region": self._region,
                "frame": [int(width), int(height)],
            }
            try:
                proc.stdin.write(json.dumps(req) + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
                if not line:
                    self._restart_locked()
                    return self.for_frame(width, height)
                resp = json.loads(line)
            except Exception:
                self._restart_locked()
                return self.for_frame(width, height)
            if resp.get("status") != "elements":
                return self.for_frame(width, height)
            els = resp.get("elements") or []
            if not els:
                return None
            self._counter += 1
            payload = {
                "table": f"wdrive_{self._counter}",
                "frame_seq": int(seq),
                "frame": [int(width), int(height)],
                "elements": els,
                "truncated": bool(resp.get("truncated", False)),
            }
            try:
                table = parse_table(payload)
            except Exception:
                return None
            self.latest = table
            self.received += 1
            self._last_seq = int(seq)
            return table

    def _restart_locked(self) -> None:
        if self._proc is not None:
            try:
                self._proc.kill()
                self._proc.wait(timeout=1.0)
            except Exception:
                pass
            self._proc = None

    async def wait_for(self, seq: int, width: int, height: int, timeout: float = 0.65) -> ElementTable | None:
        if not self.available:
            return None
        cur = self.latest
        if cur is not None and cur.frame_seq >= seq and cur.fits(width, height) and (time.monotonic() - cur.t) < 0.25:
            return cur
        try:
            async with asyncio.timeout(max(0.25, min(timeout, 0.85))):
                return await asyncio.to_thread(self._query_sync, seq, width, height)
        except TimeoutError:
            return self.for_frame(width, height)

    def close(self) -> None:
        self._closed = True
        with self._lock:
            if self._proc is not None:
                try:
                    if self._proc.stdin:
                        self._proc.stdin.write('{"op":"shutdown"}\n')
                        self._proc.stdin.flush()
                except Exception:
                    pass
                self._restart_locked()
