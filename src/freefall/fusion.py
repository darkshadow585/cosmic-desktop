"""Unified Audio-Visual Context Fuser (zero-GPU, < 120 tokens, privacy-safe).

Fuses spoken intent (including Hinglish/English deictic words like "ye", "isko",
"this", "here"), pointer coordinates, local Win32 foreground `(exe, title)`,
element under pointer, and active CDP tab into one compact structured context
block so voice and screen stay tightly synchronized with zero extra model hops.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Sequence

from .redact import redact

_DEICTIC_RE = re.compile(
    r"\b(?:this|that|here|there|it|ye|yeh|wo|woh|ise|isko|usko|is\s+par|is\s+pe|yahan|wahan)\b|"
    r"(?:ये|यह|वो|वह|इसे|इसको|उसको|इस\s+पर|इस\s+पे|यहाँ|यहा|वहाँ|वहा)",
    re.I,
)


def has_deictic_reference(text: str) -> bool:
    """True when speech points at something visible on screen ("ye band karo", "click here")."""
    return bool(_DEICTIC_RE.search(text or ""))


@dataclass(frozen=True)
class FusedContext:
    summary: str
    deictic: bool
    pointer_element: str = ""
    foreground: str = ""


def _element_under_pointer(cursor_px: tuple[int, int] | None, elements: Sequence[Any]) -> str:
    if cursor_px is None or not elements:
        return ""
    px, py = cursor_px
    best: tuple[float, str] | None = None
    for el in elements:
        if isinstance(el, dict):
            x, y, w, h = el.get("x"), el.get("y"), el.get("w"), el.get("h")
            role = str(el.get("role") or "").strip()
            name = str(el.get("name") or el.get("title") or el.get("label") or "").strip()
        else:
            x = getattr(el, "x", None)
            y = getattr(el, "y", None)
            w = getattr(el, "w", None)
            h = getattr(el, "h", None)
            role = str(getattr(el, "role", "") or "").strip()
            name = str(getattr(el, "name", "") or getattr(el, "title", "") or "").strip()
        if not all(isinstance(v, (int, float)) for v in (x, y, w, h)):
            continue
        if w <= 0 or h <= 0:
            continue
        if x <= px <= x + w and y <= py <= y + h:
            area = float(w) * float(h)
            desc = f'{role} "{redact(name)[:36]}"'.strip() if name else role
            if desc and (best is None or area < best[0]):
                best = (area, desc)
    return best[1] if best else ""


def fuse_audio_visual_context(
    *,
    speech: str = "",
    cursor_px: tuple[int, int] | None = None,
    fg_exe: str | None = None,
    fg_title: str | None = None,
    elements: Sequence[Any] = (),
    active_url: str | None = None,
    tile: str = "",
) -> FusedContext:
    """Build a compact fused Audio-Visual context line (< 120 tokens, redacted)."""
    deictic = has_deictic_reference(speech)
    parts: list[str] = []
    fg_desc = ""
    if fg_exe:
        safe_title = redact(" ".join((fg_title or "").split()))[:48]
        fg_desc = f"{fg_exe}" + (f' ("{safe_title}")' if safe_title else "")
        parts.append(f"app={fg_desc}")
    if active_url:
        parts.append(f"tab={redact(active_url)[:64]}")
    ptr_el = _element_under_pointer(cursor_px, elements)
    if cursor_px is not None:
        loc = f"({cursor_px[0]},{cursor_px[1]})" + (f"[{tile}]" if tile else "")
        parts.append(f"ptr={loc}" + (f" over {ptr_el}" if ptr_el else ""))
    if deictic:
        parts.append("ref=deictic (resolve 'ye/this/here' using ptr/active app above)")
    if not parts:
        return FusedContext("", deictic=deictic)
    line = "AV-Fusion: " + " | ".join(parts)
    return FusedContext(summary=line[:320], deictic=deictic, pointer_element=ptr_el, foreground=fg_desc)
