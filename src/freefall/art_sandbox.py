"""Sandboxed Code-to-Canvas Art Engine & Local Artifact Sandbox.

Renders crisp 2x-supersampled illustrations, 3D perspective scenes, diagrams,
declarative JSON shapes, or AST-restricted Pillow scripts to PNG in
`~/Pictures/Freefall` and optionally copies them to the Windows clipboard as
`CF_DIB` so Paint / Canva / Figma can receive them with a single `Ctrl+V`.

Also provides `make_artifact()` to write safe standalone `.html`, `.svg`,
`.md`, `.csv`, `.json`, or `.txt` files (including interactive 3D HTML5 Canvas
viewers via `3d_html:<title>`) into `~/Documents/Freefall`.
"""

from __future__ import annotations

import ast
import colorsys
import html
import io
import json
import math
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFilter, ImageFont

DEFAULT_ART_DIR = Path.home() / "Pictures" / "Freefall"
DEFAULT_ARTIFACT_DIR = Path.home() / "Documents" / "Freefall"
SAFE_ARTIFACT_EXTS = frozenset({".html", ".svg", ".md", ".csv", ".json", ".txt"})

_FORBIDDEN_NAMES = frozenset(
    {
        "open",
        "eval",
        "exec",
        "compile",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
        "dir",
        "type",
        "object",
        "super",
        "input",
        "breakpoint",
        "memoryview",
        "bytearray",
    }
)
_FORBIDDEN_NODES = (
    ast.Import,
    ast.ImportFrom,
    ast.Global,
    ast.Nonlocal,
    ast.Delete,
    ast.With,
    ast.AsyncWith,
    ast.AsyncFor,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.Raise,
    ast.Try,
)
_SAFE_BUILTINS = {
    "abs": abs,
    "min": min,
    "max": max,
    "sum": sum,
    "len": len,
    "range": range,
    "enumerate": enumerate,
    "zip": zip,
    "round": round,
    "int": int,
    "float": float,
    "str": str,
    "bool": bool,
    "tuple": tuple,
    "list": list,
    "dict": dict,
    "set": set,
    "sorted": sorted,
    "reversed": reversed,
    "map": map,
    "filter": filter,
    "any": any,
    "all": all,
    "pow": pow,
    "divmod": divmod,
}


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (text or "art").lower()).strip("_")
    return (s or "art")[:32]


def _clamp_size(width: int, height: int) -> tuple[int, int]:
    return max(320, min(1920, int(width))), max(240, min(1080, int(height)))


def _font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    candidates = (
        ["C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/arialbd.ttf"]
        if bold
        else ["C:/Windows/Fonts/segoeui.ttf", "C:/Windows/Fonts/arial.ttf"]
    )
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _vertical_gradient(w: int, h: int, top: tuple[int, int, int], bottom: tuple[int, int, int]) -> Image.Image:
    base = Image.new("RGB", (w, h), top)
    draw = ImageDraw.Draw(base)
    denom = max(h - 1, 1)
    for y in range(h):
        t = y / denom
        c = (
            int(top[0] + (bottom[0] - top[0]) * t),
            int(top[1] + (bottom[1] - top[1]) * t),
            int(top[2] + (bottom[2] - top[2]) * t),
        )
        draw.line([(0, y), (w, y)], fill=c)
    return base


def _parse_color(value: Any, fallback: tuple[int, int, int] = (240, 240, 245)) -> tuple[int, int, int]:
    if isinstance(value, (list, tuple)) and len(value) >= 3:
        try:
            return (
                max(0, min(255, int(value[0]))),
                max(0, min(255, int(value[1]))),
                max(0, min(255, int(value[2]))),
            )
        except (TypeError, ValueError):
            return fallback
    if isinstance(value, str):
        s = value.strip().lstrip("#")
        if len(s) == 6:
            try:
                return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
            except ValueError:
                return fallback
        if len(s) == 3:
            try:
                return (int(s[0] * 2, 16), int(s[1] * 2, 16), int(s[2] * 2, 16))
            except ValueError:
                return fallback
    return fallback


def copy_image_to_clipboard(img: Image.Image) -> bool:
    """Copy a PIL image onto the Windows clipboard as CF_DIB (for Paint Ctrl+V)."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="BMP")
        dib = buf.getvalue()[14:]  # strip 14-byte BITMAPFILEHEADER
        if not dib:
            return False

        GMEM_MOVEABLE = 0x0002
        CF_DIB = 8
        k32 = ctypes.windll.kernel32
        u32 = ctypes.windll.user32

        k32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
        k32.GlobalAlloc.restype = ctypes.c_void_p
        k32.GlobalLock.argtypes = [ctypes.c_void_p]
        k32.GlobalLock.restype = ctypes.c_void_p
        k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        k32.GlobalUnlock.restype = ctypes.c_int
        k32.GlobalFree.argtypes = [ctypes.c_void_p]
        k32.GlobalFree.restype = ctypes.c_void_p

        u32.OpenClipboard.argtypes = [ctypes.c_void_p]
        u32.OpenClipboard.restype = ctypes.c_int
        u32.EmptyClipboard.argtypes = []
        u32.EmptyClipboard.restype = ctypes.c_int
        u32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
        u32.SetClipboardData.restype = ctypes.c_void_p
        u32.CloseClipboard.argtypes = []
        u32.CloseClipboard.restype = ctypes.c_int

        hmem = k32.GlobalAlloc(GMEM_MOVEABLE, len(dib))
        if not hmem:
            return False
        ptr = k32.GlobalLock(hmem)
        if not ptr:
            k32.GlobalFree(hmem)
            return False
        ctypes.memmove(ptr, dib, len(dib))
        k32.GlobalUnlock(hmem)

        opened = False
        for _ in range(5):
            if u32.OpenClipboard(None):
                opened = True
                break
            time.sleep(0.04)
        if not opened:
            k32.GlobalFree(hmem)
            return False
        try:
            u32.EmptyClipboard()
            if not u32.SetClipboardData(CF_DIB, hmem):
                k32.GlobalFree(hmem)
                return False
            hmem = None  # ownership moved to OS
            return True
        finally:
            u32.CloseClipboard()
    except Exception:
        return False


def _validate_safe_canvas_ast(code: str) -> None:
    """Reject imports, dunders, and dangerous builtins in sandboxed canvas scripts."""
    tree = ast.parse(code, mode="exec")
    for node in ast.walk(tree):
        if isinstance(node, _FORBIDDEN_NODES):
            raise ValueError(f"forbidden syntax in canvas code: {type(node).__name__}")
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise ValueError(f"forbidden private attribute access: {node.attr}")
        if isinstance(node, ast.Name) and (node.id.startswith("_") or node.id in _FORBIDDEN_NAMES):
            raise ValueError(f"forbidden name in canvas code: {node.id}")


def _draw_chess_piece(
    draw: ImageDraw.ImageDraw, cx: float, by: float, scale: float, kind: str, is_white: bool
) -> None:
    """Draw a shaded 3D-style chess piece anchored at bottom-center (cx, by)."""
    if is_white:
        body = (242, 232, 212)
        shade = (196, 178, 148)
        edge = (96, 78, 56)
        hi = (255, 252, 242)
    else:
        body = (44, 42, 48)
        shade = (22, 20, 26)
        edge = (128, 118, 108)
        hi = (98, 94, 108)

    s = scale
    # Soft contact shadow
    draw.ellipse([cx - 18 * s, by - 4 * s, cx + 21 * s, by + 6 * s], fill=(18, 12, 8))
    # Pedestal base
    draw.ellipse([cx - 15 * s, by - 7 * s, cx + 15 * s, by + 3 * s], fill=shade, outline=edge, width=max(1, int(s)))
    draw.rectangle([cx - 13 * s, by - 11 * s, cx + 13 * s, by - 3 * s], fill=body, outline=edge, width=max(1, int(s)))

    if kind == "P":
        draw.polygon([(cx - 9 * s, by - 10 * s), (cx - 4 * s, by - 28 * s), (cx + 4 * s, by - 28 * s), (cx + 9 * s, by - 10 * s)], fill=body, outline=edge)
        draw.ellipse([cx - 7 * s, by - 40 * s, cx + 7 * s, by - 26 * s], fill=body, outline=edge, width=max(1, int(s)))
        draw.ellipse([cx - 4 * s, by - 37 * s, cx, by - 33 * s], fill=hi)
    elif kind == "R":
        draw.polygon([(cx - 11 * s, by - 10 * s), (cx - 9 * s, by - 40 * s), (cx + 9 * s, by - 40 * s), (cx + 11 * s, by - 10 * s)], fill=body, outline=edge)
        draw.rectangle([cx - 12 * s, by - 48 * s, cx + 12 * s, by - 38 * s], fill=body, outline=edge, width=max(1, int(s)))
        for ox in (-9, -1, 7):
            draw.rectangle([cx + ox * s, by - 53 * s, cx + (ox + 4) * s, by - 46 * s], fill=shade, outline=edge)
    elif kind == "N":
        pts = [
            (cx - 10 * s, by - 10 * s),
            (cx - 8 * s, by - 36 * s),
            (cx - 2 * s, by - 52 * s),
            (cx + 11 * s, by - 42 * s),
            (cx + 12 * s, by - 34 * s),
            (cx + 3 * s, by - 32 * s),
            (cx + 10 * s, by - 10 * s),
        ]
        draw.polygon(pts, fill=body, outline=edge)
        draw.ellipse([cx + 2 * s, by - 44 * s, cx + 5 * s, by - 41 * s], fill=hi)
    elif kind == "B":
        draw.polygon([(cx - 10 * s, by - 10 * s), (cx - 5 * s, by - 38 * s), (cx + 5 * s, by - 38 * s), (cx + 10 * s, by - 10 * s)], fill=body, outline=edge)
        draw.ellipse([cx - 8 * s, by - 55 * s, cx + 8 * s, by - 35 * s], fill=body, outline=edge, width=max(1, int(s)))
        draw.ellipse([cx - 3 * s, by - 59 * s, cx + 3 * s, by - 53 * s], fill=hi, outline=edge)
    elif kind == "Q":
        draw.polygon([(cx - 12 * s, by - 10 * s), (cx - 7 * s, by - 45 * s), (cx + 7 * s, by - 45 * s), (cx + 12 * s, by - 10 * s)], fill=body, outline=edge)
        draw.polygon([(cx - 12 * s, by - 45 * s), (cx - 13 * s, by - 59 * s), (cx - 4 * s, by - 51 * s), (cx, by - 64 * s), (cx + 4 * s, by - 51 * s), (cx + 13 * s, by - 59 * s), (cx + 12 * s, by - 45 * s)], fill=body, outline=edge)
        draw.ellipse([cx - 3 * s, by - 67 * s, cx + 3 * s, by - 61 * s], fill=hi, outline=edge)
    elif kind == "K":
        draw.polygon([(cx - 12 * s, by - 10 * s), (cx - 7 * s, by - 48 * s), (cx + 7 * s, by - 48 * s), (cx + 12 * s, by - 10 * s)], fill=body, outline=edge)
        draw.ellipse([cx - 10 * s, by - 58 * s, cx + 10 * s, by - 44 * s], fill=body, outline=edge, width=max(1, int(s)))
        draw.rectangle([cx - 2 * s, by - 73 * s, cx + 2 * s, by - 56 * s], fill=hi, outline=edge)
        draw.rectangle([cx - 7 * s, by - 68 * s, cx + 7 * s, by - 64 * s], fill=hi, outline=edge)


def _render_3d_chessboard(w: int, h: int, title: str = "3D Chessboard") -> Image.Image:
    W, H = w * 2, h * 2
    img = _vertical_gradient(W, H, (16, 18, 26), (34, 28, 38))
    draw = ImageDraw.Draw(img)

    # Ambient warm studio spotlight behind the board
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse([W * 0.16, H * 0.08, W * 0.84, H * 0.82], fill=(245, 180, 95, 58))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=max(18, W // 28)))
    img = Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB")
    draw = ImageDraw.Draw(img)

    def proj(u: float, v: float) -> tuple[float, float]:
        # Perspective trapezoid: u in [0, 1] left-right, v in [0, 1] back-front
        top_w = W * 0.44
        bot_w = W * 0.78
        y_top = H * 0.25
        y_bot = H * 0.78
        t = -((-v) ** 1.08) if v < 0 else (v ** 1.08)
        span = top_w + (bot_w - top_w) * t
        x = (W / 2.0) - (span / 2.0) + span * u
        y = y_top + (y_bot - y_top) * t
        return x, y

    # Extruded beveled wooden frame
    pad = 0.075
    f_tl = proj(-pad, -pad)
    f_tr = proj(1 + pad, -pad)
    f_br = proj(1 + pad, 1 + pad)
    f_bl = proj(-pad, 1 + pad)
    thick = H * 0.085

    # Ground shadow under board
    sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sh)
    sd.polygon(
        [(f_bl[0] - 28, f_bl[1] + thick + 20), (f_br[0] + 34, f_br[1] + thick + 20), (f_tr[0] + 55, f_tr[1] + thick + 10), (f_tl[0] - 40, f_tl[1] + thick + 10)],
        fill=(0, 0, 0, 145),
    )
    sh = sh.filter(ImageFilter.GaussianBlur(radius=max(12, W // 48)))
    img = Image.alpha_composite(img.convert("RGBA"), sh).convert("RGB")
    draw = ImageDraw.Draw(img)

    # Frame bottom thickness (front mahogany lip) + bevel top
    draw.polygon([(f_bl[0], f_bl[1]), (f_br[0], f_br[1]), (f_br[0], f_br[1] + thick), (f_bl[0], f_bl[1] + thick)], fill=(62, 34, 20), outline=(40, 20, 10))
    draw.line([(f_bl[0], f_bl[1] + thick * 0.35), (f_br[0], f_br[1] + thick * 0.35)], fill=(116, 68, 38), width=3)
    draw.polygon([f_tl, f_tr, f_br, f_bl], fill=(92, 52, 28), outline=(146, 98, 56))
    # Inner brass trim
    tp = 0.014
    draw.polygon([proj(-tp, -tp), proj(1 + tp, -tp), proj(1 + tp, 1 + tp), proj(-tp, 1 + tp)], fill=(198, 158, 86))

    # 8x8 perspective squares
    for r in range(8):
        for c in range(8):
            p0 = proj(c / 8.0, r / 8.0)
            p1 = proj((c + 1) / 8.0, r / 8.0)
            p2 = proj((c + 1) / 8.0, (r + 1) / 8.0)
            p3 = proj(c / 8.0, (r + 1) / 8.0)
            is_light = (r + c) % 2 == 0
            # Slight depth tint for natural 3D falloff
            depth = r / 7.0
            if is_light:
                col = (int(224 + 14 * depth), int(196 + 12 * depth), int(148 + 10 * depth))
            else:
                col = (int(78 + 16 * depth), int(44 + 10 * depth), int(26 + 6 * depth))
            draw.polygon([p0, p1, p2, p3], fill=col)

    # Render chess pieces back-to-front so front ranks naturally overlap back ranks
    back_rank = ["R", "N", "B", "Q", "K", "B", "N", "R"]
    for r in range(8):
        for c in range(8):
            kind = None
            is_white = False
            if r == 0:
                kind, is_white = back_rank[c], False
            elif r == 1:
                kind, is_white = "P", False
            elif r == 6:
                kind, is_white = "P", True
            elif r == 7:
                kind, is_white = back_rank[c], True
            if kind:
                px, py = proj((c + 0.5) / 8.0, (r + 0.62) / 8.0)
                scale = (0.78 + 0.55 * (r / 7.0)) * (W / 1280.0)
                _draw_chess_piece(draw, px, py, scale, kind, is_white)

    # Clean minimal caption at top-left
    draw.text((W * 0.04, H * 0.045), title or "3D Chessboard", font=_font(int(H * 0.042), bold=True), fill=(244, 240, 232))
    draw.text((W * 0.04, H * 0.10), "Perspective Wood · Full Starting Position · Freefall Canvas Engine", font=_font(int(H * 0.022)), fill=(176, 168, 158))
    return img.resize((w, h), Image.Resampling.LANCZOS)


def _draw_iso_box(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    rx: float,
    ry: float,
    rz: float,
    top_col: tuple[int, int, int],
    left_col: tuple[int, int, int],
    right_col: tuple[int, int, int],
) -> None:
    top = [(cx, cy - rz - ry), (cx + rx, cy - rz), (cx, cy - rz + ry), (cx - rx, cy - rz)]
    left = [(cx - rx, cy - rz), (cx, cy - rz + ry), (cx, cy + ry), (cx - rx, cy)]
    right = [(cx + rx, cy - rz), (cx, cy - rz + ry), (cx, cy + ry), (cx + rx, cy)]
    draw.polygon(left, fill=left_col)
    draw.polygon(right, fill=right_col)
    draw.polygon(top, fill=top_col)


def _render_3d_scene(w: int, h: int, title: str = "3D Isometric Scene") -> Image.Image:
    W, H = w * 2, h * 2
    img = _vertical_gradient(W, H, (14, 18, 32), (28, 36, 56))
    draw = ImageDraw.Draw(img)
    cx0, cy0 = W * 0.5, H * 0.62
    tile_w, tile_h = W * 0.068, H * 0.062

    # Base island grid + shaded towers
    heights = [
        [2, 3, 5, 2],
        [1, 4, 3, 2],
        [2, 2, 1, 3],
        [1, 1, 2, 1],
    ]
    palettes = [
        ((120, 210, 255), (42, 118, 178), (28, 78, 128)),
        ((255, 200, 112), (210, 130, 52), (150, 86, 32)),
        ((140, 240, 195), (46, 156, 120), (30, 108, 86)),
    ]
    for r in range(4):
        for c in range(4):
            sx = cx0 + (c - r) * tile_w
            sy = cy0 + (c + r - 3) * tile_h
            bh = heights[r][c] * H * 0.062
            p = palettes[(r + c) % len(palettes)]
            _draw_iso_box(draw, sx, sy, tile_w * 0.94, tile_h * 0.94, bh, p[0], p[1], p[2])

    draw.text((W * 0.04, H * 0.05), title or "3D Isometric Scene", font=_font(int(H * 0.042), bold=True), fill=(242, 246, 252))
    return img.resize((w, h), Image.Resampling.LANCZOS)


def _render_solar_system(w: int, h: int, title: str = "Solar System") -> Image.Image:
    W, H = w * 2, h * 2
    img = _vertical_gradient(W, H, (4, 6, 16), (12, 10, 26))
    draw = ImageDraw.Draw(img)
    # Deterministic starfield
    for i in range(220):
        sx = (i * 4999 + 123) % W
        sy = (i * 2311 + 87) % H
        sr = 1 if i % 5 else 2
        b = 140 + (i * 37) % 115
        draw.ellipse([sx - sr, sy - sr, sx + sr, sy + sr], fill=(b, b, min(255, b + 12)))

    cx, cy = W * 0.5, H * 0.53
    # Sun glow
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse([cx - 190, cy - 190, cx + 190, cy + 190], fill=(255, 168, 38, 120))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=38))
    img = Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB")
    draw = ImageDraw.Draw(img)
    draw.ellipse([cx - 72, cy - 72, cx + 72, cy + 72], fill=(255, 208, 72))

    planets = [
        ("Mercury", 0.14, 0.25, 10, (176, 170, 162)),
        ("Venus", 0.20, 1.30, 16, (226, 188, 126)),
        ("Earth", 0.27, 2.35, 18, (64, 146, 236)),
        ("Mars", 0.34, 3.60, 14, (214, 98, 68)),
        ("Jupiter", 0.44, 0.65, 36, (206, 168, 128)),
        ("Saturn", 0.56, 2.95, 30, (224, 200, 146)),
        ("Uranus", 0.68, 4.45, 22, (132, 212, 222)),
        ("Neptune", 0.78, 5.50, 21, (68, 112, 228)),
    ]
    lbl_font = _font(int(H * 0.02))
    for name, frac, ang, rad, col in planets:
        rx = W * 0.46 * frac
        ry = H * 0.42 * frac
        draw.ellipse([cx - rx, cy - ry, cx + rx, cy + ry], outline=(62, 72, 102), width=2)
        px = cx + math.cos(ang) * rx
        py = cy + math.sin(ang) * ry
        r = rad * (W / 1280.0)
        if name == "Saturn":
            draw.ellipse([px - r * 1.9, py - r * 0.55, px + r * 1.9, py + r * 0.55], outline=(212, 194, 152), width=5)
        draw.ellipse([px - r, py - r, px + r, py + r], fill=col)
        draw.text((px + r + 8, py - 10), name, font=lbl_font, fill=(225, 230, 244))

    draw.text((W * 0.04, H * 0.045), title or "Solar System", font=_font(int(H * 0.042), bold=True), fill=(248, 244, 236))
    return img.resize((w, h), Image.Resampling.LANCZOS)


def _render_sunset_landscape(w: int, h: int, title: str = "Sunset Landscape") -> Image.Image:
    W, H = w * 2, h * 2
    img = _vertical_gradient(W, H, (38, 24, 72), (255, 136, 76))
    draw = ImageDraw.Draw(img)
    horizon = int(H * 0.62)
    # Sun + reflection
    cx = W * 0.52
    sr = H * 0.14
    draw.ellipse([cx - sr, horizon - sr * 1.25, cx + sr, horizon + sr * 0.75], fill=(255, 224, 132))
    # Layered mountains
    m1 = [(0, horizon), (W * 0.16, H * 0.38), (W * 0.34, H * 0.54), (W * 0.54, H * 0.42), (W * 0.75, H * 0.56), (W * 0.90, H * 0.36), (W, horizon)]
    m2 = [(0, horizon), (W * 0.12, H * 0.50), (W * 0.29, H * 0.46), (W * 0.46, H * 0.58), (W * 0.68, H * 0.44), (W * 0.85, H * 0.52), (W, horizon)]
    draw.polygon(m1 + [(W, horizon), (0, horizon)], fill=(72, 34, 68))
    draw.polygon(m2 + [(W, horizon), (0, horizon)], fill=(38, 20, 46))
    # Water lake
    for y in range(horizon, H):
        t = (y - horizon) / max(H - horizon - 1, 1)
        col = (int(84 - 58 * t), int(48 - 28 * t), int(92 - 42 * t))
        draw.line([(0, y), (W, y)], fill=col)
        if y % 6 == 0:
            span = (sr * 1.1) * (1.0 - t * 0.55)
            wob = math.sin(y * 0.18) * 18
            draw.line([(cx - span + wob, y), (cx + span + wob, y)], fill=(255, 198, 118), width=3)
    draw.text((W * 0.04, H * 0.05), title or "Sunset Landscape", font=_font(int(H * 0.042), bold=True), fill=(255, 246, 232))
    return img.resize((w, h), Image.Resampling.LANCZOS)


def _render_diagram(w: int, h: int, text: str) -> Image.Image:
    W, H = w * 2, h * 2
    img = _vertical_gradient(W, H, (14, 16, 22), (24, 26, 36))
    draw = ImageDraw.Draw(img)
    steps = [s.strip() for s in re.split(r"->|=>|\||;", text) if s.strip()][:6]
    if len(steps) < 2:
        steps = ["Input", "Plan (Helium)", "Fast Act", "Verify"]
    n = len(steps)
    gap = W * 0.04
    total_w = W * 0.88
    box_w = (total_w - gap * (n - 1)) / n
    box_h = H * 0.22
    y0 = H * 0.42
    fnt = _font(int(H * 0.03), bold=True)
    for i, label in enumerate(steps):
        x0 = W * 0.06 + i * (box_w + gap)
        draw.rounded_rectangle([x0, y0, x0 + box_w, y0 + box_h], radius=24, fill=(32, 36, 48), outline=(245, 158, 11), width=4)
        draw.text((x0 + box_w * 0.5, y0 + box_h * 0.5), label[:20], font=fnt, fill=(244, 244, 248), anchor="mm")
        if i < n - 1:
            ax0 = x0 + box_w + 8
            ax1 = x0 + box_w + gap - 8
            ay = y0 + box_h * 0.5
            draw.line([(ax0, ay), (ax1, ay)], fill=(56, 189, 248), width=6)
            draw.polygon([(ax1, ay), (ax1 - 18, ay - 12), (ax1 - 18, ay + 12)], fill=(56, 189, 248))
    draw.text((W * 0.06, H * 0.08), "Workflow Diagram", font=_font(int(H * 0.042), bold=True), fill=(244, 244, 248))
    return img.resize((w, h), Image.Resampling.LANCZOS)


def _render_json_dsl(spec: dict[str, Any], width: int, height: int) -> Image.Image:
    w, h = _clamp_size(int(spec.get("width", width)), int(spec.get("height", height)))
    W, H = w * 2, h * 2
    bg = spec.get("bg", "#14161e")
    if isinstance(bg, list) and len(bg) >= 2:
        img = _vertical_gradient(W, H, _parse_color(bg[0]), _parse_color(bg[1]))
    else:
        img = Image.new("RGB", (W, H), _parse_color(bg, (20, 22, 30)))
    draw = ImageDraw.Draw(img)
    shapes = spec.get("shapes") or []
    for sh in shapes[:250]:
        if not isinstance(sh, dict):
            continue
        t = str(sh.get("type", "")).lower()
        fill = _parse_color(sh["fill"]) if "fill" in sh else None
        outline = _parse_color(sh["outline"]) if "outline" in sh else None
        sw = max(1, int(sh.get("width", 2)) * 2)
        if t == "rect":
            x, y, rw, rh = [float(sh.get(k, 0)) * 2 for k in ("x", "y", "w", "h")]
            draw.rectangle([x, y, x + rw, y + rh], fill=fill, outline=outline, width=sw)
        elif t == "round_rect":
            x, y, rw, rh = [float(sh.get(k, 0)) * 2 for k in ("x", "y", "w", "h")]
            rad = max(2, int(float(sh.get("r", 12)) * 2))
            draw.rounded_rectangle([x, y, x + rw, y + rh], radius=rad, fill=fill, outline=outline, width=sw)
        elif t == "ellipse":
            x, y, rw, rh = [float(sh.get(k, 0)) * 2 for k in ("x", "y", "w", "h")]
            draw.ellipse([x, y, x + rw, y + rh], fill=fill, outline=outline, width=sw)
        elif t == "circle":
            cx, cy, r = [float(sh.get(k, 0)) * 2 for k in ("x", "y", "r")]
            draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=fill, outline=outline, width=sw)
        elif t == "line":
            x1, y1, x2, y2 = [float(sh.get(k, 0)) * 2 for k in ("x1", "y1", "x2", "y2")]
            draw.line([(x1, y1), (x2, y2)], fill=fill or outline or (240, 240, 245), width=sw)
        elif t in ("polygon", "polyline"):
            pts = [(float(p[0]) * 2, float(p[1]) * 2) for p in (sh.get("points") or []) if isinstance(p, (list, tuple)) and len(p) >= 2]
            if len(pts) >= 2:
                if t == "polygon" and len(pts) >= 3:
                    draw.polygon(pts, fill=fill, outline=outline)
                else:
                    draw.line(pts, fill=fill or outline or (240, 240, 245), width=sw)
        elif t == "iso_box":
            cx, cy = float(sh.get("x", 0)) * 2, float(sh.get("y", 0)) * 2
            rx, ry, rz = float(sh.get("rx", 40)) * 2, float(sh.get("ry", 22)) * 2, float(sh.get("rz", 48)) * 2
            base = fill or (96, 165, 250)
            left = (max(0, int(base[0] * 0.68)), max(0, int(base[1] * 0.68)), max(0, int(base[2] * 0.68)))
            right = (max(0, int(base[0] * 0.46)), max(0, int(base[1] * 0.46)), max(0, int(base[2] * 0.46)))
            _draw_iso_box(draw, cx, cy, rx, ry, rz, base, left, right)
        elif t == "text":
            x, y = float(sh.get("x", 0)) * 2, float(sh.get("y", 0)) * 2
            size = max(12, int(float(sh.get("size", 24)) * 2))
            draw.text((x, y), str(sh.get("text", ""))[:120], font=_font(size, bool(sh.get("bold"))), fill=fill or (245, 245, 250))
    return img.resize((w, h), Image.Resampling.LANCZOS)


def _render_safe_code(code: str, width: int, height: int) -> Image.Image:
    _validate_safe_canvas_ast(code)
    w, h = _clamp_size(width, height)
    img = Image.new("RGB", (w, h), (18, 20, 28))
    draw = ImageDraw.Draw(img)
    env: dict[str, Any] = {
        "__builtins__": _SAFE_BUILTINS,
        "math": math,
        "colorsys": colorsys,
        "Image": Image,
        "ImageDraw": ImageDraw,
        "ImageFilter": ImageFilter,
        "img": img,
        "draw": draw,
        "W": w,
        "H": h,
    }
    err_box: list[BaseException] = []

    def _run() -> None:
        try:
            exec(compile(code, "<freefall-canvas>", "exec"), env, env)
        except BaseException as exc:
            err_box.append(exc)

    th = threading.Thread(target=_run, daemon=True, name="freefall-canvas-sandbox")
    th.start()
    th.join(timeout=3.0)
    if th.is_alive():
        raise TimeoutError("canvas code exceeded 3s execution limit")
    if err_box:
        raise ValueError(f"canvas code failed: {err_box[0]}")
    out = env.get("img")
    return out if isinstance(out, Image.Image) else img


def render_art(
    spec: str,
    *,
    width: int = 1280,
    height: int = 720,
    out_dir: Path | None = None,
    copy_clipboard: bool = True,
) -> dict[str, Any]:
    """Render high-resolution artwork to PNG and optionally place it on clipboard."""
    raw = (spec or "").strip()
    if not raw:
        raise ValueError("render_art requires a non-empty spec")
    w, h = _clamp_size(width, height)
    low = raw.lower()

    if raw.startswith("json:"):
        data = json.loads(raw[5:].strip())
        if not isinstance(data, dict):
            raise ValueError("json: render_art payload must be a JSON object")
        if str(data.get("type") or "").lower() == "html" or "<!doctype html" in str(data.get("code") or "").lower():
            raise ValueError('render_art creates PNG images, not HTML; use make_artifact "file.html" "3d_html:Title"')
        img = _render_json_dsl(data, w, h)
        kind = "json_dsl"
    elif raw.startswith("code:"):
        img = _render_safe_code(raw[5:], w, h)
        kind = "safe_code"
    elif "chess" in low:
        img = _render_3d_chessboard(w, h, "3D Chessboard")
        kind = "3d_chessboard"
    elif "solar" in low or "planet" in low:
        img = _render_solar_system(w, h, "Solar System")
        kind = "solar_system"
    elif "sunset" in low or "landscape" in low or "mountain" in low:
        img = _render_sunset_landscape(w, h, "Sunset Landscape")
        kind = "sunset_landscape"
    elif "diagram" in low or "flowchart" in low or "->" in raw:
        img = _render_diagram(w, h, raw)
        kind = "diagram"
    elif any(k in low for k in ("3d", "isometric", "cube", "tower", "scene")):
        img = _render_3d_scene(w, h, raw[:40])
        kind = "3d_scene"
    else:
        img = _render_3d_scene(w, h, raw[:40])
        kind = "styled_card"

    target_dir = out_dir or DEFAULT_ART_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    path = target_dir / f"{ts}_{_slug(kind)}.png"
    img.save(path, format="PNG")
    copied = copy_image_to_clipboard(img) if copy_clipboard else False
    return {
        "path": str(path),
        "width": img.width,
        "height": img.height,
        "clipboard": copied,
        "kind": kind,
    }


def _build_endless_runner_html(title: str) -> str:
    safe_title = html.escape(title.strip() or "Temple Endless Runner")
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>{safe_title}</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{ height: 100%; background: #0f172a; color: #f8fafc; font-family: "Segoe UI", system-ui, sans-serif; display: flex; flex-direction: column; align-items: center; justify-content: center; overflow: hidden; user-select: none; }}
  .wrap {{ position: relative; width: min(960px, 96vw); aspect-ratio: 16 / 9; border-radius: 16px; overflow: hidden; box-shadow: 0 24px 64px rgba(0,0,0,0.65); border: 1px solid #334155; }}
  canvas {{ width: 100%; height: 100%; display: block; }}
  .hud {{ position: absolute; top: 14px; left: 18px; right: 18px; display: flex; justify-content: space-between; align-items: center; pointer-events: none; font-weight: 700; text-shadow: 0 2px 8px rgba(0,0,0,0.7); }}
  .pill {{ background: rgba(15,23,42,0.72); border: 1px solid rgba(148,163,184,0.3); padding: 6px 14px; border-radius: 999px; font-size: 14px; }}
  .overlay {{ position: absolute; inset: 0; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 14px; background: rgba(15,23,42,0.68); backdrop-filter: blur(4px); }}
  .overlay.hidden {{ display: none; }}
  .overlay h1 {{ font-size: 36px; letter-spacing: -0.02em; color: #fbbf24; }}
  .overlay p {{ color: #cbd5e1; font-size: 15px; }}
  .btn {{ background: linear-gradient(135deg,#f59e0b,#ef4444); border: none; color: #fff; font-weight: 800; font-size: 16px; padding: 12px 28px; border-radius: 12px; cursor: pointer; box-shadow: 0 8px 24px rgba(245,158,11,0.4); }}
  .btn:hover {{ transform: translateY(-1px); }}
</style>
</head>
<body>
<div class="wrap">
  <canvas id="game" width="960" height="540"></canvas>
  <div class="hud">
    <div class="pill">{safe_title}</div>
    <div class="pill">Score: <span id="sc">0</span> · Coins: <span id="cn">0</span> · Best: <span id="hi">0</span></div>
  </div>
  <div id="ov" class="overlay">
    <h1 id="ov-title">{safe_title}</h1>
    <p id="ov-sub">Space / Up / Click = Jump (Double-Jump!) · Down = Duck / Slide</p>
    <button id="start-btn" class="btn">Play Now</button>
  </div>
</div>
<script>
const canvas = document.getElementById('game'), ctx = canvas.getContext('2d');
const W = 960, H = 540, GROUND = 448;
const scEl = document.getElementById('sc'), cnEl = document.getElementById('cn'), hiEl = document.getElementById('hi');
const ov = document.getElementById('ov'), ovTitle = document.getElementById('ov-title'), ovSub = document.getElementById('ov-sub');
let best = Number(localStorage.getItem('ff_runner_best') || 0);
hiEl.textContent = best;
let state = 'ready', score = 0, coins = 0, speed = 7.2, frame = 0, bgX = 0;
let obstacles = [], coinList = [], parts = [];
const player = {{ x: 140, y: GROUND, vy: 0, w: 38, h: 64, jumps: 0, duck: false }};

function reset() {{
  score = 0; coins = 0; speed = 7.4; frame = 0;
  obstacles = []; coinList = []; parts = [];
  player.y = GROUND; player.vy = 0; player.jumps = 0; player.duck = false;
  state = 'play'; ov.classList.add('hidden');
}}
function jump() {{
  if (state !== 'play') {{ reset(); return; }}
  if (player.jumps < 2) {{
    player.vy = player.jumps === 0 ? -15.5 : -13.2;
    player.jumps++;
    for (let i = 0; i < 8; i++) parts.push({{ x: player.x + 18, y: player.y, vx: (Math.random()-0.5)*5, vy: -Math.random()*3, life: 20, col: '#fbbf24' }});
  }}
}}
addEventListener('keydown', e => {{
  if (e.code === 'Space' || e.code === 'ArrowUp' || e.code === 'KeyW') {{ e.preventDefault(); jump(); }}
  if (e.code === 'ArrowDown' || e.code === 'KeyS') {{ e.preventDefault(); player.duck = true; }}
}});
addEventListener('keyup', e => {{ if (e.code === 'ArrowDown' || e.code === 'KeyS') player.duck = false; }});
canvas.addEventListener('pointerdown', jump);
document.getElementById('start-btn').onclick = reset;

function spawn() {{
  const r = Math.random();
  if (r < 0.55) obstacles.push({{ x: W + 40, y: GROUND, w: 34, h: 52, kind: 'totem' }});
  else if (r < 0.82) obstacles.push({{ x: W + 40, y: GROUND, w: 56, h: 34, kind: 'spikes' }});
  else obstacles.push({{ x: W + 40, y: GROUND - 54, w: 56, h: 24, kind: 'beam' }});
  if (Math.random() < 0.75) {{
    const cy = GROUND - (Math.random() < 0.5 ? 46 : 112);
    for (let i = 0; i < 3; i++) coinList.push({{ x: W + 160 + i * 38, y: cy, r: 11, got: false }});
  }}
}}

function drawBg() {{
  const g = ctx.createLinearGradient(0, 0, 0, H);
  g.addColorStop(0, '#1e1b4b'); g.addColorStop(0.55, '#7c2d12'); g.addColorStop(1, '#451a03');
  ctx.fillStyle = g; ctx.fillRect(0, 0, W, H);
  // Glowing temple sun
  ctx.fillStyle = 'rgba(251,191,36,0.22)'; ctx.beginPath(); ctx.arc(760, 140, 86, 0, Math.PI*2); ctx.fill();
  ctx.fillStyle = '#fbbf24'; ctx.beginPath(); ctx.arc(760, 140, 48, 0, Math.PI*2); ctx.fill();
  // Distant temple ruins parallax
  bgX = (bgX + speed * 0.35) % 240;
  ctx.fillStyle = '#291528';
  for (let x = -bgX; x < W + 240; x += 240) {{
    ctx.fillRect(x + 20, GROUND - 150, 44, 150);
    ctx.fillRect(x + 12, GROUND - 164, 60, 16);
    ctx.fillRect(x + 120, GROUND - 98, 72, 98);
  }}
  // Stone temple road
  ctx.fillStyle = '#44403c'; ctx.fillRect(0, GROUND, W, H - GROUND);
  ctx.fillStyle = '#d97706'; ctx.fillRect(0, GROUND, W, 6);
  ctx.fillStyle = '#57534e';
  const tileOff = (frame * speed) % 64;
  for (let x = -tileOff; x < W; x += 64) ctx.fillRect(x, GROUND + 18, 34, 8);
}}

function update() {{
  drawBg();
  if (state === 'play') {{
    frame++; score += speed * 0.16; speed = Math.min(15.5, 7.4 + frame * 0.0022);
    const interval = Math.max(46, Math.round(92 - speed * 3));
    if (frame % interval === 0) spawn();
    player.vy += 0.82; player.y += player.vy;
    if (player.y >= GROUND) {{ player.y = GROUND; player.vy = 0; player.jumps = 0; }}
    const ph = player.duck && player.y === GROUND ? 34 : player.h;
    const py = player.y - ph;
    // Obstacles
    for (let i = obstacles.length - 1; i >= 0; i--) {{
      const o = obstacles[i]; o.x -= speed;
      if (o.kind === 'totem') {{ ctx.fillStyle = '#991b1b'; ctx.fillRect(o.x, o.y - o.h, o.w, o.h); ctx.fillStyle = '#fbbf24'; ctx.fillRect(o.x + 6, o.y - o.h + 10, o.w - 12, 8); }}
      else if (o.kind === 'spikes') {{ ctx.fillStyle = '#e11d48'; for (let k=0;k<3;k++){{ ctx.beginPath(); ctx.moveTo(o.x+k*18, o.y); ctx.lineTo(o.x+k*18+9, o.y-o.h); ctx.lineTo(o.x+k*18+18, o.y); ctx.fill(); }} }}
      else {{ ctx.fillStyle = '#f97316'; ctx.fillRect(o.x, o.y - o.h, o.w, o.h); }}
      const oy = o.y - o.h;
      if (player.x + 6 < o.x + o.w - 4 && player.x + player.w - 6 > o.x + 4 && py + 4 < o.y - 2 && py + ph > oy + 4) {{
        state = 'over';
        const finalSc = Math.floor(score) + coins * 25;
        if (finalSc > best) {{ best = finalSc; localStorage.setItem('ff_runner_best', String(best)); hiEl.textContent = best; }}
        ovTitle.textContent = 'Game Over!'; ovSub.textContent = `Score: ${{finalSc}} · Coins: ${{coins}} · Press Space or Click to retry`;
        ov.classList.remove('hidden');
      }}
      if (o.x + o.w < -20) obstacles.splice(i, 1);
    }}
    // Coins
    for (let i = coinList.length - 1; i >= 0; i--) {{
      const c = coinList[i]; c.x -= speed;
      if (!c.got) {{
        ctx.fillStyle = '#facc15'; ctx.beginPath(); ctx.arc(c.x, c.y, c.r, 0, Math.PI*2); ctx.fill();
        ctx.strokeStyle = '#fef08a'; ctx.lineWidth = 2; ctx.stroke();
        if (Math.hypot(player.x + player.w/2 - c.x, py + ph/2 - c.y) < 30) {{
          c.got = true; coins++;
          for (let j=0;j<6;j++) parts.push({{ x: c.x, y: c.y, vx: (Math.random()-0.5)*6, vy: (Math.random()-0.5)*6, life: 18, col: '#fef08a' }});
        }}
      }}
      if (c.x < -20 || c.got) coinList.splice(i, 1);
    }}
    // Runner
    ctx.fillStyle = '#38bdf8'; ctx.fillRect(player.x, py + 16, player.w, ph - 16);
    ctx.fillStyle = '#fde68a'; ctx.beginPath(); ctx.arc(player.x + player.w/2, py + 11, 11, 0, Math.PI*2); ctx.fill();
    ctx.fillStyle = '#ef4444'; ctx.fillRect(player.x - 10, py + 20, 14, 7); // scarf
    const leg = Math.sin(frame * 0.4) * 7;
    ctx.strokeStyle = '#e2e8f0'; ctx.lineWidth = 5; ctx.beginPath();
    ctx.moveTo(player.x + 12, player.y - 4); ctx.lineTo(player.x + 12 + leg, player.y + 4);
    ctx.moveTo(player.x + 26, player.y - 4); ctx.lineTo(player.x + 26 - leg, player.y + 4); ctx.stroke();
    scEl.textContent = String(Math.floor(score) + coins * 25); cnEl.textContent = String(coins);
  }}
  for (let i = parts.length - 1; i >= 0; i--) {{
    const p = parts[i]; p.x += p.vx; p.y += p.vy; p.life--;
    ctx.fillStyle = p.col; ctx.fillRect(p.x, p.y, 4, 4);
    if (p.life <= 0) parts.splice(i, 1);
  }}
  requestAnimationFrame(update);
}}
update();
</script>
</body>
</html>
"""


def _build_clicker_html(title: str) -> str:
    safe_title = html.escape(title.strip() or "Neon Clicker")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><title>{safe_title}</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; font-family: "Segoe UI", system-ui, sans-serif; }}
  body {{ min-height: 100vh; background: radial-gradient(circle at 50% 20%, #1e293b, #020617); color: #f8fafc; display: flex; align-items: center; justify-content: center; }}
  .card {{ width: 420px; background: rgba(15,23,42,0.85); border: 1px solid #334155; border-radius: 20px; padding: 28px; text-align: center; box-shadow: 0 24px 60px rgba(0,0,0,0.6); }}
  h1 {{ font-size: 24px; color: #38bdf8; margin-bottom: 6px; }}
  .score {{ font-size: 54px; font-weight: 800; margin: 14px 0; color: #fbbf24; }}
  .orb {{ width: 150px; height: 150px; border-radius: 50%; border: none; background: radial-gradient(circle at 35% 30%, #38bdf8, #2563eb 70%, #1e1b4b); color: #fff; font-size: 22px; font-weight: 800; cursor: pointer; box-shadow: 0 0 36px rgba(56,189,248,0.55); transition: transform 0.08s; margin: 10px 0 18px; }}
  .orb:active {{ transform: scale(0.93); }}
  .shop {{ display: grid; gap: 10px; margin-top: 12px; }}
  .up {{ display: flex; justify-content: space-between; align-items: center; padding: 11px 14px; background: #1e293b; border: 1px solid #334155; border-radius: 12px; color: #f1f5f9; cursor: pointer; font-weight: 600; }}
  .up:disabled {{ opacity: 0.45; cursor: not-allowed; }}
</style></head><body>
<div class="card">
  <h1>{safe_title}</h1>
  <div style="color:#94a3b8;font-size:13px;">Power: +<span id="pwr">1</span>/click · Auto: +<span id="cps">0</span>/s</div>
  <div id="sc" class="score">0</div>
  <button id="orb" class="orb">TAP!</button>
  <div class="shop">
    <button id="u1" class="up"><span>+1 Click Power</span><span id="c1">15</span></button>
    <button id="u2" class="up"><span>+2 Auto/sec</span><span id="c2">40</span></button>
  </div>
</div>
<script>
let sc = 0, pwr = 1, cps = 0, c1 = 15, c2 = 40;
const sync = () => {{
  document.getElementById('sc').textContent = Math.floor(sc);
  document.getElementById('pwr').textContent = pwr; document.getElementById('cps').textContent = cps;
  document.getElementById('c1').textContent = c1; document.getElementById('c2').textContent = c2;
  document.getElementById('u1').disabled = sc < c1; document.getElementById('u2').disabled = sc < c2;
}};
document.getElementById('orb').onclick = () => {{ sc += pwr; sync(); }};
document.getElementById('u1').onclick = () => {{ if (sc >= c1) {{ sc -= c1; pwr += 1; c1 = Math.round(c1 * 1.6); sync(); }} }};
document.getElementById('u2').onclick = () => {{ if (sc >= c2) {{ sc -= c2; cps += 2; c2 = Math.round(c2 * 1.7); sync(); }} }};
setInterval(() => {{ if (cps > 0) {{ sc += cps / 10; sync(); }} }}, 100);
sync();
</script></body></html>
"""


def _build_snake_html(title: str) -> str:
    safe_title = html.escape(title.strip() or "Neon Snake")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><title>{safe_title}</title>
<style>
  body {{ margin: 0; min-height: 100vh; background: #090d16; color: #f8fafc; font-family: "Segoe UI", sans-serif; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 12px; }}
  canvas {{ background: #111827; border: 2px solid #38bdf8; border-radius: 12px; box-shadow: 0 18px 50px rgba(0,0,0,0.6); }}
  .bar {{ display: flex; gap: 20px; font-weight: 700; font-size: 16px; }}
  button {{ background: #38bdf8; color: #0f172a; border: none; padding: 8px 18px; border-radius: 8px; font-weight: 700; cursor: pointer; }}
</style></head><body>
<div class="bar"><span>{safe_title}</span><span>Score: <b id="s">0</b></span><button id="r">Restart</button></div>
<canvas id="c" width="480" height="480"></canvas>
<div style="font-size:13px;color:#94a3b8;">Arrow Keys or WASD to steer</div>
<script>
const ctx = document.getElementById('c').getContext('2d'), G = 20, N = 24;
let snake, dir, food, score, dead;
function init() {{ snake = [{{x:12,y:12}},{{x:11,y:12}},{{x:10,y:12}}]; dir = {{x:1,y:0}}; food = {{x:18,y:12}}; score = 0; dead = false; document.getElementById('s').textContent = 0; }}
addEventListener('keydown', e => {{
  const m = {{ArrowUp:[0,-1],KeyW:[0,-1],ArrowDown:[0,1],KeyS:[0,1],ArrowLeft:[-1,0],KeyA:[-1,0],ArrowRight:[1,0],KeyD:[1,0]}}[e.code];
  if (m && (m[0] !== -dir.x || m[1] !== -dir.y)) dir = {{x:m[0], y:m[1]}};
  if (e.code === 'Space' && dead) init();
}});
document.getElementById('r').onclick = init;
init();
setInterval(() => {{
  if (dead) return;
  const h = {{x: snake[0].x + dir.x, y: snake[0].y + dir.y}};
  if (h.x < 0 || h.y < 0 || h.x >= N || h.y >= N || snake.some(p => p.x === h.x && p.y === h.y)) {{ dead = true; ctx.fillStyle='rgba(0,0,0,0.6)'; ctx.fillRect(0,0,480,480); ctx.fillStyle='#fbbf24'; ctx.font='bold 30px sans-serif'; ctx.fillText('Game Over — Space', 96, 248); return; }}
  snake.unshift(h);
  if (h.x === food.x && h.y === food.y) {{ score += 10; document.getElementById('s').textContent = score; food = {{x: Math.floor(Math.random()*N), y: Math.floor(Math.random()*N)}}; }}
  else snake.pop();
  ctx.fillStyle = '#111827'; ctx.fillRect(0,0,480,480);
  ctx.fillStyle = '#ef4444'; ctx.fillRect(food.x*G+2, food.y*G+2, G-4, G-4);
  snake.forEach((p, i) => {{ ctx.fillStyle = i===0 ? '#38bdf8' : '#22c55e'; ctx.fillRect(p.x*G+1, p.y*G+1, G-2, G-2); }});
}}, 105);
</script></body></html>
"""


def _build_tictactoe_html(title: str) -> str:
    safe_title = html.escape(title.strip() or "Tic-Tac-Toe")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><title>{safe_title}</title>
<style>
  body {{ margin:0; min-height:100vh; background:#0f172a; color:#f8fafc; font-family:"Segoe UI",sans-serif; display:flex; flex-direction:column; align-items:center; justify-content:center; gap:16px; }}
  .grid {{ display:grid; grid-template-columns:repeat(3,110px); gap:10px; }}
  .cell {{ width:110px; height:110px; border-radius:14px; border:1px solid #334155; background:#1e293b; color:#38bdf8; font-size:48px; font-weight:800; cursor:pointer; }}
  .cell.o {{ color:#f43f5e; }}
  button.rst {{ background:#38bdf8; color:#0f172a; border:none; padding:10px 22px; border-radius:10px; font-weight:700; cursor:pointer; }}
</style></head><body>
<h1>{safe_title}</h1><div id="st">Your turn (X)</div><div id="g" class="grid"></div><button class="rst" id="r">New Game</button>
<script>
const wins=[[0,1,2],[3,4,5],[6,7,8],[0,3,6],[1,4,7],[2,5,8],[0,4,8],[2,4,6]];
let b=Array(9).fill(''), over=false;
const g=document.getElementById('g'), st=document.getElementById('st');
const winner=a=>wins.find(([x,y,z])=>a[x]&&a[x]===a[y]&&a[x]===a[z]);
function render(){{ g.innerHTML=''; b.forEach((v,i)=>{{ const c=document.createElement('button'); c.className='cell '+(v==='O'?'o':''); c.textContent=v; c.onclick=()=>play(i); g.appendChild(c); }}); }}
function play(i){{
  if(over||b[i]) return; b[i]='X';
  if(winner(b)){{ over=true; st.textContent='You Win!'; render(); return; }}
  const empty=b.map((v,k)=>v?'':k).filter(v=>v!=='');
  if(!empty.length){{ over=true; st.textContent='Draw!'; render(); return; }}
  const ai=empty[Math.floor(Math.random()*empty.length)]; b[ai]='O';
  if(winner(b)){{ over=true; st.textContent='AI Wins!'; }}
  render();
}}
document.getElementById('r').onclick=()=>{{ b=Array(9).fill(''); over=false; st.textContent='Your turn (X)'; render(); }};
render();
</script></body></html>
"""


def extract_generated_code(raw: str, ext: str) -> str | None:
    """Extract clean code from an LLM reply (strips markdown fences) and verify completeness."""
    text = (raw or "").strip()
    if not text:
        return None
    m = re.search(r"```(?:html|htm|svg|css|js|javascript|json|md|csv)?\s*\n(.*?)```", text, re.S | re.I)
    if m:
        text = m.group(1).strip()
    if ext in (".html", ".htm"):
        idx = text.lower().find("<!doctype")
        if idx < 0:
            idx = text.lower().find("<html")
        if idx >= 0:
            text = text[idx:]
        low = text.lower()
        if len(text) < 350 or ("<script" not in low and "<canvas" not in low and "<style" not in low):
            return None
        if "</html>" not in low and "</script>" not in low and "</body>" not in low:
            return None
    return text


def _build_interactive_3d_html(title: str) -> str:
    low = (title or "").lower()
    if any(k in low for k in ("runner", "temple", "endless", "dino", "dash", "jump", "parkour")):
        return _build_endless_runner_html(title)
    if any(k in low for k in ("clicker", "tapper", "idle")):
        return _build_clicker_html(title)
    if "snake" in low:
        return _build_snake_html(title)
    if "tic" in low and "tac" in low:
        return _build_tictactoe_html(title)
    safe_title = html.escape(title.strip() or "Interactive 3D Scene")
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>{safe_title}</title>
<style>
  html, body {{ margin: 0; height: 100%; background: radial-gradient(circle at 50% 35%, #1d2438 0%, #0b0d14 75%); color: #eef2ff; font-family: "Segoe UI", system-ui, sans-serif; overflow: hidden; }}
  canvas {{ display: block; width: 100vw; height: 100vh; cursor: grab; }}
  canvas:active {{ cursor: grabbing; }}
  .hud {{ position: fixed; top: 18px; left: 22px; pointer-events: none; }}
  .hud h1 {{ margin: 0; font-size: 20px; font-weight: 650; letter-spacing: -0.02em; }}
  .hud p {{ margin: 4px 0 0; font-size: 12px; color: #94a3b8; }}
</style>
</head>
<body>
<div class="hud"><h1>{safe_title}</h1><p>Drag to orbit · Scroll to zoom · Generated by Freefall Art Sandbox</p></div>
<canvas id="c"></canvas>
<script>
const canvas = document.getElementById('c');
const ctx = canvas.getContext('2d');
let yaw = 0.65, pitch = 0.55, dist = 5.4, dragging = false, lx = 0, ly = 0;
function resize() {{ canvas.width = innerWidth * devicePixelRatio; canvas.height = innerHeight * devicePixelRatio; }}
addEventListener('resize', resize); resize();
canvas.addEventListener('pointerdown', e => {{ dragging = true; lx = e.clientX; ly = e.clientY; }});
addEventListener('pointerup', () => dragging = false);
addEventListener('pointermove', e => {{ if (!dragging) return; yaw += (e.clientX - lx) * 0.008; pitch = Math.max(0.18, Math.min(1.4, pitch + (e.clientY - ly) * 0.007)); lx = e.clientX; ly = e.clientY; }});
addEventListener('wheel', e => {{ dist = Math.max(2.6, Math.min(11, dist + e.deltaY * 0.003)); }}, {{ passive: true }});
function rot(p) {{
  const cy = Math.cos(yaw), sy = Math.sin(yaw), cp = Math.cos(pitch), sp = Math.sin(pitch);
  const x = p[0]*cy - p[2]*sy, z0 = p[0]*sy + p[2]*cy;
  const y = p[1]*cp - z0*sp, z = p[1]*sp + z0*cp + dist;
  const s = Math.min(canvas.width, canvas.height) * 0.92 / z;
  return [canvas.width/2 + x*s, canvas.height/2 - y*s, z];
}}
const tiles = [];
for (let r = -4; r < 4; r++) for (let c = -4; c < 4; c++) tiles.push({{ r, c, light: (r+c)&1 }});
function draw() {{
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  if (!dragging) yaw += 0.003;
  const faces = tiles.map(t => {{
    const x0 = t.c * 0.36, z0 = t.r * 0.36, s = 0.36;
    const pts = [[x0,0,z0],[x0+s,0,z0],[x0+s,0,z0+s],[x0,0,z0+s]].map(rot);
    const z = pts.reduce((a,p) => a+p[2], 0) / 4;
    return {{ pts, z, fill: t.light ? '#e3c795' : '#4a2b1a' }};
  }}).sort((a,b) => b.z - a.z);
  for (const f of faces) {{
    ctx.beginPath(); ctx.moveTo(f.pts[0][0], f.pts[0][1]);
    for (let i=1;i<4;i++) ctx.lineTo(f.pts[i][0], f.pts[i][1]);
    ctx.closePath(); ctx.fillStyle = f.fill; ctx.fill();
    ctx.strokeStyle = 'rgba(0,0,0,0.18)'; ctx.stroke();
  }}
  requestAnimationFrame(draw);
}}
draw();
</script>
</body>
</html>
"""


def make_artifact(filename: str, content_or_spec: str, *, out_dir: Path | None = None) -> dict[str, Any]:
    """Write a safe local artifact file inside `~/Documents/Freefall` (or `~/Desktop` if explicitly targeted)."""
    raw_name = (filename or "").strip()
    if not raw_name or "\0" in raw_name or ".." in raw_name:
        raise ValueError(f"invalid artifact filename: {filename!r}")
    target_dir = out_dir or DEFAULT_ARTIFACT_DIR
    name = raw_name
    if any(ch in raw_name for ch in ("/", "\\", ":")):
        if out_dir is not None:
            raise ValueError(f"invalid artifact filename: {filename!r}")
        norm = raw_name.replace("\\\\", "\\").replace("/", "\\")
        low_norm = norm.lower()
        parts = [p for p in norm.split("\\") if p]
        base = parts[-1] if parts else ""
        if not base or any(ch in base for ch in ("/", "\\", ":", "\0")):
            raise ValueError(f"invalid artifact filename: {filename!r}")
        home = Path.home().resolve()
        desktop_prefix = str((home / "Desktop").resolve()).lower() + "\\"
        docs_prefix = str((home / "Documents" / "Freefall").resolve()).lower() + "\\"
        if (
            low_norm.startswith(desktop_prefix)
            or low_norm.startswith("~\\desktop\\")
            or low_norm.startswith("$home\\desktop\\")
            or low_norm.startswith("$env:userprofile\\desktop\\")
        ):
            target_dir = home / "Desktop"
        elif low_norm.startswith(docs_prefix) or low_norm.startswith("~\\documents\\freefall\\"):
            target_dir = home / "Documents" / "Freefall"
        else:
            raise ValueError(f"invalid artifact filename: {filename!r}")
        if (target_dir / base).resolve().parent != target_dir.resolve():
            raise ValueError(f"invalid artifact filename: {filename!r}")
        name = base
    ext = Path(name).suffix.lower()
    if ext not in SAFE_ARTIFACT_EXTS:
        raise ValueError(f"disallowed artifact extension {ext!r}; allowed: {', '.join(sorted(SAFE_ARTIFACT_EXTS))}")
    raw = content_or_spec or ""
    if raw.startswith("3d_html:"):
        data = _build_interactive_3d_html(raw[len("3d_html:") :])
    elif raw.startswith("game:"):
        data = _build_interactive_3d_html(raw[len("game:") :])
    elif raw.startswith("ai:"):
        data = _build_interactive_3d_html(raw[len("ai:") :])
    else:
        data = raw
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / name
    encoded = data.encode("utf-8")
    path.write_bytes(encoded)
    return {"path": str(path), "bytes": len(encoded)}
