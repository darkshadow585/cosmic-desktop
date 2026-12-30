//! Native Windows OCR fallback (`Windows.Media.Ocr`) for surfaces with sparse
//! UI Automation trees (canvas/video/games/WebGL/unlabeled browser controls).
//!
//! Operates strictly on the already-masked, fitted BGRA frame shared from
//! `WinCapture` and also drops any OCR rectangle intersecting `secret_rects` so
//! credentials can never enter the element table. Fails soft on any WinRT error.

use std::sync::{Arc, Mutex};

use freefall_client_core::privacy::{AxNode, TargetBinding};
use windows::Graphics::Imaging::{BitmapPixelFormat, SoftwareBitmap};
use windows::Media::Ocr::OcrEngine;
use windows::Security::Cryptography::CryptographicBuffer;

use crate::frame::Bgra;

pub const MAX_OCR_LINES: usize = 64;
const MAX_OCR_TITLE_CHARS: usize = 120;

/// Returns `true` when UIA coverage is sparse (< 20 actionable controls) OR leaves
/// a large vertical portion of the viewport uncovered (< 42% vertical span, e.g.
/// Chrome top chrome above a PDF/canvas/WebGL viewport).
pub fn should_augment_with_ocr(
    existing: &[freefall_client_core::protocol::AxElement],
    frame: [u32; 2],
) -> bool {
    let fw = frame[0].max(1) as f64;
    let fh = frame[1].max(1) as f64;
    let mut actionable = 0usize;
    let mut min_y = f64::INFINITY;
    let mut max_y = f64::NEG_INFINITY;
    for e in existing {
        if e.enabled == Some(false)
            || matches!(
                e.role.as_str(),
                "text" | "image" | "ocr" | "pane" | "document" | "group" | "window" | "scroll"
            )
        {
            continue;
        }
        let ew = e.w as f64;
        let eh = e.h as f64;
        // Giant viewport containers (e.g. Edge/Chrome web canvas or Electron host pane)
        // must never disguise an unexposed webpage as "covered" by UIA controls.
        if ew >= fw * 0.70 || eh >= fh * 0.50 {
            continue;
        }
        actionable += 1;
        let y0 = e.y as f64;
        let y1 = y0 + eh;
        if eh > 0.0 {
            min_y = min_y.min(y0);
            max_y = max_y.max(y1);
        }
    }
    if actionable < 20 {
        return true;
    }
    if !min_y.is_finite() || !max_y.is_finite() {
        return true;
    }
    let span_ratio = ((max_y - min_y).max(0.0)) / fh;
    span_ratio < 0.42
}

fn rect_iou(a: [f64; 4], b: [f64; 4]) -> f64 {
    let x0 = a[0].max(b[0]);
    let y0 = a[1].max(b[1]);
    let x1 = (a[0] + a[2]).min(b[0] + b[2]);
    let y1 = (a[1] + a[3]).min(b[1] + b[3]);
    let inter = (x1 - x0).max(0.0) * (y1 - y0).max(0.0);
    if inter <= 0.0 {
        return 0.0;
    }
    let ua = (a[2].max(0.0) * a[3].max(0.0)) + (b[2].max(0.0) * b[3].max(0.0)) - inter;
    if ua <= 0.0 { 0.0 } else { inter / ua }
}

/// Drops OCR nodes that duplicate an already-exposed actionable UIA element.
pub fn dedup_ocr_against_existing(
    ocr_nodes: Vec<AxNode>,
    existing: &[freefall_client_core::protocol::AxElement],
    frame: [u32; 2],
) -> Vec<AxNode> {
    let frame_area = (frame[0].max(1) as f64) * (frame[1].max(1) as f64);
    ocr_nodes
        .into_iter()
        .filter(|n| {
            let nr = [n.rect[0] as f64, n.rect[1] as f64, n.rect[2] as f64, n.rect[3] as f64];
            let cx = nr[0] + nr[2] * 0.5;
            let cy = nr[1] + nr[3] * 0.5;
            let nt = n.title.as_deref().unwrap_or("").trim().to_ascii_lowercase();
            !existing.iter().any(|e| {
                if e.enabled == Some(false) || matches!(e.role.as_str(), "image" | "ocr") {
                    return false;
                }
                let er = [e.x as f64, e.y as f64, e.w as f64, e.h as f64];
                let ea = er[2].max(0.0) * er[3].max(0.0);
                let inside = cx >= er[0] && cx <= er[0] + er[2] && cy >= er[1] && cy <= er[1] + er[3];
                if inside && ea < frame_area * 0.15 {
                    return true;
                }
                if rect_iou(nr, er) > 0.35 {
                    return true;
                }
                if inside && !nt.is_empty() {
                    let et = e.title.as_deref().unwrap_or("").trim().to_ascii_lowercase();
                    if !et.is_empty() && (et == nt || et.contains(&nt) || nt.contains(&et)) {
                        return true;
                    }
                }
                false
            })
        })
        .collect()
}

/// Latest masked, fitted frame pixels and matching frame-space secret rects.
pub type SharedFrame = Arc<Mutex<Option<(Bgra, Vec<[f64; 4]>)>>>;

fn rects_overlap(a: [f64; 4], b: [f64; 4]) -> bool {
    a[0] < b[0] + b[2] && a[0] + a[2] > b[0] && a[1] < b[1] + b[3] && a[1] + a[3] > b[1]
}

fn luhn_ok(digits: &str) -> bool {
    let bytes = digits.as_bytes();
    if !(13..=19).contains(&bytes.len()) || !bytes.iter().all(|b| b.is_ascii_digit()) {
        return false;
    }
    let mut sum = 0u32;
    for (i, &b) in bytes.iter().rev().enumerate() {
        let mut d = (b - b'0') as u32;
        if i % 2 == 1 {
            d *= 2;
            if d > 9 {
                d -= 9;
            }
        }
        sum += d;
    }
    sum % 10 == 0
}

/// On-device PII/secret filter: drops OCR boxes carrying API keys, JWTs,
/// Bearer tokens, GitHub/AWS keys, or Luhn-valid payment card numbers so they
/// never enter the element table sent to the cloud.
pub fn is_sensitive_ocr_text(text: &str) -> bool {
    let low = text.to_ascii_lowercase();
    for prefix in ["sk-", "aiza", "ghp_", "gho_", "ghu_", "ghs_", "github_pat_", "xoxb-", "xoxp_", "vck_", "akia", "asia"] {
        if let Some(pos) = low.find(prefix) {
            let tail = &text[pos + prefix.len()..];
            let run = tail.chars().take_while(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '-').count();
            if run >= 10 {
                return true;
            }
        }
    }
    if low.contains("bearer ") || low.contains("eyj") && text.matches('.').count() >= 2 {
        return true;
    }
    if low.contains("cvv") || low.contains("verification code") || low.contains("one-time password") {
        return true;
    }
    let digits: String = text.chars().filter(|c| c.is_ascii_digit()).collect();
    if (13..=19).contains(&digits.len()) && luhn_ok(&digits) {
        return true;
    }
    false
}

/// Convert recognized `(text, [x, y, w, h])` lines into safe `AxNode`s with
/// `role: "ocr"`, capped at [`MAX_OCR_LINES`], filtering empty/1-char noise,
/// sensitive secret/PII strings, and any box overlapping a secret rectangle.
pub fn ocr_lines_to_ax_nodes(
    lines: &[(String, [f64; 4])],
    target: TargetBinding,
    secret_rects: &[[f64; 4]],
) -> Vec<AxNode> {
    let mut out = Vec::new();
    for (raw, rect) in lines {
        if out.len() >= MAX_OCR_LINES {
            break;
        }
        let text = raw.split_whitespace().collect::<Vec<_>>().join(" ");
        if text.chars().count() < 2 {
            continue;
        }
        if is_sensitive_ocr_text(&text) {
            continue;
        }
        if rect[2] <= 0.0 || rect[3] <= 0.0 {
            continue;
        }
        if secret_rects.iter().any(|s| s[2] > 0.0 && s[3] > 0.0 && rects_overlap(*rect, *s)) {
            continue;
        }
        let title: String = text.chars().take(MAX_OCR_TITLE_CHARS).collect();
        out.push(AxNode {
            role: "ocr".into(),
            title: Some(title),
            enabled: true,
            secure: false,
            owner: Some(target),
            rect: [
                rect[0].round() as i64,
                rect[1].round() as i64,
                rect[2].round() as i64,
                rect[3].round() as i64,
            ],
            ..Default::default()
        });
    }
    out
}

pub struct WinOcr {
    engine: Option<OcrEngine>,
    cache: Mutex<Option<OcrFrameCache>>,
}

#[derive(Clone)]
struct OcrFrameCache {
    pid: u32,
    frame: [u32; 2],
    sig: u64,
    secret_sig: u64,
    nodes: Vec<AxNode>,
}

/// Ultra-fast (<0.15 ms) 64-bit FNV-1a luminance fingerprint sampled over a 64x36 grid.
/// Quantizes luma by >>3 (tolerates sub-pixel ClearType jitter while catching text/scroll changes).
pub fn frame_signature(bgra: &Bgra) -> u64 {
    let w = bgra.width as usize;
    let h = bgra.height as usize;
    if w == 0 || h == 0 || bgra.data.len() < w.saturating_mul(h).saturating_mul(4) {
        return 0;
    }
    let sx = (w / 64).max(1);
    let sy = (h / 36).max(1);
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    let mut y = 0usize;
    while y < h {
        let row = y * w * 4;
        let mut x = 0usize;
        while x < w {
            let idx = row + x * 4;
            let b = bgra.data[idx] as u32;
            let g = bgra.data[idx + 1] as u32;
            let r = bgra.data[idx + 2] as u32;
            let luma_q = ((r * 77 + g * 150 + b * 29) >> 11) as u64;
            hash ^= luma_q;
            hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
            x += sx;
        }
        y += sy;
    }
    hash ^ ((w as u64) << 32) ^ (h as u64)
}

fn secrets_signature(secret_rects: &[[f64; 4]]) -> u64 {
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for r in secret_rects {
        for &v in r {
            hash ^= (v.round() as i64) as u64;
            hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
        }
    }
    hash ^ (secret_rects.len() as u64)
}

impl WinOcr {
    pub fn new() -> Self {
        Self {
            engine: OcrEngine::TryCreateFromUserProfileLanguages().ok(),
            cache: Mutex::new(None),
        }
    }

    pub fn recognize(
        &self,
        bgra: &Bgra,
        target: TargetBinding,
        frame: [u32; 2],
        secret_rects: &[[f64; 4]],
    ) -> Vec<AxNode> {
        let Some(engine) = &self.engine else {
            return Vec::new();
        };
        let expected_len = (bgra.width as usize)
            .saturating_mul(bgra.height as usize)
            .saturating_mul(4);
        if bgra.width == 0
            || bgra.height == 0
            || bgra.width > i32::MAX as u32
            || bgra.height > i32::MAX as u32
            || bgra.data.len() != expected_len
        {
            return Vec::new();
        }
        // Dirty-frame cache hit (<0.15 ms): skip redundant 45-90 ms WinRT OCR when screen pixels are unchanged.
        let sig = frame_signature(bgra);
        let secret_sig = secrets_signature(secret_rects);
        if let Ok(guard) = self.cache.lock()
            && let Some(cached) = guard.as_ref()
            && cached.pid == target.pid
            && cached.frame == frame
            && cached.sig == sig
            && cached.secret_sig == secret_sig
        {
            return cached.nodes.clone();
        }
        let Ok(buffer) = CryptographicBuffer::CreateFromByteArray(&bgra.data) else {
            return Vec::new();
        };
        let Ok(bitmap) =
            SoftwareBitmap::CreateCopyFromBuffer(&buffer, BitmapPixelFormat::Bgra8, bgra.width as i32, bgra.height as i32)
        else {
            return Vec::new();
        };
        let result = engine.RecognizeAsync(&bitmap).and_then(|op| op.join());
        let _ = bitmap.Close();
        let Ok(ocr_result) = result else {
            return Vec::new();
        };
        let Ok(ocr_lines) = ocr_result.Lines() else {
            return Vec::new();
        };
        let mut raw_lines: Vec<(String, [f64; 4])> = Vec::new();
        for line in ocr_lines {
            let Ok(text) = line.Text() else {
                continue;
            };
            let Ok(words) = line.Words() else {
                continue;
            };
            let mut min_x = f64::INFINITY;
            let mut min_y = f64::INFINITY;
            let mut max_x = f64::NEG_INFINITY;
            let mut max_y = f64::NEG_INFINITY;
            let mut any = false;
            for word in words {
                if let Ok(r) = word.BoundingRect() {
                    let x0 = r.X as f64;
                    let y0 = r.Y as f64;
                    let x1 = x0 + r.Width as f64;
                    let y1 = y0 + r.Height as f64;
                    if r.Width > 0.0 && r.Height > 0.0 {
                        min_x = min_x.min(x0);
                        min_y = min_y.min(y0);
                        max_x = max_x.max(x1);
                        max_y = max_y.max(y1);
                        any = true;
                    }
                }
            }
            if any {
                raw_lines.push((text.to_string(), [min_x, min_y, max_x - min_x, max_y - min_y]));
            }
        }
        let mut nodes = ocr_lines_to_ax_nodes(&raw_lines, target, secret_rects);
        if bgra.width != frame[0] || bgra.height != frame[1] {
            let sx = frame[0] as f64 / bgra.width.max(1) as f64;
            let sy = frame[1] as f64 / bgra.height.max(1) as f64;
            for n in &mut nodes {
                n.rect = [
                    (n.rect[0] as f64 * sx).round() as i64,
                    (n.rect[1] as f64 * sy).round() as i64,
                    (n.rect[2] as f64 * sx).round() as i64,
                    (n.rect[3] as f64 * sy).round() as i64,
                ];
            }
        }
        if let Ok(mut guard) = self.cache.lock() {
            *guard = Some(OcrFrameCache {
                pid: target.pid,
                frame,
                sig,
                secret_sig,
                nodes: nodes.clone(),
            });
        }
        nodes
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn target() -> TargetBinding {
        TargetBinding {
            pid: 42,
            start_time: 99,
        }
    }

    #[test]
    fn converts_lines_filters_noise_and_secret_rects() {
        let lines = vec![
            ("x".into(), [10.0, 10.0, 12.0, 12.0]),
            ("   ".into(), [10.0, 30.0, 50.0, 20.0]),
            ("secret123".into(), [100.0, 100.0, 80.0, 20.0]),
            ("Skip  Ad".into(), [200.2, 300.6, 60.4, 24.1]),
            ("Zero Width".into(), [10.0, 10.0, 0.0, 20.0]),
        ];
        let secrets = vec![[95.0, 95.0, 100.0, 30.0]];
        let nodes = ocr_lines_to_ax_nodes(&lines, target(), &secrets);
        assert_eq!(nodes.len(), 1);
        assert_eq!(nodes[0].role, "ocr");
        assert_eq!(nodes[0].title.as_deref(), Some("Skip Ad"));
        assert!(nodes[0].enabled);
        assert!(!nodes[0].secure);
        assert_eq!(nodes[0].owner, Some(target()));
        assert_eq!(nodes[0].rect, [200, 301, 60, 24]);
    }

    #[test]
    fn caps_ocr_nodes_at_limit() {
        let lines: Vec<(String, [f64; 4])> = (0..80)
            .map(|i| (format!("Item {i}"), [10.0, i as f64 * 12.0, 80.0, 10.0]))
            .collect();
        let nodes = ocr_lines_to_ax_nodes(&lines, target(), &[]);
        assert_eq!(nodes.len(), MAX_OCR_LINES);
        assert_eq!(nodes[0].title.as_deref(), Some("Item 0"));
        assert_eq!(nodes[MAX_OCR_LINES - 1].title.as_deref(), Some("Item 63"));
    }

    #[test]
    fn spatial_gap_fill_triggers_for_top_chrome_and_dedups_overlaps() {
        use freefall_client_core::protocol::AxElement;
        let frame = [1280u32, 720u32];
        // 24 toolbar buttons all confined to y=0..80 (span ~11% < 42%)
        let chrome: Vec<AxElement> = (0..24)
            .map(|i| AxElement {
                n: Some(i + 1),
                role: "button".into(),
                title: Some(format!("Tab {i}")),
                x: (i as i64) * 48,
                y: 12,
                w: 44,
                h: 32,
                enabled: Some(true),
                ..Default::default()
            })
            .collect();
        assert!(should_augment_with_ocr(&chrome, frame));

        // Edge/Chrome top chrome + one giant webpage document/pane container MUST still trigger OCR.
        let mut chrome_with_pane = chrome.clone();
        chrome_with_pane.push(AxElement {
            n: Some(99),
            role: "pane".into(),
            title: Some("YouTube".into()),
            x: 0,
            y: 95,
            w: 1280,
            h: 575,
            enabled: Some(true),
            ..Default::default()
        });
        assert!(should_augment_with_ocr(&chrome_with_pane, frame));

        // 24 buttons spanning y=20..660 (~89% >= 42%)
        let dense: Vec<AxElement> = (0..24)
            .map(|i| AxElement {
                n: Some(i + 1),
                role: "button".into(),
                title: Some(format!("Btn {i}")),
                x: 40,
                y: 20 + (i as i64) * 26,
                w: 120,
                h: 22,
                enabled: Some(true),
                ..Default::default()
            })
            .collect();
        assert!(!should_augment_with_ocr(&dense, frame));

        let ocr_raw = vec![
            AxNode {
                role: "ocr".into(),
                title: Some("Tab 0".into()),
                rect: [6, 14, 34, 24],
                enabled: true,
                ..Default::default()
            },
            AxNode {
                role: "ocr".into(),
                title: Some("Export PDF".into()),
                rect: [520, 480, 110, 32],
                enabled: true,
                ..Default::default()
            },
        ];
        let deduped = dedup_ocr_against_existing(ocr_raw, &chrome, frame);
        assert_eq!(deduped.len(), 1);
        assert_eq!(deduped[0].title.as_deref(), Some("Export PDF"));
    }

    #[test]
    fn filters_api_keys_and_luhn_cards_on_device() {
        let lines = vec![
            ("sk-proj-1234567890abcdef".into(), [10.0, 10.0, 120.0, 18.0]),
            ("AIzaSyDummyKeyValue1234567890abcd".into(), [10.0, 32.0, 160.0, 18.0]),
            ("ghp_1234567890abcdefghijklmnop".into(), [10.0, 54.0, 160.0, 18.0]),
            ("4532 0151 1283 0366".into(), [10.0, 76.0, 140.0, 18.0]),
            ("Order #1234567890123".into(), [10.0, 98.0, 140.0, 18.0]),
            ("Play Music".into(), [10.0, 120.0, 100.0, 18.0]),
        ];
        let nodes = ocr_lines_to_ax_nodes(&lines, target(), &[]);
        let titles: Vec<&str> = nodes.iter().filter_map(|n| n.title.as_deref()).collect();
        assert_eq!(titles, vec!["Order #1234567890123", "Play Music"]);
    }

    #[test]
    fn dirty_frame_signature_is_stable_and_detects_region_change() {
        let mut a = Bgra {
            width: 320,
            height: 180,
            data: vec![30u8; 320 * 180 * 4],
        };
        let s1 = frame_signature(&a);
        let s2 = frame_signature(&a);
        assert_eq!(s1, s2);
        // Flip a 40x20 patch in the middle (simulating a popup or text change)
        for y in 80..100 {
            for x in 120..160 {
                let i = (y * 320 + x) * 4;
                a.data[i] = 240;
                a.data[i + 1] = 240;
                a.data[i + 2] = 240;
            }
        }
        let s3 = frame_signature(&a);
        assert_ne!(s1, s3);
    }
}
