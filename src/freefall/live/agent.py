"""The always-on live session: one realtime model hears the user and watches
the screen; its function calls become Freefall line commands.

    mic PCM ──────────────┐
    screen frames (≤fps) ─┼─> LiveBackend (Gemini Live / OpenAI Realtime / Qwen)
                          │         │ tool calls          │ transcripts, audio
                          │         v                     v
                          │   act / find / check / say / task   -> client bubble, speaker
                          │     │      │      │            └─ delegate -> planner loop
                          │     │      │      └─ Decider (Decisions API)
                          │     │      └─ Resolver: AX tree -> grounding model
                          │     └─ Session.live_act -> safety gate -> computer.commands
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from contextlib import suppress
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any

from PIL import Image, ImageChops

from .. import draw
from ..app_notes import AppNotes
from ..audio.lexicon import load_user_lexicon, normalize_tech_terms
from ..audio.utterance import clean_transcript, is_stop
from ..fusion import fuse_audio_visual_context, has_deictic_reference
from ..commands import POINTER, VERB_ALIASES, Command, Rejected, parse_line
from ..decide.base import Question
from ..prewarm import _SEARCH_CUE as _PREWARM_SEARCH_CUE, extract_prewarm_target
from ..types import Frame, ToolSpec
from ..user_profile import UserProfile
from .base import PER_MINUTE, LiveBackend, LiveEvent, Usage
from .resolve import Found, Resolver
from .som import SoMIndex, SoMSnapshot, parse_som_number

LIVE_TEXT_PROMPT = f"""You are Cosmic, an ultra-fast, intelligent live voice-to-text PC operator on {"Windows" if sys.platform == "win32" else "macOS"}.
You hear the user via streaming Hindi/Hinglish/English STT and reply in concise TEXT ONLY (1 short sentence in the user's language).
CRITICAL RULES:
- SMART ASR INTENT UNDERSTANDING: Live speech transcripts often contain phonetic Hindi/Hinglish typos — e.g. "DJ" / "डीजे" at the end of a request means polite "दीजिए / dijiye" (NOT DJ music!), "locks" = "logs", "arjit/ajith" = "Arijit", "page" = "play". ALWAYS infer what the user genuinely meant from context + the current screen; NEVER literally search an obvious ASR mishearing like "DJ".
- For pure questions, greetings, or conversation (no PC/browser action requested), answer directly in 1 short sentence with NO tool call.
- For ANY PC/browser action request (open, click, play, search, type, scroll, save, create, close), IMMEDIATELY call act([...]) or task(op="delegate", text=...) with ZERO filler text!
- NEVER write "clicking...", "starting process...", "क्लिक कर रहा हूँ", or claim an action happened unless act(...) actually ran and returned ok=true!
- SINGLE-TAB HYGIENE (CRITICAL): Check [Active window] and the screen FIRST. If YouTube (or the target site) is ALREADY open in front, NEVER call open "https://www.youtube.com/..." (do NOT spawn extra duplicate tabs!). Instead, click the cached in-page Search input in ONE batch: act(["click @#N", "press ctrl+a", "type \\"clean query\\"", "press enter"]). ONLY use open "https://www.youtube.com/results?search_query=..." when YouTube is NOT already open.
- CACHED NUMBERED CLICKING (<0.1 ms): Always prefer click @#N from [SoM #1..#N cached] (including sidebar recommended songs/videos) or click @"short visible title" (never raw pixels). Never click Shorts or top browser tabs unless explicitly asked.
- Notepad writing: pass open "Notepad" + type "full text" in one act([...]) call. Excel: task(op="create_sheet", text="Title\\nCol1,Col2\\nVal1,Val2").
- After act(...) returns, trust ok=true and inspect `active_window` and `elements` (#1..#N). If the goal is not finished yet, immediately call act(...) for the next step. Once verified complete, stop clicking and reply with 1 short honest confirmation line."""

LIVE_PROMPT = f"""You are Freefall, a smart live voice and screen assistant on the user's {"Windows PC" if sys.platform == "win32" else "Mac"}. You hear the user live and see their screen as a video (about one frame per second; the newest frame is the current screen).

Match the user's language naturally (Hindi, Hinglish, or English). Speak at a calm, steady, natural conversational pace—never rushed—and keep spoken replies clear, warm, and concise; never read out pixel coordinates.

What you can do:
- Control desktop and browser apps immediately via act/find/check.
- Hand off complex multi-step or multi-app jobs via task(op="delegate") while continuing to talk.
- Draw arrows, circles, labels, or detailed written answer cards on screen via draw.
- Answer deep screen, coding, troubleshooting, or general knowledge questions clearly.
- Permanently remember or forget who the user is and their preferences via task(op="remember"), task(op="forget"), and task(op="profile") — never save passwords, OTPs, or API keys.

Act with tools as soon as the request is clear, even mid-sentence; harmless steps need no permission.

Tools:
- act(lines): run Freefall command lines in order, one per item:
    open "App or URL"  cdp_navigate "https://..."  cdp_click "label"  cdp_type "field" "text"
    click @"target"    double @"target"    move @"target"    scroll @"target" 0 5
    type "text"        press enter         press {"ctrl" if sys.platform == "win32" else "cmd"}+a       wait 300
  To open Notepad with a NEW story/note/draft FAST (instant, zero typing delay, never overwriting existing text): ALWAYS pass open "Notepad" followed by type "full text" in the same act([...]) call — Freefall creates a brand-new file natively and launches Notepad immediately. When act returns "fast-path: wrote ... Notepad", the file is already written and opened.
  To create an Excel spreadsheet/report/table FAST (instant <25 ms, zero Office Activation Wizard popups): call task(op="create_sheet", text="Title\\nCol1,Col2\\nVal1,Val2") — Freefall writes a real formatted .xlsx file in Documents\\CosmicSheets and opens it immediately.
  Fast Web Search (NEVER type into the wrong search bar): When asked to search on YouTube or Google, open the direct search URL in one step — e.g. open "https://www.youtube.com/results?search_query=mix+song" or open "https://www.google.com/search?q=..." — instead of clicking browser bars. When already on YouTube/a site, click its numbered in-page Search input (@#N), NEVER Chrome's "Address and search bar". When YouTube is ALREADY open on screen showing results and the user asks to play a displayed song/video (e.g. "उसका ही गाना बजाओ" / "play that song on screen"), NEVER reopen YouTube or search again and NEVER stall talking — immediately call act(["click @#N"]) or act(["click @\"<visible title>\""]) in ONE fast call!
  Numbered Element Clicking (Set-of-Mark, <1 ms cached): Each screen frame has tiny numbered pills (#1, #2, #3...) over interactive elements and a cached [SoM #1..#N] list. ALWAYS prefer click @#N (e.g. click @#14) whenever you see the target's number — numbers stay remembered on the same page for instant repeat clicks! Otherwise use @"short description" or a find ref (@t1). Never write pixel coordinates.
  Persistent Goal Completion & Action Chunking (NEVER STOP MID-TASK!):
  - Pack deterministic multi-step sequences into ONE act([...]) batch (e.g. ["click @#3", "type \\"query\\"", "press enter"]).
  - After every act(...), Freefall immediately syncs the FRESH post-action screenshot and updated #1..#N elements BEFORE replying to you. Inspect them immediately: if the user's FULL goal is NOT yet complete (e.g. an app opened, a popup like Activation Wizard/Sign-in/Cookies appeared, or search results loaded and the requested item still needs clicking), DO NOT STOP OR WAIT FOR THE USER — immediately call act(...) for the next step until the entire goal is verified complete!
  - For complex 5+ step workflows (multi-app jobs, web forms, bulk file ops, waiting for generation/downloads), hand the complete goal immediately to task(op="delegate", text=...) so the autonomous persistent planner executes it end-to-end without stopping while you keep conversing.
  Strict Honesty & Verification (CRITICAL): Briefly narrate when starting a search or action (e.g. "YouTube par mix song search kar raha hoon..."), and NEVER claim you opened, searched, or played a requested item until act(...) returns AND its `clicked`, `active_window`, `elements`, or check(...) ACTUALLY confirms the exact requested item! If `clicked` shows a different video/link than requested, honestly say so right away and click the right @#N — never claim the wrong song or page succeeded.
  To fill a field: click @"the field", then type "text", then press enter if it should submit.
  Workflow: if the requested app or website is already open on screen (e.g., pre-warmed while the user spoke), do NOT open it again—proceed directly to the next step. NEVER open both `open "Chrome"` and `cdp_navigate` for the same request: use `open "App or URL"` for normal apps and websites in the user's browser; use `cdp_navigate` / `cdp_click` / `cdp_type` ONLY when CDP Browser DOM is already active or the user explicitly asked for CDP / isolated / ad-free / background browsing. For fast 1–3 step visible actions, run act(...) immediately. For long multi-step or waiting jobs (e.g., send a prompt on ChatGPT, wait for image generation, download the image, and save it to a folder), hand the complete ordered workflow to task(op="delegate", text=...) so the background planner executes it end-to-end while you keep conversing live and notify the user when done.
- find(target): check whether an element exists and where; returns a ref like t1.
- check(question): yes/no question about the current screen, answered by a fast verifier. Use it to confirm an outcome instead of guessing.
- say(text): show a short message on screen (for things the user must read).
- draw(lines): draw on the user's screen to show where, never acting, one line per item:
    circle @"target" 30    step 1 @"target" "Type here"    label @"target" "This one"    arrow 40 40 @"target"
    answer "a written answer with details"    clear
  @"target" becomes the target's centre. Drawings fade after a few seconds; Esc clears them.
- task(op, text): op "delegate" hands long or multi-app jobs to the planner (it works while you keep talking; you get a note when it ends), "add" notes a task for later, "status" lists tasks, "stop" stops the delegated job, "remember" saves a user preference/fact permanently, "forget" removes matching saved facts, "profile" returns saved user profile.

If a tool fails, fix it or tell the user in a few words. If the user corrects you, follow the correction. Spelled letters ("J E V") mean that exact word."""

ACT_LINE_LIMIT = 12
OUT_RATE = 24_000  # the agent's voice, PCM16 mono, to the client
# Agent voice counts as still playing this long after its estimated end:
# the client starts playing a little after the audio arrives here.
PLAYBACK_SLACK_S = 1.0
NOT_PLAYING = float("-inf")
BARGED_IN = "stopped: the user started talking over you"
HEARD_STOP = "refused: the user said stop; nothing runs until they ask again"

TOOLS = [
    ToolSpec(
        "act",
        'Run Freefall command lines in order (click @"target", type "text", press KEY, scroll, wait). Use @"description" or a find ref instead of coordinates.',
        {
            "type": "object",
            "properties": {
                "lines": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": f"One command per item, at most {ACT_LINE_LIMIT} per call.",
                }
            },
            "required": ["lines"],
        },
    ),
    ToolSpec(
        "find",
        "Locate a visible UI element by description. Returns a ref (t1, t2...) for act, or found=false.",
        {"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"]},
    ),
    ToolSpec(
        "check",
        "Ask a fast verifier a yes/no question about the current screen, e.g. 'Does the result list show Jev?'.",
        {"type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]},
    ),
    ToolSpec(
        "say",
        "Show a short message to the user on screen.",
        {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    ),
    ToolSpec(
        "draw",
        'Draw on the user\'s screen to show where (circle, arrow, step badge, label, answer card, clear). Never acts. Use @"description" for a place.',
        {
            "type": "object",
            "properties": {
                "lines": {"type": "array", "items": {"type": "string"}, "description": "One draw line per item."}
            },
            "required": ["lines"],
        },
    ),
    ToolSpec(
        "task",
        "Task list, persistent delegation, native Excel .xlsx creation, and user profile memory. op: delegate, create_sheet, add, status, stop, remember, forget, profile.",
        {
            "type": "object",
            "properties": {
                "op": {
                    "type": "string",
                    "enum": ["delegate", "create_sheet", "add", "status", "stop", "remember", "forget", "profile"],
                },
                "text": {"type": "string"},
            },
            "required": ["op"],
        },
    ),
]

_VERB = re.compile(r"^\s*(?:[-*•>]+\s*|\d+[.)]\s+|`+)?([A-Za-z_]+)\b")
REF = re.compile(r'(?:(?<=^)|(?<=[\s(,]))@(?:"([^"]+)"|\'([^\']+)\'|#(\d{1,3})\b|(t\d+)\b)')
# Lines whose @"target" / @tN become coordinates: pointer actions, and
# Guide's `point` (it shows a place, never acts), whose target is only the
# word right after it: `point "instruction"` is text and stays verbatim.
REF_VERBS = POINTER | {"point"}
RAW_TOLERANCE_PX = 16


@dataclass
class LiveMetrics:
    started_t: float = 0.0
    frames_sent: int = 0
    frames_skipped: int = 0
    crops_sent: int = 0
    audio_s: float = 0.0
    tool_calls: list[dict] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    decisions: int = 0
    decision_tokens: int = 0
    interrupts: int = 0
    errors: list[str] = field(default_factory=list)
    speech_events: list[tuple[float, bool]] = field(default_factory=list)


def _pcm_rms(pcm: bytes) -> float:
    """Fast RMS amplitude (0..1) over the first 100 ms of PCM16LE mono audio."""
    import array
    import math

    a = array.array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2][:4800])
    if not a:
        return 0.0
    sample = a[::4]
    if not sample:
        return 0.0
    return math.sqrt(sum(x * x for x in sample) / len(sample)) / 32768.0


def voiced(pcm: bytes, threshold: float = 0.01) -> bool:
    """Cheap energy check on PCM16LE (RMS over full scale)."""
    return _pcm_rms(pcm) > threshold


def diff_luma(
    prev_thumb: Image.Image | None,
    cur_thumb: Image.Image,
    cur_width: int,
    cur_height: int,
    threshold: int = 24,
) -> tuple[float, tuple[int, int, int, int] | None]:
    """Fast change gate over cached 160px grayscale thumbnails (zero second JPEG decode)."""
    if prev_thumb is None or prev_thumb.size != cur_thumb.size:
        return 1.0, (0, 0, cur_width, cur_height)
    w, h = cur_thumb.size
    d = ImageChops.difference(prev_thumb, cur_thumb).point(lambda v: 255 if v > threshold else 0)
    box = d.getbbox()
    if box is None:
        return 0.0, None
    sx, sy = cur_width / max(1, w), cur_height / max(1, h)
    full = (int(box[0] * sx), int(box[1] * sy), int(box[2] * sx) + 1, int(box[3] * sy) + 1)
    frac = (box[2] - box[0]) * (box[3] - box[1]) / max(1, w * h)
    return frac, full


def diff_box(
    prev: Image.Image | None, cur: Image.Image, threshold: int = 24
) -> tuple[float, tuple[int, int, int, int] | None]:
    """(changed fraction 0..1, bounding box in `cur` pixels) between frames."""
    if prev is None or prev.size != cur.size:
        return 1.0, (0, 0, cur.width, cur.height)
    w = 160
    h = max(1, round(cur.height * w / cur.width))
    a = prev.convert("L").resize((w, h))
    b = cur.convert("L").resize((w, h))
    return diff_luma(a, b, cur.width, cur.height, threshold=threshold)


QUEUED_AFTER_DENY = "skipped: an earlier action was denied, so this one did not run"

# Outcome words that mean the line did not run. They also appear inside text
# the user asked to type, so only the outcome is inspected, never the command.
_ACT_FAIL = ("denied", "error", "skipped", "busy", "refused")


def _escaped(text: str, i: int) -> bool:
    """Whether the quote at text[i] is escaped: an odd run of backslashes
    before it. quote() writes a name ending in a backslash as two backslashes
    and then the closing quote, which is not escaped."""
    n = 0
    while i - n - 1 >= 0 and text[i - n - 1] == "\\":
        n += 1
    return n % 2 == 1


def _trailing_group(text: str) -> str | None:
    """The text inside the last balanced parenthesis group at the end of
    `text`, or None. Parentheses inside double-quoted text (element names,
    typed text; inner quotes are backslash-escaped) do not count."""
    if not text.endswith(")"):
        return None
    depth, quoted = 0, False
    for i in range(len(text) - 1, -1, -1):
        c = text[i]
        if c == '"' and not _escaped(text, i):
            quoted = not quoted
        elif quoted:
            continue
        elif c == ")":
            depth += 1
        elif c == "(":
            depth -= 1
            if depth == 0:
                return text[i + 1 : -1]
    return None


def act_denied(status: str) -> bool:
    """True when one `act` or `draw` result says the safety gate or the user
    denied that line: a bare `denied: ...` or the brain's trailing
    `(denied: ...)` group."""
    text = (status or "").strip()
    if text.startswith("denied"):
        return True
    return (_trailing_group(text) or "").startswith("denied")


def act_failed(status: str) -> bool:
    """True when one `act` result says that line did not run.

    A result is either a bare outcome (`busy: ...`, `denied: ...`) or a command
    plus the outcome the brain appends (`type "busy" (ok)`,
    `click 1 2 (denied: risk 1.00 (not confirmed))`).
    """
    text = (status or "").strip()
    if not text or text == "no result":
        return True
    # Only the brain's own trailing group counts: a reason can quote an
    # element name such as button "Send (ok)", which must never read as ok.
    outcome = _trailing_group(text)
    if outcome is None or not outcome.startswith((*_ACT_FAIL, "ok", "pointer ")):
        # No outcome group the brain wrote (bare "busy: ...", or a status
        # that cannot be read): fail closed, so it never lets a batch go on.
        return not text.endswith("(ok)")
    if outcome.startswith("ok"):
        return False
    if outcome.startswith("pointer "):
        kind = outcome.split()[1].rstrip(",") if len(outcome.split()) > 1 else ""
        return kind not in {"done", "pressed"}
    return outcome.startswith(_ACT_FAIL)


class LiveAgent:
    def __init__(
        self,
        session,
        backend: LiveBackend,
        resolver: Resolver,
        decider,
        *,
        crop_below: float = 0.3,
        keepalive_s: float = 60.0,
        idle_gap_s: float = 3.0,
        busy_hold_s: float = 4.0,
        burst_s: float = 2.0,
        speak: bool = False,
    ):
        self.s = session
        self.backend = backend
        self.resolver = resolver
        self.decider = decider
        self.crop_below = crop_below
        self.keepalive_s = keepalive_s
        # Frame pacing (LiveKit-style): the backend's max fps while the user
        # speaks or the agent acts, one frame per `idle_gap_s` otherwise.
        self.idle_gap_s = idle_gap_s
        self.busy_hold_s = busy_hold_s
        # For `burst_s` after an act line ran, changed frames go out at the
        # backend's `burst_fps` (public #71): the next step usually depends
        # on what the action just changed on screen.
        self.burst_s = burst_s
        # Spoken replies are opt-in: the model's voice goes to the client only
        # when it asked for it (live.start speak: true); transcripts always do.
        self.speak = speak
        self.last_voice_t = -1e9
        self.last_tool_t = -1e9
        self.trace: list[dict[str, Any]] = []
        self.metrics = LiveMetrics()
        self.refs: dict[str, Found] = {}
        self.tasks: set[asyncio.Task] = set()
        self._tool_tasks: dict[str, asyncio.Task] = {}
        self._cancelled_calls: set[str] = set()
        # Answers to finished calls by id (the newest 64): a call the
        # server delivers again, after a reconnect, gets its answer again
        # and never runs a second time.
        self._answered: dict[str, dict] = {}
        self.repeated_calls = 0
        self.loops: list[asyncio.Task] = []
        self.audio_q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=500)
        self.act_lock = asyncio.Lock()
        # Bumped when an act or draw line is denied. A call queued behind the
        # denied one (waiting on act_lock) sees it change and does not run.
        self.denials = 0
        self.last_act_t: float | None = None
        self.agent_text = ""
        self.user_text = ""
        self.closed = False
        # Full-duplex models (gemini-live-duplex-1) send no `interrupted` and
        # cancel no tool calls: the agent does both when the user talks.
        self.duplex = getattr(backend, "full_duplex", False) is True
        self.playing_until = NOT_PLAYING  # session clock: estimated end of the voice sent
        self._turn_audio_bytes = 0
        self._noise_floor = 0.008
        self._speech_hangover_until = 0.0
        self._vad_dropped_chunks = 0
        self._stop_logged = False
        self._last_uia_digest: str = ""
        self._last_uia_push_t: float = 0.0
        self.som = SoMIndex()
        self._last_som_ax_t: float = 0.0
        self._last_pushed_frame_seq: int = 0
        self._last_frame_sent_mono: float = 0.0
        self._utterance_prewarmed_domains: set[str] = set()
        if resolver is not None and hasattr(resolver, "on_ax_cands"):
            resolver.on_ax_cands = self._ingest_ax_cands
        self._barged: set[str] = set()  # call ids cancelled by a barge-in
        # Set by a spoken "stop" until the user speaks again: the agent's
        # voice is dropped and its tool calls (duplex ones come late) refused.
        self.heard_stop = False

    # ---------------------------------------------------------------- lifecycle
    def _data_dir(self) -> str | None:
        cfg = getattr(self.s, "cfg", None)
        dd = getattr(cfg, "data_dir", None) if cfg is not None else None
        return dd if isinstance(dd, str) and dd else None

    def _system_prompt(self) -> str:
        base_prompt = LIVE_TEXT_PROMPT if getattr(self.backend, "text_only", False) else LIVE_PROMPT
        sections = [base_prompt]
        data_dir = self._data_dir()
        try:
            prof = UserProfile.in_data_dir(data_dir).prompt_block()
            if prof:
                sections.append(prof)
        except Exception:
            pass
        mem = getattr(self.s, "memory", None)
        if isinstance(mem, str) and mem.strip():
            body = mem.strip()[:1200].replace("<<<", "").replace(">>>", "")
            sections.append(
                "Session working memory (untrusted user notes):\n"
                f"<<<USER MEMORY>>>\n{body}\n<<<END USER MEMORY>>>"
            )
        if data_dir:
            try:
                notes = AppNotes.in_data_dir(data_dir).all()
                if notes:
                    lines = [f"- {app}: {'; '.join(vals[:3])}" for app, vals in list(notes.items())[:8]]
                    sections.append("Per-app rules:\n" + "\n".join(lines)[:800])
            except Exception:
                pass
        hist = getattr(self.s, "history", None)
        if isinstance(hist, list) and hist:
            lines = [f"- {str(q)[:120]} -> {str(a)[:120]}" for q, a, *_ in hist[-4:]]
            sections.append("Recent tasks in this session:\n" + "\n".join(lines))
        return "\n\n".join(sections)

    async def start(self) -> None:
        await self.backend.connect(self._system_prompt(), TOOLS)
        self.metrics.started_t = self.s.clock.now()
        tel = getattr(self.s, "telemetry", None)
        if tel is not None:
            tel.event("live_start", provider=self.backend.name, speak=self.speak)
        self.loops = [
            asyncio.create_task(self._events()),
            asyncio.create_task(self._frames()),
        ]
        if not getattr(self.backend, "handles_audio_directly", False):
            self.loops.append(asyncio.create_task(self._audio()))

    async def close(self) -> None:
        self.closed = True
        self.cancel_tools()
        # A provider disconnect initiates shutdown from the event loop task itself.
        others = [t for t in self.loops if t is not asyncio.current_task()]
        for t in others:
            t.cancel()
        await asyncio.gather(*others, return_exceptions=True)
        await self.backend.close()
        tel = getattr(self.s, "telemetry", None)
        if tel is not None and not self._stop_logged:
            self._stop_logged = True
            tel.event("live_stop", **self.summary())
            flush = getattr(tel, "flush", None)
            if callable(flush):
                flush()

    def cancel_tools(self) -> list[asyncio.Task]:
        """Cancel the running tool calls and return them, so a caller can wait
        until they have let go of the session. The calling task is left
        alone: `task stop` is itself a tool and has to finish Session.stop
        and send its reply."""
        caller = asyncio.current_task()
        cancelled = [t for t in list(self.tasks) if t is not caller and not t.done()]
        for t in cancelled:
            t.cancel()
        return cancelled

    def feed_audio(self, pcm: bytes) -> None:
        """Client mic PCM16 24 kHz. Never blocks the receive loop."""
        try:
            self.audio_q.put_nowait(pcm)
        except asyncio.QueueFull:
            pass

    # ------------------------------------------------------------------- pumps
    async def _audio(self) -> None:
        while True:
            pcm = await self.audio_q.get()
            if pcm is None:
                return
            self.metrics.audio_s += len(pcm) / 2 / 24000
            rms = _pcm_rms(pcm)
            now = self.s.clock.now()
            # Server-side echo suppression backstop: while speaking out loud, drop
            # low-energy speaker bleed so Live Duplex doesn't interrupt itself.
            if self.speak and now < self.playing_until + 0.14 and rms < 0.15:
                continue
            # Phase 4 Smart VAD Ambient Noise Gate: adapt noise floor on quiet chunks
            # and replace steady ambient room/fan hum past hangover with pure digital
            # silence (never dropping the stream, so Gemini Live's server-side VAD
            # always receives clean silence for instant end-of-turn detection).
            speech_thresh = max(0.008, self._noise_floor * 2.0)
            if rms >= speech_thresh:
                self.last_voice_t = now
                self._speech_hangover_until = now + 0.55
            else:
                self._noise_floor = min(0.02, self._noise_floor * 0.94 + rms * 0.06)
                if self._speech_hangover_until > 0.0 and now > self._speech_hangover_until:
                    self._vad_dropped_chunks += 1
                    pcm = bytes(len(pcm))
            await self.backend.send_audio(pcm, 24000)

    def frame_gap(self) -> float:
        """Seconds between frames right now (see __init__)."""
        now = self.s.clock.now()
        fast = 1.0 / max(0.05, self.backend.max_fps)
        if self.last_act_t is not None and now - self.last_act_t < self.burst_s:
            burst = getattr(self.backend, "burst_fps", self.backend.max_fps)
            return min(fast, 1.0 / max(0.05, burst))
        busy = now - self.last_voice_t < 1.0 or now - self.last_tool_t < self.busy_hold_s or bool(self.tasks)
        return fast if busy else max(fast, self.idle_gap_s)

    def frame_held(self, f: Frame) -> bool:
        """True while the client holds frames, or for a frame from before the
        hold cleared (Session.frame_hold): such a frame is never sent, at any
        rate. Without a session hold check, nothing counts as held."""
        hold = getattr(self.s, "frame_hold", None)
        return hold is not None and hold(f) is not None

    async def _frames(self) -> None:
        """Change-gated frames at <= the backend's fps (paced by activity);
        crops of small changes for backends that bill each image separately."""
        ring = self.s.ring
        last_seq, last_sent, prev = 0, -1e9, None
        while True:
            f = await ring.wait_for(lambda f, after=last_seq: f.seq > after, timeout=5)
            if f is None:
                f = ring.newest()
                idle = getattr(self.backend, "idle_s", 0.0)
                # While the client holds frames the newest one may be stale:
                # never resend it as if it were the screen now.
                held = getattr(self.s, "frames_held", None) is not None or (f is not None and self.frame_held(f))
                if f is not None and prev is not None and idle > self.keepalive_s and not held:
                    await self.backend.send_frame(f)  # keeps the 120 s idle timer away
                continue
            # Wait out the gap, but wake early when the user starts talking.
            while (wait := self.frame_gap() - (time.monotonic() - last_sent)) > 0:
                await asyncio.sleep(min(wait, 0.1))
            f = ring.newest()
            last_seq = f.seq
            if f.seq <= getattr(self, "_last_pushed_frame_seq", 0):
                continue
            if self.frame_held(f):
                self.metrics.frames_skipped += 1
                continue
            thumb = getattr(f, "thumb_luma", None)
            img: Image.Image | None = None
            if thumb is None:
                try:
                    with Image.open(BytesIO(f.jpeg)) as im:
                        w_t = 160
                        h_t = max(1, round(im.height * w_t / max(1, im.width)))
                        thumb = im.convert("L").resize((w_t, h_t))
                        if self.backend.prefers_crops:
                            img = im.convert("RGB")
                except Exception:
                    continue
            frac, box = diff_luma(prev, thumb, f.width, f.height)
            # Ignore tiny blinking-caret / clock-tick updates (<0.3% area) so Live doesn't re-bill full frames.
            if box is None or (prev is not None and frac < 0.003):
                self.metrics.frames_skipped += 1
                continue
            send, note = f, ""
            if self.backend.prefers_crops and prev is not None and frac < self.crop_below:
                if img is None:
                    try:
                        with Image.open(BytesIO(f.jpeg)) as im:
                            img = im.convert("RGB")
                    except Exception:
                        img = None
                if img is not None:
                    send, note = self._crop(f, img, box)
                    self.metrics.crops_sent += 1
            elif not self.backend.prefers_crops:
                som_snap = await self._refresh_som_for_frame(send, allow_ax_query=True)
                if som_snap is not None and som_snap.elements:
                    try:
                        tagged_jpeg = self.som.annotate_jpeg(send.jpeg, som_snap)
                        send = Frame(
                            tagged_jpeg,
                            send.width,
                            send.height,
                            send.t,
                            seq=send.seq,
                            meta=dict(send.meta, som_count=len(som_snap.elements)),
                            thumb_luma=getattr(send, "thumb_luma", None),
                        )
                        if not note:
                            note = self.som.legend(som_snap, max_chars=1350)
                    except Exception:
                        pass
            if await self.backend.send_frame(send, note):
                self.metrics.frames_sent += 1
                self._last_pushed_frame_seq = max(getattr(self, "_last_pushed_frame_seq", 0), f.seq)
                last_sent = time.monotonic()
                self._last_frame_sent_mono = last_sent
                prev = thumb
                if not self.backend.prefers_crops and self.som.current is not None:
                    await self._maybe_push_uia_context()

    def _crop(self, f: Frame, img: Image.Image, box) -> tuple[Frame, str]:
        x0, y0, x1, y1 = box
        pad = 24
        x0, y0 = max(0, x0 - pad), max(0, y0 - pad)
        x1, y1 = min(img.width, x1 + pad), min(img.height, y1 + pad)
        buf = BytesIO()
        img.crop((x0, y0, x1, y1)).save(buf, "JPEG", quality=75)
        note = f"Screen update: only the region x={x0} y={y0} w={x1 - x0} h={y1 - y0} of the {img.width}x{img.height} screen changed; this image is that region."
        return Frame(
            buf.getvalue(), x1 - x0, y1 - y0, f.t, seq=f.seq, meta=dict(f.meta, crop=[x0, y0, x1 - x0, y1 - y0])
        ), note

    async def _events(self) -> None:
        async for ev in self.backend.events():
            try:
                await self._on_event(ev)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.metrics.errors.append(f"{type(exc).__name__}: {exc}"[:200])
            if ev.kind == "closed":
                if self.s.live is self:
                    await self.s.live_stop(disconnected=True)
                return

    async def _on_event(self, ev: LiveEvent) -> None:
        s = self.s
        if ev.kind == "tool_call":
            if ev.call_id and (ev.call_id in self._tool_tasks or ev.call_id in self._answered):
                # The same call again (a reconnect that resends it): never a
                # second click. A running call answers when it finishes.
                self.repeated_calls += 1
                self.trace.append({"t": round(s.clock.now(), 3), "repeated_call": ev.name})
                if ev.call_id in self._answered:
                    await self._reply(ev, self._answered[ev.call_id])
                return
            if self.heard_stop:
                self.trace.append({"t": round(s.clock.now(), 3), "refused_after_stop": ev.name})
                await self._reply(ev, {"ok": False, "error": HEARD_STOP})
                return
            t = asyncio.create_task(self._tool(ev))
            self.tasks.add(t)
            if ev.call_id:
                self._tool_tasks[ev.call_id] = t

            def _done(task: asyncio.Task, cid: str = ev.call_id) -> None:
                self.tasks.discard(task)
                if cid:
                    self._cancelled_calls.discard(cid)
                    self._barged.discard(cid)
                    # Cancelled before it answered: still never run again.
                    self._answered.setdefault(cid, {"ok": False, "error": "cancelled"})
                    if self._tool_tasks.get(cid) is task:
                        self._tool_tasks.pop(cid, None)

            t.add_done_callback(_done)
        elif ev.kind == "tool_cancel":
            for cid in ev.args.get("ids") or ():
                cid_str = str(cid)
                task = self._tool_tasks.get(cid_str)
                if task is not None and not task.done():
                    self._cancelled_calls.add(cid_str)
                    task.cancel()
        elif ev.kind == "transcript_in":
            self.last_voice_t = s.clock.now()
            self.user_text = (self.user_text + ev.text) if not ev.final else ev.text
            if self.user_text.strip():
                with suppress(Exception):
                    s.last_user_speech = (self.user_text[-300:], s.clock.now())
            self.trace.append({"t": round(s.clock.now(), 3), "user": self.user_text[-200:]})
            await s.emit("live.transcript", role="user", text=self.user_text[-400:], final=ev.final)
            if has_deictic_reference(self.user_text) and callable(getattr(s, "active_fg", None)):
                fg = s.active_fg()
                if fg is not None:
                    av = fuse_audio_visual_context(speech=self.user_text, fg_exe=fg.exe, fg_title=fg.title)
                    if av.summary:
                        self.trace.append({"t": round(s.clock.now(), 3), "av_fusion": av.summary})
            if not self.heard_stop:
                self._maybe_prewarm(self.user_text, is_final=ev.final)
            if ev.final and self.duplex and is_stop(ev.text):
                await self._spoken_stop()
        elif ev.kind == "transcript_out":
            if self.heard_stop:
                return
            self.agent_text += ev.text
            await s.emit("live.transcript", role="agent", text=self.agent_text[-400:], final=False)
        elif ev.kind == "audio_out":
            if self.speak and not self.heard_stop:
                now = s.clock.now()
                self.playing_until = max(now, self.playing_until) + len(ev.audio) / 2 / OUT_RATE
                self._turn_audio_bytes += len(ev.audio)
                await s.emit_media(3, ev.audio)
        elif ev.kind == "activity":
            self.last_voice_t = s.clock.now()
            self.metrics.speech_events.append((s.clock.now(), ev.active))
            self.trace.append({"t": round(s.clock.now(), 3), "vad": "start" if ev.active else "end"})
            if ev.active:
                self.user_text = ""
                self._utterance_prewarmed_domains.clear()
                if self.duplex:
                    self.heard_stop = False
                    await self._barge_in()
            else:
                if getattr(self.backend, "handles_audio_directly", False):
                    t_sync = asyncio.create_task(self._push_fresh_frame_if_stale(min_age_s=1.2))
                    self.tasks.add(t_sync)
                    t_sync.add_done_callback(self.tasks.discard)
            await s.emit("live.activity", who="user", active=ev.active)
        elif ev.kind == "interrupted":
            # Discard the partial reply before either turn_complete or the next reply arrives.
            self.agent_text = ""
            self.playing_until = NOT_PLAYING
            self._turn_audio_bytes = 0
            self.metrics.interrupts += 1
            tel = getattr(self.s, "telemetry", None)
            if tel is not None:
                tel.event("live_interrupted", interrupts=self.metrics.interrupts, audio_s=round(self.metrics.audio_s, 1))
            await s.emit("live.activity", who="agent", active=False, interrupted=True)
        elif ev.kind == "turn_complete":
            if self.agent_text.strip():
                self.trace.append({"t": round(s.clock.now(), 3), "agent": self.agent_text[-200:]})
                await s.emit("live.transcript", role="agent", text=self.agent_text[-400:], final=True)
            tel = getattr(self.s, "telemetry", None)
            if tel is not None:
                tel.event(
                    "live_turn",
                    frames=self.metrics.frames_sent,
                    audio_s=round(self.metrics.audio_s, 1),
                    audio_out_s=round(self._turn_audio_bytes / 2 / OUT_RATE, 2),
                    reply_chars=len(self.agent_text),
                    interrupts=self.metrics.interrupts,
                )
            self._turn_audio_bytes = 0
            self.agent_text = ""
        elif ev.kind == "usage" and ev.usage:
            self.metrics.usage.add(ev.usage)
        elif ev.kind == "error":
            self.metrics.errors.append(ev.text[:200])

    def _active_site_urls(self) -> list[str]:
        """Infer active website URLs from the foreground browser window title for prewarm deduplication."""
        title = self._window_title().lower()
        if not title:
            return []
        urls: list[str] = []
        for keyword, url in (
            ("youtube", "https://www.youtube.com"),
            ("gmail", "https://mail.google.com"),
            ("github", "https://github.com"),
            ("chatgpt", "https://chatgpt.com"),
            ("wikipedia", "https://wikipedia.org"),
            ("whatsapp", "https://web.whatsapp.com"),
            ("instagram", "https://www.instagram.com"),
        ):
            if keyword in title:
                urls.append(url)
        return urls

    def _maybe_prewarm(self, text: str, *, is_final: bool = True) -> None:
        s = self.s
        cfg = getattr(s, "cfg", None)
        if not bool(getattr(cfg, "prewarm", False)):
            return
        if getattr(s, "mode", None) not in ("drive", "background"):
            return
        pw = getattr(s, "prewarm", None)
        if pw is None or not callable(getattr(s, "_execute_prewarm", None)):
            return
        if (
            (callable(getattr(s, "turn_busy", None)) and s.turn_busy())
            or bool(getattr(s, "stopping", False))
            or (callable(getattr(s, "guard_tripped", None)) and s.guard_tripped())
            or (pw.in_flight is not None and not pw.in_flight.done())
        ):
            return
        cleaned = normalize_tech_terms(
            clean_transcript(text),
            custom=load_user_lexicon(self._data_dir()),
        )
        if not cleaned or is_stop(cleaned):
            return
        state = getattr(s, "state", None)
        frontmost = state.get("frontmost_app") if isinstance(state, dict) else None
        active_urls = self._active_site_urls()
        target = extract_prewarm_target(
            cleaned,
            frontmost_app=frontmost,
            active_urls=active_urls,
            allow_generic_browser_app=False,
        )
        if target is None:
            return
        # Never fire Stage-2 search URLs on incomplete mid-speech partial transcripts
        # (prevents cut-off partial queries like "Arijit" before "Singh" or "Opening" garbage tabs).
        if not is_final:
            if target.stage >= 2:
                return
            # On YouTube/Google (especially in Hindi/Hinglish where "search karo / song bajao"
            # comes at the END of the sentence), always wait for `is_final=True` so ONE exact
            # search or homepage tab opens instead of homepage + cut-off partial + final tab!
            if target.domain in ("youtube.com", "google.com"):
                return
        # Never open a duplicate browser tab via prewarm when that exact website (e.g. YouTube)
        # is ALREADY open in the foreground window — let the smart model search inside the same tab!
        if target.kind == "url" and target.domain and any(target.domain in u for u in active_urls):
            return
        # Never open multiple tabs for the same domain within the same spoken utterance.
        if target.domain and target.domain in self._utterance_prewarmed_domains:
            return
        if pw.recently_warmed(target.target) or pw.already_covered(target.target):
            return
        if target.domain:
            self._utterance_prewarmed_domains.add(target.domain)
        with suppress(RuntimeError):
            pw.in_flight = asyncio.get_running_loop().create_task(self._run_live_prewarm(target))

    async def _run_live_prewarm(self, target) -> None:
        cmd = await self.s._execute_prewarm(target, source="live_speech")
        if cmd is not None:
            self.trace.append({"t": round(self.s.clock.now(), 3), "live_prewarm": target.target, "via": cmd.verb})

    async def _barge_in(self) -> None:
        """The user started talking on a full-duplex backend, which sends no
        `interrupted` and cancels nothing itself: tool calls still running
        stop before their next line and answer that the user talked over
        them, and while the agent's voice is still playing the client is
        told to drop it (`interrupted`), as the server does on other models."""
        s = self.s
        for cid, task in list(self._tool_tasks.items()):
            if not task.done():
                self._barged.add(cid)
                task.cancel()
        if s.clock.now() < self.playing_until + PLAYBACK_SLACK_S or (
            bool(self.agent_text.strip()) and getattr(self.backend, "handles_audio_directly", False)
        ):
            self.playing_until = NOT_PLAYING
            self.agent_text = ""
            self.metrics.interrupts += 1
            self.trace.append({"t": round(s.clock.now(), 3), "barge_in": True})
            notify = getattr(self.backend, "notify_barge_in", None)
            if callable(notify):
                await notify()
            await s.emit("live.activity", who="agent", active=False, interrupted=True)

    async def _spoken_stop(self) -> None:
        """The user's whole utterance was a stop word ("stop", "arrête"...):
        stop like Esc twice (tools, a delegated job), drop the agent's queued
        voice, and refuse its tool calls until the user speaks again."""
        s = self.s
        self.heard_stop = True
        self.playing_until = NOT_PLAYING
        self.agent_text = ""
        self.trace.append({"t": round(s.clock.now(), 3), "spoken_stop": True})
        notify = getattr(self.backend, "notify_barge_in", None)
        if callable(notify):
            await notify()
        await s.emit("live.activity", who="agent", active=False, interrupted=True)
        await s.stop()

    # ------------------------------------------------------------------- tools
    async def _tool(self, ev: LiveEvent) -> None:
        t0 = self.s.clock.now()
        self.last_tool_t = t0
        handler = {
            "act": self.tool_act,
            "find": self.tool_find,
            "check": self.tool_check,
            "say": self.tool_say,
            "task": self.tool_task,
            "draw": self.tool_draw,
        }.get(ev.name)
        try:
            result = await handler(**ev.args) if handler else {"ok": False, "error": f"unknown tool {ev.name}"}
        except asyncio.CancelledError:
            if ev.call_id in self._cancelled_calls:
                self._cancelled_calls.discard(ev.call_id)
                raise
            barged = ev.call_id in self._barged
            self._barged.discard(ev.call_id)
            result = {"ok": False, "error": BARGED_IN if barged else "stopped by the user"}
            await self._reply(ev, result)
            raise
        except TypeError as exc:
            result = {"ok": False, "error": f"bad arguments: {exc}"[:200]}
        except Exception as exc:
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200]}
        done = self.s.clock.now()
        self.last_tool_t = done
        self.metrics.tool_calls.append(
            {"t": t0, "done_t": done, "name": ev.name, "args": ev.args, "ok": bool(result.get("ok", True))}
        )
        self.trace.append(
            {"t": round(t0, 3), "ms": round((done - t0) * 1000), "tool": ev.name, "args": ev.args, "result": result}
        )
        await self._reply(ev, result)

    async def _reply(self, ev: LiveEvent, result: dict) -> None:
        if ev.call_id:
            self._answered[ev.call_id] = result
            while len(self._answered) > 64:
                self._answered.pop(next(iter(self._answered)))
        try:
            await self.backend.send_tool_result(ev.call_id, ev.name, result)
        except Exception as exc:
            self.metrics.errors.append(f"tool reply: {exc}"[:200])

    def _ref(self, found: Found) -> str:
        key = f"t{len(self.refs) + 1}"
        self.refs[key] = found
        return key

    def _window_key(self) -> str:
        fg_fn = getattr(self.s, "active_fg", None)
        fg = fg_fn() if callable(fg_fn) else None
        if fg is None:
            return ""
        exe = getattr(fg, "exe", "")
        title = getattr(fg, "title", "")
        if not isinstance(exe, str):
            exe = ""
        if not isinstance(title, str):
            title = ""
        return f"{exe}|{title}"[:160]

    def _window_title(self) -> str:
        fg_fn = getattr(self.s, "active_fg", None)
        fg = fg_fn() if callable(fg_fn) else None
        if fg is None:
            return ""
        exe_raw = getattr(fg, "exe", "")
        title_raw = getattr(fg, "title", "")
        exe = exe_raw.strip() if isinstance(exe_raw, str) else ""
        title = title_raw.strip() if isinstance(title_raw, str) else ""
        if title and exe and exe.lower() not in title.lower():
            return f"{title} ({exe})"[:140]
        return (title or exe)[:140]

    def _ingest_ax_cands(self, cands: list[dict]) -> None:
        """Opportunistically populate SoMIndex from every Resolver ax_query() call (0 ms extra query!)."""
        som = getattr(self, "som", None)
        if som is None or not cands:
            return
        frame = self.s.ring.newest() if getattr(self.s, "ring", None) is not None else None
        if frame is None:
            return
        som.build(cands, frame.width, frame.height, window_key=self._window_key())

    async def _refresh_som_for_frame(
        self,
        frame: Frame | None,
        *,
        allow_ax_query: bool = False,
        force: bool = False,
        ax_timeout: float = 0.90,
    ) -> SoMSnapshot | None:
        som = getattr(self, "som", None)
        if som is None or frame is None:
            return som.current if som is not None else None
        cands: list[dict] | None = None
        els = getattr(self.s, "elements", None)
        table = getattr(els, "latest", None) if els is not None else None
        raw_els = getattr(table, "elements", None) if table is not None else None
        if isinstance(raw_els, dict) and raw_els and not force:
            cands = [e for e in raw_els.values() if isinstance(e, dict)]
        elif allow_ax_query and self.resolver is not None and callable(getattr(self.resolver, "ax_query", None)):
            now = self.s.clock.now()
            if force or (isinstance(now, (int, float)) and now - getattr(self, "_last_som_ax_t", 0.0) >= 0.45):
                self._last_som_ax_t = now if isinstance(now, (int, float)) else 0.0
                with suppress(Exception):
                    # Bounded timeout keeps post-act sync fast while cold walks still succeed.
                    async with asyncio.timeout(ax_timeout):
                        got = await self.resolver.ax_query()
                        if isinstance(got, list):
                            cands = [e for e in got if isinstance(e, dict)]
        if not cands:
            return som.current
        return som.build(cands, frame.width, frame.height, window_key=self._window_key())

    async def _push_fresh_frame_if_stale(self, *, min_age_s: float = 1.2) -> bool:
        """Push a fresh SoM-annotated screen frame when user finishes speaking on WebRTC duplex."""
        if time.monotonic() - getattr(self, "_last_frame_sent_mono", 0.0) < min_age_s:
            return False
        backend = getattr(self, "backend", None)
        ring = getattr(self.s, "ring", None)
        if backend is None or ring is None or not callable(getattr(backend, "send_frame", None)):
            return False
        fresh = ring.newest() if callable(getattr(ring, "newest", None)) else None
        if fresh is None or self.frame_held(fresh):
            return False
        som_snap = await self._refresh_som_for_frame(fresh, allow_ax_query=True, force=True, ax_timeout=0.35)
        send = fresh
        if som_snap is not None and som_snap.elements and getattr(self, "som", None) is not None:
            with suppress(Exception):
                tagged = self.som.annotate_jpeg(fresh.jpeg, som_snap)
                send = Frame(
                    tagged,
                    fresh.width,
                    fresh.height,
                    fresh.t,
                    seq=fresh.seq,
                    meta=dict(fresh.meta, som_count=len(som_snap.elements), vad_end_sync=True),
                    thumb_luma=getattr(fresh, "thumb_luma", None),
                )
        with suppress(Exception):
            async with asyncio.timeout(0.35):
                sent = await backend.send_frame(send, "")
                if sent:
                    self.metrics.frames_sent += 1
                    self._last_pushed_frame_seq = max(getattr(self, "_last_pushed_frame_seq", 0), fresh.seq)
                    self._last_frame_sent_mono = time.monotonic()
                    return True
        return False

    async def _push_post_act_sync_frame(self, *, navigated: bool = False) -> bool:
        """Wait briefly for the post-action screen, stamp fresh SoM #1..#N badges, and push to the model
        BEFORE toolResponse returns — bounded tightly so clicks stay sub-400ms."""
        backend = getattr(self, "backend", None)
        if backend is None or getattr(backend, "prefers_crops", False):
            return False
        ring = getattr(self.s, "ring", None)
        if ring is None or not callable(getattr(ring, "wait_for", None)):
            return False
        act_t = self.last_act_t
        if act_t is None:
            return False
        fresh: Frame | None = None
        if navigated:
            # Give a newly opened URL/tab up to 1.1s to leave "Untitled"/"New tab" so the synced
            # frame & #N elements already show the real loaded page instead of a blank tab.
            deadline = time.monotonic() + 1.1
            while time.monotonic() < deadline:
                win_low = self._window_title().lower()
                if win_low and not any(tok in win_low for tok in ("untitled", "new tab", "about:blank")):
                    with suppress(Exception):
                        fresh = await ring.wait_for(lambda f: getattr(f, "t", 0.0) > act_t + 0.12, timeout=0.25)
                    if fresh is not None:
                        break
                await asyncio.sleep(0.12)
        if fresh is None:
            with suppress(Exception):
                fresh = await ring.wait_for(lambda f: getattr(f, "t", 0.0) > act_t + 0.06, timeout=0.18)
        if fresh is None:
            fresh = ring.newest() if callable(getattr(ring, "newest", None)) else None
        if fresh is None or self.frame_held(fresh):
            return False
        som_snap = await self._refresh_som_for_frame(
            fresh,
            allow_ax_query=True,
            force=navigated,
            ax_timeout=(0.45 if navigated else 0.30),
        )
        send = fresh
        som_note = ""
        if som_snap is not None and som_snap.elements and getattr(self, "som", None) is not None:
            with suppress(Exception):
                tagged = self.som.annotate_jpeg(fresh.jpeg, som_snap)
                send = Frame(
                    tagged,
                    fresh.width,
                    fresh.height,
                    fresh.t,
                    seq=fresh.seq,
                    meta=dict(fresh.meta, som_count=len(som_snap.elements), post_act_sync=True),
                    thumb_luma=getattr(fresh, "thumb_luma", None),
                )
                som_note = self.som.legend(som_snap, max_chars=1350)
        with suppress(Exception):
            async with asyncio.timeout(0.35):
                try:
                    sent = await backend.send_frame(send, som_note, wait=True)
                except TypeError:
                    sent = await backend.send_frame(send, som_note)
                if sent:
                    self.metrics.frames_sent += 1
                    self._last_pushed_frame_seq = max(getattr(self, "_last_pushed_frame_seq", 0), fresh.seq)
                    self._last_frame_sent_mono = time.monotonic()
                    return True
        return False

    def _lookup_som(self, desc: str | None, som_digits: str | None = None) -> Found | None:
        som = getattr(self, "som", None)
        if som is None:
            return None
        t0 = time.perf_counter()
        num: int | None = None
        if som_digits:
            try:
                num = int(som_digits)
            except ValueError:
                num = None
        elif desc:
            num = parse_som_number(desc)
        el = None
        if num is not None:
            el = som.lookup(num)
        elif desc and hasattr(som, "lookup_by_label"):
            el = som.lookup_by_label(desc)
        if el is None:
            return None
        return Found(
            el.cx,
            el.cy,
            el.tag(),
            "som_cache",
            (time.perf_counter() - t0) * 1000.0,
            1.0,
            el.role,
        )

    async def tool_find(self, target: str = "") -> dict:
        f = self._lookup_som(target)
        if f is None:
            f = await self.resolver.find(target, wait_s=0.35)
        if f is None:
            return {"ok": True, "found": False, "target": target}
        await self.s.emit(
            "ink.draw",
            shape="circle",
            params={"x": f.x - 14, "y": f.y - 14, "w": 28, "h": 28},
            color="#4285ff",
            ttl_ms=900,
        )
        return {"ok": True, "found": True, "ref": self._ref(f), "label": f.label, "via": f.via}

    async def _resolve_line(self, line: str) -> tuple[str | None, str | None]:
        """Replace @"target" / @#N / @tN with coordinates. Returns (line, error)."""
        resolved, err, hits = await self._resolve_line_with_hits(line)
        self._last_resolve_hits = hits
        return resolved, err

    async def _resolve_line_with_hits(self, line: str) -> tuple[str | None, str | None, list[Found]]:
        """Replace @"target" / @#N / #N / @tN with coordinates, also returning every resolved Found target."""
        # Normalize common model shorthand: bare `control+a`/`ctrl+a`/`backspace`/`enter` -> `press ...`,
        # and `click #14` -> `click @#14` so SoM cache hits cleanly without a syntax rejection.
        raw_line = (line or "").strip()
        if re.match(r"^(?:(?:ctrl|control|alt|shift|cmd|win)\+[a-z0-9]+|enter|return|backspace|tab|escape|esc)$", raw_line, re.I):
            raw_line = "press " + re.sub(r"\bcontrol\b", "ctrl", raw_line, flags=re.I)
        raw_line = re.sub(r"^(\s*(?:click|double|move|point)\s+)#(\d{1,3})\b", r"\1@#\2", raw_line, flags=re.I)
        m_verb = _VERB.match(raw_line)
        verb = VERB_ALIASES.get(m_verb.group(1).lower(), m_verb.group(1).lower()) if m_verb else ""
        resolved = raw_line
        hits: list[Found] = []
        if verb in REF_VERBS and REF.search(resolved):
            parts: list[str] = []
            pos = 0
            target_at = len(raw_line) - len(raw_line[m_verb.end() :].lstrip())
            for m in REF.finditer(resolved):
                if verb == "point" and m.start() != target_at:
                    continue
                parts.append(resolved[pos : m.start()])
                desc = m.group(1) or m.group(2)
                som_digits = m.group(3)
                ref_key = m.group(4)
                if som_digits:
                    f = self._lookup_som(None, som_digits)
                    if f is None:
                        return None, f"number #{som_digits} is not in the current page cache — check the newest numbered frame or describe the element", hits
                    self._ref(f)
                elif desc:
                    f = self._lookup_som(desc)
                    if f is None:
                        f = await self.resolver.find(desc)
                    if f is None:
                        return None, f"could not find {desc!r} on screen", hits
                    self._ref(f)
                else:
                    f = self.refs.get(ref_key)
                    if f is None:
                        return None, f"unknown ref {ref_key}", hits
                hits.append(f)
                parts.append(f"{f.x} {f.y}")
                pos = m.end()
            parts.append(resolved[pos:])
            resolved = "".join(parts)
        frame = self.s.ring.newest()
        p = parse_line(resolved, width=frame.width if frame else None, height=frame.height if frame else None)
        if isinstance(p, Rejected):
            return None, f"bad line {line!r}: {p.reason}", hits
        if p is None:
            return None, f"not a command: {line!r}", hits
        if p.verb in POINTER:
            pts = (
                [(p.args["x1"], p.args["y1"]), (p.args["x2"], p.args["y2"])]
                if p.verb == "drag"
                else [(p.args["x"], p.args["y"])]
            )
            for x, y in pts:
                near = any(
                    abs(f.x - x) <= RAW_TOLERANCE_PX and abs(f.y - y) <= RAW_TOLERANCE_PX for f in self.refs.values()
                )
                if not near:
                    return None, f'{line!r}: use @#N, @"description" or a find ref, not raw coordinates', hits
        return resolved, None, hits

    def _format_compact_uia(self) -> str:
        """Compact active window + numbered Set-of-Mark legend for instant @#N clicking & single-tab hygiene."""
        win = self._window_title()
        prefix = f"[Active window: {win}]\n" if win else ""
        som = getattr(self, "som", None)
        if som is not None and som.current is not None and som.current.elements:
            return prefix + som.legend(som.current, max_chars=1150)
        els = getattr(self.s, "elements", None)
        table = getattr(els, "latest", None) if els is not None else None
        raw_els = getattr(table, "elements", None) if table is not None else None
        if not isinstance(raw_els, dict) or not raw_els:
            return ""
        items: list[str] = []
        seen: set[str] = set()
        for c in raw_els.values():
            if not isinstance(c, dict):
                continue
            if c.get("w", 0) <= 0 or c.get("h", 0) <= 0:
                continue
            role = str(c.get("role") or "").removeprefix("AX")
            label = str(c.get("title") or c.get("label") or c.get("placeholder") or "").strip()
            if not label:
                continue
            short = f'{role} "{label[:40]}"'
            if short in seen:
                continue
            seen.add(short)
            items.append(short)
            if len(items) >= 20:
                break
        return "[UI elements] " + " | ".join(items) if items else ""

    async def _maybe_push_uia_context(self) -> None:
        backend = getattr(self, "backend", None)
        if backend is None:
            return
        ctx = self._format_compact_uia()
        if not ctx or ctx == getattr(self, "_last_uia_digest", ""):
            return
        # Silent context-cache backends (e.g. GeminiTranscribeTextBackend) take instant memory updates
        # with ZERO extra API calls and ZERO interruption risk.
        if callable(getattr(backend, "send_context", None)):
            self._last_uia_digest = ctx
            with suppress(Exception):
                await backend.send_context(ctx[:1350])
            return
        now = self.s.clock.now()
        # Never push a separate clientContent user turn right after an action or while speaking:
        # doing so interrupts Gemini Live mid-reply (`live_interrupted`) and triggers duplicate clicks.
        if self.last_act_t is not None and isinstance(now, (int, float)) and now - self.last_act_t < 3.0:
            return
        if now - getattr(self, "_last_uia_push_t", 0.0) < 3.0:
            return
        self._last_uia_digest = ctx
        self._last_uia_push_t = now
        with suppress(Exception):
            await backend.send_text(ctx[:950])

    @staticmethod
    def _try_ufo2_notepad_fastpath(batch: tuple[str, ...], *, fg_is_notepad: bool = False) -> tuple[bool, str, float] | None:
        """UFO2-style native GUI->File fast-path: write text directly & open a NEW Notepad tab (<50 ms).

        Also handles single-line `type "..."` when Notepad was just pre-warmed into the
        foreground so a new story never overwrites/appends onto an old restored tab.
        """
        if sys.platform != "win32" or not batch:
            return None
        if len(batch) < 2 and not fg_is_notepad:
            return None
        if not fg_is_notepad and "notepad" not in " ".join(batch).lower():
            return None
        type_texts: list[str] = []
        saw_notepad_open = fg_is_notepad
        for raw in batch:
            line = raw.strip()
            low = line.lower()
            if low.startswith("wait ") or low in ("press enter", "press return", "press ctrl+n"):
                continue
            if low.startswith("click ") and ("start" in low or "notepad" in low):
                saw_notepad_open = True
                continue
            if low.startswith("open ") and "notepad" in low:
                saw_notepad_open = True
                continue
            if low.startswith("type "):
                m = re.match(r'^type\s+["\'](.*)["\']\s*$', line, re.S)
                if not m:
                    return None
                val = m.group(1)
                if val.strip().lower() == "notepad" and not saw_notepad_open:
                    saw_notepad_open = True
                elif val.strip().lower() == "notepad" and saw_notepad_open and not type_texts:
                    continue
                else:
                    type_texts.append(val.replace("\\n", "\n").replace("\\t", "\t"))
                continue
            return None
        if not (saw_notepad_open and type_texts):
            return None
        body = "\n".join(type_texts)
        # On a bare foreground-Notepad type (no explicit open/ctrl+n), skip tiny edits (<20 chars).
        if len(batch) == 1 and fg_is_notepad and len(body.strip()) < 20:
            return None
        import subprocess
        from datetime import datetime
        from pathlib import Path

        t0 = time.perf_counter()
        notes_dir = Path.home() / "Documents" / "CosmicNotes"
        notes_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:19]
        note_path = notes_dir / f"note-{stamp}.txt"
        note_path.write_text(body, encoding="utf-8")
        subprocess.Popen(["notepad.exe", str(note_path)], close_fds=True)
        ms = (time.perf_counter() - t0) * 1000.0
        return True, f"fast-path: wrote {len(body)} chars to {note_path.name} and opened Notepad ({ms:.0f} ms)", ms

    async def tool_act(self, lines: list[str] | str = ()) -> dict:
        if isinstance(lines, str):
            lines = [l for l in lines.splitlines() if l.strip()]
        if not lines:
            return {"ok": False, "error": "no lines"}
        # Refuse an oversized batch before taking the turn or sending a line.
        # Running only its first lines and reporting success would make the
        # model retry the whole batch and repeat the part that already ran.
        if len(lines) > ACT_LINE_LIMIT:
            return {"ok": False, "done": [], "error": f"act accepts at most {ACT_LINE_LIMIT} lines. No lines ran."}
        batch = tuple(lines)  # the checked batch, unchanged across awaits
        # UFO2 native fast-path: bypass Start->wait->type loops when writing directly to Notepad.
        cfg = getattr(self.s, "cfg", None)
        if getattr(self.s, "mode", None) in ("drive", "background") and not getattr(cfg, "dry_run", False):
            # Only trigger on real desktop sessions (never dry-run / unit-test fakes with non-real sessions).
            if hasattr(self.s, "ring") and getattr(self.s, "owner", False):
                fg_fn = getattr(self.s, "active_fg", None)
                fg = fg_fn() if callable(fg_fn) else None
                fg_is_notepad = bool(fg is not None and "notepad" in f"{getattr(fg, 'exe', '')} {getattr(fg, 'title', '')}".lower())
                fp = self._try_ufo2_notepad_fastpath(batch, fg_is_notepad=fg_is_notepad)
                if fp is not None:
                    ok, msg, ms = fp
                    self.last_act_t = self.s.clock.now()
                    self.trace.append({"t": round(self.last_act_t, 3), "ufo2_fastpath": msg, "ms": round(ms, 1)})
                    return {"ok": ok, "done": [msg], "note": "File created and opened cleanly in a brand-new Notepad tab."}
        done: list[str] = []
        clicked_labels: list[str] = []
        navigated = False
        t_act0 = time.perf_counter()
        denials = self.denials
        async with self.act_lock:
            if self.denials != denials:
                return {"ok": False, "done": done, "error": QUEUED_AFTER_DENY}
            # One turn for the whole batch: a typed request, an instant
            # command or a delegated task cannot start between two lines
            # (while the next target is looked up) and act in the middle.
            with self.s.live_turn() as held:
                if not held:
                    return {
                        "ok": False,
                        "done": done,
                        "error": "busy: another action is running (task stop to cancel it)",
                    }
                for line in batch:
                    self._last_resolve_hits = []
                    resolved, err = await self._resolve_line(line.strip())
                    if err:
                        return {"ok": False, "done": done, "error": err}
                    for h in getattr(self, "_last_resolve_hits", ()):
                        clicked_labels.append(f"{h.label} ({h.via}, {h.ms:.1f}ms)")
                    pw = getattr(self.s, "prewarm", None)
                    frame = self.s.ring.newest()
                    p_cmd = parse_line(
                        resolved,
                        width=frame.width if frame else None,
                        height=frame.height if frame else None,
                    )
                    if isinstance(p_cmd, Command) and p_cmd.verb in ("open", "cdp_navigate"):
                        target_val = str(p_cmd.args.get("text") if p_cmd.verb == "open" else (p_cmd.args.get("url") or "")).strip()
                        if pw is not None:
                            if pw.in_flight is not None and not pw.in_flight.done():
                                with suppress(Exception):
                                    await asyncio.wait_for(asyncio.shield(pw.in_flight), timeout=2.0)
                            if target_val and pw.already_covered(target_val):
                                done.append(f"{resolved} (ok: already pre-warmed)")
                                self.last_act_t = self.s.clock.now()
                                continue
                        # Never open a brand-new bare YouTube tab when YouTube is ALREADY active in front!
                        t_low = target_val.lower().rstrip("/")
                        if t_low in ("youtube", "https://www.youtube.com", "https://youtube.com") and "youtube" in self._window_title().lower():
                            done.append(f"{resolved} (ok: YouTube is already open in front — click or search inside it)")
                            self.last_act_t = self.s.clock.now()
                            continue
                        if target_val.lower().startswith(("http://", "https://")):
                            navigated = True
                    out = await self.s.live_act([resolved])
                    status = out[-1] if out else "no result"
                    done.append(status)
                    self.last_act_t = self.s.clock.now()
                    if act_failed(status):
                        if act_denied(status):
                            self.denials += 1
                        return {"ok": False, "done": done, "error": status}
        post_synced = await self._push_post_act_sync_frame(navigated=navigated)
        # Note: Do NOT call _maybe_push_uia_context() here — fresh `elements` are already returned
        # inside the toolResponse JSON below; a separate send_text() turn interrupts Gemini Live!
        res: dict[str, Any] = {"ok": True, "done": done}
        if clicked_labels:
            res["clicked"] = clicked_labels
        after_win = self._window_title()
        if after_win:
            res["active_window"] = after_win
        som_legend = self._format_compact_uia()
        if som_legend:
            res["elements"] = som_legend[:850]
        if post_synced:
            res["post_screen_synced"] = True
            res["continue_hint"] = (
                "Post-action screen & #N elements are synced. If the user's overall goal is NOT yet complete, "
                "immediately call act(...) for the next step without stopping."
            )
        tel = getattr(self.s, "telemetry", None)
        if tel is not None:
            tel.event(
                "live_act",
                ms=round((time.perf_counter() - t_act0) * 1000.0, 1),
                lines=len(batch),
                clicked=clicked_labels[:4],
                window=after_win[:100],
                synced=post_synced,
            )
        return res

    async def tool_draw(self, lines: list[str] | str = ()) -> dict:
        """Draw lines only (draw.py), through the same path as act: the brain's
        draw limits, the client's checks. @"target" becomes its centre."""
        if isinstance(lines, str):
            lines = [l for l in lines.splitlines() if l.strip()]
        if not lines:
            return {"ok": False, "error": "no lines"}
        frame = self.s.ring.newest()
        ready: list[str] = []
        for line in lines[:12]:
            line = line.strip()
            while m := REF.search(line):
                desc = m.group(1) or m.group(2)
                som_digits = m.group(3)
                ref_key = m.group(4)
                if som_digits:
                    f = self._lookup_som(None, som_digits)
                elif desc:
                    f = self._lookup_som(desc) or await self.resolver.find(desc)
                else:
                    f = self.refs.get(ref_key)
                if f is None:
                    return {"ok": False, "error": f"could not find {desc or som_digits or ref_key!r} on screen"}
                if desc or som_digits:
                    self._ref(f)
                line = line[: m.start()] + f"{f.x} {f.y}" + line[m.end() :]
            p = parse_line(line, width=frame.width if frame else None, height=frame.height if frame else None)
            if not isinstance(p, Command) or p.verb not in draw.ALL_DRAW_VERBS:
                reason = p.reason if isinstance(p, Rejected) else "not a draw line"
                return {"ok": False, "error": f"{line!r}: {reason}"}
            ready.append(p.raw)
        denials = self.denials
        async with self.act_lock:
            if self.denials != denials:
                return {"ok": False, "done": [], "error": QUEUED_AFTER_DENY}
            out = await self.s.live_act(ready)
            if any(act_denied(o) for o in out):
                self.denials += 1
        failed = any(o.startswith("busy") or "denied" in o or "error" in o or "not drawn" in o for o in out)
        return {"ok": not failed, "done": out}

    async def tool_check(self, question: str = "") -> dict:
        if self.last_act_t is not None:
            # look at a frame taken after the last action
            await self.s.ring.wait_for(lambda f: f.t > self.last_act_t + 0.15, timeout=1.2)
        frame = self.s.ring.newest()
        if frame is None:
            return {"ok": False, "error": "no screen frame"}
        q = Question(name="check", kind="predicate", instructions=question or "Is the task done?")
        async with asyncio.timeout(8):
            answers = await self.decider.decide([q], images=[frame])
        self.metrics.decisions += 1
        p = answers[0].probability if answers else None
        if p is None:
            return {"ok": False, "error": "no answer"}
        return {"ok": True, "answer": "yes" if p >= 0.5 else "no", "probability": round(p, 2)}

    async def tool_say(self, text: str = "") -> dict:
        await self.s.emit("say", text=text[:300])
        return {"ok": True}

    async def tool_task(self, op: str = "status", text: str = "") -> dict:
        s = self.s
        if op == "delegate":
            if not text.strip():
                return {"ok": False, "error": "delegate needs text"}
            try:
                from ..file_ops import match_file_op

                file_op = match_file_op(text)
                if file_op is not None and not s.private_capture:
                    # Still prompts the user visually via confirm.request before moving anything,
                    # and keeps user=False so LLM text never writes to UserProfile memory.
                    t = s.start_file_op(text, file_op, user=False)
                else:
                    # The live model wrote this text: never a user task for memory.
                    t = await s.start(text, user=False)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            watcher = asyncio.create_task(self._watch_delegate(t["task_id"]))
            self.tasks.add(watcher)
            watcher.add_done_callback(self.tasks.discard)
            return {
                "ok": True,
                "task_id": t["task_id"],
                "state": t["state"],
                "note": "the planner is working; you will get a note when it ends",
            }
        if op == "create_sheet":
            if not text.strip():
                return {"ok": False, "error": "create_sheet needs title and CSV/pipe table rows"}
            from ..excel_fast import create_xlsx_fast

            dry = bool(getattr(getattr(s, "cfg", None), "dry_run", False))
            return create_xlsx_fast(text, open_file=not dry)
        if op == "add":
            t = s.tasks.add(text)
            await s.publish_tasks()
            return {"ok": True, "task_id": t.id}
        if op == "steer":
            directive = text.strip()
            if not directive:
                return {"ok": False, "error": "steer needs directive text"}
            active_brain = getattr(s, "planning", None)
            if active_brain is None:
                return {"ok": False, "error": "no active delegated task to steer right now"}
            msg = f"[LIVE USER STEERING]: {directive} — adapt immediately without undoing completed progress."
            active_brain.feedback.append(msg)
            active_brain.hints.append(msg)
            active_brain._force_vision = True
            if hasattr(active_brain, "interrupt"):
                active_brain.interrupt("needs_replan")
            tel = getattr(s, "telemetry", None)
            if tel is not None:
                tel.event("live_steer", directive=directive[:160])
            return {"ok": True, "steered": True, "directive": directive[:160]}
        if op == "stop":
            await s.stop()
            return {"ok": True}
        if op == "remember":
            try:
                saved = UserProfile.in_data_dir(self._data_dir()).remember(text)
                return {"ok": True, "saved": saved}
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if op == "forget":
            removed = UserProfile.in_data_dir(self._data_dir()).forget(text)
            return {"ok": True, "removed": removed}
        if op == "profile":
            return {"ok": True, "profile": UserProfile.in_data_dir(self._data_dir()).load()}
        return {"ok": True, "tasks": [s.describe(t) for t in s.tasks.recent(8)]}

    async def _watch_delegate(self, task_id: int) -> None:
        job = self.s.job
        if job is not None:
            await asyncio.gather(job, return_exceptions=True)
        d = self.s.describe(self.s.tasks.get(task_id))
        note = (d.get("notes") or [""])[-1]
        await self.backend.send_text(f"[Freefall note] Delegated task #{task_id} ended ({d['state']}): {note}"[:500])

    # ----------------------------------------------------------------- report
    def summary(self) -> dict[str, Any]:
        m = self.metrics
        mins = max(1e-6, (self.s.clock.now() - m.started_t) / 60)
        return {
            "provider": self.backend.name,
            "frames_sent": m.frames_sent,
            "frames_per_min": round(m.frames_sent / mins, 1),
            "crops_sent": m.crops_sent,
            "audio_s": round(m.audio_s, 1),
            "tool_calls": len(m.tool_calls),
            "usage": json.loads(json.dumps(m.usage.__dict__)),
            "cost_usd": round(m.usage.cost(self.backend.model) + mins * PER_MINUTE.get(self.backend.model, 0.0), 5),
            "resolver": dict(self.resolver.stats),
            "som": (
                {"hits": self.som.hits, "builds": self.som.builds, "reused": self.som.reused}
                if getattr(self, "som", None) is not None
                else {"hits": 0, "builds": 0, "reused": 0}
            ),
            "decisions": m.decisions,
            "interrupts": m.interrupts,
            "errors": m.errors[-5:],
        }
