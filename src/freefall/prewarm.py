"""Pre-Warming ("Talk-While-Acting"): zero-token speculative app/URL pre-launch.

Matches safe, allowlisted destinations from early/partial transcripts (local
STT) or right before Turn 1 calls the planner (cloud STT like Gemini, or typed
requests). Never pre-warms destructive, negated, sensitive, or informational
requests; deduplicates against the frontmost app and open CDP tabs so nothing
is opened twice.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote_plus

from .audio.utterance import is_stop
from .decide.local import readings
from .redact import redact
from .safety.gate import SENSITIVE_FIELD


@dataclass(frozen=True)
class PreWarmTarget:
    kind: str  # "url" | "app"
    target: str
    label: str
    domain: str = ""
    app_names: tuple[str, ...] = ()
    stage: int = 1
    prefer_personal_browser: bool = False
    has_trailing_clause: bool = False


_ASR_HESITATION_RE = re.compile(
    r"(?:\?\s*(?:uh+|um+|erm)\s*[,!]?\s*|,\s*(?:uh+|um+|erm)\s*[,!]?\s*|\s+(?:uh+|um+|erm)\s+)",
    re.I,
)
_ASR_LEADING_FILLER_RE = re.compile(
    r"^(?:(?:uh+|um+|erm|oh|hey|yo|bro|okay|ok|alright|cool|nice|yeah|yes|so|but|and|now|actually|wait\s+no|"
    r"how\s+can\s+you|again\s+you|can\s+you|could\s+you|would\s+you|please|just)[\s,?!.]+)+",
    re.I,
)
_ASR_VERB_PUNCT_RE = re.compile(r"\b(open|launch|play|start|visit|switch)\s*[?,]+\s+", re.I)
_TRAILING_CLAUSE_RE = re.compile(
    r"(?:\b(?:and|then|aur|phir|fir|uske\s+baad|ke\s+baad)\b|,\s*\S)",
    re.I,
)
_LAUNCH_VERB_PREFIX = r"(?:open|launch|start|visit|go\s+to|switch\s+(?:back\s+)?to|back\s+to|return\s+to|kholo?|खोल)\s+(?:the\s+|my\s+)?"


def _normalize_asr_hesitations(text: str) -> str:
    """Strip ASR mid-pause punctuation and filler words (ported from BUADive local.rs)."""
    cleaned = _ASR_HESITATION_RE.sub(" ", text.strip())
    cleaned = _ASR_VERB_PUNCT_RE.sub(r"\1 ", cleaned)
    cleaned = _ASR_LEADING_FILLER_RE.sub("", cleaned)
    cleaned = _ASR_VERB_PUNCT_RE.sub(r"\1 ", cleaned)
    return " ".join(cleaned.split())


_STOP_CONVERSATIONAL_PREFIX = re.compile(
    r"^(?:(?:okay|ok|hey|no|wait|please|just|actually|oh)[\s,!.]+)+",
    re.I,
)
_STOP_EXACT = frozenset(
    {
        "stop",
        "stop it",
        "stop that",
        "stop this",
        "stop now",
        "stop stop",
        "stop drawing",
        "stop typing",
        "stop clicking",
        "cancel",
        "cancel it",
        "cancel that",
        "cancel this",
        "abort",
        "never mind",
        "nevermind",
        "ruko",
        "ruk jao",
        "band karo",
    }
)
_STOP_NON_CANCEL = re.compile(
    r"\b(?:don'?t\s+stop|do\s+not\s+stop|stop\s+(?:the\s+)?(?:music|song|video|audio|playback|media|recording))\b",
    re.I,
)
_HOLD_RE = re.compile(r"^(?:wait(?:\s+a\s+(?:sec|second|moment))?|hold\s+on|actually|one\s+second|pause|ruko\s+ek)\b", re.I)
_PREPARE_FILLER_RE = re.compile(
    r"^(?:(?:uh+|um+|erm|hey|ok|okay|can\s+you|could\s+you|would\s+you|please|i\s+want\s+to|help\s+me)(?:[\s,?!.]+|$))+$",
    re.I,
)
_EARLY_LOCAL_2WORD_RE = re.compile(
    r"^(?:(?:open|launch)\s+[a-z0-9._-]+|scroll\s+(?:up|down)|next\s+tab|previous\s+tab|zoom\s+(?:in|out)|go\s+back|go\s+forward|new\s+tab)$",
    re.I,
)


@dataclass(frozen=True)
class SteerDecision:
    kind: str  # "none" | "stop" | "hold" | "prepare" | "emit_partial" | "finalize"
    full: str = ""
    delta: str = ""
    word_count: int = 0
    is_initial: bool = False
    revision: int = 0


def _is_voice_cancel(text: str) -> bool:
    low = text.strip().rstrip(".!?,;").lower().replace("\u2019", "'")
    if not low or _STOP_NON_CANCEL.search(low):
        return False
    stripped = _STOP_CONVERSATIONAL_PREFIX.sub("", low).strip()
    return stripped in _STOP_EXACT or is_stop(stripped)


class AdaptiveWordSteerer:
    """3-word stride mid-flight voice/partial steerer (ported from BUADive steerer.rs).

    Triggers early launches on complete 2-word commands or every `stride` words
    (e.g. `"open youtube and"` fires YouTube immediately while the user keeps speaking).
    """

    def __init__(self, stride: int = 3) -> None:
        self.stride = max(1, int(stride))
        self._last_words: list[str] = []
        self._has_started = False
        self._revision = 0
        self._prepared_emitted = False

    def reset(self) -> None:
        self._last_words.clear()
        self._has_started = False
        self._revision = 0
        self._prepared_emitted = False

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def has_started(self) -> bool:
        return self._has_started

    def on_partial(self, raw_text: str, *, require_word_boundary: bool = False) -> SteerDecision:
        if not isinstance(raw_text, str):
            return SteerDecision("none", revision=self._revision)
        trimmed = raw_text.strip()
        if not trimmed:
            return SteerDecision("none", revision=self._revision)

        if _is_voice_cancel(trimmed):
            self._revision += 1
            return SteerDecision("stop", full=trimmed, revision=self._revision)

        low = trimmed.lower().rstrip(".!?,")
        if _HOLD_RE.match(low) and len(low.split()) <= 4:
            self._revision += 1
            return SteerDecision("hold", full=trimmed, revision=self._revision)

        if not self._has_started and _PREPARE_FILLER_RE.match(trimmed):
            if not self._prepared_emitted:
                self._prepared_emitted = True
                return SteerDecision("prepare", full=trimmed, revision=self._revision)
            return SteerDecision("none", revision=self._revision)

        has_boundary = raw_text[-1].isspace() or raw_text[-1] in ".!?,"
        words = trimmed.split()
        if not self._has_started and has_boundary and len(words) == 2 and _EARLY_LOCAL_2WORD_RE.match(low):
            self._last_words = words
            self._has_started = True
            self._revision += 1
            full = " ".join(words)
            return SteerDecision("emit_partial", full=full, delta=full, word_count=2, is_initial=True, revision=self._revision)

        if require_word_boundary and not has_boundary:
            return SteerDecision("none", revision=self._revision)

        new_count = len(words) - len(self._last_words)
        if new_count < self.stride:
            return SteerDecision("none", revision=self._revision)

        # Hold incomplete trailing lead-in with no destination yet if still before first emit
        if not self._has_started and words[-1].lower() in {"open", "launch", "go", "switch", "the", "my", "to"}:
            return SteerDecision("none", revision=self._revision)

        is_initial = not self._has_started
        delta_words = words[len(self._last_words) :]
        self._last_words = words
        self._has_started = True
        self._revision += 1
        return SteerDecision(
            "emit_partial",
            full=" ".join(words),
            delta=" ".join(delta_words),
            word_count=len(words),
            is_initial=is_initial,
            revision=self._revision,
        )

    def finalize(self, raw_text: str) -> SteerDecision:
        trimmed = " ".join((raw_text or "").split())
        if not trimmed:
            return SteerDecision("none", revision=self._revision)
        if _is_voice_cancel(trimmed):
            self._revision += 1
            return SteerDecision("stop", full=trimmed, revision=self._revision)
        words = trimmed.split()
        is_initial = not self._has_started
        delta = " ".join(words[len(self._last_words) :]) if len(words) > len(self._last_words) else ""
        self._last_words = words
        self._has_started = True
        self._revision += 1
        return SteerDecision(
            "finalize",
            full=trimmed,
            delta=delta,
            word_count=len(words),
            is_initial=is_initial,
            revision=self._revision,
        )


_PERSONAL_BROWSER = re.compile(
    r"\b(?:personal|normal|regular|main|mere|apne)\s+(?:google\s+)?chrome\b|"
    r"(?:पर्सनल|नॉर्मल|मेरे)\s+क्रोम",
    re.I,
)

# Order matters: URLs first so "open chrome and go to youtube" directly opens YouTube,
# and "whatsapp web" matches before the desktop WhatsApp app rule.
_URL_RULES: tuple[tuple[re.Pattern[str], PreWarmTarget], ...] = (
    (
        re.compile(r"(?:\byoutube\b|\byt\b|यूट्यूब)", re.I),
        PreWarmTarget("url", "https://www.youtube.com", "YouTube", domain="youtube.com"),
    ),
    (
        re.compile(r"(?:\bgmail\b|जीमेल)", re.I),
        PreWarmTarget("url", "https://mail.google.com", "Gmail", domain="mail.google.com"),
    ),
    (
        re.compile(r"(?:\bgithub\b|गिटहब)", re.I),
        PreWarmTarget("url", "https://github.com", "GitHub", domain="github.com"),
    ),
    (
        re.compile(r"(?:\bgoogle\s+maps\b|गूगल\s+मैप्स)", re.I),
        PreWarmTarget("url", "https://maps.google.com", "Google Maps", domain="maps.google.com"),
    ),
    (
        re.compile(r"(?:\bchat\s*gpt\b|चैट\s*जीपीटी)", re.I),
        PreWarmTarget("url", "https://chatgpt.com", "ChatGPT", domain="chatgpt.com"),
    ),
    (
        re.compile(r"(?:\bgemini\b|जेमिनी)", re.I),
        PreWarmTarget("url", "https://gemini.google.com", "Gemini", domain="gemini.google.com"),
    ),
    (
        re.compile(r"(?:\bwhatsapp\s+web\b|व्हाट्सएप\s+वेब)", re.I),
        PreWarmTarget("url", "https://web.whatsapp.com", "WhatsApp Web", domain="web.whatsapp.com"),
    ),
    (
        re.compile(r"(?:\bopen\s*router\b|ओपन\s*राउटर)", re.I),
        PreWarmTarget("url", "https://openrouter.ai/activity", "OpenRouter", domain="openrouter.ai"),
    ),
    (
        re.compile(r"\bclaude\b", re.I),
        PreWarmTarget("url", "https://claude.ai", "Claude", domain="claude.ai"),
    ),
    (
        re.compile(r"\bperplexity\b", re.I),
        PreWarmTarget("url", "https://www.perplexity.ai", "Perplexity", domain="perplexity.ai"),
    ),
    (
        re.compile(r"\blinked\s*in\b", re.I),
        PreWarmTarget("url", "https://www.linkedin.com", "LinkedIn", domain="linkedin.com"),
    ),
    (
        re.compile(r"\bnetflix\b", re.I),
        PreWarmTarget("url", "https://www.netflix.com", "Netflix", domain="netflix.com"),
    ),
    (
        re.compile(r"\bamazon\b", re.I),
        PreWarmTarget("url", "https://www.amazon.in", "Amazon", domain="amazon.in"),
    ),
    (
        re.compile(r"\bflipkart\b", re.I),
        PreWarmTarget("url", "https://www.flipkart.com", "Flipkart", domain="flipkart.com"),
    ),
    (
        re.compile(rf"(?:\bgoogle\s+docs?\b|{_LAUNCH_VERB_PREFIX}docs?\b)", re.I),
        PreWarmTarget("url", "https://docs.google.com/", "Google Docs", domain="docs.google.com"),
    ),
    (
        re.compile(rf"(?:\bgoogle\s+sheets?\b|{_LAUNCH_VERB_PREFIX}sheets?\b)", re.I),
        PreWarmTarget("url", "https://sheets.google.com/", "Google Sheets", domain="sheets.google.com"),
    ),
    (
        re.compile(rf"(?:\bgoogle\s+slides?\b|{_LAUNCH_VERB_PREFIX}slides?\b)", re.I),
        PreWarmTarget("url", "https://slides.google.com/", "Google Slides", domain="slides.google.com"),
    ),
    (
        re.compile(rf"(?:\bgoogle\s+drive\b|{_LAUNCH_VERB_PREFIX}drive\b)", re.I),
        PreWarmTarget("url", "https://drive.google.com/", "Google Drive", domain="drive.google.com"),
    ),
    (
        re.compile(rf"(?:\bgoogle\s+calendar\b|{_LAUNCH_VERB_PREFIX}calendar\b)", re.I),
        PreWarmTarget("url", "https://calendar.google.com/", "Google Calendar", domain="calendar.google.com"),
    ),
    (
        re.compile(r"\b(?:excalidraw|xcalidraw)\b", re.I),
        PreWarmTarget("url", "https://excalidraw.com/", "Excalidraw", domain="excalidraw.com"),
    ),
    (
        re.compile(r"\bfigma\b", re.I),
        PreWarmTarget("url", "https://www.figma.com/", "Figma", domain="figma.com"),
    ),
    (
        re.compile(r"\bnotion\b", re.I),
        PreWarmTarget("url", "https://www.notion.so/", "Notion", domain="notion.so"),
    ),
    (
        re.compile(r"\breddit\b", re.I),
        PreWarmTarget("url", "https://www.reddit.com/", "Reddit", domain="reddit.com"),
    ),
    (
        re.compile(r"\btwitch\b", re.I),
        PreWarmTarget("url", "https://www.twitch.tv/", "Twitch", domain="twitch.tv"),
    ),
    (
        re.compile(r"\binstagram\b", re.I),
        PreWarmTarget("url", "https://www.instagram.com/", "Instagram", domain="instagram.com"),
    ),
    (
        re.compile(r"\bwikipedia\b", re.I),
        PreWarmTarget("url", "https://www.wikipedia.org/", "Wikipedia", domain="wikipedia.org"),
    ),
    (
        re.compile(rf"(?:\btwitter\b|{_LAUNCH_VERB_PREFIX}x\b)", re.I),
        PreWarmTarget("url", "https://x.com/", "X", domain="x.com"),
    ),
    (
        re.compile(r"\bvercel\b", re.I),
        PreWarmTarget("url", "https://vercel.com/", "Vercel", domain="vercel.com"),
    ),
    (
        re.compile(
            r"(?:\bgoogle\b(?!\s+(?:chrome|maps|drive|docs|sheets|meet|slides|account|password|calendar))|गूगल(?!\s+(?:क्रोम|मैप्स)))",
            re.I,
        ),
        PreWarmTarget("url", "https://www.google.com", "Google", domain="google.com"),
    ),
)

_APP_RULES: tuple[tuple[re.Pattern[str], PreWarmTarget], ...] = (
    (
        re.compile(r"(?:\bwhatsapp\b|व्हाट्सएप|वॉट्सएप|वाट्सएप)", re.I),
        PreWarmTarget("app", "WhatsApp", "WhatsApp", app_names=("whatsapp", "whatsapp.exe")),
    ),
    (
        re.compile(r"(?:\bgoogle\s+chrome\b|\bchrome\b|क्रोम)", re.I),
        PreWarmTarget("app", "Chrome", "Chrome", app_names=("chrome", "chrome.exe", "google chrome")),
    ),
    (
        re.compile(r"(?:\bmicrosoft\s+edge\b|\bmsedge\b|\bedge\b|एज)", re.I),
        PreWarmTarget("app", "Edge", "Edge", app_names=("msedge", "msedge.exe", "edge", "microsoft edge")),
    ),
    (
        re.compile(r"(?:\bnotepad\b|नोटपैड)", re.I),
        PreWarmTarget("app", "Notepad", "Notepad", app_names=("notepad", "notepad.exe")),
    ),
    (
        re.compile(r"(?:\bcalculator\b|\bcalc\b|कैलकुलेटर)", re.I),
        PreWarmTarget(
            "app",
            "Calculator",
            "Calculator",
            app_names=("calc", "calc.exe", "calculator", "calculatorapp", "calculatorapp.exe"),
        ),
    ),
    (
        re.compile(r"(?:\bsettings\b|सेटिंग्स)", re.I),
        PreWarmTarget("app", "Settings", "Settings", app_names=("systemsettings", "systemsettings.exe", "settings")),
    ),
    (
        re.compile(r"(?:\bspotify\b|स्पॉटिफाई)", re.I),
        PreWarmTarget("app", "Spotify", "Spotify", app_names=("spotify", "spotify.exe")),
    ),
    (
        re.compile(r"(?:\bvisual\s+studio\s+code\b|\bvs\s*code\b|\bvscode\b)", re.I),
        PreWarmTarget(
            "app",
            "Visual Studio Code",
            "VS Code",
            app_names=("code", "code.exe", "visual studio code"),
        ),
    ),
    (
        re.compile(r"(?:\bfile\s+explorer\b|\bexplorer\b|एक्सप्लोरर)", re.I),
        PreWarmTarget("app", "Explorer", "File Explorer", app_names=("explorer", "explorer.exe", "file explorer")),
    ),
    (
        re.compile(r"(?:\bterminal\b|\bpowershell\b|\bcommand\s+prompt\b|टर्मिनल)", re.I),
        PreWarmTarget(
            "app",
            "Terminal",
            "Terminal",
            app_names=("windowsterminal", "windowsterminal.exe", "wt", "powershell", "pwsh", "cmd"),
        ),
    ),
    (
        re.compile(r"(?:\b(?:ms)?paint\b|पेंट)", re.I),
        PreWarmTarget("app", "Paint", "Paint", app_names=("mspaint", "mspaint.exe", "paint")),
    ),
    (
        re.compile(r"(?:\b(?:ms\s+|microsoft\s+)?word\b|वर्ड)", re.I),
        PreWarmTarget("app", "Word", "Word", app_names=("winword", "winword.exe", "word")),
    ),
    (
        re.compile(r"(?:\b(?:ms\s+|microsoft\s+)?excel\b|एक्सेल)", re.I),
        PreWarmTarget("app", "Excel", "Excel", app_names=("excel", "excel.exe")),
    ),
    (
        re.compile(r"(?:\b(?:ms\s+|microsoft\s+)?powerpoint\b|पावरपॉइंट)", re.I),
        PreWarmTarget("app", "PowerPoint", "PowerPoint", app_names=("powerpnt", "powerpnt.exe", "powerpoint")),
    ),
    (
        re.compile(r"(?:\btelegram\b|टेलीग्राम)", re.I),
        PreWarmTarget("app", "Telegram", "Telegram", app_names=("telegram", "telegram.exe")),
    ),
    (
        re.compile(r"(?:\bdiscord\b|डिस्कॉर्ड)", re.I),
        PreWarmTarget("app", "Discord", "Discord", app_names=("discord", "discord.exe")),
    ),
    (
        re.compile(r"(?:\bvlc\b)", re.I),
        PreWarmTarget("app", "VLC", "VLC", app_names=("vlc", "vlc.exe")),
    ),
    (
        re.compile(r"(?:\btask\s+manager\b|\btaskmgr\b|टास्क\s+मैनेजर)", re.I),
        PreWarmTarget("app", "Task Manager", "Task Manager", app_names=("taskmgr", "taskmgr.exe")),
    ),
    (
        re.compile(r"(?:\bsnipping\s+tool\b|स्निपिंग\s+टूल)", re.I),
        PreWarmTarget("app", "Snipping Tool", "Snipping Tool", app_names=("snippingtool", "snippingtool.exe")),
    ),
    (
        re.compile(r"(?:\bcamera\b|कैमरा)", re.I),
        PreWarmTarget("app", "Camera", "Camera", app_names=("windowscamera", "windowscamera.exe", "camera")),
    ),
    (
        re.compile(r"(?:\bzoom\b)", re.I),
        PreWarmTarget("app", "Zoom", "Zoom", app_names=("zoom", "zoom.exe")),
    ),
    (
        re.compile(r"(?:\bobs(?:\s+studio)?\b)", re.I),
        PreWarmTarget("app", "OBS", "OBS Studio", app_names=("obs64", "obs64.exe", "obs")),
    ),
    (
        re.compile(r"(?:\bmicrosoft\s+store\b|माइक्रोसॉफ्ट\s+स्टोर)", re.I),
        PreWarmTarget("app", "Microsoft Store", "Microsoft Store", app_names=("winstore.app", "microsoft store")),
    ),
    (
        re.compile(rf"{_LAUNCH_VERB_PREFIX}downloads?\b", re.I),
        PreWarmTarget("app", "Downloads", "Downloads", app_names=()),
    ),
    (
        re.compile(rf"{_LAUNCH_VERB_PREFIX}desktop\b", re.I),
        PreWarmTarget("app", "Desktop", "Desktop", app_names=()),
    ),
)

_NEGATION_OR_CLOSE = re.compile(
    r"\b(?:don'?t|do\s+not|never|mat|nahi|nahin|close|band|quit|kill|exit|delete|remove|uninstall|format|shutdown|restart)\b|"
    r"(?:मत|नहीं|बंद|हटाओ|डिलीट|अनइंस्टॉल)",
    re.I,
)
_QUESTION_PREFIX = re.compile(
    r"^(?:what|who|why|how|tell\s+me\s+about|explain)\b|\bkya\s+hai\b|क्या\s+है",
    re.I,
)
_ACTION_CUE = re.compile(
    r"\b(?:open|kholo?|launch|start|go\s+to|visit|jao|jaakar|play|chala(?:o)?|baja(?:o)?|search|find|check|watch|dekh(?:o)?|"
    r"write|likh(?:o)?|type|show|dikha(?:o)?|message|bhej(?:o)?|send)\b|"
    r"(?:खोल|जाओ|जाकर|बना|चला|बजा|देख|लिख|दिखा|भेज|सर्च)",
    re.I,
)
_GOOGLE_EXTRA_CUE = re.compile(r"\b(?:search|par|pe|on|open|kholo?|find)\b|(?:सर्च|खोल|पर)", re.I)

_YT_SITE = re.compile(r"(?:\byoutube\b|\byt\b|यूट्यूब)", re.I)
_GOOGLE_SITE = re.compile(
    r"(?:\bgoogle\b(?!\s+(?:chrome|maps|drive|docs|sheets|meet|slides|account|password))|गूगल(?!\s+(?:क्रोम|मैप्स)))",
    re.I,
)
_SEARCH_CUE = re.compile(
    r"\b(?:search|play|chala(?:o)?|chala\s+do|baja(?:o)?|baja\s+do|find)\b|(?:सर्च|चलाओ|चला\s+दो|बजाओ|बजा\s+दो|खोजो)",
    re.I,
)
_TRAILING_PLAYBACK = re.compile(
    r"(?:\s+(?:aur|and|then|fir|phir|uske\s+baad|ke\s+baad|और|उसके\s+बाद|के\s+बाद|फिर)\s+)?"
    r"(?:(?:first|second|third|1st|2nd|3rd|top|pehla|dusra|doosra|teesra|पहला|दूसरा|तीसरा|फर्स्ट|सेकंड)"
    r"(?:\s+(?:ya|or|या)\s+(?:first|second|third|1st|2nd|3rd|pehla|dusra|doosra|पहला|दूसरा|फर्स्ट|सेकंड))?"
    r"\s+(?:video|song|gaana|gana|result|link|वाला|वीडियो|गाना|रिजल्ट|लिंक))?.*"
    r"$"
)
_STRIP_NOISE = re.compile(
    r"(?:^|\s+)(?:"
    r"please|hey|freefall|skydive|panda|cosmic|open|launch|visit|go\s+to|navigate\s+to|navigate|browse|watch|kholo?|khol\s+do|"
    r"click|clicked|tap|press|scroll|"
    r"uh+|um+|umm+|hmm+|like|you\s+can|can\s+you|could\s+you|for\s+me|any|some|one|it|that|this|you|me|"
    r"google\s+chrome|chrome|personal|normal|regular|main|mere|apne|"
    r"youtube|yt|google|"
    r"usme|usmein|isme|ismein|mein|me|par|pe|on|in|for|to|the|a|an|ek|"
    r"aur|and|then|after\s+that|uske\s+baad|ke\s+baad|fir|phir|"
    r"search\s+karo|search\s+kar|search|find|play|chala\s+do|chalao|chala|baja\s+do|bajao|dikhao|dikha\s+do|"
    r"ka|ki|ke|ko|se|bhi|wala|wali|"
    r"कृपया|प्लीज|अरे|पांडा|पंडा|खोलो|खोल\s+दो|खोल|"
    r"पर्सनल|नॉर्मल|मेरे|क्रोम|यूट्यूब|गूगल|"
    r"उसमें|इसमें|में|पर|पे|एक|और|उसके\s+बाद|के\s+बाद|फिर|"
    r"सर्च\s+करो|सर्च\s+कर|सर्च|चलाओ|चला\s+दो|चला|बजाओ|बजा\s+दो|दिखाओ|खोजो|"
    r"का|की|के|को|से|भी|वाला|वाली"
    r")(?=\s+|$)",
    re.I,
)
_TRIM_MEDIA_TAIL = re.compile(
    r"\s+(?:song|songs|gaana|gana|music|video|videos|गाना|गाने|वीडियो|म्यूजिक|सॉन्ग)$",
    re.I,
)
_TRIM_CLAUSE = re.compile(
    r"\s+(?:aur|and|then|uske\s+baad|ke\s+baad|fir|phir|और|उसके\s+बाद|के\s+बाद|फिर)\s+"
    r"(?:(?:usme|usmein|woh|wo|first|second|third|1st|2nd|pehla|dusra|doosra|top|"
    r"उसमें|वो|पहला|दूसरा|तीसरा|फर्स्ट|सेकंड).*)$",
    re.I,
)
_TRIM_SEARCH_PREFIX = re.compile(
    r"^(?:.*?\b(?:search|play|find)\s+|.*?सर्च\s+)",
    re.I,
)
_GENERIC_QUERIES = frozenset(
    {
        "",
        "gana",
        "gaana",
        "song",
        "songs",
        "music",
        "video",
        "videos",
        "kuch",
        "kuch bhi",
        "something",
        "anything",
        "search",
        "गाना",
        "गाने",
        "वीडियो",
        "म्यूजिक",
        "सॉन्ग",
        "कुछ",
        "सर्च",
        "first",
        "second",
        "pehla",
        "dusra",
        "click",
        "clicked",
        "tap",
        "press",
        "scroll",
        "type",
        "write",
        "open",
        "opening",
        "close",
        "back",
        "next",
        "searching",
        "playing",
        "loading",
        "clicking",
        "typing",
        "scrolling",
        "watching",
        "listening",
        "showing",
        "running",
        "starting",
        "going",
        "coming",
        "getting",
        "looking",
        "checking",
        "finding",
        "working",
        "cosmic",
        "button",
        "link",
        "tab",
        "page",
        "screen",
        "here",
        "there",
        "now",
        "wait",
        "stop",
        "pause",
        "resume",
        "hi",
        "hello",
        "hey",
        "ok",
        "okay",
        "yes",
        "no",
        "thanks",
        "thank",
        "sorry",
        "just",
        "this",
        "that",
        "it",
    }
)
_KNOWN_SITE_DOMAINS: dict[str, str] = {
    "youtube": "youtube.com",
    "yt": "youtube.com",
    "gmail": "mail.google.com",
    "github": "github.com",
    "google maps": "maps.google.com",
    "maps": "maps.google.com",
    "chatgpt": "chatgpt.com",
    "gemini": "gemini.google.com",
    "whatsapp web": "web.whatsapp.com",
    "google docs": "docs.google.com",
    "docs": "docs.google.com",
    "google sheets": "sheets.google.com",
    "sheets": "sheets.google.com",
    "google slides": "slides.google.com",
    "slides": "slides.google.com",
    "google drive": "drive.google.com",
    "drive": "drive.google.com",
    "google calendar": "calendar.google.com",
    "calendar": "calendar.google.com",
    "excalidraw": "excalidraw.com",
    "figma": "figma.com",
    "notion": "notion.so",
    "reddit": "reddit.com",
    "twitch": "twitch.tv",
    "instagram": "instagram.com",
    "wikipedia": "wikipedia.org",
    "twitter": "x.com",
    "x": "x.com",
    "vercel": "vercel.com",
    "google": "google.com",
}


def _clean_search_query_segment(text: str) -> str:
    # Drop trailing playback clauses like "aur pehla video chala do".
    text = _TRIM_CLAUSE.sub("", text)
    text = re.sub(
        r"\b(?:first|second|third|1st|2nd|3rd|pehla|dusra|doosra|teesra)\s+(?:ya|or)\s+\S+\s+(?:video|song|result)\b.*$",
        "",
        text,
        flags=re.I,
    )
    text = re.sub(
        r"(?:पहला|दूसरा|तीसरा|फर्स्ट|सेकंड)\s*(?:या\s*(?:पहला|दूसरा|तीसरा|फर्स्ट|सेकंड))?\s*(?:वीडियो|गाना|रिजल्ट|लिंक).*$",
        "",
        text,
        flags=re.I,
    )
    text = re.sub(r"[,.;:!?]+", " ", text)
    # Remove noise words repeatedly so adjacent filler tokens disappear cleanly.
    prev = None
    cur = text
    while prev != cur:
        prev = cur
        cur = _STRIP_NOISE.sub(" ", cur)
        cur = " ".join(cur.split())
    # Strip trailing generic media nouns ("arijit singh song" -> "arijit singh"), keeping multi-word titles intact.
    stripped_media = _TRIM_MEDIA_TAIL.sub("", cur).strip()
    if stripped_media and len(stripped_media) >= 2:
        cur = stripped_media
    return cur.strip()


def _clean_search_query(clean: str) -> str:
    # For messy multi-sentence transcripts ("Open YouTube... Uh, like... You play Leaf of Autumn."),
    # prefer the final sentence that contains a search/play cue if it yields a crisp query.
    parts = [p.strip() for p in re.split(r"[.!?]+", clean) if p.strip()]
    if len(parts) > 1:
        for seg in reversed(parts):
            if _SEARCH_CUE.search(seg):
                cand = _clean_search_query_segment(seg)
                cand_low = cand.lower().strip()
                if cand_low not in _GENERIC_QUERIES and 2 <= len(cand) <= 80 and len(cand.split()) <= 7:
                    return cand
    return _clean_search_query_segment(clean)


def extract_search_target(
    clean: str,
    *,
    active_urls: Iterable[str] = (),
    prefer_personal: bool = False,
) -> PreWarmTarget | None:
    """Extract a Stage 2 direct YouTube/Google search URL when a specific query is spoken."""
    if not _SEARCH_CUE.search(clean):
        return None
    has_yt = bool(_YT_SITE.search(clean))
    has_google = bool(_GOOGLE_SITE.search(clean)) and not has_yt
    if not has_yt and not has_google:
        return None
    query = _clean_search_query(clean)
    q_low = query.lower().strip()
    if q_low in _GENERIC_QUERIES or len(query) < 2 or len(query) > 120 or len(query.split()) > 7:
        return None
    if any(SENSITIVE_FIELD.search(r) for r in readings(query)):
        return None
    encoded = quote_plus(query)
    if has_yt:
        url = f"https://www.youtube.com/results?search_query={encoded}"
        domain = "youtube.com"
        label = f"YouTube search: {query}"
    else:
        url = f"https://www.google.com/search?q={encoded}"
        domain = "google.com"
        label = f"Google search: {query}"
    urls_low = [str(u).lower() for u in active_urls if u]
    url_low = url.lower()
    if any(url_low in u or (encoded.lower() in u and domain in u) for u in urls_low):
        return None
    return PreWarmTarget(
        "url",
        url,
        label,
        domain=domain,
        stage=2,
        prefer_personal_browser=prefer_personal,
    )


def extract_prewarm_target(
    text: str,
    *,
    frontmost_app: str | None = None,
    active_urls: Iterable[str] = (),
    allow_generic_browser_app: bool = True,
) -> PreWarmTarget | None:
    """Return a safe allowlisted target to pre-launch, or None when unsafe/ambiguous/already open."""
    if not isinstance(text, str):
        return None
    raw_clean = " ".join(text.split())
    if not raw_clean or len(raw_clean) > 400 or not raw_clean.isprintable():
        return None
    if redact(raw_clean) != raw_clean or is_stop(raw_clean):
        return None
    clean = _normalize_asr_hesitations(raw_clean)
    if not clean or is_stop(clean):
        return None
    if any(SENSITIVE_FIELD.search(r) for r in readings(clean)):
        return None
    if _NEGATION_OR_CLOSE.search(clean) or _QUESTION_PREFIX.search(clean):
        return None
    if not _ACTION_CUE.search(clean):
        return None

    has_trailing = bool(_TRAILING_CLAUSE_RE.search(clean))
    prefer_personal = bool(_PERSONAL_BROWSER.search(raw_clean) or _PERSONAL_BROWSER.search(clean))
    urls_low = [str(u).lower() for u in active_urls if u]

    search_target = extract_search_target(clean, active_urls=urls_low, prefer_personal=prefer_personal)
    if search_target is not None:
        return PreWarmTarget(
            search_target.kind,
            search_target.target,
            search_target.label,
            domain=search_target.domain,
            app_names=search_target.app_names,
            stage=search_target.stage,
            prefer_personal_browser=search_target.prefer_personal_browser,
            has_trailing_clause=has_trailing,
        )

    for rx, target in _URL_RULES:
        if not rx.search(clean):
            continue
        if target.domain == "google.com" and not _GOOGLE_EXTRA_CUE.search(clean):
            continue
        if any(target.domain in u for u in urls_low):
            return None
        return PreWarmTarget(
            target.kind,
            target.target,
            target.label,
            domain=target.domain,
            app_names=target.app_names,
            stage=target.stage,
            prefer_personal_browser=prefer_personal,
            has_trailing_clause=has_trailing,
        )

    front = ""
    if isinstance(frontmost_app, str):
        front = frontmost_app.strip().lower().removesuffix(".exe")
    for rx, target in _APP_RULES:
        if not rx.search(clean):
            continue
        if not allow_generic_browser_app and target.target.lower() in {"chrome", "edge"} and not prefer_personal:
            return None
        if front and front in {a.removesuffix(".exe") for a in target.app_names}:
            return None
        return PreWarmTarget(
            target.kind,
            target.target,
            target.label,
            domain=target.domain,
            app_names=target.app_names,
            stage=target.stage,
            prefer_personal_browser=prefer_personal,
            has_trailing_clause=has_trailing,
        )

    return None


@dataclass
class PreWarmState:
    last_target: str = ""
    last_label: str = ""
    last_at: float = 0.0
    last_cmd: Any = None
    ttl_s: float = 25.0
    in_flight: asyncio.Task | None = None
    completed: list[tuple[PreWarmTarget, Any, float]] = field(default_factory=list)

    def _prune(self, now: float) -> None:
        self.completed = [item for item in self.completed if (now - item[2]) <= self.ttl_s]

    def mark(self, target: PreWarmTarget, cmd: Any = None, now: float | None = None) -> None:
        t = time.monotonic() if now is None else now
        self._prune(t)
        self.completed.append((target, cmd, t))
        self.last_target = target.target
        self.last_label = target.label
        self.last_at = t
        self.last_cmd = cmd

    def recently_warmed(self, target_str: str, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        self._prune(t)
        if any(item[0].target == target_str for item in self.completed):
            return True
        return bool(self.last_target) and self.last_target == target_str and (t - self.last_at) <= self.ttl_s

    def already_covered(self, name_or_url: str, now: float | None = None) -> bool:
        """True when an unexpired pre-warm step already opened `name_or_url`."""
        t = time.monotonic() if now is None else now
        self._prune(t)
        raw = str(name_or_url or "").strip().lower().removesuffix(".exe")
        if not raw:
            return False
        want_domain = _KNOWN_SITE_DOMAINS.get(raw, "")
        for tgt, _cmd, _at in self.completed:
            if tgt.target.lower() == raw or tgt.label.lower() == raw:
                return True
            if raw in {a.lower().removesuffix(".exe") for a in tgt.app_names}:
                return True
            if want_domain and tgt.domain and tgt.domain.lower() == want_domain:
                return True
            if tgt.domain and tgt.domain.lower() in raw:
                from urllib.parse import parse_qs, urlsplit

                r_parts = urlsplit(raw if "://" in raw else f"https://{raw}")
                t_parts = urlsplit(tgt.target.lower())
                r_path = (r_parts.path or "").strip("/")
                t_path = (t_parts.path or "").strip("/")
                # A bare homepage pre-warm (e.g. youtube.com) must NEVER swallow a deeper search/watch URL.
                if (r_path and r_path != t_path) or (r_parts.query and r_parts.query != t_parts.query):
                    # However, if a Stage-2 search URL for the same normalized query already opened,
                    # don't open a duplicate tab just because the model appended "+song" or "%20".
                    if tgt.stage >= 2 and r_path == t_path and r_parts.query and t_parts.query:
                        r_qs = parse_qs(r_parts.query)
                        t_qs = parse_qs(t_parts.query)
                        rq = " ".join((r_qs.get("search_query") or r_qs.get("q") or [""])[0].split()).lower()
                        tq = " ".join((t_qs.get("search_query") or t_qs.get("q") or [""])[0].split()).lower()
                        rq_norm = _TRIM_MEDIA_TAIL.sub("", rq).strip() or rq
                        tq_norm = _TRIM_MEDIA_TAIL.sub("", tq).strip() or tq
                        if rq_norm and tq_norm and (rq_norm == tq_norm or rq_norm in tq_norm or tq_norm in rq_norm):
                            return True
                    continue
                return True
        return False

    def personal_browser_warmed(self, now: float | None = None) -> bool:
        """True when a desktop browser app (Chrome/Edge) was recently pre-warmed."""
        t = time.monotonic() if now is None else now
        self._prune(t)
        return any(
            item[0].kind == "app" and item[0].target.lower() in {"chrome", "edge", "firefox", "brave"}
            for item in self.completed
        )

    def consume_all(self, now: float | None = None) -> tuple[str | None, list[Any]]:
        t = time.monotonic() if now is None else now
        self._prune(t)
        items = list(self.completed)
        self.completed.clear()
        if not items and (not self.last_label or (t - self.last_at) > self.ttl_s):
            self.last_label = ""
            self.last_cmd = None
            return None, []
        lines: list[str] = []
        cmds: list[Any] = []
        if items:
            for tgt, cmd, _at in items:
                if cmd is not None:
                    cmds.append(cmd)
                if tgt.stage >= 2:
                    lines.append(
                        f"Pre-warmed: {tgt.label} ({tgt.target}) is already loaded locally before this turn. "
                        "Do NOT open or search again; the search results page is already loaded — "
                        "continue with the remaining step (e.g., open/click the requested video or link)."
                    )
                else:
                    lines.append(
                        f"Pre-warmed: {tgt.label} ({tgt.target}) was already opened locally before this turn. "
                        "Do NOT call open on it again; wait briefly if it is still loading and continue with the rest of the task."
                    )
        else:
            if self.last_cmd is not None:
                cmds.append(self.last_cmd)
            lines.append(
                f"Pre-warmed: {self.last_label} ({self.last_target}) was already opened locally before this turn. "
                "Do NOT call open on it again; wait briefly if it is still loading and continue with the rest of the task."
            )
        self.last_label = ""
        self.last_cmd = None
        return "\n".join(lines), cmds

    def consume_hint(self, now: float | None = None) -> tuple[str | None, Any]:
        hint, cmds = self.consume_all(now)
        return hint, (cmds[-1] if cmds else None)

    def cancel(self) -> None:
        task = self.in_flight
        self.in_flight = None
        if task is not None and not task.done():
            task.cancel()
        with suppress(Exception):
            if task is not None and task.done() and not task.cancelled():
                task.exception()
