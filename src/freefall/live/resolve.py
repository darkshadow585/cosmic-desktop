"""Resolve a spoken target ("the search field", "the second result") to a point.

Order, cheapest first:
1. the accessibility tree from the client (zero model cost, a few ms);
2. a grounding model on the newest frame (configurable: Gemini computer use,
   any vision model through a provider spec, or a local MLX/LM Studio server
   through `openai-compatible:` / `lmstudio:`).

The live model never sends raw coordinates it is unsure of: it names the
target and this module finds it.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from ..capture.ring import FrameRing
from ..commands import POINTER, Command, parse_line
from ..elements import ElementStore, ElementTable
from ..providers.base import Message
from ..providers.fallback import CircuitBreaker
from ..types import Frame

TEXT_ROLES = {
    "AXTextField",
    "AXTextArea",
    "AXSearchField",
    "AXComboBox",
    # Windows UIA lowercase control roles (clients/windows/src/uia.rs)
    "edit",
    "textbox",
    "text_field",
    "search",
    "searchbox",
    "combobox",
    "combo",
}
BUTTON_ROLES = {
    "AXButton",
    "AXMenuButton",
    "AXPopUpButton",
    "AXLink",
    "AXCheckBox",
    "AXRadioButton",
    "AXTab",
    "AXMenuItem",
    # Windows UIA lowercase control roles
    "button",
    "splitbutton",
    "hyperlink",
    "link",
    "checkbox",
    "radio",
    "radiobutton",
    "tab",
    "tabitem",
    "menuitem",
    "listitem",
    "treeitem",
}
ROLE_WORDS: dict[str, set[str]] = {
    "field": TEXT_ROLES,
    "box": TEXT_ROLES,
    "input": TEXT_ROLES,
    "textbox": TEXT_ROLES,
    "searchbox": TEXT_ROLES,
    "bar": TEXT_ROLES,
    "url": TEXT_ROLES,
    "address": TEXT_ROLES,
    "type": TEXT_ROLES,
    "write": TEXT_ROLES,
    "likh": TEXT_ROLES,
    "button": BUTTON_ROLES,
    "btn": BUTTON_ROLES,
    "link": {"AXLink"},
    "checkbox": {"AXCheckBox"},
    "tab": {"AXTab", "AXRadioButton"},
    "menu": {"AXMenuItem", "AXMenuButton", "AXPopUpButton", "AXMenuBarItem"},
}
# Lightweight English/Hinglish UI synonyms so direct AX hits succeed without an LLM chooser.
UI_SYNONYMS: dict[str, tuple[str, ...]] = {
    "url": ("address", "search", "location", "omnibox", "link"),
    "address": ("url", "search", "location"),
    "find": ("search", "lookup", "filter", "khoj"),
    "search": ("find", "lookup", "khoj"),
    "khoj": ("search", "find"),
    "khojo": ("search", "find"),
    "submit": ("search", "send", "go", "ok", "apply", "done", "enter", "save"),
    "send": ("submit", "post", "reply", "go", "bhej"),
    "play": ("watch", "stream", "start", "open", "resume", "chala"),
    "watch": ("play", "video", "open"),
    "chala": ("play", "open", "start"),
    "close": ("dismiss", "cancel", "exit", "hide", "band"),
    "band": ("close", "cancel", "stop"),
    "back": ("previous", "return"),
    "next": ("forward", "continue"),
    "type": ("search", "input", "write", "message", "ask", "enter"),
    "write": ("type", "input", "message", "compose"),
    "here": (),
    "video": ("watch", "play", "clip", "song", "radio"),
    "song": ("music", "audio", "radio", "video", "play", "gana"),
    "gana": ("song", "music", "audio", "video", "play"),
}
ORDINALS = {
    "first": 1,
    "1st": 1,
    "second": 2,
    "2nd": 2,
    "third": 3,
    "3rd": 3,
    "fourth": 4,
    "4th": 4,
    "fifth": 5,
    "5th": 5,
    "sixth": 6,
    "6th": 6,
    "seventh": 7,
    "eighth": 8,
    "ninth": 9,
    "tenth": 10,
    "last": -1,
}
STOP = {
    "the",
    "a",
    "an",
    "on",
    "in",
    "of",
    "to",
    "at",
    "for",
    "please",
    "that",
    "this",
    "it",
    "one",
    "item",
    "element",
    "named",
    "called",
    "labeled",
    "with",
    "list",
    "page",
    "screen",
    "window",
    "click",
    "open",
    "press",
    "tap",
    "here",
}
INTERACTIVE = (
    TEXT_ROLES
    | BUTTON_ROLES
    | {
        "AXCell",
        "AXRow",
        "AXMenuBarItem",
        "AXDisclosureTriangle",
        "AXImage",
        "AXStaticText",
        "ocr",
        # Windows UIA lowercase passive/grid roles
        "cell",
        "row",
        "dataitem",
        "image",
        "text",
        "slider",
        "switch",
        "toggle",
    }
)


def words(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9]+", text.lower()):
        out.append(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return out


@dataclass
class Found:
    x: int
    y: int
    label: str
    via: str  # "ax" | "grounder:<name>"
    ms: float
    score: float = 1.0
    role: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"x": self.x, "y": self.y, "label": self.label, "via": self.via, "ms": round(self.ms, 1)}


def candidate_text(c: dict) -> str:
    return " ".join(str(c.get(k) or "") for k in ("title", "label", "placeholder", "id", "value"))


def describe(c: dict) -> str:
    name = next((c[k] for k in ("title", "label", "placeholder", "id") if c.get(k)), "")
    return f"{c.get('role', '')} '{name}'".strip()


def _word_matches_set(w: str, cw: set[str]) -> float:
    if w in cw:
        return 1.0
    if any(x.startswith(w) or w.startswith(x) for x in cw if len(x) > 2 and len(w) > 2):
        return 0.9
    syns = UI_SYNONYMS.get(w, ())
    if syns and any(s in cw for s in syns):
        return 0.85
    return 0.0


_ADDRESS_BAR_PHRASES = (
    "address and search bar",
    "address bar",
    "omnibox",
    "url bar",
    "location bar",
)
_ADDRESS_TARGET_WORDS = frozenset({"address", "url", "omnibox", "location", "browser"})
_TAB_TARGET_WORDS = frozenset({"tab", "tabs", "switch"})


def _is_browser_tab(c: dict) -> bool:
    role = str(c.get("role", "")).lower()
    y = int(c.get("y", 999))
    raw = candidate_text(c).lower()
    if role in {"axtab", "tab", "tabitem"} and y < 72:
        return True
    if y < 56 and ("memory usage" in raw or "audio playing" in raw):
        return True
    return False


def _is_browser_address_bar(c: dict) -> bool:
    raw = candidate_text(c).lower()
    if any(p in raw for p in _ADDRESS_BAR_PHRASES):
        return True
    role = c.get("role", "")
    if role in TEXT_ROLES and int(c.get("y", 999)) < 85 and ("address" in raw or "url" in raw):
        return True
    return False


def score_candidate(
    target_words: list[str],
    roles: set[str] | None,
    c: dict,
    *,
    allow_address_bar: bool | None = None,
) -> float:
    raw_text = candidate_text(c).lower()
    cw = set(words(raw_text))
    if not target_words:
        s = 0.6 if roles else 0.0
    else:
        total = sum(_word_matches_set(w, cw) for w in target_words)
        s = total / len(target_words)
        # Phrase substring boost catches multi-word matches inside noisy accessible labels.
        phrase = " ".join(target_words)
        if len(phrase) >= 3 and phrase in raw_text:
            s = max(s, 0.85) + 0.15
    role = c.get("role", "")
    if roles:
        if role in roles:
            s = s + 0.3
        elif role == "ocr":
            # Native Windows.Media.Ocr nodes don't expose button/text roles: preserve exact text hits!
            s = s * 0.9
        else:
            s = s * 0.5
    # Never hijack in-page "Search" boxes (YouTube/Google/Docs) with Chrome's top "Address and search bar"
    # unless the target explicitly asks for address/url/omnibox.
    wants_addr = (
        allow_address_bar
        if allow_address_bar is not None
        else any(w in _ADDRESS_TARGET_WORDS for w in target_words)
    )
    if _is_browser_address_bar(c):
        if wants_addr:
            s = max(s, 0.95)
        else:
            s *= 0.45
    # Never hijack in-page video/link clicks with Edge/Chrome top browser tabs (e.g.
    # "tab 'Uska Hi Banana - YouTube - Audio playing'") unless the user explicitly asked for a tab.
    if _is_browser_tab(c) and not any(w in _TAB_TARGET_WORDS for w in target_words):
        s *= 0.42
    if role == "AXStaticText":
        s *= 0.8
    elif role == "ocr":
        s *= 0.88
    elif role not in INTERACTIVE:
        s *= 0.6
    if c.get("w", 1) <= 0 or c.get("h", 1) <= 0:
        s = 0.0
    return min(s, 1.0)


def match_ax(target: str, candidates: list[dict], threshold: float = 0.5) -> tuple[dict, float] | None:
    """Best AX candidate for a description, with ordinals ("second result")."""
    toks = words(target)
    ordinal = next((ORDINALS[t] for t in toks if t in ORDINALS), None)
    wants_addr = any(w in _ADDRESS_TARGET_WORDS for w in toks)
    roles: set[str] | None = None
    for t in toks:
        if t in ROLE_WORDS:
            roles = (roles or set()) | ROLE_WORDS[t]
    content = [t for t in toks if t not in STOP and t not in ORDINALS and t not in ROLE_WORDS]
    scored = [(score_candidate(content, roles, c, allow_address_bar=wants_addr), c) for c in candidates]
    scored = [(s, c) for s, c in scored if s > 0]
    if not scored:
        return None
    best = max(s for s, _ in scored)
    if best < threshold:
        return None
    if ordinal is None:
        # Equal matches: what sits in an open menu, popover, sheet or dialog
        # wins (it is on top; the one behind may be covered), then the higher.
        s, c = max(scored, key=lambda sc: (sc[0], bool(sc[1].get("layer")), -sc[1].get("y", 0)))
        return c, s
    # Ordinals: among good matches, keep the most common role (rows of
    # results rather than the heading that also says "results"), then count
    # in reading order.
    group = [(s, c) for s, c in scored if s >= best - 0.15]
    counts: dict[str, int] = {}
    for _, c in group:
        counts[c.get("role", "")] = counts.get(c.get("role", ""), 0) + 1
    role = max(counts, key=lambda r: (counts[r], r in INTERACTIVE and r != "AXStaticText"))
    group = sorted(
        (c for _, c in group if c.get("role", "") == role), key=lambda c: (round(c.get("y", 0) / 8), c.get("x", 0))
    )
    if not group:
        return None
    i = len(group) - 1 if ordinal == -1 else ordinal - 1
    if i >= len(group):
        return None
    return group[i], best


class ProviderGrounder:
    """Ask a vision model for one `click X Y` line on the newest frame.

    Works with `gemini-computer-use:<model>` (native computer-use actions on
    a 0-999 grid, mapped back to frame pixels by the adapter), any provider
    that takes images, and local servers (MLX via `mlx_vlm.server` or LM
    Studio) through `openai-compatible:` / `lmstudio:` specs.
    """

    def __init__(self, spec: str, config):
        from ..providers import get_provider

        self.spec = spec
        self.provider = get_provider(spec, config)
        self.name = spec
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0

    async def locate(self, target: str, frame: Frame) -> tuple[int, int] | None:
        from ..commands import GRID, NORM1000, coordinate_space, grid_to_frame

        grid = coordinate_space(self.provider) == NORM1000  # e.g. Gemini models point on a 0-1000 grid
        units = (
            f"on a 0-{GRID} grid (0 0 top-left, {GRID} {GRID} bottom-right)"
            if grid
            else f"in screenshot pixels (the screenshot is {frame.width}x{frame.height})"
        )
        prompt = (
            f"Click the center of: {target}.\n"
            f'Reply with exactly one line `click X Y` {units}, or `say "not found"` if it is not visible.'
        )
        msgs = [
            Message("system", "You are a GUI grounding model. Output one command line only."),
            Message("user", prompt),
        ]
        text = ""
        self.calls += 1
        async for chunk in self.provider.stream(msgs, images=[frame], max_tokens=200):
            text += chunk
        t = getattr(self.provider, "timing", None)
        self.input_tokens += getattr(t, "input_tokens", 0) or 0
        self.output_tokens += getattr(t, "output_tokens", 0) or 0
        for line in text.splitlines():
            if grid:
                p = parse_line(line, width=GRID + 1, height=GRID + 1)
                p = grid_to_frame(p, frame.width, frame.height) if isinstance(p, Command) else p
            else:
                p = parse_line(line, width=frame.width, height=frame.height)
            if isinstance(p, Command) and p.verb in POINTER and "x" in p.args:
                return int(p.args["x"]), int(p.args["y"])
        # UI-TARS / Qwen3-VL fallback patterns: point(x,y), click(x,y), start_box='(x,y)', (x, y)
        m = _GROUND_COORD_RE.search(text)
        if m:
            raw_x, raw_y = float(m.group(1)), float(m.group(2))
            if grid or (0.0 <= raw_x <= 1.0 and 0.0 <= raw_y <= 1.0):
                if 0.0 <= raw_x <= 1.0 and 0.0 <= raw_y <= 1.0:
                    gx = int(round(raw_x * max(frame.width - 1, 0)))
                    gy = int(round(raw_y * max(frame.height - 1, 0)))
                else:
                    from ..commands import grid_to_px

                    gx = grid_to_px(raw_x, frame.width)
                    gy = grid_to_px(raw_y, frame.height)
            else:
                gx, gy = int(round(raw_x)), int(round(raw_y))
            gx = max(0, min(max(frame.width - 1, 0), gx))
            gy = max(0, min(max(frame.height - 1, 0), gy))
            return gx, gy
        return None


_GROUND_COORD_RE = re.compile(
    r"(?:start_box\s*=\s*['\"]?\s*[\(\[]|(?:click|point)\s*[\(\[]|\(\s*)(-?\d+(?:\.\d+)?)\s*[, ]\s*(-?\d+(?:\.\d+)?)\s*[\)\]]",
    re.I,
)


AxQuery = Callable[[], Awaitable[list[dict] | None]]
AX_POLL_S = 0.10


class Resolver:
    """Tiers: AX fuzzy match (free, ms) -> a choice question over the numbered
    AX table (Decisions API, text only) -> pixel grounder on the frame."""

    def __init__(
        self,
        ax_query: AxQuery | None,
        grounder: ProviderGrounder | None,
        frame: Callable[[], Frame | None],
        chooser=None,
        max_choices: int = 40,
        *,
        elements: ElementStore | None = None,
        ring: FrameRing | None = None,
        fallback_grounder: ProviderGrounder | None = None,
        grounder_breaker: CircuitBreaker | None = None,
    ):
        self.ax_query = ax_query
        self.elements = elements
        self.ring = ring  # a changed frame wakes a pending AX retry
        self.grounder = grounder
        self.fallback_grounder = fallback_grounder
        self._grounder_breaker = grounder_breaker or CircuitBreaker(cooldown_s=60.0)
        self.frame = frame
        self.chooser = chooser  # a Decider; None disables the choice tier
        self.max_choices = max_choices
        self.on_ax_cands: Callable[[list[dict]], None] | None = None
        self.stats = {"ax": 0, "ax_choice": 0, "grounder": 0, "grounder_fallback": 0, "miss": 0}

    def _found(self, c: dict, via: str, t0: float, score: float) -> Found:
        return Found(
            int(c["x"] + c["w"] / 2),
            int(c["y"] + c["h"] / 2),
            describe(c),
            via,
            (time.perf_counter() - t0) * 1000,
            score,
            c.get("role", ""),
        )

    async def _choose(self, target: str, cands: list[dict]) -> dict | None:
        from ..decide.base import Question

        valid = [c for c in cands if c.get("w", 0) > 0 and c.get("h", 0) > 0]
        if not valid:
            return None
        # Rank candidates by lexical relevance + in-page priority BEFORE slicing to max_choices,
        # so 40+ browser tabs/toolbar buttons never crowd out YouTube/web content links!
        toks = words(target)
        roles: set[str] | None = None
        for t in toks:
            if t in ROLE_WORDS:
                roles = (roles or set()) | ROLE_WORDS[t]
        content = [t for t in toks if t not in STOP and t not in ORDINALS and t not in ROLE_WORDS]
        want_chrome = any(w in _ADDRESS_TARGET_WORDS or w in {"tab", "back", "forward", "reload", "bookmark"} for w in toks)
        ranked = sorted(
            valid,
            key=lambda c: (
                score_candidate(content, roles, c),
                1 if (want_chrome or int(c.get("y", 0)) >= 88) else 0,
                1 if c.get("role", "") in (TEXT_ROLES | BUTTON_ROLES) else 0,
            ),
            reverse=True,
        )
        usable = ranked[: max(self.max_choices, 60)]
        # Reading order, numbered, so "second" and "below X" are answerable.
        usable.sort(key=lambda c: (round(c.get("y", 0) / 8), c.get("x", 0)))
        options = [
            f"{i + 1}. {describe(c)}" + (f" = {c['value'][:40]!r}" if c.get("value") else "")
            for i, c in enumerate(usable)
        ]
        options.append("none of these")
        q = Question(
            name="target",
            kind="choice",
            instructions=f"Elements of the app on screen, in reading order (top to bottom). Which one does the user mean by: {target!r}?",
            options=options,
        )
        try:
            async with asyncio.timeout(6):
                answers = await self.chooser.decide([q])
        except Exception:
            return None
        a = answers[0] if answers else None
        if a is None or not a.choice or a.choice == "none of these":
            return None
        p = (a.probabilities or {}).get(a.choice, a.confidence if a.confidence is not None else 1.0)
        if p is not None and p < 0.4:
            return None
        return usable[options.index(a.choice)] if a.choice in options else None

    async def _matching_table(self, target: str, previous: ElementTable | None) -> None:
        while True:
            previous = await self.elements.next_table(previous)
            if match_ax(target, list(previous.elements.values())):
                return

    async def _wait_for_retry(self, target: str, previous: ElementTable | None, delay: float, seq: int) -> None:
        """Wait up to `delay` for a reason to query AX again: a pushed table
        that matches (never act on its coordinates) or a changed screen frame
        after `seq` (public #71: the control usually appears with the frame,
        so the retry runs then instead of at the end of a fixed delay)."""
        waits = []
        if self.elements is not None:
            waits.append(self._matching_table(target, previous))
        if self.ring is not None:
            waits.append(self.ring.wait_for(lambda f: f.seq > seq and f.changed, timeout=delay))
        if not waits:
            await asyncio.sleep(delay)
            return
        tasks = [asyncio.ensure_future(w) for w in waits]
        try:
            # The table can be truncated or the client may not push one: the delay still bounds the wait.
            await asyncio.wait(tasks, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def find(self, target: str, *, wait_s: float = 0.45) -> Found | None:
        """AX first (retrying briefly: the element may be about to appear),
        then the grounder."""
        t0 = time.perf_counter()
        deadline = t0 + wait_s
        cands: list[dict] | None = None
        while self.ax_query is not None:
            # A table can arrive while the client is answering ax.query.
            previous = self.elements.latest if self.elements is not None else None
            seq = self.ring.seq if self.ring is not None else 0  # a frame during the query wakes the retry
            cands = await self.ax_query()
            if cands is None:  # client cannot answer AX queries
                break
            if cands and self.on_ax_cands is not None:
                try:
                    self.on_ax_cands(cands)
                except Exception:
                    pass
            m = match_ax(target, cands)
            if m:
                c, s = m
                self.stats["ax"] += 1
                return self._found(c, "ax", t0, s)
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                break
            await self._wait_for_retry(target, previous, min(AX_POLL_S, remaining), seq)
        if cands and self.chooser is not None:
            c = await self._choose(target, cands)
            if c is not None:
                self.stats["ax_choice"] += 1
                return self._found(c, "ax+choice", t0, 0.8)
        frame = self.frame()
        if frame is not None:
            if self.grounder is not None and not self._grounder_breaker.is_open():
                primary_timeout = 5.5
                try:
                    async with asyncio.timeout(primary_timeout):
                        pt = await self.grounder.locate(target, frame)
                except Exception as exc:
                    self._grounder_breaker.trip(f"{type(exc).__name__}: {exc}")
                    pt = None
                if pt:
                    self.stats["grounder"] += 1
                    return Found(
                        pt[0], pt[1], target, f"grounder:{self.grounder.name}", (time.perf_counter() - t0) * 1000, 0.7
                    )
            if self.fallback_grounder is not None:
                try:
                    async with asyncio.timeout(6.0):
                        pt = await self.fallback_grounder.locate(target, frame)
                except Exception:
                    pt = None
                if pt:
                    self.stats["grounder_fallback"] += 1
                    return Found(
                        pt[0],
                        pt[1],
                        target,
                        f"grounder-fallback:{self.fallback_grounder.name}",
                        (time.perf_counter() - t0) * 1000,
                        0.7,
                    )
        self.stats["miss"] += 1
        return None
