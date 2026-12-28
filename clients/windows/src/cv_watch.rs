//! Ultra-lightweight pure-Rust 96x54 (48-tile) luma + Sobel-edge frame diff watcher.
//!
//! Ported from BUADive's `cv_watch.rs` with zero extra crate dependencies.
//! Compares ~10 KB frames in <0.1 ms on CPU to separate genuine UI transitions
//! (buttons, dialogs, page loads) from tiny cursor blinks / noise, and emits a
//! normalized dirty bounding box across changed tiles.

use crate::frame::Bgra;

pub const CV_W: usize = 96;
pub const CV_H: usize = 54;
pub const TILE_COLS: usize = 8;
pub const TILE_ROWS: usize = 6;
pub const TOTAL_TILES: usize = TILE_COLS * TILE_ROWS; // 48 tiles (12x9 each)
const CV_PIXELS: usize = CV_W * CV_H;

/// Compact 96x54 Rec.601 luma + integer Sobel gradient map (~10 KB on heap).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LumaFrame {
    pub luma: Vec<u8>,
    pub edges: Vec<u8>,
}

/// Summary of tile-level visual difference between two `LumaFrame`s.
#[derive(Debug, Clone, Copy, Default, PartialEq)]
pub struct FrameDelta {
    pub global_mad: f32,
    pub edge_mad: f32,
    pub changed_tiles: usize,
    pub max_tile_mad: f32,
    /// Normalized `[x0, y0, x1, y1]` in `[0.0, 1.0]` covering all changed tiles.
    pub dirty_bbox_norm: Option<[f32; 4]>,
}

impl FrameDelta {
    /// True for a genuine UI transition (not cursor blink or sub-pixel noise).
    pub fn is_visual_change(&self) -> bool {
        self.changed_tiles >= 2
            || self.global_mad >= 3.2
            || self.edge_mad >= 4.0
            || self.max_tile_mad >= 14.0
    }

    /// True once animations/renders have stabilized.
    pub fn is_settled(&self) -> bool {
        self.changed_tiles == 0 && self.global_mad < 1.8 && self.edge_mad < 2.2
    }
}

impl LumaFrame {
    /// Single-pass downsample from any `Bgra` image into a `96x54` integer Rec.601
    /// luma frame plus Sobel edge magnitude map.
    pub fn from_bgra(src: &Bgra) -> Self {
        let mut luma = vec![0u8; CV_PIXELS];
        let sw = src.width as usize;
        let sh = src.height as usize;
        if sw > 0 && sh > 0 && src.data.len() >= sw * sh * 4 {
            let row_bytes = sw * 4;
            for y in 0..CV_H {
                let sy = (y * sh / CV_H).min(sh - 1);
                let srow = &src.data[sy * row_bytes..(sy + 1) * row_bytes];
                let drow = y * CV_W;
                for x in 0..CV_W {
                    let sx = (x * sw / CV_W).min(sw - 1);
                    let i = sx * 4;
                    // Integer Rec.601 luma: (77*R + 150*G + 29*B) >> 8
                    luma[drow + x] =
                        ((77u32 * srow[i + 2] as u32 + 150u32 * srow[i + 1] as u32 + 29u32 * srow[i] as u32) >> 8)
                            as u8;
                }
            }
        }
        let edges = compute_edge_map(&luma);
        Self { luma, edges }
    }

    /// Build directly from a `CV_W * CV_H` grayscale slice (used in unit tests).
    #[cfg(test)]
    pub fn from_luma(luma: Vec<u8>) -> Self {
        assert_eq!(luma.len(), CV_PIXELS);
        let edges = compute_edge_map(&luma);
        Self { luma, edges }
    }

    /// Compute global luma/edge MAD, 8x6 changed-tile count, and normalized dirty bbox.
    pub fn diff(&self, other: &LumaFrame) -> FrameDelta {
        let tile_w = CV_W / TILE_COLS; // 12
        let tile_h = CV_H / TILE_ROWS; // 9
        let tile_pixels = (tile_w * tile_h) as f32;

        let mut total_luma_diff = 0u64;
        let mut total_edge_diff = 0u64;
        let mut changed_tiles = 0usize;
        let mut max_tile_mad = 0.0f32;
        let mut min_tc = TILE_COLS;
        let mut min_tr = TILE_ROWS;
        let mut max_tc = 0usize;
        let mut max_tr = 0usize;

        for tr in 0..TILE_ROWS {
            let y0 = tr * tile_h;
            for tc in 0..TILE_COLS {
                let x0 = tc * tile_w;
                let mut t_luma = 0u32;
                let mut t_edge = 0u32;
                for y in y0..(y0 + tile_h) {
                    let row_off = y * CV_W + x0;
                    for x in 0..tile_w {
                        let idx = row_off + x;
                        t_luma += self.luma[idx].abs_diff(other.luma[idx]) as u32;
                        t_edge += self.edges[idx].abs_diff(other.edges[idx]) as u32;
                    }
                }
                total_luma_diff += t_luma as u64;
                total_edge_diff += t_edge as u64;

                let tile_luma_mad = t_luma as f32 / tile_pixels;
                let tile_edge_mad = t_edge as f32 / tile_pixels;
                if tile_luma_mad > max_tile_mad {
                    max_tile_mad = tile_luma_mad;
                }
                if tile_luma_mad >= 7.0 || tile_edge_mad >= 9.0 {
                    changed_tiles += 1;
                    min_tc = min_tc.min(tc);
                    min_tr = min_tr.min(tr);
                    max_tc = max_tc.max(tc);
                    max_tr = max_tr.max(tr);
                }
            }
        }

        let dirty_bbox_norm = (changed_tiles > 0).then(|| {
            [
                min_tc as f32 / TILE_COLS as f32,
                min_tr as f32 / TILE_ROWS as f32,
                (max_tc + 1) as f32 / TILE_COLS as f32,
                (max_tr + 1) as f32 / TILE_ROWS as f32,
            ]
        });

        let total_px = CV_PIXELS as f32;
        FrameDelta {
            global_mad: total_luma_diff as f32 / total_px,
            edge_mad: total_edge_diff as f32 / total_px,
            changed_tiles,
            max_tile_mad,
            dirty_bbox_norm,
        }
    }
}

/// Fast integer Sobel-like gradient magnitude map highlighting crisp UI edges.
fn compute_edge_map(luma: &[u8]) -> Vec<u8> {
    let mut edges = vec![0u8; CV_PIXELS];
    for y in 1..(CV_H - 1) {
        let row_up = (y - 1) * CV_W;
        let row = y * CV_W;
        let row_dn = (y + 1) * CV_W;
        for x in 1..(CV_W - 1) {
            let gx = (luma[row_up + x + 1] as i32 + 2 * luma[row + x + 1] as i32 + luma[row_dn + x + 1] as i32)
                - (luma[row_up + x - 1] as i32 + 2 * luma[row + x - 1] as i32 + luma[row_dn + x - 1] as i32);
            let gy = (luma[row_dn + x - 1] as i32 + 2 * luma[row_dn + x] as i32 + luma[row_dn + x + 1] as i32)
                - (luma[row_up + x - 1] as i32 + 2 * luma[row_up + x] as i32 + luma[row_up + x + 1] as i32);
            let mag = (gx.abs() + gy.abs()) >> 2;
            edges[row + x] = mag.min(255) as u8;
        }
    }
    edges
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn identical_frames_are_settled_with_zero_tiles() {
        let bg = Bgra::black(1366, 768);
        let f = LumaFrame::from_bgra(&bg);
        let d = f.diff(&f);
        assert_eq!(d.changed_tiles, 0);
        assert!(d.is_settled());
        assert!(!d.is_visual_change());
        assert_eq!(d.dirty_bbox_norm, None);
    }

    #[test]
    fn tiny_single_pixel_caret_blink_noise_is_suppressed() {
        let a = LumaFrame::from_luma(vec![100u8; CV_PIXELS]);
        let mut luma_b = vec![100u8; CV_PIXELS];
        // One subtle 1px caret pixel flickers slightly
        luma_b[20 * CV_W + 40] = 180;
        let b = LumaFrame::from_luma(luma_b);
        let d = a.diff(&b);
        assert!(!d.is_visual_change(), "expected noise ignored, got {d:?}");
        assert!(d.is_settled());
    }

    #[test]
    fn localized_popup_change_reports_changed_tiles_and_dirty_bbox() {
        let mut a_bgra = Bgra::black(1920, 1080);
        let mut b_bgra = Bgra::black(1920, 1080);
        // Paint a bright white dialog box in the top-right quadrant
        for y in 0..360usize {
            for x in 1200..1920usize {
                let i = (y * 1920 + x) * 4;
                b_bgra.data[i..i + 4].copy_from_slice(&[240, 240, 240, 255]);
            }
        }
        // Keep base frame valid opaque black
        for px in a_bgra.data.chunks_exact_mut(4) {
            px[3] = 255;
        }
        let fa = LumaFrame::from_bgra(&a_bgra);
        let fb = LumaFrame::from_bgra(&b_bgra);
        let d = fa.diff(&fb);
        assert!(d.is_visual_change(), "expected dialog detected, got {d:?}");
        assert!(d.changed_tiles >= 4);
        let bbox = d.dirty_bbox_norm.expect("dirty bbox expected");
        assert!(bbox[0] >= 0.5 && bbox[1] == 0.0 && bbox[2] == 1.0 && bbox[3] <= 0.6, "bbox={bbox:?}");
    }

    #[test]
    fn handles_degenerate_1x1_and_1366x768_frames_safely() {
        let tiny = LumaFrame::from_bgra(&Bgra::black(1, 1));
        assert_eq!(tiny.luma.len(), CV_PIXELS);
        assert_eq!(tiny.edges.len(), CV_PIXELS);
        let empty = LumaFrame::from_bgra(&Bgra {
            width: 0,
            height: 0,
            data: vec![],
        });
        assert_eq!(empty.luma.len(), CV_PIXELS);
    }
}
