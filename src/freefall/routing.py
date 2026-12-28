"""Smart browser/CDP routing and safe explicit-close intent helpers.

Zero external dependencies, zero LLM tokens, strictly local.
- Never sends window titles or exe names over the wire or to run logs.
- Prevents double-browser launches (personal Chrome + isolated CDP Chrome).
- Allows explicit user-requested closes when `confirmations` is off AND no
  unsaved-work indicator is visible AND the target window actually matches.
"""

from __future__ import annotations

import ctypes
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .instant import is_browser

# Explicit user wording that opts into the isolated CDP browser even in Drive mode.
_EXPLICIT_CDP = re.compile(
    r"\b(?:cdp|isolated(?:\s+browser)?|devtools|ad[\s-]?free|skip\s+ads?|freefall\s+browser)\b|"
    r"(?:आइसोलेटेड\s+ब्राउज़र|सीडीपी|ऐड\s*फ्री|बिना\s+ऐड)",
    re.I,
)

# Explicit user wording that requests closing/quitting a tab, window, or app.
_CLOSE_VERB = re.compile(
    r"\b(?:close|quit|exit|shut\s*down|band\s+kar(?:o|\s+do|\s+de|\s+dena)?|bnd\s+kar(?:o|\s+do)?|hata\s*do)\b|"
    r"(?:बंद\s*कर(?:ो|ना|\s*दो|\s*दे|\s*देना)?|बन्द\s*कर(?:ो|ना|\s*दो|\s*दे)?|हटा\s*दो|क्विट)",
    re.I,
)

# Reject negated or conditional close phrases ("don't close", "mat band karo").
_CLOSE_NEGATION = re.compile(
    r"\b(?:don'?t|do\s+not|never|mat|nahi|nahin|without|if|before|after)\b|(?:मत|नहीं|बिना)",
    re.I,
)

# Never treat destructive system/account words as a safe app-close request.
_CLOSE_DANGEROUS = re.compile(
    r"\b(?:delete|remove|uninstall|format|shutdown\s+(?:pc|computer|laptop|system|windows)|"
    r"restart|reboot|log\s*out|sign\s*out|lock|account|subscription|order|plan|membership|tabhi)\b|"
    r"(?:डिलीट|अनइंस्टॉल|लॉगआउट|अकाउंट|सिस्टम\s+बंद|लैपटॉप\s+बंद|कंप्यूटर\s+बंद)",
    re.I,
)

_TAB_WORD = re.compile(r"\b(?:tab|tabs)\b|टैब", re.I)
_WINDOW_WORD = re.compile(r"\b(?:window|app|application|this|it|current|ye|yeh|ise|isko)\b|विंडो|ऐप|एप|इसे|इसको|ये|यह", re.I)

# Unsaved-work markers in window titles or AX dialog text.
_UNSAVED_TITLE = re.compile(r"(?:^\s*[*•●]|\s[*•●]\s|[*•●]\s*$|\bunsaved\b|\bnot\s+saved\b|\bsave\s+changes\b|\bmodified\b)", re.I)
_EDITOR_EXES = frozenset(
    {
        "notepad",
        "winword",
        "excel",
        "powerpnt",
        "mspaint",
        "paint",
        "wordpad",
        "code",
        "devenv",
        "pycharm64",
        "sublime_text",
        "notepad++",
        "blender",
        "gimp",
        "photoshop",
        "obsidian",
    }
)
_UNTITLED_RE = re.compile(r"\buntitled\b", re.I)

# Map friendly names (English / Hinglish / Hindi) to Windows process stems or browser title tokens.
_APP_ALIASES: dict[str, tuple[str, ...]] = {
    "chrome": ("chrome", "google chrome"),
    "google chrome": ("chrome", "google chrome"),
    "क्रोम": ("chrome", "google chrome"),
    "edge": ("msedge", "microsoft edge"),
    "microsoft edge": ("msedge", "microsoft edge"),
    "msedge": ("msedge",),
    "एज": ("msedge",),
    "firefox": ("firefox",),
    "brave": ("brave",),
    "browser": ("chrome", "msedge", "firefox", "brave", "opera", "vivaldi", "arc"),
    "ब्राउज़र": ("chrome", "msedge", "firefox", "brave", "opera", "vivaldi", "arc"),
    "notepad": ("notepad",),
    "नोटपैड": ("notepad",),
    "paint": ("mspaint", "paint"),
    "mspaint": ("mspaint", "paint"),
    "पेंट": ("mspaint", "paint"),
    "calculator": ("calculatorapp", "calc"),
    "calc": ("calculatorapp", "calc"),
    "कैलकुलेटर": ("calculatorapp", "calc"),
    "explorer": ("explorer",),
    "file explorer": ("explorer",),
    "terminal": ("windowsterminal", "wt", "powershell", "pwsh", "cmd"),
    "powershell": ("powershell", "pwsh", "windowsterminal"),
    "cmd": ("cmd", "windowsterminal"),
    "टर्मिनल": ("windowsterminal", "wt", "powershell", "pwsh", "cmd"),
    "vscode": ("code",),
    "vs code": ("code",),
    "visual studio code": ("code",),
    "word": ("winword",),
    "excel": ("excel",),
    "powerpoint": ("powerpnt",),
    "spotify": ("spotify",),
    "स्पॉटिफाई": ("spotify",),
    "whatsapp": ("whatsapp",),
    "व्हाट्सएप": ("whatsapp",),
    "telegram": ("telegram",),
    "टेलीग्राम": ("telegram",),
    "discord": ("discord",),
    "vlc": ("vlc",),
    "settings": ("systemsettings",),
    "सेटिंग्स": ("systemsettings",),
    "task manager": ("taskmgr",),
    "taskmgr": ("taskmgr",),
    "snipping tool": ("snippingtool",),
    "camera": ("windowscamera",),
    "zoom": ("zoom",),
    "obs": ("obs64", "obs"),
}

_SITE_TITLE_TOKENS: dict[str, str] = {
    "youtube": "youtube",
    "yt": "youtube",
    "यूट्यूब": "youtube",
    "chatgpt": "chatgpt",
    "चैटजीपीटी": "chatgpt",
    "gmail": "gmail",
    "जीमेल": "gmail",
    "github": "github",
    "गिटहब": "github",
    "google": "google",
    "गूगल": "google",
    "gemini": "gemini",
    "जेमिनी": "gemini",
    "netflix": "netflix",
    "amazon": "amazon",
    "flipkart": "flipkart",
    "whatsapp web": "whatsapp",
}

_CLOSE_NOISE = re.compile(
    r"\b(?:please|hey|freefall|skydive|panda|the|this|that|current|active|app|application|window|tab|"
    r"close|quit|exit|shut\s*down|band|bnd|karo|kar|do|de|dena|hata|ko|se|mera|meri|mere|my|ek|ye|yeh|ise|isko)\b|"
    r"(?:कृपया|प्लीज|अरे|पांडा|पंडा|बंद|बन्द|करो|करना|कर|दो|दे|देना|हटा|क्विट|ऐप|एप|विंडो|टैब|को|मेरा|मेरी|मेरे|ये|यह|इसे|इसको)",
    re.I,
)


@dataclass(frozen=True)
class ForegroundInfo:
    pid: int
    exe: str  # lowercased exe stem without ".exe", e.g. "chrome", "notepad"
    title: str  # window title (local only — NEVER sent over wire or logged)


def read_local_foreground() -> ForegroundInfo | None:
    """Read active foreground `(pid, exe_stem, window_title)` on Windows locally."""
    if sys.platform != "win32":
        return None
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        pid_val = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
        pid = int(pid_val.value)
        if pid <= 0:
            return None
        title = ""
        length = user32.GetWindowTextLengthW(hwnd)
        if 0 < length <= 512:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
        exe = ""
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if handle:
            try:
                path_len = ctypes.c_ulong(1024)
                pbuf = ctypes.create_unicode_buffer(1024)
                if kernel32.QueryFullProcessImageNameW(handle, 0, pbuf, ctypes.byref(path_len)):
                    exe = Path(pbuf.value).stem.lower()
            finally:
                kernel32.CloseHandle(handle)
        return ForegroundInfo(pid=pid, exe=exe, title=title)
    except Exception:
        return None


def explicit_cdp_requested(text: str) -> bool:
    return bool(_EXPLICIT_CDP.search(text or ""))


def should_use_cdp(
    cdp: Any,
    text: str,
    *,
    mode: str = "drive",
    frontmost_app: str | None = None,
    foreground_pid: int | None = None,
    prefer_personal: bool = False,
    personal_browser_warmed: bool = False,
    is_url: bool = True,
) -> bool:
    """Decide whether a URL action should route to isolated CDP vs default browser.

    Prevents spawning a second CDP Chrome window alongside the user's normal Chrome:
    - Never use CDP for non-URL apps, explicit personal Chrome requests, or right
      after opening regular Chrome/Edge.
    - When CDP is ALREADY connected: use it unless the user is actively sitting
      inside their personal browser window (different PID) and didn't ask for CDP.
    - When CDP is NOT connected: auto-launch ONLY in `background` mode (silent web
      control) or when the user explicitly requests CDP/isolated/ad-free browsing.
    """
    if cdp is None or not is_url or prefer_personal or personal_browser_warmed:
        return False
    explicit = explicit_cdp_requested(text)
    connected = bool(getattr(cdp, "connected", False))
    if connected:
        if explicit or mode == "background":
            return True
        if is_browser(frontmost_app):
            fg_ok = getattr(cdp, "is_foreground_browser", None)
            if callable(fg_ok):
                try:
                    ok = fg_ok(foreground_pid=foreground_pid) if foreground_pid is not None else fg_ok()
                except TypeError:
                    ok = fg_ok()
                if not ok:
                    return False
        return True
    if not bool(getattr(cdp, "auto_launch", False)):
        return False
    if bool(getattr(cdp, "include_default_profiles", False)):
        return False
    return explicit or mode == "background"


@dataclass(frozen=True)
class CloseRequest:
    kind: str  # "tab" | "window" | "app" | "site"
    target: str = ""  # normalized alias or site key when named


def classify_close_request(text: str) -> CloseRequest | None:
    """Classify an explicit, safe user request to close a tab, window, site, or app."""
    if not isinstance(text, str):
        return None
    clean = " ".join(text.strip().split())
    if not clean or len(clean) > 200:
        return None
    if _CLOSE_NEGATION.search(clean) or _CLOSE_DANGEROUS.search(clean):
        return None
    if not _CLOSE_VERB.search(clean):
        return None
    if _TAB_WORD.search(clean):
        return CloseRequest("tab")
    low = clean.lower()
    # Check multi-word sites and aliases first so "whatsapp web" beats "whatsapp".
    for site in sorted(_SITE_TITLE_TOKENS, key=len, reverse=True):
        if site in low:
            return CloseRequest("site", site)
    for alias in sorted(_APP_ALIASES, key=len, reverse=True):
        if re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", low, re.I):
            return CloseRequest("app", alias)
    # Check if there is any unrecognized app name left after stripping close noise.
    rem = _CLOSE_NOISE.sub(" ", clean)
    rem = re.sub(r"[,.;:!?]+", " ", rem)
    rem = " ".join(rem.split())
    if rem:
        if len(rem.split()) <= 3:
            return CloseRequest("app", rem.lower())
        return None
    if _WINDOW_WORD.search(clean) or len(clean.split()) <= 4:
        return CloseRequest("window")
    return None


def has_unsaved_indicator(exe: str | None, title: str | None, dialog_texts: list[str] | None = None) -> bool:
    """True when the target window title or dialog suggests unsaved changes."""
    exe_norm = (exe or "").strip().lower().removesuffix(".exe")
    t = (title or "").strip()
    if t and _UNSAVED_TITLE.search(t):
        return True
    if t and exe_norm in _EDITOR_EXES and _UNTITLED_RE.search(t):
        return True
    for d in dialog_texts or ():
        if d and _UNSAVED_TITLE.search(d):
            return True
    return False


def close_target_matches(req: CloseRequest, exe: str | None, title: str | None) -> bool:
    """True when `req` safely refers to the currently foreground `(exe, title)`."""
    exe_norm = (exe or "").strip().lower().removesuffix(".exe")
    title_low = (title or "").lower()
    if req.kind == "tab":
        return is_browser(exe_norm)
    if req.kind == "window":
        # Protect Freefall itself from accidental self-closing via generic "band karo".
        return bool(exe_norm) and "freefall" not in exe_norm
    if req.kind == "site":
        tok = _SITE_TITLE_TOKENS.get(req.target, req.target)
        return is_browser(exe_norm) and tok in title_low
    if req.kind == "app":
        if not exe_norm:
            return False
        aliases = _APP_ALIASES.get(req.target)
        if aliases:
            return exe_norm in aliases or any(a == exe_norm for a in aliases)
        target_clean = req.target.strip().lower().removesuffix(".exe")
        return bool(target_clean) and (target_clean == exe_norm or target_clean in title_low)
    return False


def is_safe_explicit_close(
    task_text: str,
    keys: set[str],
    *,
    exe: str | None = None,
    title: str | None = None,
    dialog_texts: list[str] | None = None,
) -> tuple[bool, str]:
    """Check whether a close key combo matches an explicit safe user close request.

    Never bypasses logout combos (`ctrl+shift+q`) or windows with unsaved work.
    """
    if "shift" in keys and "q" in keys:
        return False, "logout shortcut always confirms"
    req = classify_close_request(task_text)
    if req is None:
        return False, ""
    # Do not let a tab close request (`ctrl+w`) silently quit an app (`alt+f4`).
    if req.kind == "tab" and keys not in ({"control", "w"}, {"control", "f4"}, {"cmd", "w"}):
        return False, "not a tab close shortcut"
    if has_unsaved_indicator(exe, title, dialog_texts):
        return False, "unsaved work indicator detected"
    if req.kind in ("app", "site", "tab", "window") and exe:
        if not close_target_matches(req, exe, title):
            return False, "foreground window does not match requested close target"
    elif req.kind in ("app", "site"):
        return False, "foreground app unknown"
    return True, f"explicit user close ({req.kind}: {req.target or 'current'})"
