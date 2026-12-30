"""Cosmic Reflex Engine — Local Sub-15ms Target Re-Lock for Dynamic & Shifting UIs.

Runs purely on CPU (Intel i5 AVX2 via NumPy + live Windows UIA/OCR tables) right before
mouse dispatch to close the cloud-TTFT race window:
  1. `relock_element_in_table`: <0.2 ms live UIA/OCR label re-lock when a popup/banner
     shifts `#N` indices or moves a button vertically/horizontally during cloud inference.
  2. `relock_visual_patch`: ~3-8 ms vectorized grayscale template tracker over a local
     search window (`±130 px` Y, `±80 px` X) comparing the screenshot the LLM saw against
     the newest live frame so clicks follow moving/scrolling buttons mid-flight.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from io import BytesIO
from typing import Any

import numpy as np
from PIL import Image

from .types import Frame


@dataclass(frozen=True)
class ReflexRelock:
    x: int
    y: int
    dx: int
    dy: int
    via: str  # "uia_relock" | "patch_relock"
    ms: float
    score: float
    new_id: int | None = None
    label: str = ""


def _el_label(el: dict[str, Any]) -> str:
    for k in ("title", "label", "name", "placeholder", "id"):
        v = str(el.get(k) or "").strip()
        if v:
            return " ".join(v.split()).lower()
    return ""


def _el_center(el: dict[str, Any]) -> tuple[int, int]:
    return (
        int(el.get("x", 0)) + max(1, int(el.get("w", 1))) // 2,
        int(el.get("y", 0)) + max(1, int(el.get("h", 1))) // 2,
    )


def relock_element_in_table(
    old_el: dict[str, Any] | None,
    latest_elements: dict[int, dict[str, Any]] | None,
    *,
    old_id: int | None = None,
    max_shift_px: int = 280,
) -> ReflexRelock | None:
    """Re-locate an intended UIA/OCR control in the newest live element table (<0.2 ms).

    Returns a `ReflexRelock` ONLY if the control actually moved (or its `#N` id shifted)
    and a high-confidence same-(role, label) match exists within `max_shift_px`.
    """
    if not old_el or not latest_elements:
        return None
    t0 = time.perf_counter()
    old_lbl = _el_label(old_el)
    if len(old_lbl) < 2:
        return None
    old_role = str(old_el.get("role") or "").lower()
    old_cx, old_cy = _el_center(old_el)
    if old_id is None:
        raw_id = old_el.get("id") or old_el.get("n")
        old_id = int(raw_id) if isinstance(raw_id, int) else None

    # Fast check: if the exact same ID still has the exact same label and didn't move >4 px, no relock needed.
    if isinstance(old_id, int) and old_id in latest_elements:
        cur = latest_elements[old_id]
        if _el_label(cur) == old_lbl:
            ncx, ncy = _el_center(cur)
            if abs(ncx - old_cx) <= 4 and abs(ncy - old_cy) <= 4:
                return None

    best: tuple[float, int, int, int, int, str] | None = None
    for eid, cand in latest_elements.items():
        if not isinstance(cand, dict):
            continue
        if int(cand.get("w", 0)) <= 0 or int(cand.get("h", 0)) <= 0:
            continue
        lbl = _el_label(cand)
        if not lbl:
            continue
        exact = lbl == old_lbl
        substr = (not exact) and len(old_lbl) >= 4 and (old_lbl in lbl or lbl in old_lbl)
        if not (exact or substr):
            continue
        ncx, ncy = _el_center(cand)
        dist = abs(ncx - old_cx) + abs(ncy - old_cy)
        if dist > max_shift_px:
            continue
        role_match = str(cand.get("role") or "").lower() == old_role
        score = (1.0 if exact else 0.84) + (0.08 if role_match else 0.0) - (dist / 2000.0)
        if best is None or score > best[0]:
            best = (score, int(eid), ncx, ncy, dist, lbl)

    if best is None:
        return None
    score, new_id, ncx, ncy, _dist, lbl = best
    dx, dy = ncx - old_cx, ncy - old_cy
    if abs(dx) <= 4 and abs(dy) <= 4 and (old_id is None or new_id == old_id):
        return None
    return ReflexRelock(
        x=ncx,
        y=ncy,
        dx=dx,
        dy=dy,
        via="uia_relock",
        ms=round((time.perf_counter() - t0) * 1000.0, 2),
        score=round(min(1.0, score), 3),
        new_id=new_id,
        label=lbl[:60],
    )


def _decode_gray(frame: Frame) -> np.ndarray | None:
    try:
        with Image.open(BytesIO(frame.jpeg)) as im:
            return np.asarray(im.convert("L"), dtype=np.float32)
    except Exception:
        return None


def _ncc_score(patch_z: np.ndarray, patch_norm: float, cand: np.ndarray) -> float:
    cz = cand - cand.mean()
    cn = float(np.linalg.norm(cz))
    if cn < 1e-4 or patch_norm < 1e-4:
        return 0.0
    return float(np.sum(patch_z * cz) / (patch_norm * cn))


def relock_visual_patch(
    old_frame: Frame | None,
    new_frame: Frame | None,
    x: int,
    y: int,
    *,
    patch_half_w: int = 26,
    patch_half_h: int = 16,
    search_x: int = 84,
    search_y: int = 136,
    min_corr: float = 0.86,
    min_gain: float = 0.14,
) -> ReflexRelock | None:
    """Track a clicked button/icon across frames via fast vectorized NCC (~3-8 ms on i5).

    Returns a `ReflexRelock` ONLY if:
      1. The patch around `(x, y)` actually changed on `new_frame` (old NCC < 0.82),
      2. A shifted copy of the exact visual button/icon is found nearby with NCC >= `min_corr`,
      3. The shifted match beats the original `(x, y)` position by at least `min_gain`.
    """
    if old_frame is None or new_frame is None:
        return None
    if old_frame.seq == new_frame.seq or old_frame.width != new_frame.width or old_frame.height != new_frame.height:
        return None
    t0 = time.perf_counter()
    g_old = _decode_gray(old_frame)
    g_new = _decode_gray(new_frame)
    if g_old is None or g_new is None or g_old.shape != g_new.shape:
        return None
    h, w = g_old.shape
    if x < patch_half_w or x + patch_half_w >= w or y < patch_half_h or y + patch_half_h >= h:
        return None

    ph = 2 * patch_half_h + 1
    pw = 2 * patch_half_w + 1
    tmpl = g_old[y - patch_half_h : y + patch_half_h + 1, x - patch_half_w : x + patch_half_w + 1]
    if float(tmpl.std()) < 8.0:
        return None  # flat solid region — unsafe to track

    tmpl_z = tmpl - tmpl.mean()
    tmpl_norm = float(np.linalg.norm(tmpl_z))
    if tmpl_norm < 1e-3:
        return None

    # Fast check at original (x, y): if target has not moved, exit immediately (<1 ms)!
    same_patch = g_new[y - patch_half_h : y + patch_half_h + 1, x - patch_half_w : x + patch_half_w + 1]
    orig_corr = _ncc_score(tmpl_z, tmpl_norm, same_patch)
    if orig_corr >= 0.82:
        return None

    # Coarse-to-fine vectorized search over local window (stride 2 -> refine ±2 px at stride 1).
    x0 = max(0, x - search_x - patch_half_w)
    x1 = min(w, x + search_x + patch_half_w + 1)
    y0 = max(0, y - search_y - patch_half_h)
    y1 = min(h, y + search_y + patch_half_h + 1)
    roi = g_new[y0:y1, x0:x1]
    if roi.shape[0] < ph or roi.shape[1] < pw:
        return None

    # Downsample both template and ROI by 2x for ultra-fast coarse correlation (~1-2 ms).
    t2 = tmpl[::2, ::2]
    r2 = roi[::2, ::2]
    t2h, t2w = t2.shape
    if r2.shape[0] < t2h or r2.shape[1] < t2w:
        return None
    t2z = t2 - t2.mean()
    t2n = float(np.linalg.norm(t2z))
    if t2n < 1e-3:
        return None

    from numpy.lib.stride_tricks import sliding_window_view

    wins = sliding_window_view(r2, (t2h, t2w))  # shape (oh, ow, t2h, t2w)
    means = wins.mean(axis=(2, 3), keepdims=True)
    wz = wins - means
    wn = np.sqrt(np.sum(wz * wz, axis=(2, 3)))
    num = np.sum(wz * t2z, axis=(2, 3))
    denom = np.maximum(wn * t2n, 1e-5)
    corr_map = num / denom

    best_flat = int(np.argmax(corr_map))
    by2, bx2 = divmod(best_flat, corr_map.shape[1])
    if float(corr_map[by2, bx2]) < (min_corr - 0.08):
        return None

    # Fine 1-pixel refinement in full resolution around coarse peak (±3 px).
    cx_est = x0 + bx2 * 2 + patch_half_w
    cy_est = y0 + by2 * 2 + patch_half_h
    best_corr = -1.0
    best_x, best_y = x, y
    for ry in range(max(patch_half_h, cy_est - 3), min(h - patch_half_h, cy_est + 4)):
        for rx in range(max(patch_half_w, cx_est - 3), min(w - patch_half_w, cx_est + 4)):
            cand = g_new[ry - patch_half_h : ry + patch_half_h + 1, rx - patch_half_w : rx + patch_half_w + 1]
            sc = _ncc_score(tmpl_z, tmpl_norm, cand)
            if sc > best_corr:
                best_corr = sc
                best_x, best_y = rx, ry

    dx, dy = best_x - x, best_y - y
    if best_corr < min_corr or (best_corr - orig_corr) < min_gain or (abs(dx) <= 3 and abs(dy) <= 3):
        return None
    return ReflexRelock(
        x=best_x,
        y=best_y,
        dx=dx,
        dy=dy,
        via="patch_relock",
        ms=round((time.perf_counter() - t0) * 1000.0, 2),
        score=round(best_corr, 3),
    )
