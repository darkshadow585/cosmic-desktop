"""Visual grounding helpers (Phase 3 — 2-Stage Zoom-and-Crop Grounding)."""

from .zoom_crop import (
    DENSE_CANVAS_APPS,
    ZoomCrop,
    ZoomGroundResult,
    crop_zoom_region,
    parse_point_from_text,
    refine_point_two_stage,
    should_auto_zoom,
)

__all__ = [
    "DENSE_CANVAS_APPS",
    "ZoomCrop",
    "ZoomGroundResult",
    "crop_zoom_region",
    "parse_point_from_text",
    "refine_point_two_stage",
    "should_auto_zoom",
]
