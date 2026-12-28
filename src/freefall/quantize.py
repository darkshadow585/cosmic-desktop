"""Discrete Action Grid & Self-Snapping Target Quantizer (zero-GPU).

Maps continuous `(x, y)` coordinates onto a compact `20 x 12` discrete grid
(tile IDs like `G07_03`) for compact tracking, and snaps slightly off-center
clicks cleanly into the center of nearby small UIA/OCR clickable elements
(e.g., 24x24 Close `X`, toolbar icons) while never disturbing canvas drawing.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Sequence

GRID_COLS = 20
GRID_ROWS = 12

_CLICKABLE_ROLES = frozenset(
    {
        "button",
        "link",
        "tab",
        "menuitem",
        "checkbox",
        "radio",
        "radiobutton",
        "combobox",
        "textfield",
        "edit",
        "searchfield",
        "list",
        "listitem",
        "treeitem",
        "icon",
        "image",
        "hyperlink",
        "splitbutton",
        "togglebutton",
    }
)


@dataclass(frozen=True)
class QuantizedTarget:
    x: int
    y: int
    tile: str
    snapped: bool
    label: str = ""
    delta_px: float = 0.0


def quantize_point(x: float, y: float, width: int, height: int) -> str:
    """Map pixel `(x, y)` inside `width x height` to a discrete `20 x 12` tile ID."""
    if width <= 0 or height <= 0:
        return "G00_00"
    col = max(0, min(GRID_COLS - 1, int(x * GRID_COLS / width)))
    row = max(0, min(GRID_ROWS - 1, int(y * GRID_ROWS / height)))
    return f"G{col:02d}_{row:02d}"


def dequantize_tile(tile: str, width: int, height: int) -> tuple[int, int] | None:
    """Convert a discrete tile ID (`G07_03`) back to its cell center pixel."""
    if not isinstance(tile, str) or len(tile) != 6 or tile[0] != "G" or tile[3] != "_":
        return None
    try:
        col = int(tile[1:3])
        row = int(tile[4:6])
    except ValueError:
        return None
    if not (0 <= col < GRID_COLS and 0 <= row < GRID_ROWS) or width <= 0 or height <= 0:
        return None
    cx = int((col + 0.5) * width / GRID_COLS)
    cy = int((row + 0.5) * height / GRID_ROWS)
    return cx, cy


def _rect_of(el: Any) -> tuple[float, float, float, float, str, str] | None:
    if isinstance(el, dict):
        x, y, w, h = el.get("x"), el.get("y"), el.get("w"), el.get("h")
        role = str(el.get("role") or "").strip().lower()
        name = str(el.get("name") or el.get("title") or el.get("label") or "")[:40]
    else:
        x = getattr(el, "x", None)
        y = getattr(el, "y", None)
        w = getattr(el, "w", None)
        h = getattr(el, "h", None)
        role = str(getattr(el, "role", "") or "").strip().lower()
        name = str(getattr(el, "name", "") or getattr(el, "title", "") or "")[:40]
    if not all(isinstance(v, (int, float)) for v in (x, y, w, h)):
        return None
    if w <= 0 or h <= 0:
        return None
    return float(x), float(y), float(w), float(h), role, name


_TEXT_INPUT_ROLES = frozenset({"textfield", "edit", "searchfield", "combobox"})


def snap_to_element(
    x: int,
    y: int,
    width: int,
    height: int,
    elements: Sequence[Any] = (),
    *,
    max_dist_px: float = 16.0,
    max_box_w: float = 340.0,
    max_box_h: float = 96.0,
    max_input_w: float = 680.0,
) -> QuantizedTarget:
    """Snap slightly off-center pixel clicks to the nearest clickable element center.

    - Leaves clicks untouched if they are already well inside a large container/canvas.
    - Allows wider single-line search/text boxes (`max_input_w=680`) to snap accurately.
    - Leaves clicks untouched if no clickable box lies within `max_dist_px`.
    """
    best: tuple[float, float, int, int, str] | None = None
    for el in elements or ():
        parsed = _rect_of(el)
        if parsed is None:
            continue
        rx, ry, rw, rh, role, name = parsed
        w_cap = max_input_w if role in _TEXT_INPUT_ROLES else max_box_w
        if rw > w_cap or rh > max_box_h:
            continue
        if role and role not in _CLICKABLE_ROLES:
            continue
        # Only snap if the element actually represents a real control box (not a giant banner).
        if rw * rh < 16 or rw * rh > w_cap * max_box_h:
            continue
        cx = rx + rw * 0.5
        cy = ry + rh * 0.5
        # Distance from click to box edge (0 when already inside).
        dx_edge = max(rx - x, 0.0, x - (rx + rw))
        dy_edge = max(ry - y, 0.0, y - (ry + rh))
        edge_dist = math.hypot(dx_edge, dy_edge)
        if edge_dist > max_dist_px:
            continue
        center_dist = math.hypot(cx - x, cy - y)
        # Skip snapping when already near dead-center (avoid needless jitter).
        if edge_dist == 0.0 and center_dist <= 3.0:
            return QuantizedTarget(x, y, quantize_point(x, y, width, height), snapped=False, label=name, delta_px=0.0)
        # Prefer boxes containing the click, then smallest area, then closest center.
        score = edge_dist * 4.0 + (rw * rh) * 0.0005 + center_dist * 0.25
        cand = (score, center_dist, int(round(cx)), int(round(cy)), name)
        if best is None or cand[0] < best[0]:
            best = cand

    if best is None:
        return QuantizedTarget(x, y, quantize_point(x, y, width, height), snapped=False)
    _, dist, sx, sy, name = best
    sx = max(0, min(max(0, width - 1), sx)) if width > 0 else sx
    sy = max(0, min(max(0, height - 1), sy)) if height > 0 else sy
    return QuantizedTarget(
        x=sx,
        y=sy,
        tile=quantize_point(sx, sy, width, height),
        snapped=(sx != x or sy != y),
        label=name,
        delta_px=round(dist, 1),
    )
