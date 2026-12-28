"""Hinglish and tech domain lexicon normalizer for speech transcripts.

Fixes common cloud STT mishearings (for example "opera router" -> "OpenRouter",
"desktop" -> "dashboard" in usage checks, "git hub" -> "GitHub") and supplies a
compact vocabulary hint for GeminiTranscription without adding latency.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

LEXICON_FILE = "lexicon.json"

_DEFAULT_TERMS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:opera\s+router|open\s+router|open\s+rauter)\b", re.I), "OpenRouter"),
    (re.compile(r"(?:ओपेरा\s+राउटर|ओपन\s+राउटर|ओपेरा\s+राऊटर)"), "OpenRouter"),
    (re.compile(r"\bgit\s+hub\b", re.I), "GitHub"),
    (re.compile(r"गिट\s*हब"), "GitHub"),
    (re.compile(r"\bwhat'?s\s+app\b", re.I), "WhatsApp"),
    (re.compile(r"(?:व्हाट्स\s*एप|वॉट्स\s*एप|वाट्स\s*एप)"), "WhatsApp"),
    (re.compile(r"\bchat\s+g\s*p\s*t\b", re.I), "ChatGPT"),
    (re.compile(r"चैट\s*जीपीटी"), "ChatGPT"),
    (re.compile(r"\b(?:vs\s+code|visual\s+studio\s+code)\b", re.I), "VS Code"),
    (re.compile(r"\byou\s+tube\b", re.I), "YouTube"),
    (re.compile(r"यूट्यूब"), "YouTube"),
    (re.compile(r"\bcos\s*mic\b", re.I), "Cosmic"),
    (re.compile(r"(?:कॉस्मिक|कोस्मिक)"), "Cosmic"),
    (re.compile(r"\bfree\s+fall\b", re.I), "Freefall"),
    (re.compile(r"फ्री\s*फॉल"), "Freefall"),
    (re.compile(r"\bsky\s+dive\b", re.I), "Skydive"),
    (re.compile(r"स्काई\s*डाइव"), "Skydive"),
    (re.compile(r"\bspot\s+ify\b", re.I), "Spotify"),
    (re.compile(r"\blinked\s+in\b", re.I), "LinkedIn"),
)

_USAGE_CONTEXT = re.compile(
    r"\b(?:usage|model|models|credit|credits|balance|activity|kitna|use\s+hua|check|limit|quota|dashboard)\b",
    re.I,
)
_DESKTOP_WORD = re.compile(r"\bdesktop\b", re.I)

_BASE_VOCAB = (
    "Cosmic",
    "OpenRouter",
    "YouTube",
    "WhatsApp",
    "ChatGPT",
    "GitHub",
    "VS Code",
    "Chrome",
    "Freefall",
    "Skydive",
    "Panda",
    "dashboard",
    "activity",
)


def load_user_lexicon(data_dir: str | Path | None = None) -> dict[str, str]:
    """Load optional user lexicon JSON mapping wrong phrases -> right terms."""
    root = Path(data_dir).expanduser() if data_dir else (Path.home() / ".freefall")
    path = root / LEXICON_FILE
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        if isinstance(k, str) and isinstance(v, str):
            ks, vs = k.strip(), v.strip()
            if 0 < len(ks) <= 80 and 0 < len(vs) <= 80:
                out[ks] = vs
        if len(out) >= 64:
            break
    return out


def normalize_tech_terms(text: str, *, custom: dict[str, str] | None = None) -> str:
    """Normalize common Hinglish and technical STT mishearings."""
    if not text:
        return ""
    out = text
    for pattern, repl in _DEFAULT_TERMS:
        out = pattern.sub(repl, out)
    if custom:
        for wrong, right in sorted(custom.items(), key=lambda kv: len(kv[0]), reverse=True):
            if not wrong or not right:
                continue
            pat = re.compile(rf"(?<!\w){re.escape(wrong)}(?!\w)", re.I)
            out = pat.sub(right, out)
    if "openrouter" in out.lower() and _USAGE_CONTEXT.search(out):
        out = _DESKTOP_WORD.sub("dashboard", out)
    return " ".join(out.split())


def stt_vocab_hint(custom: dict[str, str] | None = None) -> str:
    """Compact vocabulary hint injected into cloud STT prompts."""
    terms = list(_BASE_VOCAB)
    seen = {t.lower() for t in terms}
    if custom:
        for val in custom.values():
            clean = val.strip()
            if clean and clean.lower() not in seen:
                terms.append(clean)
                seen.add(clean.lower())
            if len(terms) >= len(_BASE_VOCAB) + 10:
                break
    return "Common terms: " + ", ".join(terms) + "."
