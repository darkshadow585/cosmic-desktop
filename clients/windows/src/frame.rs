//! Captured pixels to the frame that is sent, pure: D3D11 readback rows to a
//! packed BGRA image, the full-screen crop, the Private-mode composite (only
//! the target's own window captures on black, nothing else), downscaling,
//! and the 24-bit BGR rows the JPEG encoder takes.

/// Packed 8-bit BGRA, `width * 4` bytes per row.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Bgra {
    pub width: u32,
    pub height: u32,
    pub data: Vec<u8>,
}

/// Limit the longer edge before encoding. A second resize by the model
/// can put its pixel coordinates in a different space than the sent frame
/// (and the brain refuses frames over 16 MP).
pub const MAX_EDGE: u32 = 1920;
/// Lower capture resolution for free-tier UI sessions (~55% fewer vision pixels/tokens).
pub const UI_TOKEN_SAVER_MAX_EDGE: u32 = 1280;

/// Reusable scratch buffers for zero-churn i5 frame scaling and BGR conversion.
#[derive(Debug, Default)]
pub struct FrameScratch {
    pub resized: Vec<u8>,
    pub bgr24: Vec<u8>,
    x_spans: Vec<(usize, usize, u32)>,
}

/// Compute the `[x, y, w, h]` bounding box of pixels changed between `prev` and `curr`
/// (strided by 4 px with small noise threshold), or `None` when identical.
/// Uses `u32` whole-pixel equality fast-skip so static desktop rows finish in ~1 cycle/sample.
pub fn diff_rect(prev: &Bgra, curr: &Bgra) -> Option<[i64; 4]> {
    if curr.width == 0 || curr.height == 0 {
        return None;
    }
    if prev.width != curr.width || prev.height != curr.height || prev.data.len() != curr.data.len() {
        return Some([0, 0, curr.width as i64, curr.height as i64]);
    }
    const STEP: usize = 4;
    const THRESH: i32 = 18;
    let w = curr.width as usize;
    let h = curr.height as usize;
    let row_bytes = w * 4;
    let mut min_x = w;
    let mut min_y = h;
    let mut max_x = 0usize;
    let mut max_y = 0usize;
    let mut changed = false;
    let mut y = 0usize;
    while y < h {
        let base = y * row_bytes;
        let prow = &prev.data[base..base + row_bytes];
        let crow = &curr.data[base..base + row_bytes];
        let mut x = 0usize;
        while x < w {
            let i = x * 4;
            let p_px = u32::from_ne_bytes([prow[i], prow[i + 1], prow[i + 2], prow[i + 3]]);
            let c_px = u32::from_ne_bytes([crow[i], crow[i + 1], crow[i + 2], crow[i + 3]]);
            if p_px != c_px {
                let db = (prow[i] as i32 - crow[i] as i32).abs();
                let dg = (prow[i + 1] as i32 - crow[i + 1] as i32).abs();
                let dr = (prow[i + 2] as i32 - crow[i + 2] as i32).abs();
                if db + dg + dr > THRESH {
                    changed = true;
                    if x < min_x {
                        min_x = x;
                    }
                    if y < min_y {
                        min_y = y;
                    }
                    if x > max_x {
                        max_x = x;
                    }
                    if y > max_y {
                        max_y = y;
                    }
                }
            }
            x += STEP;
        }
        y += STEP;
    }
    if !changed {
        return None;
    }
    let rx = min_x as i64;
    let ry = min_y as i64;
    let rw = ((max_x + STEP).min(w) - min_x) as i64;
    let rh = ((max_y + STEP).min(h) - min_y) as i64;
    Some([rx, ry, rw, rh])
}

/// Scale down until neither edge is over `max_edge` (box filter, aspect kept).
pub fn fit(src: Bgra, max_edge: u32) -> Bgra {
    let edge = max_edge.max(1);
    if src.height <= src.width.max(edge) || src.width == 0 {
        return downscale(src, edge);
    }
    // Fix the height directly. A narrow crop may already be one pixel wide.
    let width = ((src.width as u64 * edge as u64) / src.height as u64).max(1) as u32;
    resize(src, width, edge)
}

/// Whether a captured frame's content size has pixels to read. Windows
/// Graphics Capture sends 0x0 (or negative) sizes while a window is
/// minimized or being resized; such a frame is skipped.
pub fn has_pixels(width: i32, height: i32) -> bool {
    width > 0 && height > 0
}

impl Bgra {
    pub fn black(width: u32, height: u32) -> Bgra {
        let mut data = vec![0u8; width as usize * height as usize * 4];
        for px in data.chunks_exact_mut(4) {
            px[3] = 255;
        }
        Bgra { width, height, data }
    }

    /// Rows of a mapped staging texture (`row_pitch` bytes apart, padded).
    pub fn from_rows(width: u32, height: u32, row_pitch: usize, src: &[u8]) -> Result<Bgra, String> {
        let row = width as usize * 4;
        if row_pitch < row || src.len() < row_pitch * (height as usize).saturating_sub(1) + row {
            return Err("capture: short texture readback".into());
        }
        let mut data = Vec::with_capacity(row * height as usize);
        for y in 0..height as usize {
            data.extend_from_slice(&src[y * row_pitch..y * row_pitch + row]);
        }
        Ok(Bgra { width, height, data })
    }

    /// Drop-in zero-copy crop from borrowed slice without copying unchanged pixels.
    #[allow(dead_code)]
    fn px(&self, x: u32, y: u32) -> &[u8] {
        let i = (y as usize * self.width as usize + x as usize) * 4;
        &self.data[i..i + 4]
    }
}

fn clamp_rect(r: [f64; 4], w: u32, h: u32) -> Option<[u32; 4]> {
    let x0 = r[0].floor().max(0.0) as i64;
    let y0 = r[1].floor().max(0.0) as i64;
    let x1 = ((r[0] + r[2]).ceil() as i64).min(w as i64);
    let y1 = ((r[1] + r[3]).ceil() as i64).min(h as i64);
    (x1 > x0 && y1 > y0).then_some([x0 as u32, y0 as u32, (x1 - x0) as u32, (y1 - y0) as u32])
}

/// The part of `src` (whose top-left pixel is at global `origin`) inside
/// `region` (global pixels).
pub fn crop(src: &Bgra, origin: [f64; 2], region: [f64; 4]) -> Result<Bgra, String> {
    let local = [region[0] - origin[0], region[1] - origin[1], region[2], region[3]];
    let [x, y, w, h] = clamp_rect(local, src.width, src.height).ok_or("capture: region outside the display")?;
    let mut data = Vec::with_capacity(w as usize * h as usize * 4);
    for row in y..y + h {
        let start = (row as usize * src.width as usize + x as usize) * 4;
        data.extend_from_slice(&src.data[start..start + w as usize * 4]);
    }
    Ok(Bgra {
        width: w,
        height: h,
        data,
    })
}

/// Paint opaque black over sensitive rectangles (`[x, y, w, h]` in global
/// pixels) on `img`, whose top-left pixel is at global `origin`, before
/// downscaling and JPEG encoding.
pub fn mask_rects(img: &mut Bgra, origin: [f64; 2], rects: &[[f64; 4]]) {
    for r in rects {
        if !r.iter().all(|v| v.is_finite()) || r[2] <= 0.0 || r[3] <= 0.0 {
            continue;
        }
        let local = [r[0] - origin[0], r[1] - origin[1], r[2], r[3]];
        let Some([x, y, rw, rh]) = clamp_rect(local, img.width, img.height) else {
            continue;
        };
        for row in y..y + rh {
            let start = (row as usize * img.width as usize + x as usize) * 4;
            let end = start + rw as usize * 4;
            for px in img.data[start..end].chunks_exact_mut(4) {
                px.copy_from_slice(&[0, 0, 0, 255]);
            }
        }
    }
}

/// One captured window of the target: its pixels and where they sit
/// (global pixels, top-left), and the parts of it the plan keeps.
pub struct Layer<'a> {
    pub image: &'a Bgra,
    pub origin: [f64; 2],
    pub keep: [f64; 4],
}

/// Private mode: a black frame of `region`, with each layer's own pixels
/// painted inside its `keep` rect, bottom layer first. Pixels from anything
/// but these per-window captures never enter it.
pub fn composite(region: [f64; 4], layers: &[Layer]) -> Bgra {
    let w = region[2].round().max(1.0) as u32;
    let h = region[3].round().max(1.0) as u32;
    let mut out = Bgra::black(w, h);
    for l in layers {
        let local = [l.keep[0] - region[0], l.keep[1] - region[1], l.keep[2], l.keep[3]];
        let Some([x, y, kw, kh]) = clamp_rect(local, w, h) else {
            continue;
        };
        // Find contiguous source columns, then reuse each span across rows.
        let src_x = |ox: u32| region[0] + ox as f64 - l.origin[0];
        let mut ox = x;
        while ox < x + kw {
            let gx = src_x(ox);
            if !(0.0..l.image.width as f64).contains(&gx) {
                ox += 1;
                continue;
            }
            let sx = gx as u32;
            // Usually one run. With fractional origins the global-to-window
            // calculation can repeat or skip a column at a rounding boundary.
            let limit = (x + kw - ox).min(l.image.width - sx);
            let len = (1..limit).find(|&i| src_x(ox + i) as u32 != sx + i).unwrap_or(limit);
            let bytes = len as usize * 4;
            for oy in y..y + kh {
                let gy = region[1] + oy as f64 - l.origin[1];
                if !(0.0..l.image.height as f64).contains(&gy) {
                    continue;
                }
                let s = (gy as usize * l.image.width as usize + sx as usize) * 4;
                let d = (oy as usize * w as usize + ox as usize) * 4;
                let src = &l.image.data[s..s + bytes];
                let dst = &mut out.data[d..d + bytes];
                for (to, from) in dst.chunks_exact_mut(4).zip(src.chunks_exact(4)) {
                    to[..3].copy_from_slice(&from[..3]); // keep the frame opaque
                }
            }
            ox += len;
        }
    }
    out
}

/// Scale down to at most `max_width` wide (box filter), keeping the aspect.
pub fn downscale(src: Bgra, max_width: u32) -> Bgra {
    if src.width <= max_width {
        return src;
    }
    let w = max_width;
    let h = ((src.height as u64 * w as u64) / src.width as u64).max(1) as u32;
    resize(src, w, h)
}

fn resize_into(src: &Bgra, w: u32, h: u32, scratch: &mut FrameScratch) -> Bgra {
    let sw = src.width as usize;
    let sh = src.height as usize;
    let dw = w as usize;
    let dh = h as usize;
    let needed = dw * dh * 4;
    let mut data = std::mem::take(&mut scratch.resized);
    if data.len() != needed {
        data.resize(needed, 0);
    }

    // Precompute source column spans + Q16 fixed-point reciprocals (zero division inside pixel loops!).
    scratch.x_spans.clear();
    scratch.x_spans.reserve(dw);
    for x in 0..dw {
        let x0 = x * sw / dw;
        let x1 = ((x + 1) * sw / dw).max(x0 + 1).min(sw);
        let span = (x1 - x0) as u32;
        let recip = ((1u32 << 16) + span - 1) / span;
        scratch.x_spans.push((x0, x1, recip));
    }

    let row_bytes_src = sw * 4;
    let row_bytes_dst = dw * 4;
    let mut row_recips = [0u32; 8];
    for y in 0..dh {
        let y0 = y * sh / dh;
        let y1 = ((y + 1) * sh / dh).max(y0 + 1).min(sh);
        let y_count = (y1 - y0) as u32;
        let dst_row = &mut data[y * row_bytes_dst..(y + 1) * row_bytes_dst];
        if y_count == 1 {
            let src_row = &src.data[y0 * row_bytes_src..(y0 + 1) * row_bytes_src];
            for (x, &(x0, x1, recip)) in scratch.x_spans.iter().enumerate() {
                let d = x * 4;
                let span = x1 - x0;
                if span == 1 {
                    let s = x0 * 4;
                    dst_row[d..d + 4].copy_from_slice(&src_row[s..s + 4]);
                } else if span == 2 {
                    let s = x0 * 4;
                    dst_row[d] = ((src_row[s] as u32 + src_row[s + 4] as u32) >> 1) as u8;
                    dst_row[d + 1] = ((src_row[s + 1] as u32 + src_row[s + 5] as u32) >> 1) as u8;
                    dst_row[d + 2] = ((src_row[s + 2] as u32 + src_row[s + 6] as u32) >> 1) as u8;
                    dst_row[d + 3] = ((src_row[s + 3] as u32 + src_row[s + 7] as u32) >> 1) as u8;
                } else {
                    let mut acc = [0u32; 4];
                    for sx in x0..x1 {
                        let s = sx * 4;
                        acc[0] += src_row[s] as u32;
                        acc[1] += src_row[s + 1] as u32;
                        acc[2] += src_row[s + 2] as u32;
                        acc[3] += src_row[s + 3] as u32;
                    }
                    dst_row[d] = ((acc[0] * recip) >> 16) as u8;
                    dst_row[d + 1] = ((acc[1] * recip) >> 16) as u8;
                    dst_row[d + 2] = ((acc[2] * recip) >> 16) as u8;
                    dst_row[d + 3] = ((acc[3] * recip) >> 16) as u8;
                }
            }
        } else {
            let y_idx = (y_count as usize).min(row_recips.len() - 1);
            let y_recip = if y_idx == y_count as usize && row_recips[y_idx] != 0 {
                row_recips[y_idx]
            } else {
                let r = ((1u32 << 16) + y_count - 1) / y_count;
                if y_idx == y_count as usize {
                    row_recips[y_idx] = r;
                }
                r
            };
            for (x, &(x0, x1, x_recip)) in scratch.x_spans.iter().enumerate() {
                let d = x * 4;
                let span = x1 - x0;
                if y_count == 2 && span == 1 {
                    let s0 = y0 * row_bytes_src + x0 * 4;
                    let s1 = s0 + row_bytes_src;
                    dst_row[d] = ((src.data[s0] as u32 + src.data[s1] as u32) >> 1) as u8;
                    dst_row[d + 1] = ((src.data[s0 + 1] as u32 + src.data[s1 + 1] as u32) >> 1) as u8;
                    dst_row[d + 2] = ((src.data[s0 + 2] as u32 + src.data[s1 + 2] as u32) >> 1) as u8;
                    dst_row[d + 3] = ((src.data[s0 + 3] as u32 + src.data[s1 + 3] as u32) >> 1) as u8;
                } else if y_count == 2 && span == 2 {
                    let s0 = y0 * row_bytes_src + x0 * 4;
                    let s1 = s0 + row_bytes_src;
                    dst_row[d] = ((src.data[s0] as u32 + src.data[s0 + 4] as u32 + src.data[s1] as u32 + src.data[s1 + 4] as u32) >> 2) as u8;
                    dst_row[d + 1] = ((src.data[s0 + 1] as u32 + src.data[s0 + 5] as u32 + src.data[s1 + 1] as u32 + src.data[s1 + 5] as u32) >> 2) as u8;
                    dst_row[d + 2] = ((src.data[s0 + 2] as u32 + src.data[s0 + 6] as u32 + src.data[s1 + 2] as u32 + src.data[s1 + 6] as u32) >> 2) as u8;
                    dst_row[d + 3] = ((src.data[s0 + 3] as u32 + src.data[s0 + 7] as u32 + src.data[s1 + 3] as u32 + src.data[s1 + 7] as u32) >> 2) as u8;
                } else {
                    let mut acc = [0u32; 4];
                    for sy in y0..y1 {
                        let srow = &src.data[sy * row_bytes_src..(sy + 1) * row_bytes_src];
                        for sx in x0..x1 {
                            let s = sx * 4;
                            acc[0] += srow[s] as u32;
                            acc[1] += srow[s + 1] as u32;
                            acc[2] += srow[s + 2] as u32;
                            acc[3] += srow[s + 3] as u32;
                        }
                    }
                    let n = y_count * span as u32;
                    let recip = if n == y_count {
                        y_recip
                    } else if n == span as u32 {
                        x_recip
                    } else {
                        ((1u32 << 16) + n - 1) / n
                    };
                    dst_row[d] = ((acc[0] * recip) >> 16) as u8;
                    dst_row[d + 1] = ((acc[1] * recip) >> 16) as u8;
                    dst_row[d + 2] = ((acc[2] * recip) >> 16) as u8;
                    dst_row[d + 3] = ((acc[3] * recip) >> 16) as u8;
                }
            }
        }
    }
    Bgra {
        width: w,
        height: h,
        data,
    }
}

/// Scale down into `scratch` (avoids per-frame 3.7 MB allocations when caller returns the old `prev_frame`).
pub fn fit_into(src: Bgra, max_edge: u32, scratch: &mut FrameScratch) -> Bgra {
    let edge = max_edge.max(1);
    if src.width == 0 || src.height == 0 {
        return src;
    }
    if src.height <= src.width.max(edge) {
        if src.width <= edge {
            return src;
        }
        let w = edge;
        let h = ((src.height as u64 * w as u64) / src.width as u64).max(1) as u32;
        return resize_into(&src, w, h, scratch);
    }
    let w = ((src.width as u64 * edge as u64) / src.height as u64).max(1) as u32;
    resize_into(&src, w, edge, scratch)
}

fn resize(src: Bgra, w: u32, h: u32) -> Bgra {
    if src.width == w && src.height == h {
        return src;
    }
    let mut scratch = FrameScratch::default();
    resize_into(&src, w, h, &mut scratch)
}

/// Convert BGRA pixels into 24-bit padded BGR inside reusable `out` buffer (zero heap churn).
pub fn to_bgr24_into(src: &Bgra, out: &mut Vec<u8>) -> u32 {
    let w = src.width as usize;
    let h = src.height as usize;
    let stride = (w * 3).div_ceil(4) * 4;
    let needed = stride * h;
    if out.len() != needed {
        out.resize(needed, 0);
    }
    let row_src = w * 4;
    let row_dst = w * 3;
    for y in 0..h {
        let srow = &src.data[y * row_src..(y + 1) * row_src];
        let drow = &mut out[y * stride..y * stride + row_dst];
        for (s, d) in srow.chunks_exact(4).zip(drow.chunks_exact_mut(3)) {
            d[0] = s[0];
            d[1] = s[1];
            d[2] = s[2];
        }
    }
    stride as u32
}

/// 24-bit BGR rows (GUID_WICPixelFormat24bppBGR), each padded to 4 bytes.
/// Returns the stride and the buffer.
pub fn to_bgr24(src: &Bgra) -> (u32, Vec<u8>) {
    let mut out = Vec::new();
    let stride = to_bgr24_into(src, &mut out);
    (stride, out)
}

/// Why Windows.Graphics.Capture cannot start, or None when it can (public
/// #1266, from public #1013). `session`: this process's Windows session id;
/// `supported`: what `GraphicsCaptureSession::IsSupported` returned. The
/// check's own error is kept: it used to read as "not supported", which on
/// Windows 11 sent people looking at their Windows version. Session 0 (an
/// SSH or service logon) has no desktop to capture.
pub fn capture_unavailable(session: Option<u32>, supported: Result<bool, String>) -> Option<String> {
    if session == Some(0) {
        return Some(
            "capture: this process runs in Windows session 0 (an SSH or service logon), which has no desktop \
             to capture. Run freefall-windows from a signed-in desktop session, or use --fake"
                .into(),
        );
    }
    match supported {
        Ok(true) => None,
        Ok(false) => Some(
            "capture: Windows says screen capture (Windows.Graphics.Capture) is not available in this session. \
             It needs Windows 10 1903 or later and a desktop with a display driver: a remote, virtual or \
             locked-down session (no GPU or Basic Display Adapter only, capture blocked by policy) can turn it \
             off. Run freefall-windows from the signed-in desktop of this PC, or use --fake to check the rest"
                .into(),
        ),
        Err(e) => Some(format!(
            "capture: the Windows.Graphics.Capture check failed: {e}. Run freefall-windows from the signed-in \
             desktop of this PC, and include this line if you report it"
        )),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn capture_in_session_zero_names_the_session_not_the_windows_version() {
        let why = capture_unavailable(Some(0), Err("the specified service is not installed".into())).unwrap();
        assert!(why.contains("session 0"), "{why}");
        assert!(!why.contains("1903"), "{why}");
    }

    #[test]
    fn capture_reports_the_real_error_and_what_to_try() {
        assert_eq!(capture_unavailable(Some(7), Ok(true)), None);
        assert_eq!(capture_unavailable(None, Ok(true)), None);
        let off = capture_unavailable(Some(7), Ok(false)).unwrap();
        assert!(
            off.contains("not available in this session") && off.contains("--fake"),
            "{off}"
        );
        let why = capture_unavailable(Some(7), Err("Class not registered (0x80040154)".into())).unwrap();
        assert!(
            why.contains("0x80040154") && why.contains("check failed") && !why.contains("1903"),
            "{why}"
        );
        // A session id that cannot be read does not count as session 0.
        assert!(capture_unavailable(None, Ok(false)).unwrap().contains("not available"));
    }

    #[test]
    fn empty_capture_frames_have_no_pixels() {
        assert!(!has_pixels(0, 720));
        assert!(!has_pixels(1280, 0));
        assert!(!has_pixels(-1, -1));
        assert!(has_pixels(1280, 720));
    }

    #[test]
    fn fit_into_and_to_bgr24_into_reuse_buffers_and_match() {
        let mut src = Bgra::black(1920, 1080);
        for (i, px) in src.data.chunks_exact_mut(4).enumerate() {
            px[0] = (i.wrapping_mul(7) & 0xFF) as u8;
            px[1] = (i.wrapping_mul(13) & 0xFF) as u8;
            px[2] = (i.wrapping_mul(19) & 0xFF) as u8;
            px[3] = 255;
        }
        let mut scratch = FrameScratch::default();
        let f1 = fit_into(src.clone(), 1280, &mut scratch);
        assert_eq!((f1.width, f1.height), (1280, 720));
        let ptr_before = f1.data.as_ptr();
        scratch.resized = f1.data;
        let f2 = fit_into(src.clone(), 1280, &mut scratch);
        assert_eq!(f2.data.as_ptr(), ptr_before);
        let (s1, b1) = to_bgr24(&f2);
        let s2 = to_bgr24_into(&f2, &mut scratch.bgr24);
        assert_eq!(s1, s2);
        assert_eq!(b1, scratch.bgr24);
        assert!(diff_rect(&f2, &f2).is_none());
        let mut changed = f2.clone();
        changed.data[400] = changed.data[400].wrapping_add(100);
        assert!(diff_rect(&f2, &changed).is_some());
    }

    #[test]
    fn fit_caps_the_height_of_portrait_frames() {
        // Capping only the width left the longer edge over the limit.
        for ((w, h), want) in [
            ((2160, 3840), (1080, 1920)), // was 1920x3413
            ((1600, 2560), (1200, 1920)), // was sent as it is
            ((1920, 2880), (1280, 1920)), // was sent as it is
            ((1, 2160), (1, 1920)),       // width cannot shrink any further
            ((2, 4096), (1, 1920)),
            ((1001, 3000), (640, 1920)), // round only the short edge
        ] {
            let out = fit(Bgra::black(w, h), MAX_EDGE);
            assert_eq!((out.width, out.height), want, "{w}x{h}");
        }
        // Landscape frames keep the size the width cap gave them.
        for ((w, h), want) in [
            ((3840, 2160), (1920, 1080)),
            ((3440, 1440), (1920, 803)),
            ((1920, 1080), (1920, 1080)),
            ((1080, 1920), (1080, 1920)),
        ] {
            let out = fit(Bgra::black(w, h), MAX_EDGE);
            assert_eq!((out.width, out.height), want, "{w}x{h}");
        }
    }

    #[test]
    fn fit_averages_rows_even_when_the_width_cannot_shrink() {
        let mut strip = Bgra::black(1, 4);
        for (i, px) in strip.data.chunks_exact_mut(4).enumerate() {
            px[0] = 20 * i as u8;
        }
        let out = fit(strip, 2);
        assert_eq!((out.width, out.height), (1, 2));
        assert_eq!(out.data, [10, 0, 0, 255, 50, 0, 0, 255]);
    }

    #[test]
    fn fit_keeps_both_edges_within_the_cap_and_the_aspect() {
        for w in 1..=40 {
            for h in 1..=40 {
                let src = Bgra::black(w, h);
                let out = fit(src.clone(), 16);
                let got = format!("{w}x{h} -> {}x{}", out.width, out.height);
                if w.max(h) <= 16 {
                    assert_eq!(out, src, "{got}");
                    continue;
                }
                if h <= w {
                    assert_eq!(out, downscale(src, 16), "{got}");
                }
                assert_eq!(out.width.max(out.height), 16, "{got}");
                assert!(out.width.min(out.height) >= 1, "{got}");
                let skew = (out.width * h).abs_diff(out.height * w);
                assert!(skew <= w.max(h), "{got}");
            }
        }
    }

    /// Frame pixel -> global point, the way the session maps a click on
    /// the frame it sent (`Mapping` in the core).
    fn click(region: [f64; 4], out: &Bgra, px: i64, py: i64) -> (f64, f64) {
        freefall_client_core::plan::Mapping {
            region,
            frame: [out.width, out.height],
        }
        .to_global(px, py)
        .unwrap()
    }

    #[test]
    fn clicks_on_a_fitted_portrait_frame_land_on_both_axes() {
        // A 2160x3840 portrait monitor to the right of a 1920-wide one. The
        // width-only cap sent this as 1920x3413, over the long-edge limit.
        let region = [1920.0, 0.0, 2160.0, 3840.0];
        let old = downscale(Bgra::black(2160, 3840), MAX_EDGE);
        assert_eq!((old.width, old.height), (1920, 3413));
        let out = fit(Bgra::black(2160, 3840), MAX_EDGE);
        assert_eq!((out.width, out.height), (1080, 1920));
        // Each frame pixel covers 2x2 screen pixels; its centre is +1.
        assert_eq!(click(region, &out, 0, 0), (1921.0, 1.0));
        assert_eq!(click(region, &out, 540, 960), (1920.0 + 1081.0, 1921.0));
        assert_eq!(click(region, &out, 1079, 1919), (1920.0 + 2159.0, 3839.0));
        // The bottom row of the frame reaches the bottom of the monitor,
        // and a point past the frame is refused rather than clamped.
        let map = freefall_client_core::plan::Mapping {
            region,
            frame: [out.width, out.height],
        };
        assert!(map.to_global(0, 1920).is_err());
        assert!(map.to_global(1080, 0).is_err());
        // A narrow crop that does not divide evenly keeps each axis on
        // its own scale: the last pixel still lands inside the region.
        let region = [0.0, 0.0, 1001.0, 3000.0];
        let out = fit(Bgra::black(1001, 3000), MAX_EDGE);
        assert_eq!((out.width, out.height), (640, 1920));
        let (x, y) = click(region, &out, 639, 1919);
        assert!(
            (1000.0..1001.0).contains(&x) && (2998.0..3000.0).contains(&y),
            "{x},{y}"
        );
    }

    #[test]
    fn clicks_on_a_landscape_frame_map_as_before() {
        // Landscape frames are fitted exactly as the width-only cap did.
        let region = [0.0, 0.0, 3840.0, 2160.0];
        let out = fit(Bgra::black(3840, 2160), MAX_EDGE);
        assert_eq!(out, downscale(Bgra::black(3840, 2160), MAX_EDGE));
        assert_eq!((out.width, out.height), (1920, 1080));
        assert_eq!(click(region, &out, 0, 0), (1.0, 1.0));
        assert_eq!(click(region, &out, 960, 540), (1921.0, 1081.0));
        assert_eq!(click(region, &out, 1919, 1079), (3839.0, 2159.0));
        // A 1920x1080 screen is sent as it is: one frame pixel per point.
        let region = [-1920.0, 0.0, 1920.0, 1080.0];
        let out = fit(Bgra::black(1920, 1080), MAX_EDGE);
        assert_eq!((out.width, out.height), (1920, 1080));
        assert_eq!(click(region, &out, 100, 200), (-1820.0 + 0.5, 200.5));
    }

    fn solid(w: u32, h: u32, bgr: [u8; 3]) -> Bgra {
        let mut b = Bgra::black(w, h);
        for px in b.data.chunks_exact_mut(4) {
            px[..3].copy_from_slice(&bgr);
        }
        b
    }

    #[test]
    fn readback_strips_row_padding() {
        let mut rows = vec![0u8; 2 * 16];
        rows[..8].copy_from_slice(&[1, 2, 3, 4, 5, 6, 7, 8]);
        rows[16..24].copy_from_slice(&[9, 10, 11, 12, 13, 14, 15, 16]);
        let b = Bgra::from_rows(2, 2, 16, &rows).unwrap();
        assert_eq!(b.data, (1..=16).collect::<Vec<u8>>());
        assert!(Bgra::from_rows(2, 2, 4, &rows).is_err());
        assert!(Bgra::from_rows(2, 3, 16, &rows).is_err());
    }

    #[test]
    fn crop_takes_the_region_from_a_display_with_an_origin() {
        let mut d = solid(4, 2, [0, 0, 0]);
        let (x, y, width) = (3, 1, 4);
        d.data[(y * width + x) * 4] = 77; // pixel (3, 1)
        let c = crop(&d, [-4.0, 0.0], [-1.0, 1.0, 1.0, 1.0]).unwrap();
        assert_eq!((c.width, c.height, c.data[0]), (1, 1, 77));
        assert!(crop(&d, [0.0, 0.0], [10.0, 10.0, 5.0, 5.0]).is_err());
    }

    #[test]
    fn composite_holds_only_the_target_windows_on_black() {
        let red = solid(4, 4, [0, 0, 255]);
        let blue = solid(4, 4, [255, 0, 0]);
        // Region 10x6 at (100, 100). Red window at (101, 101), blue at (104, 102) on top of it.
        let layers = [
            Layer {
                image: &red,
                origin: [101.0, 101.0],
                keep: [101.0, 101.0, 4.0, 4.0],
            },
            Layer {
                image: &blue,
                origin: [104.0, 102.0],
                keep: [104.0, 102.0, 4.0, 4.0],
            },
        ];
        let out = composite([100.0, 100.0, 10.0, 6.0], &layers);
        let at = |x: usize, y: usize| out.data[(y * 10 + x) * 4..(y * 10 + x) * 4 + 3].to_vec();
        assert_eq!((out.width, out.height), (10, 6));
        assert_eq!(at(0, 0), vec![0, 0, 0], "padding is black");
        assert_eq!(at(1, 1), vec![0, 0, 255]);
        assert_eq!(at(4, 2), vec![255, 0, 0], "upper window wins");
        assert_eq!(at(9, 0), vec![0, 0, 0]);
        // A keep rect larger than the capture: the uncaptured part stays black.
        let small = solid(1, 1, [9, 9, 9]);
        let out = composite(
            [0.0, 0.0, 3.0, 1.0],
            &[Layer {
                image: &small,
                origin: [0.0, 0.0],
                keep: [0.0, 0.0, 3.0, 1.0],
            }],
        );
        assert_eq!(&out.data[..3], &[9, 9, 9]);
        assert_eq!(&out.data[4..7], &[0, 0, 0]);
    }

    #[test]
    fn composite_keeps_lower_pixels_outside_the_upper_capture() {
        let region = [-3.0, -1.0, 5.0, 3.0];
        let lower = solid(5, 3, [9, 7, 8]);
        let mut upper = solid(3, 2, [0, 7, 8]);
        for (i, pixel) in upper.data.chunks_exact_mut(4).enumerate() {
            pixel[0] = i as u8 + 1;
            pixel[3] = 0;
        }
        // The upper window's keep rect is larger than its captured pixels.
        let layers = [
            Layer {
                image: &lower,
                origin: [-3.0, -1.0],
                keep: region,
            },
            Layer {
                image: &upper,
                origin: [-2.0, -1.0],
                keep: region,
            },
        ];
        let out = composite(region, &layers);
        let expected = [9, 1, 2, 3, 9, 9, 4, 5, 6, 9, 9, 9, 9, 9, 9];
        let pixels: Vec<_> = expected.into_iter().flat_map(|blue| [blue, 7, 8, 255]).collect();
        assert_eq!(out.data, pixels);
    }

    #[test]
    fn composite_keeps_the_pixel_mapping_at_fractional_origins() {
        let mut image = solid(7, 1, [0, 0, 0]);
        for (i, pixel) in image.data.chunks_exact_mut(4).enumerate() {
            pixel[0] = i as u8 + 1;
        }
        let layer = Layer {
            image: &image,
            origin: [0.1, 0.0],
            keep: [1.1, 0.0, 5.0, 1.0],
        };
        // At x=4, (0.1 + 4) - 0.1 rounds just below 4, repeating column 3.
        let out = composite([0.1, 0.0, 7.0, 1.0], &[layer]);
        let blue: Vec<_> = out.data.chunks_exact(4).map(|p| p[0]).collect();
        assert_eq!(blue, [0, 2, 3, 4, 4, 6, 0]);
    }

    /// The per-pixel compositor `composite` replaced: one window lookup per
    /// pixel. The column runs must give the same bytes.
    fn composite_per_pixel(region: [f64; 4], layers: &[Layer]) -> Bgra {
        let w = region[2].round().max(1.0) as u32;
        let h = region[3].round().max(1.0) as u32;
        let mut out = Bgra::black(w, h);
        for l in layers {
            let local = [l.keep[0] - region[0], l.keep[1] - region[1], l.keep[2], l.keep[3]];
            let Some([x, y, kw, kh]) = clamp_rect(local, w, h) else {
                continue;
            };
            for oy in y..y + kh {
                for ox in x..x + kw {
                    let gx = region[0] + ox as f64 - l.origin[0];
                    let gy = region[1] + oy as f64 - l.origin[1];
                    if gx < 0.0 || gy < 0.0 || gx >= l.image.width as f64 || gy >= l.image.height as f64 {
                        continue;
                    }
                    let src = l.image.px(gx as u32, gy as u32);
                    let i = (oy as usize * w as usize + ox as usize) * 4;
                    out.data[i..i + 3].copy_from_slice(&src[..3]);
                }
            }
        }
        out
    }

    struct Rng(u64);

    impl Rng {
        fn next(&mut self) -> u64 {
            self.0 ^= self.0 << 13;
            self.0 ^= self.0 >> 7;
            self.0 ^= self.0 << 17;
            self.0
        }

        /// A whole number in [-span, span] plus a fraction. Region and
        /// origins share these fractions, so global-to-window positions land
        /// just below or above whole columns as often as they do on screen.
        fn coord(&mut self, span: u64) -> f64 {
            const FRACTIONS: [f64; 8] = [0.0, 0.0, 0.1, 0.2, 0.25, 0.3, 0.7, 0.9];
            let whole = (self.next() % (2 * span + 1)) as f64 - span as f64;
            whole + FRACTIONS[(self.next() % 8) as usize]
        }
    }

    #[test]
    fn composite_matches_the_per_pixel_mapping_on_random_layouts() {
        let mut r = Rng(0x9e37_79b9_7f4a_7c15);
        for _ in 0..2_000 {
            let region = [
                r.coord(50),
                r.coord(50),
                r.coord(30).abs() + 1.0,
                r.coord(20).abs() + 1.0,
            ];
            let images: Vec<Bgra> = (0..1 + r.next() % 3)
                .map(|_| {
                    let (w, h) = (1 + r.next() % 40, 1 + r.next() % 30);
                    let data = (0..w * h * 4).map(|_| r.next() as u8).collect();
                    Bgra {
                        width: w as u32,
                        height: h as u32,
                        data,
                    }
                })
                .collect();
            let layers: Vec<Layer> = images
                .iter()
                .map(|image| Layer {
                    image,
                    origin: [r.coord(60), r.coord(60)],
                    keep: [r.coord(60), r.coord(60), r.coord(45).abs(), r.coord(45).abs()],
                })
                .collect();
            assert_eq!(
                composite(region, &layers).data,
                composite_per_pixel(region, &layers).data,
                "region {region:?}"
            );
        }
    }

    #[test]
    fn downscale_keeps_aspect_and_averages() {
        let mut b = solid(4, 2, [0, 0, 0]);
        b.data[0] = 200; // (0,0) blue 200
        let d = downscale(b.clone(), 2);
        assert_eq!((d.width, d.height), (2, 1));
        assert_eq!(d.data[0], 50, "four pixels averaged");
        assert_eq!(downscale(b.clone(), 1920), b, "small frames untouched");
    }

    #[test]
    fn bgr24_rows_are_padded_to_four_bytes() {
        let (stride, buf) = to_bgr24(&solid(3, 2, [1, 2, 3]));
        assert_eq!(stride, 12);
        assert_eq!(&buf[..9], &[1, 2, 3, 1, 2, 3, 1, 2, 3]);
        assert_eq!(buf.len(), 24);
    }

    #[test]
    fn mask_rects_blacks_out_clamped_regions_and_ignores_invalid() {
        let mut img = solid(6, 4, [10, 20, 30]);
        mask_rects(
            &mut img,
            [100.0, 200.0],
            &[
                [101.0, 201.0, 2.0, 2.0],   // inside [1..3, 1..3]
                [104.0, 202.0, 10.0, 10.0], // clamped to [4..6, 2..4]
                [50.0, 50.0, 5.0, 5.0],     // completely outside
                [100.0, 200.0, 0.0, 2.0],   // empty width
                [f64::NAN, 200.0, 2.0, 2.0],
            ],
        );
        assert_eq!(img.px(0, 0), &[10, 20, 30, 255]);
        assert_eq!(img.px(1, 1), &[0, 0, 0, 255]);
        assert_eq!(img.px(2, 2), &[0, 0, 0, 255]);
        assert_eq!(img.px(3, 1), &[10, 20, 30, 255]);
        assert_eq!(img.px(5, 3), &[0, 0, 0, 255]);
        assert_eq!(img.px(5, 1), &[10, 20, 30, 255]);
    }

    #[test]
    fn diff_rect_finds_changed_region_and_none_when_identical() {
        let a = solid(32, 24, [10, 20, 30]);
        assert_eq!(diff_rect(&a, &a), None);

        let mut b = a.clone();
        // Paint pixel at (16, 12) which lies on the 4-px stride grid.
        let idx = (12usize * 32 + 16) * 4;
        b.data[idx..idx + 3].copy_from_slice(&[200, 200, 200]);
        assert_eq!(diff_rect(&a, &b), Some([16, 12, 4, 4]));

        let c = solid(16, 12, [10, 20, 30]);
        assert_eq!(diff_rect(&a, &c), Some([0, 0, 16, 12]));
    }
}
