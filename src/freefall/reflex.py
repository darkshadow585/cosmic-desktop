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
from collections import OrderedDict
from dataclasses import dataclass
from io import BytesIO
from typing import Any

import numpy as np
from PIL import Image

from .types import Frame

_HALF_GRAY_CACHE: OrderedDict[int, tuple[bytes, np.ndarray, float, float]] = OrderedDict()
_FULL_GRAY_CACHE: OrderedDict[int, tuple[bytes, np.ndarray]] = OrderedDict()
_GRAY_CACHE_MAX = 8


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


def _decode_half_gray(frame: Frame) -> tuple[np.ndarray, float, float] | None:
    """Decode JPEG directly into cached ~1/2-scale grayscale via libjpeg SIMD DCT (~2-4 ms)."""
    key = id(frame.jpeg)
    cached = _HALF_GRAY_CACHE.get(key)
    if cached is not None and cached[0] is frame.jpeg:
        _HALF_GRAY_CACHE.move_to_end(key)
        return cached[1], cached[2], cached[3]
    try:
        tw = max(32, frame.width // 2)
        th = max(18, frame.height // 2)
        with Image.open(BytesIO(frame.jpeg)) as im:
            im.draft("L", (tw, th))
            g = im.convert("L")
            arr = np.asarray(g, dtype=np.float32)
        if arr.shape[1] >= frame.width - 1 and arr.shape[0] >= frame.height - 1:
            arr = arr[::2, ::2]
        sx = arr.shape[1] / float(max(1, frame.width))
        sy = arr.shape[0] / float(max(1, frame.height))
    except Exception:
        return None
    _HALF_GRAY_CACHE[key] = (frame.jpeg, arr, sx, sy)
    while len(_HALF_GRAY_CACHE) > _GRAY_CACHE_MAX:
        _HALF_GRAY_CACHE.popitem(last=False)
    return arr, sx, sy


def _decode_gray(frame: Frame) -> np.ndarray | None:
    """Decode cached full-resolution grayscale using libjpeg grayscale DCT (~6-10 ms cold, 0 ms cached)."""
    key = id(frame.jpeg)
    cached = _FULL_GRAY_CACHE.get(key)
    if cached is not None and cached[0] is frame.jpeg:
        _FULL_GRAY_CACHE.move_to_end(key)
        return cached[1]
    try:
        with Image.open(BytesIO(frame.jpeg)) as im:
            im.draft("L", (frame.width, frame.height))
            arr = np.asarray(im.convert("L"), dtype=np.float32)
    except Exception:
        return None
    _FULL_GRAY_CACHE[key] = (frame.jpeg, arr)
    while len(_FULL_GRAY_CACHE) > _GRAY_CACHE_MAX:
        _FULL_GRAY_CACHE.popitem(last=False)
    return arr


def _box_sum(a: np.ndarray, bh: int, bw: int) -> np.ndarray:
    """Exact 2D sliding window sums via float64 integral image (~0.1 ms, zero cancellation)."""
    s = np.pad(a, ((1, 0), (1, 0)), mode="constant").cumsum(axis=0).cumsum(axis=1)
    return s[bh:, bw:] - s[:-bh, bw:] - s[bh:, :-bw] + s[:-bh, :-bw]


def _fft_ncc_map(roi: np.ndarray, tmpl_z: np.ndarray, tmpl_norm: float) -> np.ndarray:
    """Exact stride-1 2D NCC via PocketFFT + float64 integral image (~0.6 ms on Intel i5!)."""
    th, tw = tmpl_z.shape
    oh = roi.shape[0] - th + 1
    ow = roi.shape[1] - tw + 1
    fh = 1 << (roi.shape[0] - 1).bit_length()
    fw = 1 << (roi.shape[1] - 1).bit_length()
    r64 = roi.astype(np.float64, copy=False)
    t64 = tmpl_z.astype(np.float64, copy=False)
    num = np.fft.irfft2(
        np.fft.rfft2(r64, s=(fh, fw)) * np.conj(np.fft.rfft2(t64, s=(fh, fw))),
        s=(fh, fw),
    )[:oh, :ow]
    sum_w = _box_sum(r64, th, tw)
    sum_w2 = _box_sum(r64 * r64, th, tw)
    var_w = np.maximum(sum_w2 - (sum_w * sum_w) / float(th * tw), 1e-6)
    return num / (np.sqrt(var_w) * max(tmpl_norm, 1e-6))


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
    """Track a clicked button/icon across frames via cached half-res SIMD NCC (~4-18 ms on i5).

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
    h_old_res = _decode_half_gray(old_frame)
    h_new_res = _decode_half_gray(new_frame)
    if h_old_res is None or h_new_res is None:
        return None
    h_old, sx, sy = h_old_res
    h_new, sx2, sy2 = h_new_res
    if h_old.shape != h_new.shape or abs(sx - sx2) > 1e-3 or abs(sy - sy2) > 1e-3:
        return None

    hh, hw = h_old.shape
    hx, hy = int(round(x * sx)), int(round(y * sy))
    hpw = max(6, int(round(patch_half_w * sx)))
    hph = max(4, int(round(patch_half_h * sy)))
    if hx < hpw or hx + hpw >= hw or hy < hph or hy + hph >= hh:
        return None

    t2 = h_old[hy - hph : hy + hph + 1, hx - hpw : hx + hpw + 1]
    if float(t2.std()) < 7.5:
        return None  # flat solid region — unsafe to track
    t2z = t2 - t2.mean()
    t2n = float(np.linalg.norm(t2z))
    if t2n < 1e-3:
        return None

    # Fast exit at original (x, y) in half-res (~0.2-3 ms): if button did not move, skip full decode!
    same2 = h_new[hy - hph : hy + hph + 1, hx - hpw : hx + hpw + 1]
    if _ncc_score(t2z, t2n, same2) >= 0.84:
        return None

    # Vectorized coarse NCC over local search ROI in cached 1/2-scale grayscale (~1 ms).
    hsx = max(12, int(round(search_x * sx)))
    hsy = max(12, int(round(search_y * sy)))
    hx0 = max(0, hx - hsx - hpw)
    hx1 = min(hw, hx + hsx + hpw + 1)
    hy0 = max(0, hy - hsy - hph)
    hy1 = min(hh, hy + hsy + hph + 1)
    r2 = h_new[hy0:hy1, hx0:hx1]
    t2h, t2w = t2.shape
    if r2.shape[0] < t2h or r2.shape[1] < t2w:
        return None

    # Exact stride-1 2D FFT + float64 integral image NCC in cached 1/2-scale grayscale (~0.6 ms on i5!).
    corr_map = _fft_ncc_map(r2, t2z, t2n)

    best_flat = int(np.argmax(corr_map))
    by2, bx2 = divmod(best_flat, corr_map.shape[1])
    if float(corr_map[by2, bx2]) < (min_corr - 0.10):
        return None

    # Fine 1-pixel refinement in full resolution around coarse peak (±3 px, ~0.3 ms).
    g_old = _decode_gray(old_frame)
    g_new = _decode_gray(new_frame)
    if g_old is None or g_new is None or g_old.shape != g_new.shape:
        return None
    h, w = g_old.shape
    if x < patch_half_w or x + patch_half_w >= w or y < patch_half_h or y + patch_half_h >= h:
        return None

    tmpl = g_old[y - patch_half_h : y + patch_half_h + 1, x - patch_half_w : x + patch_half_w + 1]
    if float(tmpl.std()) < 8.0:
        return None
    tmpl_z = tmpl - tmpl.mean()
    tmpl_norm = float(np.linalg.norm(tmpl_z))
    if tmpl_norm < 1e-3:
        return None
    same_patch = g_new[y - patch_half_h : y + patch_half_h + 1, x - patch_half_w : x + patch_half_w + 1]
    orig_corr = _ncc_score(tmpl_z, tmpl_norm, same_patch)
    if orig_corr >= 0.82:
        return None

    cx_est = int(round((hx0 + bx2 + hpw) / sx))
    cy_est = int(round((hy0 + by2 + hph) / sy))
    rx0 = max(0, cx_est - 3 - patch_half_w)
    rx1 = min(w, cx_est + 4 + patch_half_w)
    ry0 = max(0, cy_est - 3 - patch_half_h)
    ry1 = min(h, cy_est + 4 + patch_half_h)
    ph, pw = tmpl.shape
    fine_roi = g_new[ry0:ry1, rx0:rx1]
    if fine_roi.shape[0] < ph or fine_roi.shape[1] < pw:
        return None
    fcorr = _fft_ncc_map(fine_roi, tmpl_z, tmpl_norm)
    fbest = int(np.argmax(fcorr))
    fby, fbx = divmod(fbest, fcorr.shape[1])
    best_corr = float(fcorr[fby, fbx])
    best_x = rx0 + fbx + patch_half_w
    best_y = ry0 + fby + patch_half_h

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
