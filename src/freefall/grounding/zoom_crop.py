"""Phase 3 — 2-Stage Zoom-and-Crop Grounding for Dense Pro Apps.

When Windows UIA cannot see small buttons inside dense canvas / professional apps
(Blender, Photoshop, Figma, GIMP, Krita, CAD, Premiere, DaVinci, Unity, VS Code,
Paint), a full-screen 1920x1080 screenshot makes tiny 18px toolbar icons blurry.

2-Stage Zoom-and-Crop Grounding solves this cleanly:
  Stage 1: Coarse point (coarse_x, coarse_y) from the planner.
  Stage 2: Crop a ~30% region around (coarse_x, coarse_y) from the crisp frame,
           upscale 2x with Lanczos, ask the vision/grounder model (Gemini 3.5
           Flash Lite, Colab UI-TARS-1.5-7B, GTA1-7B, or GUI-Actor-7B) for the
           exact center inside the zoomed crop, and map back to full-frame pixels.
"""

from __future__ import annotations

import asyncio
import io
import math
import re
import time
from dataclasses import dataclass
from typing import Any

from PIL import Image

from ..capture.ring import Frame
from ..providers.base import Message

__all__ = [
    "DENSE_CANVAS_APPS",
    "ZoomCrop",
    "ZoomGroundResult",
    "crop_zoom_region",
    "parse_point_from_text",
    "refine_point_two_stage",
    "should_auto_zoom",
]

DENSE_CANVAS_APPS = frozenset(
    {
        "blender",
        "photoshop",
        "figma",
        "gimp",
        "krita",
        "illustrator",
        "premiere",
        "afterfx",
        "davinci",
        "resolve",
        "unity",
        "unreal",
        "acad",
        "autocad",
        "fusion360",
        "freecad",
        "mspaint",
        "paint",
        "inkscape",
        "code",
        "vscode",
    }
)


@dataclass(frozen=True)
class ZoomCrop:
    jpeg: bytes
    crop_left: int
    crop_top: int
    crop_w: int
    crop_h: int
    out_w: int
    out_h: int
    frame_w: int
    frame_h: int

    def map_to_full_frame(self, local_x: float, local_y: float, *, space: str = "pixels") -> tuple[int, int]:
        """Losslessly invert a coordinate from zoomed-crop space back to full-frame pixels."""
        if space == "norm1000":
            fx = self.crop_left + (float(local_x) / 1000.0) * self.crop_w
            fy = self.crop_top + (float(local_y) / 1000.0) * self.crop_h
        else:
            sx = self.crop_w / max(1.0, float(self.out_w))
            sy = self.crop_h / max(1.0, float(self.out_h))
            fx = self.crop_left + float(local_x) * sx
            fy = self.crop_top + float(local_y) * sy
        gx = max(0, min(self.frame_w - 1, int(round(fx))))
        gy = max(0, min(self.frame_h - 1, int(round(fy))))
        return gx, gy


@dataclass(frozen=True)
class ZoomGroundResult:
    x: int
    y: int
    coarse_x: int
    coarse_y: int
    refined: bool
    delta_px: float
    latency_ms: float
    crop_box: tuple[int, int, int, int]
    raw_reply: str = ""
    reason: str = ""


def crop_zoom_region(
    frame: Frame,
    coarse_x: int,
    coarse_y: int,
    *,
    crop_ratio: float = 0.30,
    upscale: float = 2.0,
    min_crop_px: int = 240,
    jpeg_quality: int = 90,
) -> ZoomCrop:
    """Crop a clamped region centered around (coarse_x, coarse_y) and upscale cleanly."""
    with Image.open(io.BytesIO(frame.jpeg)) as img:
        rgb = img.convert("RGB")
        fw, fh = rgb.size
        cx = max(0, min(fw - 1, int(coarse_x)))
        cy = max(0, min(fh - 1, int(coarse_y)))
        cw = max(min(min_crop_px, fw), int(round(fw * crop_ratio)))
        ch = max(min(min_crop_px, fh), int(round(fh * crop_ratio)))
        cw = min(cw, fw)
        ch = min(ch, fh)

        left = max(0, min(fw - cw, cx - cw // 2))
        top = max(0, min(fh - ch, cy - ch // 2))
        cropped = rgb.crop((left, top, left + cw, top + ch))

        out_w = max(cw, min(1280, int(round(cw * upscale))))
        out_h = max(ch, min(1280, int(round(ch * upscale))))
        if (out_w, out_h) != (cw, ch):
            cropped = cropped.resize((out_w, out_h), Image.Resampling.LANCZOS)

        buf = io.BytesIO()
        cropped.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
        return ZoomCrop(
            jpeg=buf.getvalue(),
            crop_left=left,
            crop_top=top,
            crop_w=cw,
            crop_h=ch,
            out_w=out_w,
            out_h=out_h,
            frame_w=fw,
            frame_h=fh,
        )


_POINT_PATTERNS: tuple[re.Pattern[str], ...] = (
    # <point>x y</point> or <point>x, y</point> (GUI-Actor / Qwen / Molmo)
    re.compile(r"<point>\s*([0-9]+(?:\.[0-9]+)?)\s*[,\s]\s*([0-9]+(?:\.[0-9]+)?)\s*</point>", re.IGNORECASE),
    # click(start_box='(x,y)') or click(x, y) or (x, y) (UI-TARS / GTA1)
    re.compile(r"(?:click|point|tap|box)\s*\([^0-9]*([0-9]+(?:\.[0-9]+)?)\s*[,\s]\s*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE),
    re.compile(r"\(\s*([0-9]+(?:\.[0-9]+)?)\s*,\s*([0-9]+(?:\.[0-9]+)?)\s*\)"),
    # Bounding box [x1, y1, x2, y2] -> center
    re.compile(
        r"\[\s*([0-9]+(?:\.[0-9]+)?)\s*,\s*([0-9]+(?:\.[0-9]+)?)\s*,\s*([0-9]+(?:\.[0-9]+)?)\s*,\s*([0-9]+(?:\.[0-9]+)?)\s*\]"
    ),
    # Plain "X Y" or "X, Y"
    re.compile(r"\b([0-9]+(?:\.[0-9]+)?)\s*[,\s]\s*([0-9]+(?:\.[0-9]+)?)\b"),
)


def parse_point_from_text(text: str) -> tuple[float, float] | None:
    """Extract (x, y) from Gemini, UI-TARS-1.5, GTA1, GUI-Actor, or Qwen-VL outputs."""
    raw = (text or "").strip()
    if not raw:
        return None
    for idx, pat in enumerate(_POINT_PATTERNS):
        m = pat.search(raw)
        if not m:
            continue
        if idx == 3:
            # 4-tuple bbox -> center
            x1, y1, x2, y2 = (float(m.group(i)) for i in range(1, 5))
            return ((x1 + x2) / 2.0, (y1 + y2) / 2.0)
        return (float(m.group(1)), float(m.group(2)))
    return None


def should_auto_zoom(
    *,
    verb: str,
    x: int,
    y: int,
    frame: Frame,
    active_elements: tuple[dict, ...],
    app_name: str | None = None,
    task: str = "",
) -> bool:
    """Decide whether a pixel click warrants automatic 2-Stage Zoom-and-Crop refinement."""
    if verb == "zoom_click":
        return True
    if verb != "click" or frame.width < 960 or not frame.jpeg:
        return False
    # If an exact UIA element already covers (x, y), UIA quantize handles it in 0.03 ms.
    for el in active_elements:
        ex, ey = int(el.get("x", -9999)), int(el.get("y", -9999))
        ew, eh = int(el.get("w", 0)), int(el.get("h", 0))
        if ew > 0 and eh > 0 and ex <= x <= ex + ew and ey <= y <= ey + eh:
            return False
    app_low = (app_name or "").lower()
    task_low = (task or "").lower()
    return any(k in app_low or k in task_low for k in DENSE_CANVAS_APPS)


async def refine_point_two_stage(
    provider: Any,
    frame: Frame,
    coarse_x: int,
    coarse_y: int,
    target_desc: str,
    *,
    space: str = "pixels",
    timeout_s: float = 8.0,
    crop_ratio: float = 0.30,
) -> ZoomGroundResult:
    """Run Stage-2 high-resolution zoomed crop grounding and map back to full screen."""
    t0 = time.monotonic()
    if provider is None or not hasattr(provider, "stream") or not frame.jpeg:
        return ZoomGroundResult(
            x=coarse_x,
            y=coarse_y,
            coarse_x=coarse_x,
            coarse_y=coarse_y,
            refined=False,
            delta_px=0.0,
            latency_ms=round((time.monotonic() - t0) * 1000.0, 1),
            crop_box=(0, 0, frame.width, frame.height),
            reason="no_provider_or_frame",
        )
    try:
        zc = await asyncio.to_thread(crop_zoom_region, frame, coarse_x, coarse_y, crop_ratio=crop_ratio)
    except Exception as exc:
        return ZoomGroundResult(
            x=coarse_x,
            y=coarse_y,
            coarse_x=coarse_x,
            coarse_y=coarse_y,
            refined=False,
            delta_px=0.0,
            latency_ms=round((time.monotonic() - t0) * 1000.0, 1),
            crop_box=(0, 0, frame.width, frame.height),
            reason=f"crop_failed: {exc}",
        )

    zoom_frame = Frame(
        seq=frame.seq,
        t=frame.t,
        jpeg=zc.jpeg,
        width=zc.out_w,
        height=zc.out_h,
        display=frame.display,
    )
    space_note = (
        "on a 0-1000 normalized grid (0 0 top-left, 1000 1000 bottom-right)"
        if space == "norm1000"
        else f"in pixels (0..{zc.out_w - 1}, 0..{zc.out_h - 1}, origin top-left)"
    )
    desc = (target_desc or "the exact UI control near the center").strip()[:160]
    prompt = (
        f"This is a 2x zoomed crop of the screen. Find the exact clickable center of: {desc}.\n"
        f"Coordinates are {space_note}.\n"
        "Reply ONLY with two integers: X Y"
    )
    chunks: list[str] = []
    try:
        async with asyncio.timeout(timeout_s):
            async for ch in provider.stream(
                [
                    Message("system", "You are a precision GUI visual grounder. Reply ONLY with two integers: X Y"),
                    Message("user", prompt),
                ],
                images=[zoom_frame],
                max_tokens=48,
            ):
                chunks.append(ch)
    except Exception as exc:
        return ZoomGroundResult(
            x=coarse_x,
            y=coarse_y,
            coarse_x=coarse_x,
            coarse_y=coarse_y,
            refined=False,
            delta_px=0.0,
            latency_ms=round((time.monotonic() - t0) * 1000.0, 1),
            crop_box=(zc.crop_left, zc.crop_top, zc.crop_w, zc.crop_h),
            reason=f"provider_error: {type(exc).__name__}",
        )

    raw = "".join(chunks).strip()
    pt = parse_point_from_text(raw)
    if pt is None:
        return ZoomGroundResult(
            x=coarse_x,
            y=coarse_y,
            coarse_x=coarse_x,
            coarse_y=coarse_y,
            refined=False,
            delta_px=0.0,
            latency_ms=round((time.monotonic() - t0) * 1000.0, 1),
            crop_box=(zc.crop_left, zc.crop_top, zc.crop_w, zc.crop_h),
            raw_reply=raw[:120],
            reason="unparseable_reply",
        )

    lx, ly = pt
    max_x = 1000.0 if space == "norm1000" else float(zc.out_w)
    max_y = 1000.0 if space == "norm1000" else float(zc.out_h)
    if not (0.0 <= lx <= max_x and 0.0 <= ly <= max_y):
        return ZoomGroundResult(
            x=coarse_x,
            y=coarse_y,
            coarse_x=coarse_x,
            coarse_y=coarse_y,
            refined=False,
            delta_px=0.0,
            latency_ms=round((time.monotonic() - t0) * 1000.0, 1),
            crop_box=(zc.crop_left, zc.crop_top, zc.crop_w, zc.crop_h),
            raw_reply=raw[:120],
            reason="out_of_crop_bounds",
        )

    rx, ry = zc.map_to_full_frame(lx, ly, space=space)
    delta = round(math.hypot(rx - coarse_x, ry - coarse_y), 1)
    return ZoomGroundResult(
        x=rx,
        y=ry,
        coarse_x=coarse_x,
        coarse_y=coarse_y,
        refined=True,
        delta_px=delta,
        latency_ms=round((time.monotonic() - t0) * 1000.0, 1),
        crop_box=(zc.crop_left, zc.crop_top, zc.crop_w, zc.crop_h),
        raw_reply=raw[:120],
        reason="ok",
    )
