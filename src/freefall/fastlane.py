"""Direct read-only System & API fast-lane tools (0 vision tokens).

Answers common status checks directly via local OS APIs or official read-only
HTTP endpoints instead of burning 5-10 GUI/vision turns. Always redacts any
secret/token material before returning text to the UI.
"""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .redact import redact
from .user_profile import UserProfile

OPENROUTER_KEY_URL = "https://openrouter.ai/api/v1/key"
OPENROUTER_CREDITS_URL = "https://openrouter.ai/api/v1/credits"
OPENROUTER_ACTIVITY_URL = "https://openrouter.ai/activity"

_OR_KEYWORD = re.compile(r"\bopen\s*router\b", re.I)
_OR_ACTION = re.compile(
    r"\b(?:usage|credit|credits|balance|limit|quota|model|models|kitna|use\s+hua|activity|dashboard|check|spend|spent)\b",
    re.I,
)
_SYS_STATUS = re.compile(
    r"\b(?:battery\s+(?:status|level|percent|percentage|kitni|health)|"
    r"ram\s+(?:usage|status|kitni)|"
    r"cpu\s+(?:usage|status|load)|"
    r"disk\s+(?:space|usage|status)|"
    r"storage\s+(?:status|kitna|bacha)|"
    r"system\s+(?:status|info|health)|"
    r"pc\s+(?:status|health))\b",
    re.I,
)
_CLIPBOARD_READ = re.compile(
    r"\b(?:what(?:'s|\s+is)\s+in\s+my\s+clipboard|"
    r"read\s+(?:my\s+)?clipboard|"
    r"show\s+(?:my\s+)?clipboard|"
    r"clipboard\s+(?:dikhao|batao|mein\s+kya|me\s+kya|check|read))\b",
    re.I,
)
_PROFILE_REMEMBER = re.compile(
    r"^(?:please\s+)?(?:remember\s+(?:that|this|my)\s+|save\s+(?:my\s+)?preference\s+|"
    r"yaad\s+rakhna\s+(?:ki\s+)?|mera\s+naam\s+.+\s+hai\b|my\s+name\s+is\s+.+)",
    re.I,
)
_PROFILE_SHOW = re.compile(
    r"\b(?:what\s+do\s+you\s+remember\s+about\s+me|"
    r"mere\s+baare\s+mein\s+kya\s+yaad\s+hai|"
    r"who\s+am\s+i|main\s+kaun\s+hoon|main\s+kaun\s+hu|"
    r"my\s+profile|meri\s+preferences\s+dikhao)\b",
    re.I,
)
_PROFILE_FORGET = re.compile(
    r"^(?:please\s+)?(?:forget\s+(?:that|this|my)\s+|bhool\s+jao\s+)(?P<val>.+)$",
    re.I,
)
_VOL_UP = re.compile(
    r"^(?:please\s+)?(?:(?:volume|sound|audio|awaaz|awaz)\s+(?:up|badhao|badha\s+do|tez\s+karo|zyada|high|louder)|increase\s+(?:the\s+)?volume|louder|turn\s+(?:it\s+|the\s+volume\s+)?up)[.!?]*$",
    re.I,
)
_VOL_DOWN = re.compile(
    r"^(?:please\s+)?(?:(?:volume|sound|audio|awaaz|awaz)\s+(?:down|kam\s+karo|kam\s+kar\s+do|ghatao|low|quieter)|decrease\s+(?:the\s+)?volume|quieter|turn\s+(?:it\s+|the\s+volume\s+)?down)[.!?]*$",
    re.I,
)
_VOL_MUTE = re.compile(
    r"^(?:please\s+)?(?:mute|unmute|(?:volume|sound|audio|awaaz|awaz)\s+(?:mute|unmute|band\s+karo|chalu\s+karo))[.!?]*$",
    re.I,
)
_MEDIA_TOGGLE = re.compile(
    r"^(?:please\s+)?(?:pause|resume|play\s*/?\s*pause|(?:pause|resume|play|stop)\s+(?:the\s+)?(?:music|song|video|audio|track)|(?:gaana|song|video|music)\s+(?:roko|ruk\s+jao|pause\s+karo|chalao|resume\s+karo))[.!?]*$",
    re.I,
)
_MEDIA_NEXT = re.compile(
    r"^(?:please\s+)?(?:next\s+(?:song|track|video)|(?:agla|next)\s+(?:gaana|song|track))[.!?]*$",
    re.I,
)
_MEDIA_PREV = re.compile(
    r"^(?:please\s+)?(?:(?:prev|previous)\s+(?:song|track|video)|(?:pichla|pichhla)\s+(?:gaana|song|track))[.!?]*$",
    re.I,
)
_VK_CODES: dict[str, int] = {
    "volume_up": 0xAF,
    "volume_down": 0xAE,
    "volume_mute": 0xAD,
    "media_toggle": 0xB3,
    "media_next": 0xB0,
    "media_prev": 0xB1,
}


@dataclass(frozen=True)
class FastLaneIntent:
    kind: str  # "openrouter_usage" | "system_status" | "clipboard_read"
    query: str = ""


def match_fastlane(text: str) -> FastLaneIntent | None:
    """Return a matching safe read-only fast-lane intent, or None."""
    if not isinstance(text, str):
        return None
    clean = " ".join(text.strip().split())
    if not clean or len(clean) > 300:
        return None
    if _PROFILE_SHOW.search(clean):
        return FastLaneIntent("profile_show", clean)
    m_forget = _PROFILE_FORGET.match(clean)
    if m_forget:
        return FastLaneIntent("profile_forget", m_forget.group("val").strip(" .!?"))
    if _PROFILE_REMEMBER.search(clean):
        val = re.sub(
            r"^(?:please\s+)?(?:remember\s+(?:that|this|my)\s+|save\s+(?:my\s+)?preference\s+|yaad\s+rakhna\s+(?:ki\s+)?)",
            "",
            clean,
            flags=re.I,
        ).strip()
        if clean.lower().startswith("remember my "):
            val = "my " + val
        return FastLaneIntent("profile_remember", val)
    if _OR_KEYWORD.search(clean) and _OR_ACTION.search(clean):
        return FastLaneIntent("openrouter_usage", clean)
    if _CLIPBOARD_READ.search(clean):
        return FastLaneIntent("clipboard_read", clean)
    if _SYS_STATUS.search(clean):
        return FastLaneIntent("system_status", clean)
    if _VOL_UP.match(clean):
        return FastLaneIntent("volume_up", clean)
    if _VOL_DOWN.match(clean):
        return FastLaneIntent("volume_down", clean)
    if _VOL_MUTE.match(clean):
        return FastLaneIntent("volume_mute", clean)
    if _MEDIA_TOGGLE.match(clean):
        return FastLaneIntent("media_toggle", clean)
    if _MEDIA_NEXT.match(clean):
        return FastLaneIntent("media_next", clean)
    if _MEDIA_PREV.match(clean):
        return FastLaneIntent("media_prev", clean)
    return None


def _fmt_usd(val: Any) -> str:
    try:
        return f"${float(val):.4f}"
    except (TypeError, ValueError):
        return "n/a"


async def _fetch_openrouter_usage(cfg: Any) -> str:
    api_key = cfg.api_key("openrouter") if hasattr(cfg, "api_key") else None
    if not api_key:
        return (
            "OpenRouter API key is not set (`OPENROUTER_API_KEY`). "
            f"Add it to check usage directly, or open {OPENROUTER_ACTIVITY_URL}."
        )
    headers = {"Authorization": f"Bearer {api_key}"}
    key_data: dict[str, Any] = {}
    credits_data: dict[str, Any] = {}
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            resp = await client.get(OPENROUTER_KEY_URL, headers=headers)
            if resp.status_code == 200:
                payload = resp.json()
                if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
                    key_data = payload["data"]
            else:
                return redact(
                    f"Could not read OpenRouter usage (HTTP {resp.status_code}). "
                    f"Dashboard: {OPENROUTER_ACTIVITY_URL}"
                )
            try:
                cr = await client.get(OPENROUTER_CREDITS_URL, headers=headers)
                if cr.status_code == 200:
                    cp = cr.json()
                    if isinstance(cp, dict) and isinstance(cp.get("data"), dict):
                        credits_data = cp["data"]
            except Exception:
                credits_data = {}
    except Exception as exc:
        return redact(f"OpenRouter usage check failed: {type(exc).__name__}. Dashboard: {OPENROUTER_ACTIVITY_URL}")

    lines = ["**OpenRouter usage** (0 vision tokens)"]
    if "usage" in key_data:
        lines.append(f"- Total key usage: `{_fmt_usd(key_data.get('usage'))}`")
    daily = key_data.get("usage_daily")
    weekly = key_data.get("usage_weekly")
    monthly = key_data.get("usage_monthly")
    if daily is not None or weekly is not None or monthly is not None:
        parts = []
        if daily is not None:
            parts.append(f"day `{_fmt_usd(daily)}`")
        if weekly is not None:
            parts.append(f"week `{_fmt_usd(weekly)}`")
        if monthly is not None:
            parts.append(f"month `{_fmt_usd(monthly)}`")
        lines.append("- Window: " + " · ".join(parts))

    limit = key_data.get("limit")
    remaining = key_data.get("limit_remaining")
    if limit is not None or remaining is not None:
        lim_s = _fmt_usd(limit) if limit is not None else "unlimited"
        rem_s = _fmt_usd(remaining) if remaining is not None else "n/a"
        lines.append(f"- Key limit: `{lim_s}` · remaining: `{rem_s}`")
    if key_data.get("is_free_tier") is True:
        lines.append("- Tier: `free`")

    total_credits = credits_data.get("total_credits")
    total_usage = credits_data.get("total_usage")
    if total_credits is not None and total_usage is not None:
        try:
            bal = float(total_credits) - float(total_usage)
            lines.append(f"- Account credits: `{_fmt_usd(bal)}` left (`{_fmt_usd(total_usage)}` / `{_fmt_usd(total_credits)}`)")
        except (TypeError, ValueError):
            pass

    provider = getattr(cfg, "provider", "") or "n/a"
    decider = getattr(cfg, "decider", "") or "n/a"
    stt = getattr(cfg, "stt", "") or "n/a"
    lines.append(f"- Active models: planner `{provider}` · decider `{decider}` · stt `{stt}`")
    lines.append(f"- Per-model breakdown: {OPENROUTER_ACTIVITY_URL}")
    return redact("\n".join(lines))


def _windows_ram_and_battery() -> tuple[str | None, str | None]:
    if sys.platform != "win32":
        return None, None
    ram_line: str | None = None
    bat_line: str | None = None
    try:
        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = _MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            total_gb = stat.ullTotalPhys / (1024**3)
            used_gb = (stat.ullTotalPhys - stat.ullAvailPhys) / (1024**3)
            ram_line = f"- RAM: `{used_gb:.1f} / {total_gb:.1f} GB` ({stat.dwMemoryLoad}%)"
    except Exception:
        ram_line = None

    try:
        class _SYSTEM_POWER_STATUS(ctypes.Structure):
            _fields_ = [
                ("ACLineStatus", ctypes.c_ubyte),
                ("BatteryFlag", ctypes.c_ubyte),
                ("BatteryLifePercent", ctypes.c_ubyte),
                ("SystemStatusFlag", ctypes.c_ubyte),
                ("BatteryLifeTime", ctypes.c_ulong),
                ("BatteryFullLifeTime", ctypes.c_ulong),
            ]

        pwr = _SYSTEM_POWER_STATUS()
        if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(pwr)):
            if pwr.BatteryLifePercent <= 100:
                ac = "charging" if pwr.ACLineStatus == 1 else "on battery"
                bat_line = f"- Battery: `{pwr.BatteryLifePercent}%` ({ac})"
            elif pwr.ACLineStatus == 1:
                bat_line = "- Power: `AC plugged in`"
    except Exception:
        bat_line = None
    return ram_line, bat_line


def _system_status() -> str:
    lines = ["**System status** (0 tokens)"]
    ram_line, bat_line = _windows_ram_and_battery()
    if bat_line:
        lines.append(bat_line)
    if ram_line:
        lines.append(ram_line)
    try:
        du = shutil.disk_usage(Path.home())
        free_gb = du.free / (1024**3)
        total_gb = du.total / (1024**3)
        lines.append(f"- Disk free: `{free_gb:.1f} / {total_gb:.1f} GB`")
    except OSError:
        pass
    cpus = os.cpu_count()
    if cpus:
        lines.append(f"- CPU threads: `{cpus}`")
    return "\n".join(lines)


def _read_windows_clipboard() -> str | None:
    if sys.platform != "win32":
        return None
    cf_unicode_text = 13
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.GetClipboardData.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    if not user32.OpenClipboard(None):
        return None
    try:
        handle = user32.GetClipboardData(cf_unicode_text)
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def _clipboard_summary() -> str:
    text = _read_windows_clipboard()
    if text is None:
        return "Could not read the clipboard right now."
    cleaned = text.strip()
    if not cleaned:
        return "Clipboard is empty."
    if redact(cleaned) != cleaned:
        return "Clipboard contains a sensitive token/key (redacted for safety)."
    preview = cleaned[:400]
    suffix = "…" if len(cleaned) > 400 else ""
    return f"**Clipboard** ({len(cleaned)} chars):\n`{preview}{suffix}`"


def _press_windows_vk(kind: str) -> str:
    if sys.platform != "win32":
        return f"Media key `{kind}` is only supported on Windows."
    vk = _VK_CODES.get(kind)
    if vk is None:
        return f"Unknown media key: {kind}"
    # Double-tap volume keys for a perceptible +/-4% step; single-tap for mute/media.
    taps = 2 if kind in ("volume_up", "volume_down") else 1
    keyeventf_keyup = 0x0002
    user32 = ctypes.windll.user32
    for _ in range(taps):
        user32.keybd_event(vk, 0, 0, 0)
        user32.keybd_event(vk, 0, keyeventf_keyup, 0)
    labels = {
        "volume_up": "Volume increased",
        "volume_down": "Volume decreased",
        "volume_mute": "Audio mute toggled",
        "media_toggle": "Playback play/pause toggled",
        "media_next": "Skipped to next track",
        "media_prev": "Returned to previous track",
    }
    return f"{labels.get(kind, kind)} (0 AI tokens, local fast-lane)."


async def execute_fastlane(intent: FastLaneIntent, cfg: Any) -> str:
    """Execute a matched local fast-lane intent with zero vision/AI tokens."""
    if intent.kind in _VK_CODES:
        return _press_windows_vk(intent.kind)
    if intent.kind == "openrouter_usage":
        return await _fetch_openrouter_usage(cfg)
    if intent.kind == "system_status":
        return _system_status()
    if intent.kind == "clipboard_read":
        return _clipboard_summary()
    if intent.kind == "profile_show":
        return UserProfile.in_data_dir(getattr(cfg, "data_dir", None)).summary_markdown()
    if intent.kind == "profile_remember":
        try:
            msg = UserProfile.in_data_dir(getattr(cfg, "data_dir", None)).remember(intent.query)
            return f"{msg} (0 vision tokens)"
        except ValueError as exc:
            return str(exc)
    if intent.kind == "profile_forget":
        removed = UserProfile.in_data_dir(getattr(cfg, "data_dir", None)).forget(intent.query)
        return (
            f"Forgot {removed} matching item(s) from your profile."
            if removed
            else f"No saved profile item matched `{intent.query}`."
        )
    return f"Unsupported fast-lane intent: {intent.kind}"
