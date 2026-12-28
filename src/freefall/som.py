"""Set-of-Mark (#N) badge stamping and zero-LLM 'Show numbers' / 'Click N' engine.

Ported from BUADive's `som.rs` and `numbers.rs`:
- Stamps crisp high-contrast `#N` badges directly onto model-bound screenshots
  using the exact ElementTable IDs so fast/cheap models emit `press #N` or
  `type #N "..."` instead of guessing raw pixel coordinates.
- Supports instant zero-LLM voice/text commands ("Show numbers", "Hide numbers",
  "Click number 7", "Click #7", "numbers dikhao", "number 7 click karo") with
  a strict 20-second TTL and safe bounds checking (1..=48).
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, replace
from io import BytesIO

from .commands import element_name, element_role
from .elements import PASSIVE_ROLES, ElementTable
from .types import Frame

MAX_SOM_BADGES = 48
NUMBER_OVERLAY_TTL_S = 20.0

_ONES = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40}
_PASSWORD_RE = re.compile(r"\b(?:password|passcode|pin|secret|credential|secure\s*text)\b", re.I)


@dataclass(frozen=True)
class SomBadge:
    index: int  # 1..=N badge number for "Show numbers" / "Click N"
    element_n: int  # ElementTable key so model-side labels match `press #N` 1:1
    role: str
    name: str
    x: int
    y: int
    w: int
    h: int
    cx: int
    cy: int


@dataclass(frozen=True)
class NumberCommand:
    kind: str  # "show" | "hide" | "click" | "invalid"
    number: int | None = None


def _is_protected_element(el: dict) -> bool:
    role = str(el.get("role") or "")
    if role.lower() in {"axsecuretextfield", "securetextfield", "password"}:
        return True
    name = element_name(el) or ""
    el_id = str(el.get("id") or "")
    return bool(_PASSWORD_RE.search(role) or _PASSWORD_RE.search(name) or _PASSWORD_RE.search(el_id))


def select_som_badges(table: ElementTable | None, *, max_badges: int = MAX_SOM_BADGES) -> list[SomBadge]:
    """Select up to `max_badges` interactive, enabled, non-password controls from `table`."""
    if table is None or not table.elements or max_badges <= 0:
        return []
    cap = min(max_badges, MAX_SOM_BADGES)
    badges: list[SomBadge] = []
    for n, el in table.elements.items():
        if len(badges) >= cap:
            break
        role = str(el.get("role") or "")
        if role in PASSIVE_ROLES:
            continue
        if el.get("enabled") is False:
            continue
        if _is_protected_element(el):
            continue
        x = int(el.get("x", 0))
        y = int(el.get("y", 0))
        w = int(el.get("w", 0))
        h = int(el.get("h", 0))
        if w <= 0 or h <= 0:
            continue
        cx = x + w // 2
        cy = y + h // 2
        if not (0 <= cx < max(1, table.width) and 0 <= cy < max(1, table.height)):
            continue
        badges.append(
            SomBadge(
                index=len(badges) + 1,
                element_n=int(n),
                role=element_role(el),
                name=(element_name(el) or "")[:40],
                x=x,
                y=y,
                w=w,
                h=h,
                cx=cx,
                cy=cy,
            )
        )
    return badges


def stamp_set_of_mark(
    frame: Frame,
    table: ElementTable | None,
    *,
    max_badges: int = MAX_SOM_BADGES,
    jpeg_quality: int = 82,
) -> tuple[Frame, list[SomBadge]]:
    """Stamp `#N` pills onto a copy of `frame` for model vision grounding.

    Uses the exact `ElementTable` IDs (`#element_n`) so the model emits `press #N`
    directly with zero remapping. Safely returns `(frame, [])` on invalid/dummy JPEGs.
    """
    if table is None or not table.elements or not frame.jpeg or len(frame.jpeg) < 64:
        return frame, []
    badges = select_som_badges(table, max_badges=max_badges)
    if not badges:
        return frame, []
    try:
        from PIL import Image, ImageDraw, ImageFont

        img = Image.open(BytesIO(frame.jpeg)).convert("RGB")
    except Exception:
        return frame, []

    w, h = img.size
    if w <= 0 or h <= 0:
        return frame, []

    sx = w / max(1, table.width)
    sy = h / max(1, table.height)
    draw = ImageDraw.Draw(img, "RGBA")
    font = ImageFont.load_default()
    placed: list[tuple[int, int, int, int]] = []
    stamped_badges: list[SomBadge] = []

    for badge in badges:
        rx0 = int(round(badge.x * sx))
        ry0 = int(round(badge.y * sy))
        rx1 = int(round((badge.x + badge.w) * sx))
        ry1 = int(round((badge.y + badge.h) * sy))
        if rx1 < 0 or ry1 < 0 or rx0 >= w or ry0 >= h:
            continue

        # Subtle amber target outline (matching BUADive som.rs palette)
        ox0 = max(0, min(w - 1, rx0))
        oy0 = max(0, min(h - 1, ry0))
        ox1 = max(ox0, min(w - 1, rx1))
        oy1 = max(oy0, min(h - 1, ry1))
        draw.rectangle([ox0, oy0, ox1, oy1], outline=(245, 158, 11, 190), width=1)

        label = f"#{badge.element_n}"
        try:
            bbox = draw.textbbox((0, 0), label, font=font)
            tw = max(8, bbox[2] - bbox[0])
            th = max(8, bbox[3] - bbox[1])
        except Exception:
            tw = len(label) * 6
            th = 10
        bw = max(18, tw + 6)
        bh = max(14, th + 4)

        bx = max(1, min(max(1, w - bw - 1), ox0))
        by = max(1, min(max(1, h - bh - 1), oy0))
        for px0, py0, px1, py1 in placed:
            if bx < px1 and bx + bw > px0 and by < py1 and by + bh > py0:
                by = min(max(1, h - bh - 1), py1 + 1)

        # High-contrast dark slate pill + bright yellow border + crisp white #N
        draw.rectangle([bx, by, bx + bw, by + bh], fill=(15, 23, 42, 235), outline=(250, 204, 21, 255), width=1)
        draw.text((bx + 3, by + 1), label, fill=(255, 255, 255, 255), font=font)
        placed.append((bx, by, bx + bw, by + bh))
        stamped_badges.append(badge)

    if not stamped_badges:
        return frame, []

    buf = BytesIO()
    try:
        img.save(buf, format="JPEG", quality=jpeg_quality, subsampling=0)
    except Exception:
        return frame, []
    return replace(frame, jpeg=buf.getvalue()), stamped_badges


def _parse_number_token(raw: str) -> int | None:
    clean = raw.strip().lstrip("#").replace("-", " ").lower()
    if not clean:
        return None
    if clean.isdigit():
        val = int(clean)
        return val if 1 <= val <= MAX_SOM_BADGES else None
    if clean in _ONES:
        return _ONES[clean]
    parts = clean.split()
    if parts[0] in _TENS:
        base = _TENS[parts[0]]
        if len(parts) == 1:
            return base if 1 <= base <= MAX_SOM_BADGES else None
        if len(parts) == 2 and parts[1] in _ONES and 1 <= _ONES[parts[1]] <= 9:
            total = base + _ONES[parts[1]]
            return total if 1 <= total <= MAX_SOM_BADGES else None
    return None


def parse_number_command(text: str, *, overlay_active: bool = False) -> NumberCommand | None:
    """Parse spoken/typed 'Show numbers' / 'Hide numbers' / 'Click N' commands locally."""
    if not isinstance(text, str):
        return None
    clean = text.strip().rstrip(".!?,;").lower().replace("\u2019", "'")
    clean = re.sub(r"^(?:please|ok(?:ay)?|hey)\s+", "", clean).strip()
    if not clean:
        return None

    if clean in {"show numbers", "show the numbers", "number controls", "numbers dikhao", "number dikhao"}:
        return NumberCommand("show")
    if clean in {"hide numbers", "hide the numbers", "clear numbers", "numbers hatao", "number hatao"}:
        return NumberCommand("hide")

    # Hinglish: "number 7 click karo" / "7 number click karo"
    if m_hi := re.fullmatch(r"(?:number\s+)?([a-z0-9#-]+)(?:\s+number)?\s+(?:click|press|tap)\s+karo", clean):
        num = _parse_number_token(m_hi.group(1))
        return NumberCommand("click", number=num) if num is not None else NumberCommand("invalid")

    rest: str | None = None
    for prefix in ("click number ", "press number ", "tap number ", "click #", "press #", "tap #"):
        if clean.startswith(prefix):
            rest = clean[len(prefix) :]
            break
    if rest is None and overlay_active:
        for prefix in ("click ", "press ", "tap ", "number "):
            if clean.startswith(prefix):
                rest = clean[len(prefix) :]
                break
    if rest is not None:
        num = _parse_number_token(rest)
        return NumberCommand("click", number=num) if num is not None else NumberCommand("invalid")
    if overlay_active and clean in {"click", "click number", "number"}:
        return NumberCommand("invalid")
    return None


class NumberOverlayStore:
    """Thread-safe TTL store holding the active 'Show numbers' badge mapping (20 s TTL)."""

    def __init__(self, ttl_s: float = NUMBER_OVERLAY_TTL_S) -> None:
        self._ttl_s = max(1.0, float(ttl_s))
        self._lock = threading.Lock()
        self._table_id = ""
        self._expires_at = 0.0
        self._badges: list[SomBadge] = []

    def set(self, badges: list[SomBadge], table_id: str = "", *, now: float | None = None) -> None:
        t = time.monotonic() if now is None else now
        with self._lock:
            self._table_id = table_id
            self._badges = list(badges)
            self._expires_at = t + self._ttl_s

    def clear(self) -> None:
        with self._lock:
            self._table_id = ""
            self._badges = []
            self._expires_at = 0.0

    def is_active(self, *, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        with self._lock:
            if not self._badges or t >= self._expires_at:
                self._table_id = ""
                self._badges = []
                self._expires_at = 0.0
                return False
            return True

    def resolve(self, number: int, *, now: float | None = None) -> tuple[str, SomBadge] | None:
        t = time.monotonic() if now is None else now
        with self._lock:
            if not self._badges or t >= self._expires_at:
                self._table_id = ""
                self._badges = []
                self._expires_at = 0.0
                return None
            for badge in self._badges:
                if badge.index == number:
                    return self._table_id, badge
            return None
