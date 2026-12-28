"""Context-aware single-turn onboarding brain for Cosmic.

Reads JSON from stdin:
  {"seq": 1, "step": 1, "text": "...", "state": {"name": "", "age": null, ...}}

Prints JSON to stdout:
  {
    "ok": true, "seq": 1, "intent": "answer",
    "reply": "Warm short human line acknowledging the user & asking what's next.",
    "extracted": {"name": null, "age": null, "discovery": null, "prefs": null, "theme": null, "confirm": false},
    "voice_key": "step2_age"
  }

Never prints, logs, or returns API keys.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

ALLOWED_THEMES = {"cosmic", "aurora", "ocean", "sunset", "emerald", "frost"}
ALLOWED_VOICE_KEYS = {
    "step1_morning",
    "step1_afternoon",
    "step1_evening",
    "step1_hear_yes",
    "step1_retry",
    "step2_age",
    "step2_retry",
    "step3_discovery",
    "step3_retry",
    "step4_prefs",
    "step4_retry",
    "step5_theme",
    "step5_retry",
    "step6_ready",
    "wait_pause",
    "mic_check_generic",
}

SYSTEM_PROMPT = """You are Cosmic's warm, natural, intelligent onboarding voice assistant.
The user is setting up Cosmic via voice or text (may speak English, Hindi, or Hinglish).
Your job is to understand what the user ACTUALLY meant — NEVER copy confusion, questions, or filler into profile fields!

Profile slots (keep null unless the user clearly provided a REAL valid value in THIS message):
- name: Real person's first/full name (1-3 words, no digits, no questions, never "Can You", "What", "Hello", "Test", "Friend", "Yes", "No"). Strip phrases like "my name is", "I am", "mera naam ... hai".
- age: Integer 5..120 if user clearly gave their age (digits or spoken words).
- discovery: Where they heard about Cosmic (e.g. "YouTube", "Instagram Reels", "A friend", "Google Search", "GitHub"). Never filler like "what", "huh", "wait", "hello".
- prefs: What they want help with / preferences (e.g. "Coding and Hindi", "Video editing", "Study notes", "Daily workflow"). Never "what", "huh", "sorry", "ok", "yes", "no", "wait", or questions.
- theme: One of "cosmic", "aurora", "ocean", "sunset", "emerald", "frost" (map dark/black/gold->cosmic, purple/violet->aurora, blue/cyan/teal->ocean, orange/pink/red/warm->sunset, green/mint->emerald, white/light/bright->frost).
- confirm: true ONLY if all 5 fields are filled (or on step 6) and the user clearly says yes/start/go/haan/chalo/enter.

Intent:
- "answer": gave valid value for one or more slots (you can extract MULTIPLE slots from one sentence!).
- "mic_check": asked if you can hear/listen ("can you hear me", "sun rahe ho", "are you there").
- "repeat": said "what", "huh", "sorry", "pardon", "repeat", "kya", "dobara", "samajh nahi aaya".
- "pause": asked to wait/hold on/ek second/ruko.
- "skip": explicitly asked to skip the current step.
- "question": asked a question about Cosmic or setup (answer briefly in 1 warm sentence, then gently return to the next missing slot).
- "chatter": greetings, fillers, random noise.

Voice key (pick the BEST matching pre-recorded clip for the NEXT thing to say):
- mic_check on step 1 -> "step1_hear_yes"; on step 2+ -> "mic_check_generic"
- pause -> "wait_pause"
- retry on step N -> "step1_retry" | "step2_retry" | "step3_retry" | "step4_retry" | "step5_retry"
- next missing slot after applying extracted values -> "step1_afternoon" | "step2_age" | "step3_discovery" | "step4_prefs" | "step5_theme" | "step6_ready"

Return ONLY valid JSON:
{
  "intent": "answer|mic_check|repeat|pause|skip|question|chatter",
  "reply": "1 short warm natural sentence (max 18 words, human tone, no emojis)",
  "extracted": {
    "name": null,
    "age": null,
    "discovery": null,
    "prefs": null,
    "theme": null,
    "confirm": false
  },
  "voice_key": "step2_age"
}"""


def _load_keys() -> dict[str, str]:
    keys: dict[str, str] = {}
    for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENROUTER_API_KEY", "OPENAI_API_KEY"):
        val = os.environ.get(k, "").strip()
        if val:
            keys[k] = val
    candidates: list[Path] = []
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if local:
        candidates.append(Path(local) / "Freefall" / ".env")
    # Also check repo root .env (two levels above src/freefall)
    candidates.append(Path(__file__).resolve().parents[2] / ".env")
    for p in candidates:
        if not p.is_file():
            continue
        try:
            for raw in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw.strip().lstrip("\ufeff")
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and v and k not in keys:
                    keys[k] = v
        except OSError:
            continue
    return keys


def _sanitize_result(raw: dict[str, Any], seq: int) -> dict[str, Any]:
    ex_in = raw.get("extracted") if isinstance(raw.get("extracted"), dict) else {}
    name = ex_in.get("name")
    if isinstance(name, str):
        name = " ".join(name.strip().split()[:3])
        if len(name) < 2 or any(ch.isdigit() for ch in name) or "?" in name:
            name = None
    else:
        name = None

    age_raw = ex_in.get("age")
    age: int | None = None
    if isinstance(age_raw, (int, float)) and not isinstance(age_raw, bool):
        n = int(age_raw)
        if 5 <= n <= 120:
            age = n
    elif isinstance(age_raw, str) and age_raw.strip().isdigit():
        n = int(age_raw.strip())
        if 5 <= n <= 120:
            age = n

    disc = ex_in.get("discovery")
    disc = disc.strip()[:28] if isinstance(disc, str) and len(disc.strip()) >= 2 else None

    prefs = ex_in.get("prefs")
    prefs = prefs.strip()[:30] if isinstance(prefs, str) and len(prefs.strip()) >= 2 else None

    theme = ex_in.get("theme")
    theme = theme.strip().lower() if isinstance(theme, str) else None
    if theme not in ALLOWED_THEMES:
        theme = None

    confirm = bool(ex_in.get("confirm", False))
    intent = str(raw.get("intent") or "chatter").strip().lower()
    if intent not in {"answer", "mic_check", "repeat", "pause", "skip", "question", "chatter"}:
        intent = "chatter"

    reply = str(raw.get("reply") or "").strip()
    if len(reply) > 160:
        reply = reply[:157].rstrip() + "..."

    vkey = str(raw.get("voice_key") or "").strip()
    if vkey not in ALLOWED_VOICE_KEYS:
        vkey = "step1_retry"

    return {
        "ok": True,
        "seq": seq,
        "intent": intent,
        "reply": reply,
        "extracted": {
            "name": name,
            "age": age,
            "discovery": disc,
            "prefs": prefs,
            "theme": theme,
            "confirm": confirm,
        },
        "voice_key": vkey,
    }


def _call_gemini(api_key: str, user_msg: str) -> dict[str, Any] | None:
    url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"
    payload = {
        "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": user_msg}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.25,
            "maxOutputTokens": 180,
        },
    }
    r = httpx.post(url, params={"key": api_key}, json=payload, timeout=5.5)
    if r.status_code != 200:
        return None
    data = r.json()
    text = data["candidates"][0]["content"]["parts"][0]["text"]
    return json.loads(text)


def _call_openai(api_key: str, user_msg: str) -> dict[str, Any] | None:
    payload = {
        "model": "gpt-4o-mini",
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        "response_format": {"type": "json_object"},
        "temperature": 0.25,
        "max_tokens": 180,
    }
    r = httpx.post(
        "https://api.openai.com/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json=payload,
        timeout=5.5,
    )
    if r.status_code != 200:
        return None
    text = r.json()["choices"][0]["message"]["content"]
    return json.loads(text)


def _call_openrouter(api_key: str, user_msg: str) -> dict[str, Any] | None:
    payload = {
        "model": "google/gemini-2.5-flash-lite",
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        "response_format": {"type": "json_object"},
        "temperature": 0.25,
        "max_tokens": 180,
    }
    r = httpx.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json=payload,
        timeout=5.5,
    )
    if r.status_code != 200:
        return None
    text = r.json()["choices"][0]["message"]["content"]
    return json.loads(text)


def main() -> int:
    try:
        req = json.loads(sys.stdin.read() or "{}")
    except Exception:
        print(json.dumps({"ok": False, "seq": 0, "error": "bad_input"}))
        return 0
    seq = int(req.get("seq") or 0)
    step = int(req.get("step") or 1)
    text = str(req.get("text") or "").strip()
    state = req.get("state") if isinstance(req.get("state"), dict) else {}
    if not text:
        print(json.dumps({"ok": False, "seq": seq, "error": "empty_text"}))
        return 0

    keys = _load_keys()
    user_msg = json.dumps(
        {"current_step": step, "current_state": state, "user_message": text},
        ensure_ascii=False,
    )
    raw: dict[str, Any] | None = None
    try:
        gkey = keys.get("GEMINI_API_KEY") or keys.get("GOOGLE_API_KEY") or ""
        if gkey:
            raw = _call_gemini(gkey, user_msg)
    except Exception:
        raw = None
    if raw is None:
        try:
            okey = keys.get("OPENAI_API_KEY") or ""
            if okey:
                raw = _call_openai(okey, user_msg)
        except Exception:
            raw = None
    if raw is None:
        try:
            orkey = keys.get("OPENROUTER_API_KEY") or ""
            if orkey:
                raw = _call_openrouter(orkey, user_msg)
        except Exception:
            raw = None

    if not isinstance(raw, dict):
        print(json.dumps({"ok": False, "seq": seq, "error": "no_llm_response"}))
        return 0
    print(json.dumps(_sanitize_result(raw, seq), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
