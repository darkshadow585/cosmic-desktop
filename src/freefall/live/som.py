"""Set-of-Mark (SoM) Numbered Element Index & Page Memory Cache for ultra-fast Live clicking.

How it works:
1. Takes the current window's interactive UIA elements (`ax_query` / pushed `ElementTable`)
   and assigns stable numbers `#1`, `#2`, ..., `#56`, prioritizing **in-page inputs & content
   links/videos** so browser toolbar/tab icons never crowd out page elements.
2. Remembers `#1..#N` in memory (`SoMIndex`) keyed by the current page's element fingerprint
   and foreground window signature: while the user stays on the same page, repeated clicks
   (`click @#14`, `click @"#14"`, `click @"number 14"`) resolve in **< 0.05 ms** directly from
   memory with ZERO UIA rescan, ZERO `ax_choice` LLM call, and ZERO vision grounder call!
3. Optionally stamps tiny, crisp `#1`, `#2`... pill badges onto the JPEG frame copy sent to
   Gemini Live (never touching the user's real desktop), paired with a compact numbered legend
   so Gemini sees the exact number over every button/video/input and clicks `@#N` cleanly.
"""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any

from .resolve import BUTTON_ROLES, INTERACTIVE, TEXT_ROLES, _is_browser_address_bar, _is_browser_tab, describe, words

_SOM_NUM_RE = re.compile(r"^(?:#|num(?:ber)?\s*#?|no\.?\s*#?|el(?:ement)?\s*#?|id\s*#?)(\d{1,3})$", re.I)

MAX_SOM_ELEMENTS = 56
MAX_CHROME_ELEMENTS = 8
CHROME_Y_CUTOFF = 88  # top ~88px on 720p/768p screens is usually browser tabs + toolbar

# Never assign clickable #N badges to window-control chrome or YouTube player watermarks:
# a single stale #N click on these minimizes/closes the active window or hijacks playback.
_EXCLUDED_SOM_LABELS = frozenset(
    {
        "minimize",
        "maximize",
        "restore",
        "restore down",
        "close",
        "system",
        "channel watermark",
        "चैनल का वॉटरमार्क",
        "close tab",
        "translate to",
        "translate this page",
        "never translate",
        "always translate",
        "show original",
    }
)


def _is_excluded_som_element(role: str, label: str, y: int) -> bool:
    low = " ".join((label or "").strip().lower().split())
    if not low:
        return False
    if low in _EXCLUDED_SOM_LABELS:
        return True
    if "watermark" in low or "वॉटरमार्क" in low:
        return True
    if y < 52 and role.lower() in {"button", "axbutton"} and low in {"minimize", "maximize", "close", "restore"}:
        return True
    return False


@dataclass(frozen=True)
class SoMElement:
    num: int
    x: int
    y: int
    w: int
    h: int
    cx: int
    cy: int
    role: str
    label: str
    is_chrome: bool = False

    def tag(self) -> str:
        short_role = self.role.removeprefix("AX") or "El"
        short_label = " ".join(self.label.split())[:48]
        return f'#{self.num} {short_role} "{short_label}"'


@dataclass
class SoMSnapshot:
    fingerprint: str
    window_key: str
    frame_w: int
    frame_h: int
    created_t: float
    elements: tuple[SoMElement, ...]
    by_num: dict[int, SoMElement] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.by_num:
            self.by_num = {el.num: el for el in self.elements}


def parse_som_number(target: str) -> int | None:
    """Parse `#14`, `number 14`, `no 14`, `element 14` -> `14`, else None."""
    m = _SOM_NUM_RE.match((target or "").strip())
    if not m:
        return None
    n = int(m.group(1))
    return n if 1 <= n <= 200 else None


def _clean_label(c: dict) -> str:
    for k in ("title", "label", "placeholder", "value", "id"):
        v = str(c.get(k) or "").strip()
        if v:
            return " ".join(v.split())
    return ""


def _fingerprint(items: list[tuple[int, int, str, str]], window_key: str) -> str:
    h = hashlib.blake2b(digest_size=8)
    h.update(window_key.encode("utf-8", "ignore"))
    for cx, cy, role, label in items:
        h.update(f"|{cx // 16},{cy // 16},{role},{label[:24]}".encode("utf-8", "ignore"))
    return h.hexdigest()


class SoMIndex:
    """In-memory numbered element cache for the active page/window."""

    def __init__(self, *, max_items: int = MAX_SOM_ELEMENTS, max_pages: int = 8) -> None:
        self.max_items = max_items
        self.max_pages = max_pages
        self.current: SoMSnapshot | None = None
        # Remember recent pages by window_key so switching back to a tab restores instant hits too.
        self._page_cache: dict[str, SoMSnapshot] = {}
        self.hits = 0
        self.builds = 0
        self.reused = 0

    def clear(self) -> None:
        self.current = None
        self._page_cache.clear()

    def build(
        self,
        cands: list[dict[str, Any]],
        frame_w: int,
        frame_h: int,
        *,
        window_key: str = "",
        now: float | None = None,
    ) -> SoMSnapshot | None:
        if not cands or frame_w <= 0 or frame_h <= 0:
            return self.current

        content_raw: list[dict[str, Any]] = []
        chrome_raw: list[dict[str, Any]] = []
        seen_centers: list[tuple[int, int]] = []

        # Prioritize interactive inputs, buttons, and links; skip huge full-window containers & tiny 1px noise.
        def _priority(c: dict[str, Any]) -> tuple[int, int, int]:
            role = str(c.get("role") or "")
            is_input = 1 if role in TEXT_ROLES and not _is_browser_address_bar(c) else 0
            is_interactive = 1 if role in (TEXT_ROLES | BUTTON_ROLES) else 0
            y = int(c.get("y", 0))
            in_page = 1 if y >= CHROME_Y_CUTOFF else 0
            return (in_page, is_input, is_interactive)

        ordered = sorted(cands, key=_priority, reverse=True)
        for c in ordered:
            role = str(c.get("role") or "")
            if role not in INTERACTIVE:
                continue
            x = int(c.get("x", 0))
            y = int(c.get("y", 0))
            w = int(c.get("w", 0))
            h = int(c.get("h", 0))
            if w < 10 or h < 10:
                continue
            if w > frame_w * 0.92 and h > frame_h * 0.65:
                continue  # skip giant full-page document containers
            cx = max(0, min(frame_w - 1, x + w // 2))
            cy = max(0, min(frame_h - 1, y + h // 2))
            label = _clean_label(c)
            if not label and role not in TEXT_ROLES:
                continue
            if _is_excluded_som_element(role, label, y):
                continue
            if any(abs(cx - sx) <= 12 and abs(cy - sy) <= 12 for sx, sy in seen_centers):
                continue
            seen_centers.append((cx, cy))
            is_chrome = y < CHROME_Y_CUTOFF or _is_browser_address_bar(c)
            rec = {
                "x": x,
                "y": y,
                "w": w,
                "h": h,
                "cx": cx,
                "cy": cy,
                "role": role,
                "label": label or role.removeprefix("AX"),
                "is_chrome": is_chrome,
            }
            if is_chrome:
                chrome_raw.append(rec)
            else:
                content_raw.append(rec)

        # Sort each group in clean top-to-bottom, left-to-right reading order.
        content_raw.sort(key=lambda r: (round(r["y"] / 14), r["x"]))
        chrome_raw.sort(key=lambda r: (round(r["y"] / 14), r["x"]))

        content_cap = max(8, self.max_items - MAX_CHROME_ELEMENTS)
        selected = content_raw[:content_cap] + chrome_raw[:MAX_CHROME_ELEMENTS]
        if not selected:
            return None

        fp_items = [(r["cx"], r["cy"], r["role"], r["label"]) for r in selected]
        fp = _fingerprint(fp_items, window_key)
        ts = time.monotonic() if now is None else now

        # Exact page still on screen -> keep cached numbered mapping unchanged!
        if self.current is not None and self.current.fingerprint == fp:
            self.reused += 1
            return self.current

        # Stable ID Pinning: on the SAME active window/page, preserve existing #N numbers by
        # (role, normalized label) so dynamic hover bars / popups / banners never shift an old
        # #N into a different control while the model is thinking.
        prev_ids: dict[tuple[str, str], int] = {}
        if self.current is not None and window_key and self.current.window_key == window_key:
            for prev_el in self.current.elements:
                key = (prev_el.role.lower(), prev_el.label.lower()[:40])
                if key not in prev_ids:
                    prev_ids[key] = prev_el.num

        assigned: list[tuple[int, dict[str, Any]]] = []
        used_nums: set[int] = set()
        unassigned: list[dict[str, Any]] = []
        for r in selected:
            key = (r["role"].lower(), r["label"].lower()[:40])
            old_num = prev_ids.get(key)
            if old_num is not None and 1 <= old_num <= max(self.max_items, len(selected) + 8) and old_num not in used_nums:
                used_nums.add(old_num)
                assigned.append((old_num, r))
            else:
                unassigned.append(r)
        next_num = 1
        for r in unassigned:
            while next_num in used_nums:
                next_num += 1
            used_nums.add(next_num)
            assigned.append((next_num, r))
            next_num += 1
        assigned.sort(key=lambda pair: pair[0])

        elements = tuple(
            SoMElement(
                num=num,
                x=r["x"],
                y=r["y"],
                w=r["w"],
                h=r["h"],
                cx=r["cx"],
                cy=r["cy"],
                role=r["role"],
                label=r["label"],
                is_chrome=r["is_chrome"],
            )
            for num, r in assigned
        )
        snap = SoMSnapshot(
            fingerprint=fp,
            window_key=window_key,
            frame_w=frame_w,
            frame_h=frame_h,
            created_t=ts,
            elements=elements,
        )
        self.current = snap
        self.builds += 1
        if window_key:
            self._page_cache[window_key] = snap
            while len(self._page_cache) > self.max_pages:
                self._page_cache.pop(next(iter(self._page_cache)))
        return snap

    def lookup(self, num: int) -> SoMElement | None:
        if self.current is None:
            return None
        el = self.current.by_num.get(num)
        if el is not None:
            self.hits += 1
        return el

    def lookup_by_label(self, desc: str, *, min_score: float = 0.72) -> SoMElement | None:
        """Instant (<0.15 ms) RAM lookup for named elements (e.g. YouTube sidebar songs) cached on the current page."""
        if self.current is None or not self.current.elements:
            return None
        raw_q = (desc or "").strip().lower()
        q_words = [w for w in words(raw_q) if w not in {"the", "a", "an", "on", "in", "of", "song", "video", "button", "link", "click", "play"}]
        if not q_words:
            return None
        wants_tab = "tab" in raw_q.split()
        best_el: SoMElement | None = None
        best_score = 0.0
        for el in self.current.elements:
            if not wants_tab and (
                el.is_chrome and (el.role.lower() in {"axtab", "tab", "tabitem"} or el.y < 56)
            ):
                continue
            lbl = el.label.lower()
            if not lbl:
                continue
            lw = set(words(lbl))
            if not lw:
                continue
            matched = sum(
                1.0 if w in lw else (0.9 if any(x.startswith(w) or w.startswith(x) for x in lw if len(w) > 2 and len(x) > 2) else 0.0)
                for w in q_words
            )
            score = matched / len(q_words)
            phrase = " ".join(q_words)
            if len(phrase) >= 4 and phrase in lbl:
                score = max(score, 0.92) + 0.06
            # Strongly prefer in-page content elements (sidebar songs/videos/buttons) over top browser chrome.
            if not el.is_chrome:
                score += 0.04
            else:
                score *= 0.65
            if score > best_score:
                best_score = score
                best_el = el
        if best_el is not None and best_score >= min_score:
            self.hits += 1
            return best_el
        return None

    def legend(self, snap: SoMSnapshot | None = None, *, max_chars: int = 1350) -> str:
        s = snap or self.current
        if s is None or not s.elements:
            return ""
        parts: list[str] = []
        used = 24
        for el in s.elements:
            tok = el.tag()
            if used + len(tok) + 3 > max_chars:
                break
            parts.append(tok)
            used += len(tok) + 3
        return f"[SoM #{1}..#{len(parts)} cached] " + " | ".join(parts)

    def annotate_jpeg(self, jpeg_bytes: bytes, snap: SoMSnapshot | None = None, *, quality: int = 76) -> bytes:
        """Draw crisp `#1..#N` badges onto a JPEG copy for the vision model (never shown on user desktop)."""
        s = snap or self.current
        if s is None or not s.elements:
            return jpeg_bytes
        from PIL import Image, ImageDraw, ImageFont

        with Image.open(BytesIO(jpeg_bytes)) as im:
            rgb = im.convert("RGB")
            iw, ih = rgb.size
            sx = iw / max(1, s.frame_w)
            sy = ih / max(1, s.frame_h)
            draw = ImageDraw.Draw(rgb)
            font = ImageFont.load_default()
            for el in s.elements:
                bx = max(1, min(iw - 26, int(el.x * sx) + 2))
                by = max(1, min(ih - 15, int(el.y * sy) + 2))
                txt = str(el.num)
                pw = max(16, 7 * len(txt) + 6)
                ph = 13
                fill = (17, 24, 39) if not el.is_chrome else (51, 65, 85)
                outline = (56, 189, 248) if el.role in TEXT_ROLES else (245, 199, 122)
                draw.rounded_rectangle([bx, by, bx + pw, by + ph], radius=3, fill=fill, outline=outline, width=1)
                draw.text((bx + 3, by + 1), txt, fill=(248, 250, 252), font=font)
            buf = BytesIO()
            rgb.save(buf, "JPEG", quality=quality, optimize=False)
            return buf.getvalue()
