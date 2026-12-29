//! OS-neutral UI state machine, 60 Hz Drop Buddy flight kinematics,
//! screen-draw board (`x-draw`), and WebView2 popover JSON bridge models.
//! Compiled and unit-tested on every OS without calling Win32 APIs.

use std::collections::VecDeque;

use freefall_client_core::plan::Mapping;
use freefall_client_core::protocol::{AxElement, Mode};
use freefall_client_core::session::UiEvent;
use serde::{Deserialize, Serialize};
use serde_json::Value;

pub const BUDDY_SIZE: f64 = 28.0;
pub const REST_OFFSET_X: f64 = 24.0;
pub const REST_OFFSET_Y: f64 = 20.0;
pub const PILL_GAP: f64 = 22.0;
pub const BREATH_PERIOD: f64 = 3.6;
pub const MAX_TILT_DEG: f64 = 40.0;
pub const TRAIL_SAMPLES: usize = 22;
pub const APPROVE_SETTLE_S: f64 = 0.5;
pub const DEFAULT_INK_TTL_S: f64 = 7.0;
pub const GUIDE_INK_TTL_S: f64 = 6.0;
pub const MAX_DRAWS: usize = 24;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum BuddyState {
    #[default]
    Idle,
    Listening,
    Thinking,
    Working,
    Waiting,
    Paused,
    Error,
    Done,
}

impl BuddyState {
    pub fn from_label(label: &str) -> Self {
        match label {
            "Listening" => Self::Listening,
            "Thinking" => Self::Thinking,
            "Working" => Self::Working,
            "Paused" => Self::Paused,
            "Waiting for you" => Self::Waiting,
            _ => Self::Idle,
        }
    }

    pub fn word(self) -> &'static str {
        match self {
            Self::Idle => "",
            Self::Listening => "Listening",
            Self::Thinking => "Thinking",
            Self::Working => "Working",
            Self::Waiting => "Waiting for you",
            Self::Paused => "Paused",
            Self::Error => "Error",
            Self::Done => "Done",
        }
    }

    pub fn uses_canopy(self) -> bool {
        !matches!(self, Self::Waiting | Self::Paused | Self::Error)
    }

    /// Accent color matching the blue Skydive orb aesthetic (`0xRRGGBB`).
    pub fn accent_rgb(self) -> u32 {
        match self {
            Self::Waiting | Self::Paused => 0xF59E0B,
            Self::Error => 0xEF4444,
            Self::Done => 0x10B981,
            Self::Listening => 0x38BDF8,
            _ => 0xF59E0B,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct TrailDot {
    pub x: f64,
    pub y: f64,
    pub size: f64,
    pub alpha: f64,
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Flight {
    pub from_x: f64,
    pub from_y: f64,
    pub to_x: f64,
    pub to_y: f64,
    pub start_s: f64,
    pub duration_s: f64,
    pub arc_lift: f64,
}

impl Flight {
    pub fn plan(from_x: f64, from_y: f64, to_x: f64, to_y: f64, now_s: f64) -> Self {
        let d = ((to_x - from_x).powi(2) + (to_y - from_y).powi(2)).sqrt();
        let duration_s = (d / 2800.0).clamp(0.11, 0.24);
        let arc_lift = (d * 0.16).min(75.0);
        Flight {
            from_x,
            from_y,
            to_x,
            to_y,
            start_s: now_s,
            duration_s,
            arc_lift,
        }
    }

    pub fn sample(self, now_s: f64) -> (f64, f64, f64, bool) {
        if now_s >= self.start_s + self.duration_s {
            return (self.to_x, self.to_y, 0.0, true);
        }
        let raw = ((now_s - self.start_s) / self.duration_s.max(0.01)).clamp(0.0, 1.0);
        // Smoothstep easing matching Swift buddy glide feel.
        let s = raw * raw * (3.0 - 2.0 * raw);
        let x = self.from_x + (self.to_x - self.from_x) * s;
        let y = self.from_y + (self.to_y - self.from_y) * s - 4.0 * s * (1.0 - s) * self.arc_lift;
        let dx = self.to_x - self.from_x;
        let tilt = (dx / 300.0).clamp(-1.0, 1.0) * MAX_TILT_DEG * (1.0 - raw);
        (x, y, tilt, raw >= 1.0)
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct BubbleState {
    pub text: String,
    pub is_say: bool,
    pub start_s: f64,
}

impl BubbleState {
    pub fn visible_chars(&self, now_s: f64) -> usize {
        let total = self.text.chars().count();
        if !self.is_say || total == 0 {
            return total;
        }
        let per = (0.9 / total.max(1) as f64).min(0.022);
        ((now_s - self.start_s) / per).max(0.0).floor() as usize
    }

    pub fn opacity(&self, now_s: f64) -> f64 {
        if !self.is_say {
            return 1.0;
        }
        let typed = (0.022 * self.text.chars().count() as f64).min(0.9);
        let words = self.text.split_whitespace().count() as f64;
        let fade_start = self.start_s + typed + 3.2 + 0.05 * words;
        if now_s < fade_start {
            1.0
        } else {
            (1.0 - (now_s - fade_start) / 0.4).max(0.0)
        }
    }

    pub fn expired(&self, now_s: f64) -> bool {
        self.opacity(now_s) <= 0.0
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct ConfirmState {
    pub id: String,
    pub summary: String,
    pub total_s: f64,
    pub start_s: f64,
    pub paused_s: f64,
    pub hover_start_s: Option<f64>,
}

impl ConfirmState {
    pub fn remaining(&self, now_s: f64) -> f64 {
        let active_hover = self.hover_start_s.map_or(0.0, |h| (now_s - h).max(0.0));
        let elapsed = (now_s - self.start_s - self.paused_s - active_hover).max(0.0);
        (self.total_s - elapsed).max(0.0)
    }

    pub fn can_approve(&self, now_s: f64) -> bool {
        (now_s - self.start_s) >= APPROVE_SETTLE_S
    }

    pub fn set_hover(&mut self, inside: bool, now_s: f64) {
        if inside && self.hover_start_s.is_none() {
            self.hover_start_s = Some(now_s);
        } else if !inside
            && let Some(h) = self.hover_start_s.take()
        {
            self.paused_s += (now_s - h).max(0.0);
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum DrawShape {
    Box { rect: [f64; 4], highlight: bool },
    Circle { cx: f64, cy: f64, r: f64 },
    Ellipse { rect: [f64; 4] },
    Line { x1: f64, y1: f64, x2: f64, y2: f64 },
    Arrow { x1: f64, y1: f64, x2: f64, y2: f64, straight: bool },
    Stroke { points: Vec<[f64; 2]>, wide: bool },
    Step { number: u8, x: f64, y: f64 },
    Label { rect: [f64; 4] },
    Card { rect: [f64; 4], is_answer: bool },
    Text { x: f64, y: f64 },
}

#[derive(Debug, Clone, PartialEq)]
pub struct DrawItem {
    pub uid: u64,
    pub name: Option<String>,
    pub shape: DrawShape,
    pub text: Option<String>,
    pub argb: u32,
    pub width: f32,
    pub until_s: Option<f64>,
    pub fade_s: f64,
}

impl DrawItem {
    pub fn opacity(&self, now_s: f64) -> f64 {
        let Some(until) = self.until_s else {
            return 1.0;
        };
        if now_s >= until {
            return 0.0;
        }
        if self.fade_s <= 0.0 {
            return 1.0;
        }
        ((until - now_s) / self.fade_s).clamp(0.0, 1.0)
    }

    pub fn bounds(&self) -> [f64; 4] {
        match &self.shape {
            DrawShape::Box { rect, .. } | DrawShape::Ellipse { rect } | DrawShape::Label { rect } => *rect,
            DrawShape::Card { rect, .. } => *rect,
            DrawShape::Circle { cx, cy, r } => [cx - r, cy - r, r * 2.0, r * 2.0],
            DrawShape::Line { x1, y1, x2, y2 } | DrawShape::Arrow { x1, y1, x2, y2, .. } => {
                let min_x = x1.min(*x2);
                let min_y = y1.min(*y2);
                [min_x, min_y, (x1 - x2).abs().max(4.0), (y1 - y2).abs().max(4.0)]
            }
            DrawShape::Step { x, y, .. } | DrawShape::Text { x, y } => [x - 16.0, y - 16.0, 32.0, 32.0],
            DrawShape::Stroke { points, .. } => {
                if points.is_empty() {
                    return [0.0; 4];
                }
                let mut min_x = f64::INFINITY;
                let mut min_y = f64::INFINITY;
                let mut max_x = f64::NEG_INFINITY;
                let mut max_y = f64::NEG_INFINITY;
                for [x, y] in points {
                    min_x = min_x.min(*x);
                    min_y = min_y.min(*y);
                    max_x = max_x.max(*x);
                    max_y = max_y.max(*y);
                }
                [min_x, min_y, (max_x - min_x).max(4.0), (max_y - min_y).max(4.0)]
            }
        }
    }
}

#[derive(Debug, Clone, Default)]
pub struct DrawBoard {
    pub items: Vec<DrawItem>,
    pub paused: bool,
    next_uid: u64,
}

impl DrawBoard {
    pub fn expire(&mut self, now_s: f64) {
        self.items.retain(|it| it.opacity(now_s) > 0.0);
    }

    pub fn clear(&mut self) -> Vec<String> {
        let names: Vec<String> = self.items.iter().filter_map(|i| i.name.clone()).collect();
        self.items.clear();
        names
    }

    pub fn push(&mut self, mut item: DrawItem) {
        if self.paused {
            return;
        }
        if let Some(name) = &item.name {
            self.items.retain(|it| it.name.as_deref() != Some(name.as_str()));
        }
        self.next_uid += 1;
        item.uid = self.next_uid;
        self.items.push(item);
        while self.items.len() > MAX_DRAWS {
            self.items.remove(0);
        }
    }

    pub fn erase_name(&mut self, name: &str) -> bool {
        let before = self.items.len();
        self.items.retain(|i| i.name.as_deref() != Some(name));
        self.items.len() != before
    }

    pub fn erase_rect(&mut self, r: [f64; 4]) -> usize {
        let before = self.items.len();
        self.items.retain(|i| !rects_intersect(i.bounds(), r));
        before - self.items.len()
    }

    /// Parse `ink.draw` wire payload (`shape: circle | rect | arrow | line | text | clear`).
    pub fn apply_ink(&mut self, shape: &str, params: &Value, color: Option<&str>, ttl_ms: Option<u64>, now_s: f64) {
        if shape == "clear" {
            self.items.clear();
            return;
        }
        let argb = parse_color(color).unwrap_or(0xFF4285FF);
        let until_s = ttl_ms.map(|ms| now_s + (ms as f64 / 1000.0).max(0.5));
        let num = |k: &str| params.get(k).and_then(Value::as_f64).unwrap_or(0.0);
        let draw_shape = match shape {
            "circle" => DrawShape::Circle {
                cx: num("x"),
                cy: num("y"),
                r: num("r").max(6.0),
            },
            "rect" => DrawShape::Box {
                rect: [num("x"), num("y"), num("w").max(4.0), num("h").max(4.0)],
                highlight: false,
            },
            "line" => DrawShape::Line {
                x1: num("x1"),
                y1: num("y1"),
                x2: num("x2"),
                y2: num("y2"),
            },
            "arrow" => DrawShape::Arrow {
                x1: num("x1"),
                y1: num("y1"),
                x2: num("x2"),
                y2: num("y2"),
                straight: false,
            },
            "text" => DrawShape::Text {
                x: num("x"),
                y: num("y"),
            },
            _ => return,
        };
        let text = params
            .get("text")
            .and_then(Value::as_str)
            .filter(|t| !asks_for_secret(t))
            .map(strip_links);
        self.push(DrawItem {
            uid: 0,
            name: None,
            shape: draw_shape,
            text,
            argb,
            width: 3.0,
            until_s,
            fade_s: 0.5,
        });
    }

    /// Parse a wire `computer.commands` draw line into a visual `DrawItem`.
    /// Rejects text asking for secrets or intersecting known `secret_rects`.
    pub fn apply_line(
        &mut self,
        raw: &str,
        mapping: Option<Mapping>,
        element: Option<&AxElement>,
        secret_rects: &[[f64; 4]],
        default_anchor: [f64; 2],
        now_s: f64,
    ) -> Option<[f64; 2]> {
        let toks = split_tokens(raw.trim());
        let raw_verb = toks.first()?.to_ascii_lowercase();
        let verb = canonical_draw_verb(&raw_verb);
        if verb == "clear" {
            self.items.clear();
            return None;
        }
        let rest = &toks[1..];
        if verb == "erase" {
            if let Some(id) = rest.first().and_then(|s| s.strip_prefix('@')) {
                self.erase_name(id);
            } else if rest.len() >= 4
                && let (Ok(x), Ok(y), Ok(w), Ok(h)) = (
                    rest[0].parse::<f64>(),
                    rest[1].parse::<f64>(),
                    rest[2].parse::<f64>(),
                    rest[3].parse::<f64>(),
                )
            {
                let (gx, gy) = map_point(x, y, mapping);
                let (gw, gh) = map_size(w, h, mapping);
                self.erase_rect([gx, gy, gw, gh]);
            }
            return None;
        }

        let mut name: Option<String> = None;
        let mut argb: u32 = 0xFFFF6233;
        let mut keep = false;
        let mut straight = false;
        let mut width: f32 = if verb == "marker" { 14.0 } else { 2.8 };
        let mut positional: Vec<&str> = Vec::new();
        for tok in rest {
            if let Some(id) = tok.strip_prefix('@') {
                if !id.is_empty() {
                    name = Some(id.to_string());
                }
            } else if let Some(v) = tok.strip_prefix("id=") {
                if !v.is_empty() {
                    name = Some(v.to_string());
                }
            } else if let Some(c) = tok.strip_prefix("color=") {
                if let Some(parsed) = parse_color(Some(c)) {
                    argb = parsed;
                }
            } else if tok == "keep" {
                keep = true;
            } else if tok == "straight" {
                straight = true;
            } else if let Some(w_str) = tok.strip_prefix("width=") {
                if let Ok(w) = w_str.parse::<f32>() {
                    width = w.clamp(1.0, 24.0);
                }
            } else if tok.starts_with("speed=") || tok.starts_with("icon=") {
                // Visual hint options accepted gracefully.
            } else if let Some(c) = (!tok.starts_with('"') && !tok.starts_with('\''))
                .then(|| parse_color(Some(tok)))
                .flatten()
            {
                argb = c;
            } else {
                positional.push(tok);
            }
        }

        let nums_and_text = extract_nums_and_text(&positional);
        let nums = &nums_and_text.0;
        let text = nums_and_text
            .1
            .map(|t| strip_links(&unquote_token(&t)))
            .filter(|t| !t.is_empty());

        if let Some(t) = &text
            && asks_for_secret(t)
        {
            return None;
        }

        let el_rect = element.map(|el| {
            let (gx, gy) = map_point(el.x as f64, el.y as f64, mapping);
            let (gw, gh) = map_size(el.w as f64, el.h as f64, mapping);
            [gx, gy, gw.max(8.0), gh.max(8.0)]
        });

        let (shape, focus_pt) = match verb {
            "point" if nums.len() >= 2 => {
                let (gx, gy) = map_point(nums[0], nums[1], mapping);
                return Some([gx, gy]);
            }
            "box" | "highlight" => {
                let rect = if let Some(r) = el_rect {
                    r
                } else if nums.len() >= 4 {
                    let (gx, gy) = map_point(nums[0], nums[1], mapping);
                    let (gw, gh) = map_size(nums[2], nums[3], mapping);
                    [gx, gy, gw.max(4.0), gh.max(4.0)]
                } else {
                    return None;
                };
                (
                    DrawShape::Box {
                        rect,
                        highlight: verb == "highlight",
                    },
                    Some([rect[0] + rect[2] * 0.5, rect[1] + rect[3] * 0.5]),
                )
            }
            "ellipse" => {
                let rect = if let Some(r) = el_rect {
                    r
                } else if nums.len() >= 4 {
                    let (gx, gy) = map_point(nums[0], nums[1], mapping);
                    let (gw, gh) = map_size(nums[2], nums[3], mapping);
                    [gx, gy, gw.max(4.0), gh.max(4.0)]
                } else {
                    return None;
                };
                (DrawShape::Ellipse { rect }, Some([rect[0] + rect[2] * 0.5, rect[1] + rect[3] * 0.5]))
            }
            "circle" => {
                if let Some(r) = el_rect {
                    let cx = r[0] + r[2] * 0.5;
                    let cy = r[1] + r[3] * 0.5;
                    let rad = (r[2].max(r[3]) * 0.5).max(10.0);
                    (DrawShape::Circle { cx, cy, r: rad }, Some([cx, cy]))
                } else if nums.len() >= 3 {
                    let (cx, cy) = map_point(nums[0], nums[1], mapping);
                    let (rx, _) = map_size(nums[2], nums[2], mapping);
                    (DrawShape::Circle { cx, cy, r: rx.max(6.0) }, Some([cx, cy]))
                } else {
                    return None;
                }
            }
            "line" if nums.len() >= 4 => {
                let (x1, y1) = map_point(nums[0], nums[1], mapping);
                let (x2, y2) = map_point(nums[2], nums[3], mapping);
                (DrawShape::Line { x1, y1, x2, y2 }, Some([x2, y2]))
            }
            "arrow" => {
                if let Some(r) = el_rect {
                    let x2 = r[0] + r[2] * 0.5;
                    let y2 = r[1] + r[3] * 0.5;
                    let x1 = (x2 - 90.0).max(20.0);
                    let y1 = (y2 - 70.0).max(20.0);
                    (
                        DrawShape::Arrow {
                            x1,
                            y1,
                            x2,
                            y2,
                            straight,
                        },
                        Some([x2, y2]),
                    )
                } else if nums.len() >= 4 {
                    let (x1, y1) = map_point(nums[0], nums[1], mapping);
                    let (x2, y2) = map_point(nums[2], nums[3], mapping);
                    (
                        DrawShape::Arrow {
                            x1,
                            y1,
                            x2,
                            y2,
                            straight,
                        },
                        Some([x2, y2]),
                    )
                } else {
                    return None;
                }
            }
            "stroke" if nums.len() >= 4 => {
                let pts: Vec<[f64; 2]> = nums
                    .chunks_exact(2)
                    .map(|p| {
                        let (gx, gy) = map_point(p[0], p[1], mapping);
                        [gx, gy]
                    })
                    .collect();
                let last = pts.last().copied();
                (DrawShape::Stroke { points: pts, wide: false }, last)
            }
            "pen" | "marker" if nums.len() >= 4 => {
                let (mut cur_x, mut cur_y) = map_point(nums[0], nums[1], mapping);
                let mut pts = vec![[cur_x, cur_y]];
                for d in nums[2..].chunks_exact(2) {
                    let (dx, dy) = map_size(d[0], d[1], mapping);
                    cur_x += dx;
                    cur_y += dy;
                    pts.push([cur_x, cur_y]);
                }
                let last = pts.last().copied();
                (
                    DrawShape::Stroke {
                        points: pts,
                        wide: verb == "marker",
                    },
                    last,
                )
            }
            "step" if !nums.is_empty() => {
                let k = (nums[0].round() as i64).clamp(1, 99) as u8;
                let (x, y) = if let Some(r) = el_rect {
                    (r[0] + r[2] * 0.5, r[1] + r[3] * 0.5)
                } else if nums.len() >= 3 {
                    map_point(nums[1], nums[2], mapping)
                } else {
                    return None;
                };
                (DrawShape::Step { number: k, x, y }, Some([x, y]))
            }
            "label" => {
                let text = text.as_deref()?;
                let (x, y) = if let Some(r) = el_rect {
                    (r[0] + r[2] * 0.5, r[1] + r[3] + 10.0)
                } else if nums.len() >= 2 {
                    map_point(nums[0], nums[1], mapping)
                } else {
                    return None;
                };
                let w = ((text.chars().count() as f64) * 7.6 + 24.0).clamp(64.0, 320.0);
                let rect = [x - w * 0.5, y, w, 28.0];
                (DrawShape::Label { rect }, Some([x, y]))
            }
            "card" | "answer" => {
                let body = text.as_deref()?;
                let is_answer = verb == "answer";
                let (x, y) = if let Some(r) = el_rect {
                    (r[0], r[1] + r[3] + 12.0)
                } else if nums.len() >= 2 {
                    map_point(nums[0], nums[1], mapping)
                } else {
                    (default_anchor[0], default_anchor[1])
                };
                let lines = body.split("\\n").count().max(body.lines().count()).max(1);
                let w = if is_answer { 360.0 } else { 290.0 };
                let h = (24.0 + lines as f64 * 19.0).clamp(48.0, 260.0);
                let rect = [x, y, w, h];
                if is_answer {
                    name.get_or_insert_with(|| "answer_card".to_string());
                }
                (DrawShape::Card { rect, is_answer }, Some([x, y]))
            }
            "text" if nums.len() >= 2 => {
                let (x, y) = map_point(nums[0], nums[1], mapping);
                (DrawShape::Text { x, y }, Some([x, y]))
            }
            _ => return None,
        };

        let item = DrawItem {
            uid: 0,
            name,
            shape,
            text,
            argb,
            width,
            until_s: if keep || matches!(verb, "answer") {
                None
            } else {
                Some(now_s + DEFAULT_INK_TTL_S)
            },
            fade_s: 0.8,
        };
        let b = item.bounds();
        if secret_rects.iter().any(|s| rects_intersect(b, *s)) {
            return None;
        }
        self.push(item);
        focus_pt
    }
}

#[derive(Debug, Clone)]
pub struct OverlayState {
    pub buddy: BuddyState,
    pub label_text: String,
    pub visible: bool,
    pub visible_to_capture: bool,
    pub follow_pointer: bool,
    pub tip_x: f64,
    pub tip_y: f64,
    pub tilt_deg: f64,
    pub scale: f64,
    pub breath: f64,
    pub mic_level: f64,
    pub time_s: f64,
    pub trail: VecDeque<TrailDot>,
    pub ripple: Option<[f64; 3]>,  // [x, y, start_s]
    pub reticle: Option<[f64; 3]>, // [x, y, start_s]
    pub burst_start: Option<f64>,
    pub error_reset_at: Option<f64>,
    pub thinking_reset_at: Option<f64>,
    pub task_active: bool,
    pub action: BuddyAction,
    pub action_until: Option<f64>,
    pub hold_until: Option<f64>,
    pub previewing: bool,
    pub flight: Option<Flight>,
    pub bubble: Option<BubbleState>,
    pub confirm: Option<ConfirmState>,
    pub board: DrawBoard,
    /// Interactive button rects synced each paint frame `[x, y, w, h]`.
    pub interactive_rects: Vec<InteractiveTarget>,
    pub secret_rects: Vec<[f64; 4]>,
    pub screen_bounds: [f64; 4],
    pub popover_open: bool,
    pub aura_intro_start_s: Option<f64>,
    pub aura_intensity: f64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum BuddyAction {
    #[default]
    None,
    Clicking,
    Typing,
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub enum HitKind {
    Stop,
    ConfirmCancel,
    ConfirmApprove,
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct InteractiveTarget {
    pub rect: [f64; 4],
    pub kind: HitKind,
}

impl Default for OverlayState {
    fn default() -> Self {
        Self::new([0.0, 0.0, 1920.0, 1080.0])
    }
}

impl OverlayState {
    pub fn new(screen_bounds: [f64; 4]) -> Self {
        OverlayState {
            buddy: BuddyState::Idle,
            label_text: String::new(),
            visible: true,
            visible_to_capture: false,
            follow_pointer: true,
            tip_x: screen_bounds[0] + screen_bounds[2] * 0.5,
            tip_y: screen_bounds[1] + 90.0,
            tilt_deg: 0.0,
            scale: 1.0,
            breath: 0.0,
            mic_level: 0.0,
            time_s: 0.0,
            trail: VecDeque::with_capacity(TRAIL_SAMPLES),
            ripple: None,
            reticle: None,
            burst_start: None,
            error_reset_at: None,
            thinking_reset_at: None,
            task_active: false,
            action: BuddyAction::None,
            action_until: None,
            hold_until: None,
            previewing: false,
            flight: None,
            bubble: None,
            confirm: None,
            board: DrawBoard::default(),
            interactive_rects: Vec::new(),
            secret_rects: Vec::new(),
            screen_bounds,
            popover_open: true,
            aura_intro_start_s: None,
            aura_intensity: 0.0,
        }
    }

    pub fn set_popover_open(&mut self, open: bool, _now_s: f64) {
        self.popover_open = open;
        self.aura_intro_start_s = None;
    }

    pub fn set_state(&mut self, state: BuddyState, text: Option<String>, now_s: f64) {
        self.buddy = state;
        self.label_text = text.unwrap_or_else(|| state.word().to_string());
        self.error_reset_at = matches!(state, BuddyState::Error | BuddyState::Done).then_some(now_s + 4.0);
        self.thinking_reset_at = (state == BuddyState::Thinking).then_some(now_s + 6.5);
        if matches!(state, BuddyState::Idle | BuddyState::Done | BuddyState::Paused | BuddyState::Error) {
            self.action = BuddyAction::None;
            self.action_until = None;
        }
        if state == BuddyState::Done {
            self.burst_start = Some(now_s);
        }
        if state != BuddyState::Waiting {
            self.confirm = None;
        }
    }

    pub fn fly_to(&mut self, x: f64, y: f64, ripple: bool, preview: bool, now_s: f64) {
        self.previewing = preview;
        self.hold_until = if preview { None } else { Some(now_s + 2.8) };
        self.flight = Some(Flight::plan(self.tip_x, self.tip_y, x, y, now_s));
        self.reticle = Some([x, y, now_s]);
        if ripple && !preview {
            self.ripple = Some([x, y, now_s]);
        }
    }

    pub fn tick(&mut self, now_s: f64, cursor_x: f64, cursor_y: f64) {
        self.time_s = now_s;
        self.breath = 0.5 + 0.5 * (2.0 * std::f64::consts::PI * now_s / BREATH_PERIOD).sin();

        if let Some(reset_at) = self.error_reset_at
            && now_s >= reset_at
        {
            self.error_reset_at = None;
            if matches!(self.buddy, BuddyState::Error | BuddyState::Done) {
                self.set_state(BuddyState::Idle, Some(String::new()), now_s);
            }
        }
        if let Some(t_reset) = self.thinking_reset_at
            && now_s >= t_reset
        {
            if self.task_active {
                self.thinking_reset_at = Some(now_s + 4.0);
            } else {
                self.thinking_reset_at = None;
                if self.buddy == BuddyState::Thinking {
                    self.set_state(BuddyState::Idle, Some(String::new()), now_s);
                }
            }
        }
        if let Some(a_until) = self.action_until
            && now_s >= a_until
        {
            self.action = BuddyAction::None;
            self.action_until = None;
        }
        if let Some(b) = &self.bubble
            && b.expired(now_s)
        {
            self.bubble = None;
        }
        self.board.expire(now_s);
        if let Some(r) = self.ripple
            && now_s - r[2] > 0.65
        {
            self.ripple = None;
        }
        if let Some(rt) = self.reticle
            && now_s - rt[2] > 1.25
        {
            self.reticle = None;
        }

        if let Some(f) = self.flight {
            let (nx, ny, tilt, arrived) = f.sample(now_s);
            self.trail.push_back(TrailDot {
                x: nx,
                y: ny,
                size: 5.5,
                alpha: 0.92,
            });
            while self.trail.len() > TRAIL_SAMPLES {
                self.trail.pop_front();
            }
            self.tip_x = nx;
            self.tip_y = ny;
            self.tilt_deg = tilt;
            if arrived {
                self.flight = None;
                self.tilt_deg = 0.0;
            }
        } else {
            for dot in &mut self.trail {
                dot.alpha *= 0.84;
            }
            self.trail.retain(|d| d.alpha > 0.04);

            let held = self.hold_until.is_some_and(|u| now_s < u);
            if self.follow_pointer && !held && !matches!(self.buddy, BuddyState::Working | BuddyState::Waiting) {
                let target_x = (cursor_x + REST_OFFSET_X).clamp(
                    self.screen_bounds[0] + 12.0,
                    self.screen_bounds[0] + self.screen_bounds[2] - 60.0,
                );
                let target_y = (cursor_y + REST_OFFSET_Y).clamp(
                    self.screen_bounds[1] + 12.0,
                    self.screen_bounds[1] + self.screen_bounds[3] - 60.0,
                );
                self.tip_x += (target_x - self.tip_x) * 0.16;
                self.tip_y += (target_y - self.tip_y) * 0.16;
                self.tilt_deg *= 0.8;
            }
        }

        if let Some(c) = &mut self.confirm {
            let hovering_pill = self.interactive_rects.iter().any(|t| {
                matches!(t.kind, HitKind::ConfirmApprove | HitKind::ConfirmCancel)
                    && point_in_rect(cursor_x, cursor_y, t.rect)
            });
            c.set_hover(hovering_pill, now_s);
        }

        // Borderless mode: never draw the 4-edge full-screen liquid border aura.
        let aura_target = 0.0;
        self.aura_intensity += (aura_target - self.aura_intensity) * 0.14;
        if aura_target == 0.0 && self.aura_intensity < 0.005 {
            self.aura_intensity = 0.0;
        }
    }

    pub fn hit_test(&self, x: f64, y: f64) -> Option<HitKind> {
        self.interactive_rects
            .iter()
            .find(|t| point_in_rect(x, y, t.rect))
            .map(|t| t.kind)
    }

    pub fn apply_ui_event(&mut self, event: &UiEvent, listening: bool, now_s: f64) {
        match event {
            UiEvent::Label { label, detail } => {
                let st = if label == "Listening" && !listening {
                    BuddyState::Idle
                } else {
                    BuddyState::from_label(label)
                };
                let txt = if st == BuddyState::Working {
                    detail
                        .as_deref()
                        .unwrap_or(label)
                        .chars()
                        .take(30)
                        .collect::<String>()
                } else if st == BuddyState::Idle {
                    String::new()
                } else {
                    label.clone()
                };
                self.set_state(st, Some(txt), now_s);
            }
            UiEvent::Say { text } => {
                self.bubble = Some(BubbleState {
                    text: text.clone(),
                    is_say: true,
                    start_s: now_s,
                });
            }
            UiEvent::LiveState(ls) => {
                if ls.on {
                    self.set_state(BuddyState::Listening, Some("Live".into()), now_s);
                } else if let Some(err) = &ls.error {
                    self.set_state(BuddyState::Error, Some(err.chars().take(42).collect()), now_s);
                } else {
                    self.set_state(BuddyState::Idle, Some(String::new()), now_s);
                }
            }
            UiEvent::LiveTranscript(lt) => {
                self.bubble = Some(BubbleState {
                    text: lt.text.clone(),
                    is_say: lt.role == "agent",
                    start_s: now_s,
                });
            }
            UiEvent::LiveActivity(la) => {
                if la.who == "agent" && la.active {
                    self.set_state(BuddyState::Working, Some("Speaking".into()), now_s);
                } else if la.who == "user" && la.active {
                    self.set_state(BuddyState::Listening, Some("Listening...".into()), now_s);
                }
            }
            UiEvent::Error(e) => {
                self.set_state(
                    BuddyState::Error,
                    Some(e.message.chars().take(42).collect()),
                    now_s,
                );
            }
            UiEvent::ConfirmRequested(c) => {
                self.confirm = Some(ConfirmState {
                    id: c.confirm_id.clone(),
                    summary: c.summary.clone(),
                    total_s: c.countdown_s.clamp(1.0, 60.0),
                    start_s: now_s,
                    paused_s: 0.0,
                    hover_start_s: None,
                });
                self.set_state(BuddyState::Waiting, Some("Waiting for you".into()), now_s);
            }
            UiEvent::PointerHint {
                x,
                y,
                preview,
                ripple,
            } => {
                self.fly_to(*x, *y, *ripple, *preview, now_s);
            }
            UiEvent::Safety(s) if s.withdrawn == Some(true) => {
                self.previewing = false;
                self.hold_until = None;
            }
            UiEvent::InkDraw(ink) => {
                self.board
                    .apply_ink(&ink.shape, &ink.params, ink.color.as_deref(), ink.ttl_ms, now_s);
            }
            UiEvent::Draw {
                line,
                mapping,
                element,
                ..
            } => {
                let anchor = [self.screen_bounds[0] + self.screen_bounds[2] - 400.0, 80.0];
                if let Some([fx, fy]) =
                    self.board
                        .apply_line(line, *mapping, element.as_ref(), &self.secret_rects, anchor, now_s)
                {
                    self.fly_to(fx, fy, false, false, now_s);
                    self.hold_until = Some(now_s + GUIDE_INK_TTL_S);
                }
            }
            UiEvent::Task(t) if t.state == "done" => {
                self.task_active = false;
                self.thinking_reset_at = None;
                self.set_state(BuddyState::Done, Some("Done".into()), now_s);
            }
            UiEvent::Task(t) if t.state == "stopped" => {
                self.task_active = false;
                self.thinking_reset_at = None;
                self.set_state(BuddyState::Idle, Some(String::new()), now_s);
            }
            UiEvent::CommandStarted { line, .. } => {
                let verb = line.trim().split_whitespace().next().unwrap_or("").to_ascii_lowercase();
                if matches!(verb.as_str(), "type" | "cdp_type") {
                    self.action = BuddyAction::Typing;
                    self.action_until = Some(now_s + 2.4);
                } else if matches!(verb.as_str(), "click" | "double" | "press" | "click_text" | "cdp_click") {
                    self.action = BuddyAction::Clicking;
                    self.action_until = Some(now_s + 0.9);
                }
                let desc = describe_action_line(line);
                if !desc.is_empty() {
                    self.set_state(BuddyState::Working, Some(desc), now_s);
                }
            }
            UiEvent::StoppedByUser => {
                self.confirm = None;
                self.board.clear();
                self.reticle = None;
                self.set_state(BuddyState::Paused, Some("Paused".into()), now_s);
            }
            _ => {}
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PopoverStep {
    pub id: String,
    pub text: String,
    pub status: String, // "active" | "done" | "waiting" | "failed"
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PopoverTask {
    pub id: String,
    pub title: String,
    pub state: String,
    pub elapsed_s: u64,
    pub mode: String,
    pub steps: Vec<PopoverStep>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ModelOption {
    pub id: String,
    pub label: String,
    pub hint: String,
    pub local: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SttOption {
    pub id: String,
    pub label: String,
    pub hint: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct SavedSkillItem {
    pub id: i64,
    pub intent_key: String,
    pub raw_request: String,
    pub app: String,
    pub hits: i64,
    pub steps: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct AppNoteGroup {
    pub app: String,
    pub notes: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct AttachedFileInfo {
    pub name: String,
    pub path: String,
    pub size_kb: u64,
    pub kind: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct McpIntegrationItem {
    pub id: String,
    pub name: String,
    pub description: String,
    pub transport: String,
    pub enabled: bool,
    pub configured: bool,
    pub token_env: String,
    pub has_token: bool,
    pub url: String,
    pub custom: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ScheduleItem {
    pub id: String,
    pub name: String,
    pub action: String,
    pub kind: String,
    pub every_minutes: u32,
    pub daily_hhmm: String,
    pub enabled: bool,
    pub run_count: u64,
    pub error_streak: u32,
    pub last_status: String,
    pub next_run_label: String,
    pub next_run_at: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct BgJobItem {
    pub id: String,
    pub label: String,
    pub status: String,
    pub summary: String,
    pub elapsed_s: u64,
}

pub const DESKTOP_APP_VERSION: &str = "0.4.0";

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct UpdateStatusSnapshot {
    pub current_version: String,
    pub status: String,
    pub latest_version: String,
    pub message: String,
    pub notes_url: String,
    pub downloaded_path: String,
    pub auto_check: bool,
    pub last_checked_label: String,
}

impl UpdateStatusSnapshot {
    pub fn idle(auto_check: bool) -> Self {
        Self {
            current_version: DESKTOP_APP_VERSION.into(),
            status: "idle".into(),
            latest_version: String::new(),
            message: "Ready to check for signed updates".into(),
            notes_url: String::new(),
            downloaded_path: String::new(),
            auto_check,
            last_checked_label: "Never".into(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct TheaterTarget {
    pub x_norm: f64,
    pub y_norm: f64,
    pub prev_x_norm: Option<f64>,
    pub prev_y_norm: Option<f64>,
    pub label: String,
    pub app: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PopoverSnapshot {
    pub connected: bool,
    pub owner_verified: bool,
    pub status_word: String,
    pub status_color: String,
    pub mode: String,
    pub private_app: String,
    pub drive_consent: bool,
    pub visible_to_capture: bool,
    pub confirmations: bool,
    pub listening: bool,
    pub continuous_listen: bool,
    pub wake_word_only: bool,
    pub token_saver: bool,
    pub live_active: bool,
    pub live_speak: bool,
    #[serde(default)]
    pub live_webrtc: bool,
    pub live_provider: String,
    #[serde(default)]
    pub webrtc_bridge_port: Option<u16>,
    #[serde(default)]
    pub webrtc_bridge_token: Option<String>,
    #[serde(default)]
    pub webrtc_rtt_ms: Option<u32>,
    pub live_user_text: Option<String>,
    pub live_agent_text: Option<String>,
    pub live_user_speaking: bool,
    pub live_agent_speaking: bool,
    pub thinking_mode: String,
    pub mic_level: f64,
    pub brain_provider: String,
    pub brain_decider: String,
    pub brain_stt: String,
    pub stt_language: String,
    pub has_openrouter_key: bool,
    pub has_gemini_key: bool,
    pub user_name: String,
    pub user_age: Option<u8>,
    pub user_role: String,
    pub onboarding_v2_done: bool,
    pub onboarding_needed: bool,
    pub ui_theme: String,
    pub ui_sounds: bool,
    pub ui_widgets: bool,
    pub ui_motion: String,
    pub pinned_prompts: Vec<String>,
    pub sys_cpu_pct: u8,
    pub sys_ram_pct: u8,
    pub sys_ram_used_gb: f32,
    pub sys_ram_total_gb: f32,
    pub spotlight_seq: u64,
    pub attached_file: Option<AttachedFileInfo>,
    pub colab_url: String,
    pub colab_model: String,
    pub colab_use_grounder: bool,
    pub colab_use_live: bool,
    pub colab_has_token: bool,
    pub colab_switching: Option<String>,
    pub fallback_summary: String,
    pub memory_text: String,
    pub answer_text: Option<String>,
    pub error_note: Option<String>,
    pub pending_confirm: Option<UiConfirmSnapshot>,
    pub active_task: Option<PopoverTask>,
    pub recent_tasks: Vec<PopoverTask>,
    pub open_apps: Vec<String>,
    pub saved_skills: Vec<SavedSkillItem>,
    pub app_notes: Vec<AppNoteGroup>,
    pub profile_facts: Vec<String>,
    pub models: Vec<ModelOption>,
    pub decider_options: Vec<SttOption>,
    pub stt_options: Vec<SttOption>,
    pub mcp_integrations: Vec<McpIntegrationItem>,
    pub schedules: Vec<ScheduleItem>,
    pub bg_jobs: Vec<BgJobItem>,
    pub launch_on_startup: bool,
    pub update_status: UpdateStatusSnapshot,
    #[serde(default)]
    pub theater_preview_b64: Option<String>,
    #[serde(default)]
    pub theater_preview_app: String,
    #[serde(default)]
    pub theater_target: Option<TheaterTarget>,
    #[serde(default)]
    pub has_agy_cli: bool,
    #[serde(default)]
    pub has_codex_cli: bool,
    #[serde(default)]
    pub has_ollama_cli: bool,
    #[serde(default)]
    pub has_openai_key: bool,
    #[serde(default)]
    pub onboarding_reply_seq: u64,
    #[serde(default)]
    pub onboarding_reply_json: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct UiConfirmSnapshot {
    pub id: String,
    pub summary: String,
    pub remaining_s: u64,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum JsAction {
    Ready,
    Ask { text: String, replay: Option<bool> },
    StartTalk,
    StopTalk,
    StopTask,
    SetMode { mode: String },
    SetPrivateApp { app: String },
    SetDriveConsent { approved: bool },
    SetModel { provider: String },
    SetColabConfig {
        url: String,
        model: String,
        token: Option<String>,
        use_grounder: bool,
        #[serde(default)]
        use_live: Option<bool>,
        switch_now: bool,
    },
    SwitchColabModel {
        model: String,
    },
    SaveApiKey {
        vendor: String,
        key: String,
    },
    OnboardingTurn {
        seq: u64,
        step: i32,
        text: String,
        state_json: String,
    },
    CompleteOnboarding {
        name: String,
        age: Option<u8>,
        vendor: Option<String>,
        api_key: Option<String>,
        #[serde(default)]
        role: Option<String>,
        #[serde(default)]
        language: Option<String>,
        #[serde(default)]
        mode: Option<String>,
        #[serde(default)]
        live_speak: Option<bool>,
        #[serde(default)]
        launch_on_startup: Option<bool>,
        #[serde(default)]
        auto_update_check: Option<bool>,
        #[serde(default)]
        theme: Option<String>,
        #[serde(default)]
        motion: Option<String>,
        #[serde(default)]
        sounds: Option<bool>,
        #[serde(default)]
        pinned_prompts: Option<Vec<String>>,
    },
    SetUiPersonalization {
        theme: Option<String>,
        sounds: Option<bool>,
        widgets: Option<bool>,
        motion: Option<String>,
        pinned_prompts: Option<Vec<String>>,
    },
    AttachDroppedFile {
        name: String,
        mime: String,
        data_b64: String,
    },
    ClearAttachment,
    ToggleMcpIntegration {
        id: String,
        enabled: bool,
        token: Option<String>,
    },
    AddCustomMcp {
        name: String,
        url: String,
    },
    RemoveMcpIntegration {
        id: String,
    },
    AddSchedule {
        name: String,
        action: String,
        kind: String,
        every_minutes: Option<u32>,
        daily_hhmm: Option<String>,
    },
    ToggleSchedule {
        id: String,
        enabled: bool,
    },
    DeleteSchedule {
        id: String,
    },
    RunScheduleNow {
        id: String,
    },
    RunBackgroundTask {
        text: String,
    },
    CancelBgJob {
        id: String,
    },
    ClearBgJobs,
    SetLaunchOnStartup {
        on: bool,
    },
    SetAutoUpdateCheck {
        on: bool,
    },
    CheckForUpdates,
    DownloadUpdate,
    InstallStagedUpdate,
    SetDecider { decider: String },
    SetStt { stt: String },
    SetLanguage { lang: String },
    SetThinkingMode { mode: String },
    SetContinuousListen { on: bool },
    SetWakeWordOnly { on: bool },
    SetTokenSaver { on: bool },
    SetLiveMode { on: bool, speak: Option<bool> },
    SetLiveWebrtc { on: bool },
    WebrtcStats {
        #[serde(default)]
        rtt_ms: Option<u32>,
        #[serde(default)]
        peer_connected: bool,
    },
    SetVisibleToCapture { on: bool },
    SetConfirmations { on: bool },
    SetMemory { text: String },
    DeleteSkill { id: i64 },
    AddAppNote { app: String, text: String },
    RemoveAppNote { app: String },
    AddProfileFact { text: String },
    RemoveProfileFact { text: String },
    RefreshLibrary,
    ClearDrawings,
    CaptureTheaterPreview,
    TakeOver,
    ConfirmReply { id: String, approved: bool },
    CopyAnswer,
    DismissAnswer,
    StartDrag,
    Resize { width: i32, height: i32 },
    ToggleMaximize,
    Minimize,
    ShowOrbMenu,
    Quit,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq, Eq)]
pub struct PersistedUiPrefs {
    pub provider: Option<String>,
    pub decider: Option<String>,
    pub stt: Option<String>,
    pub language: Option<String>,
    pub thinking_mode: Option<String>,
    pub continuous_listen: Option<bool>,
    pub wake_word_only: Option<bool>,
    pub token_saver: Option<bool>,
    pub live_speak: Option<bool>,
    #[serde(default)]
    pub live_webrtc: Option<bool>,
    pub mode: Option<String>,
    pub confirmations: Option<bool>,
    pub memory_text: Option<String>,
    #[serde(default)]
    pub colab_url: Option<String>,
    #[serde(default)]
    pub colab_model: Option<String>,
    #[serde(default)]
    pub colab_use_grounder: Option<bool>,
    #[serde(default)]
    pub colab_use_live: Option<bool>,
    #[serde(default)]
    pub user_name: Option<String>,
    #[serde(default)]
    pub user_age: Option<u8>,
    #[serde(default)]
    pub user_role: Option<String>,
    #[serde(default)]
    pub onboarding_v2_done: Option<bool>,
    #[serde(default)]
    pub ui_theme: Option<String>,
    #[serde(default)]
    pub ui_sounds: Option<bool>,
    #[serde(default)]
    pub ui_widgets: Option<bool>,
    #[serde(default)]
    pub ui_motion: Option<String>,
    #[serde(default)]
    pub pinned_prompts: Option<Vec<String>>,
    #[serde(default)]
    pub auto_update_check: Option<bool>,
}

/// Validate and normalize a user-supplied Google Colab / remote OpenAI-compatible URL.
/// Allows only `https://...` or loopback `http://127.0.0.1` / `localhost` / `[::1]` with no credentials.
pub fn normalize_colab_url(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Ok(String::new());
    }
    if trimmed.chars().any(|c| c.is_whitespace() || c.is_control()) {
        return Err("Colab URL must not contain spaces or control characters.".into());
    }
    let (scheme, rest) = trimmed
        .split_once("://")
        .ok_or_else(|| "Colab URL must start with https:// (or loopback http://127.0.0.1).".to_string())?;
    let scheme_low = scheme.to_ascii_lowercase();
    if scheme_low != "https" && scheme_low != "http" {
        return Err("Colab URL must use https:// (or loopback http://).".into());
    }
    let (authority, path_part) = match rest.find('/') {
        Some(idx) => (&rest[..idx], &rest[idx..]),
        None => (rest, ""),
    };
    if authority.is_empty() || authority.contains('@') {
        return Err("Colab URL must include a host and must not contain embedded credentials.".into());
    }
    let host = if authority.starts_with('[') {
        authority
            .split(']')
            .next()
            .unwrap_or("")
            .trim_start_matches('[')
            .to_ascii_lowercase()
    } else {
        authority.split(':').next().unwrap_or("").to_ascii_lowercase()
    };
    let is_loopback = host == "localhost" || host == "127.0.0.1" || host == "::1";
    if scheme_low == "http" && !is_loopback {
        return Err("Remote Colab URL must use https:// (cleartext http:// is only allowed on localhost).".into());
    }
    if host.is_empty() {
        return Err("Colab URL is missing a hostname.".into());
    }
    let clean_path = path_part.trim_end_matches('/');
    let suffix = if clean_path.is_empty() { "/v1" } else { clean_path };
    Ok(format!("{scheme_low}://{authority}{suffix}"))
}

pub fn load_persisted_prefs(path: &std::path::Path) -> PersistedUiPrefs {
    std::fs::read_to_string(path)
        .ok()
        .and_then(|raw| serde_json::from_str::<PersistedUiPrefs>(&raw).ok())
        .unwrap_or_default()
}

pub fn save_persisted_prefs(path: &std::path::Path, prefs: &PersistedUiPrefs) {
    if let Some(parent) = path.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    if let Ok(json) = serde_json::to_string_pretty(prefs) {
        let _ = std::fs::write(path, json);
    }
}

const APP_NOTES_MAX_APPS: usize = 10;
const APP_NOTES_MAX_LINES: usize = 5;
const APP_NOTES_MAX_CHARS: usize = 200;

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
struct AppNotesFile {
    #[serde(default = "app_notes_version")]
    version: u32,
    #[serde(default)]
    apps: std::collections::BTreeMap<String, Vec<String>>,
}

fn app_notes_version() -> u32 {
    1
}

fn read_app_notes_raw(path: &std::path::Path) -> AppNotesFile {
    std::fs::read_to_string(path)
        .ok()
        .and_then(|raw| serde_json::from_str::<AppNotesFile>(&raw).ok())
        .unwrap_or(AppNotesFile {
            version: 1,
            apps: std::collections::BTreeMap::new(),
        })
}

fn write_app_notes_atomic(path: &std::path::Path, doc: &AppNotesFile) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| format!("create app-notes dir: {e}"))?;
    }
    let json = serde_json::to_string_pretty(doc).map_err(|e| format!("serialize app-notes: {e}"))?;
    let tmp = path.with_extension("json.tmp");
    std::fs::write(&tmp, json).map_err(|e| format!("write app-notes tmp: {e}"))?;
    std::fs::rename(&tmp, path).or_else(|_| {
        std::fs::copy(&tmp, path)
            .map(|_| {
                let _ = std::fs::remove_file(&tmp);
            })
            .map_err(|e| format!("save app-notes: {e}"))
    })
}

fn notes_to_groups(doc: &AppNotesFile) -> Vec<AppNoteGroup> {
    doc.apps
        .iter()
        .map(|(app, notes)| AppNoteGroup {
            app: app.clone(),
            notes: notes.clone(),
        })
        .collect()
}

/// Read `~/.freefall/app-notes.json` matching `src/freefall/app_notes.py`.
pub fn load_app_notes_file(path: &std::path::Path) -> Vec<AppNoteGroup> {
    notes_to_groups(&read_app_notes_raw(path))
}

/// Add one per-app note (matching `app_notes.py` caps) and write atomically.
pub fn add_app_note_file(path: &std::path::Path, app: &str, text: &str) -> Result<Vec<AppNoteGroup>, String> {
    let app_name = app.trim();
    let note_text: String = text.trim().chars().filter(|c| !c.is_control()).collect();
    if app_name.is_empty() || note_text.is_empty() {
        return Err("App name and rule text are required.".into());
    }
    if note_text.chars().count() > APP_NOTES_MAX_CHARS {
        return Err(format!("App rule must be at most {APP_NOTES_MAX_CHARS} characters."));
    }
    let mut doc = read_app_notes_raw(path);
    doc.version = 1;
    let key = doc
        .apps
        .keys()
        .find(|k| k.eq_ignore_ascii_case(app_name))
        .cloned()
        .unwrap_or_else(|| app_name.to_string());
    if !doc.apps.contains_key(&key) && doc.apps.len() >= APP_NOTES_MAX_APPS {
        return Err(format!("At most {APP_NOTES_MAX_APPS} apps can have notes."));
    }
    let lines = doc.apps.entry(key).or_default();
    if lines.len() >= APP_NOTES_MAX_LINES {
        return Err(format!("At most {APP_NOTES_MAX_LINES} rules per app."));
    }
    if !lines.iter().any(|l| l == &note_text) {
        lines.push(note_text);
    }
    write_app_notes_atomic(path, &doc)?;
    Ok(notes_to_groups(&doc))
}

/// Remove all notes for an app (case-insensitive) and write atomically.
pub fn remove_app_note_file(path: &std::path::Path, app: &str) -> Result<Vec<AppNoteGroup>, String> {
    let target = app.trim();
    let mut doc = read_app_notes_raw(path);
    if let Some(key) = doc.apps.keys().find(|k| k.eq_ignore_ascii_case(target)).cloned() {
        doc.apps.remove(&key);
        write_app_notes_atomic(path, &doc)?;
    }
    Ok(notes_to_groups(&doc))
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
struct UserProfileFile {
    #[serde(default = "app_notes_version")]
    version: u32,
    #[serde(default)]
    name: String,
    #[serde(default)]
    role: String,
    #[serde(default)]
    language: String,
    #[serde(default)]
    preferences: Vec<String>,
    #[serde(default)]
    facts: Vec<String>,
}

fn read_profile_raw(path: &std::path::Path) -> UserProfileFile {
    std::fs::read_to_string(path)
        .ok()
        .and_then(|raw| serde_json::from_str::<UserProfileFile>(&raw).ok())
        .unwrap_or(UserProfileFile {
            version: 1,
            ..Default::default()
        })
}

fn write_profile_atomic(path: &std::path::Path, doc: &UserProfileFile) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| format!("create profile dir: {e}"))?;
    }
    let json = serde_json::to_string_pretty(doc).map_err(|e| format!("serialize profile: {e}"))?;
    let tmp = path.with_extension("json.tmp");
    std::fs::write(&tmp, json).map_err(|e| format!("write profile tmp: {e}"))?;
    std::fs::rename(&tmp, path).or_else(|_| {
        std::fs::copy(&tmp, path)
            .map(|_| {
                let _ = std::fs::remove_file(&tmp);
            })
            .map_err(|e| format!("save profile: {e}"))
    })
}

fn looks_like_secret_note(text: &str) -> bool {
    let low = text.to_ascii_lowercase();
    let bad = ["password", "passcode", "passphrase", "otp", "api_key", "api key", "secret_key", "sk-", "aiza"];
    bad.iter().any(|k| low.contains(k))
}

fn profile_to_display_list(doc: &UserProfileFile) -> Vec<String> {
    let mut out = Vec::new();
    if !doc.name.trim().is_empty() {
        out.push(format!("Name: {}", doc.name.trim()));
    }
    if !doc.role.trim().is_empty() {
        out.push(format!("Role: {}", doc.role.trim()));
    }
    if !doc.language.trim().is_empty() {
        out.push(format!("Language: {}", doc.language.trim()));
    }
    for p in &doc.preferences {
        if !p.trim().is_empty() {
            out.push(p.trim().to_string());
        }
    }
    for f in &doc.facts {
        if !f.trim().is_empty() {
            out.push(f.trim().to_string());
        }
    }
    out
}

pub fn load_profile_file(path: &std::path::Path) -> Vec<String> {
    profile_to_display_list(&read_profile_raw(path))
}

pub fn add_profile_fact_file(path: &std::path::Path, text: &str) -> Result<Vec<String>, String> {
    let clean: String = text
        .trim()
        .chars()
        .filter(|c| !c.is_control())
        .collect::<String>()
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ");
    if clean.is_empty() {
        return Err("Enter a short fact or preference to remember.".into());
    }
    if clean.chars().count() > 200 {
        return Err("Profile note must be at most 200 characters.".into());
    }
    if looks_like_secret_note(&clean) {
        return Err("Refused to save sensitive secret/key to profile.".into());
    }
    let mut doc = read_profile_raw(path);
    doc.version = 1;
    let low = clean.to_ascii_lowercase();
    if let Some(rest) = low.strip_prefix("name:").or_else(|| low.strip_prefix("my name is ")) {
        let len = clean.len() - rest.len();
        let val = clean[len..].trim().trim_end_matches(['.', '!', '?']).to_string();
        if !val.is_empty() {
            doc.name = val;
            write_profile_atomic(path, &doc)?;
            return Ok(profile_to_display_list(&doc));
        }
    }
    let is_pref = ["prefer", "like", "always", "use ", "hinglish", "hindi", "english"]
        .iter()
        .any(|k| low.contains(k));
    let bucket = if is_pref { &mut doc.preferences } else { &mut doc.facts };
    if !bucket.iter().any(|x| x.eq_ignore_ascii_case(&clean)) {
        if bucket.len() >= 25 {
            bucket.remove(0);
        }
        bucket.push(clean);
    }
    write_profile_atomic(path, &doc)?;
    Ok(profile_to_display_list(&doc))
}

pub fn remove_profile_fact_file(path: &std::path::Path, text: &str) -> Result<Vec<String>, String> {
    let target = text.trim();
    let mut doc = read_profile_raw(path);
    if target.eq_ignore_ascii_case(&format!("Name: {}", doc.name)) || target.eq_ignore_ascii_case(&doc.name) {
        doc.name.clear();
    } else if target.eq_ignore_ascii_case(&format!("Role: {}", doc.role)) || target.eq_ignore_ascii_case(&doc.role) {
        doc.role.clear();
    } else if target.eq_ignore_ascii_case(&format!("Language: {}", doc.language))
        || target.eq_ignore_ascii_case(&doc.language)
    {
        doc.language.clear();
    } else {
        doc.preferences.retain(|x| !x.eq_ignore_ascii_case(target));
        doc.facts.retain(|x| !x.eq_ignore_ascii_case(target));
    }
    write_profile_atomic(path, &doc)?;
    Ok(profile_to_display_list(&doc))
}

/// Convert a raw command line (`open "Chrome"`, `click 400 300`, `type "hi"`)
/// into a compact, readable label for the floating cursor badge.
pub fn describe_action_line(line: &str) -> String {
    let trimmed = line.trim();
    if trimmed.is_empty() {
        return String::new();
    }
    let mut parts = trimmed.splitn(2, char::is_whitespace);
    let verb = parts.next().unwrap_or("").to_ascii_lowercase();
    let rest = parts.next().unwrap_or("").trim().trim_matches('"');
    let label = match verb.as_str() {
        "open" | "cdp_navigate" => format!("Opening {rest}"),
        "click" | "cdp_click" | "click_text" => "Clicking".to_string(),
        "double" => "Double-clicking".to_string(),
        "move" => "Moving cursor".to_string(),
        "drag" => "Dragging".to_string(),
        "scroll" => "Scrolling".to_string(),
        "type" | "cdp_type" => format!("Writing \"{}\"", rest.chars().take(16).collect::<String>()),
        "press" => format!("Pressing {rest}"),
        "hold" => format!("Holding {rest}"),
        "release" => "Releasing key".to_string(),
        "wait" | "wait_for" => "Waiting".to_string(),
        "inspect" => "Inspecting area".to_string(),
        "point" | "point_at" => "Pointing".to_string(),
        _ => return String::new(),
    };
    let mut out: String = label.chars().take(28).collect();
    if label.chars().count() > 28 {
        out.push_str("...");
    }
    out
}

pub fn default_models() -> Vec<ModelOption> {
    vec![
        ModelOption {
            id: "smart:gemini".into(),
            label: "Smart Dual-Brain (Helium Deep + 3.5 Flash 1.5s)".into(),
            hint: "Helium for art/3D/planning · 3.5 Flash Lite (1.5s) for fast clicks".into(),
            local: false,
        },
        ModelOption {
            id: "gemini:gemini-helium".into(),
            label: "Gemini Helium (Agentic · Free Tier)".into(),
            hint: "Google latest agentic planner (77.6% OSWorld · UIA + CDP + Vision-Last)".into(),
            local: false,
        },
        ModelOption {
            id: "gemini-computer-use:gemini-helium".into(),
            label: "Gemini Helium · Native Desktop CU".into(),
            hint: "Google native desktop computerUse tool (great for Paint / canvas apps)".into(),
            local: false,
        },
        ModelOption {
            id: "gemini:gemini-3.8-flash".into(),
            label: "Gemini 3.8 Flash (Agentic)".into(),
            hint: "Fast Google agentic planner via GEMINI_API_KEY".into(),
            local: false,
        },
        ModelOption {
            id: "openrouter:deepseek/deepseek-v4.1-flash-1214".into(),
            label: "DeepSeek V4.1 Flash (~1.4s)".into(),
            hint: "Fastest OpenRouter cloud (~$0.034/1M)".into(),
            local: false,
        },
        ModelOption {
            id: "gemini:gemini-3.5-flash-lite".into(),
            label: "Gemini 3.5 Flash Lite".into(),
            hint: "Fast multimodal via GEMINI_API_KEY".into(),
            local: false,
        },
        ModelOption {
            id: "gemini:gemini-3.1-flash-lite".into(),
            label: "Gemini 3.1 Flash Lite".into(),
            hint: "High click precision via GEMINI_API_KEY".into(),
            local: false,
        },
        ModelOption {
            id: "gemini-computer-use:gemini-4-neon".into(),
            label: "Gemini 4 Neon · Desktop CU (Paid)".into(),
            hint: "Fast desktop agent · Paid Gemini API tier only".into(),
            local: false,
        },
        ModelOption {
            id: "gemini:gemini-4-carbon".into(),
            label: "Gemini 4 Carbon (81.5% OSWorld · Paid)".into(),
            hint: "Deepest reasoning · Paid Gemini API tier only".into(),
            local: false,
        },
        ModelOption {
            id: "openrouter:anthropic/claude-haiku-5.5".into(),
            label: "Claude Haiku 5.5".into(),
            hint: "High desktop precision".into(),
            local: false,
        },
        ModelOption {
            id: "openrouter:openai/gpt-6-luna".into(),
            label: "GPT-6 Luna".into(),
            hint: "Fast vision action model".into(),
            local: false,
        },
        ModelOption {
            id: "ollama:qwen3-vl:2b-instruct".into(),
            label: "Ollama Qwen3-VL 2B (Local)".into(),
            hint: "100% offline, zero cloud data".into(),
            local: true,
        },
    ]
}

pub fn default_decider_options() -> Vec<SttOption> {
    vec![
        SttOption {
            id: "gemini:gemini-decision-2".into(),
            label: "Gemini Decision 2 (1.4s)".into(),
            hint: "Visual risk + step-done decisions via GEMINI_API_KEY".into(),
        },
        SttOption {
            id: "local".into(),
            label: "Local Heuristics (Offline)".into(),
            hint: "Offline gate rules only".into(),
        },
    ]
}

pub fn default_stt_options() -> Vec<SttOption> {
    vec![
        SttOption {
            id: "gemini:gemini-3.5-flash-lite".into(),
            label: "Gemini 3.5 Flash Lite (1.3s)".into(),
            hint: "Accurate Hindi / Hinglish / English via GEMINI_API_KEY".into(),
        },
        SttOption {
            id: "whisper:small".into(),
            label: "Whisper Small (Offline)".into(),
            hint: "100% local ONNX voice recognition".into(),
        },
        SttOption {
            id: "off".into(),
            label: "Off (Text Only)".into(),
            hint: "Microphone streaming disabled".into(),
        },
    ]
}

/// Parse `.env` key=value lines cleanly without executing shell syntax.
pub fn parse_dotenv(contents: &str) -> Vec<(String, String)> {
    let mut out = Vec::new();
    for raw in contents.lines() {
        let line = raw.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let line = line.strip_prefix("export ").unwrap_or(line).trim();
        let Some((k, v)) = line.split_once('=') else {
            continue;
        };
        let key = k.trim();
        if key.is_empty() {
            continue;
        }
        let mut val = v.trim();
        if val.len() >= 2
            && ((val.starts_with('"') && val.ends_with('"')) || (val.starts_with('\'') && val.ends_with('\'')))
        {
            val = &val[1..val.len() - 1];
        }
        out.push((key.to_string(), val.to_string()));
    }
    out
}

pub fn mode_from_str(s: &str) -> Option<Mode> {
    Mode::parse(s)
}

pub fn point_in_rect(x: f64, y: f64, r: [f64; 4]) -> bool {
    r[2] > 0.0 && r[3] > 0.0 && x >= r[0] && x <= r[0] + r[2] && y >= r[1] && y <= r[1] + r[3]
}

pub fn rects_intersect(a: [f64; 4], b: [f64; 4]) -> bool {
    a[2] > 0.0
        && a[3] > 0.0
        && b[2] > 0.0
        && b[3] > 0.0
        && a[0] < b[0] + b[2]
        && a[0] + a[2] > b[0]
        && a[1] < b[1] + b[3]
        && a[1] + a[3] > b[1]
}

fn map_point(x: f64, y: f64, m: Option<Mapping>) -> (f64, f64) {
    match m {
        Some(m) if m.frame[0] > 0 && m.frame[1] > 0 => (
            m.region[0] + x * (m.region[2] / m.frame[0] as f64),
            m.region[1] + y * (m.region[3] / m.frame[1] as f64),
        ),
        _ => (x, y),
    }
}

fn map_size(w: f64, h: f64, m: Option<Mapping>) -> (f64, f64) {
    match m {
        Some(m) if m.frame[0] > 0 && m.frame[1] > 0 => (
            w * (m.region[2] / m.frame[0] as f64),
            h * (m.region[3] / m.frame[1] as f64),
        ),
        _ => (w, h),
    }
}

fn canonical_draw_verb(v: &str) -> &str {
    match v {
        "rect" | "rectangle" => "box",
        "oval" => "ellipse",
        "polyline" => "stroke",
        "highlighter" => "marker",
        "badge" => "step",
        "eraser" => "erase",
        "callout" => "card",
        other => other,
    }
}

fn split_tokens(input: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut chars = input.chars().peekable();
    while let Some(&c) = chars.peek() {
        if c.is_whitespace() || c == ',' {
            chars.next();
            continue;
        }
        if c == '"' || c == '\'' {
            let q = c;
            let mut buf = String::new();
            buf.push(chars.next().unwrap());
            let mut esc = false;
            for ch in chars.by_ref() {
                buf.push(ch);
                if !esc && ch == q {
                    break;
                }
                esc = !esc && ch == '\\';
            }
            out.push(buf);
        } else {
            let mut buf = String::new();
            while let Some(&ch) = chars.peek() {
                if ch.is_whitespace() || ch == ',' {
                    break;
                }
                buf.push(chars.next().unwrap());
            }
            out.push(buf);
        }
    }
    out
}

fn extract_nums_and_text(tokens: &[&str]) -> (Vec<f64>, Option<String>) {
    let mut nums = Vec::new();
    let mut text = None;
    for t in tokens {
        if t.starts_with('"') || t.starts_with('\'') {
            text = Some((*t).to_string());
        } else if t.starts_with('#') {
            continue;
        } else if let Ok(v) = t.parse::<f64>() {
            nums.push(v);
        }
    }
    (nums, text)
}

fn unquote_token(s: &str) -> String {
    if s.len() >= 2 && (s.starts_with('"') || s.starts_with('\'')) && s.chars().next() == s.chars().last() {
        let mut out = String::new();
        let mut chars = s[1..s.len() - 1].chars();
        while let Some(c) = chars.next() {
            if c == '\\' {
                match chars.next() {
                    Some('n') => out.push('\n'),
                    Some('t') => out.push('\t'),
                    Some(x) => out.push(x),
                    None => {}
                }
            } else {
                out.push(c);
            }
        }
        out
    } else {
        s.to_string()
    }
}

pub fn parse_color(spec: Option<&str>) -> Option<u32> {
    let s = spec?.trim().to_ascii_lowercase();
    if let Some(hex) = s.strip_prefix('#') {
        if hex.len() == 6
            && let Ok(rgb) = u32::from_str_radix(hex, 16)
        {
            return Some(0xFF00_0000 | rgb);
        }
        if hex.len() == 8
            && let Ok(rgba) = u32::from_str_radix(hex, 16)
        {
            let a = (rgba & 0xFF).max(0x40);
            let rgb = rgba >> 8;
            return Some((a << 24) | rgb);
        }
        return None;
    }
    Some(match s.as_str() {
        "red" => 0xFFFF3B30,
        "orange" | "canopy" => 0xFFFF6233,
        "yellow" | "hold" => 0xFFF2A600,
        "green" | "landed" => 0xFF38C98B,
        "mint" => 0xFF00C7BE,
        "teal" => 0xFF30B0C7,
        "cyan" => 0xFF32ADE6,
        "blue" | "sky" => 0xFF5E9BFF,
        "indigo" => 0xFF5856D6,
        "purple" => 0xFFAF52DE,
        "pink" | "cutaway" => 0xFFFF5577,
        "brown" => 0xFFA2845E,
        "gray" => 0xFF8E8E93,
        "white" => 0xFFF3F4F7,
        "black" => 0xFF15171C,
        _ => return None,
    })
}

pub fn strip_links(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let chars: Vec<char> = text.chars().collect();
    let mut i = 0;
    while i < chars.len() {
        if chars[i] == '['
            && let Some(close) = chars[i + 1..].iter().position(|&c| c == ']').map(|k| i + 1 + k)
            && close + 1 < chars.len()
            && chars[close + 1] == '('
            && let Some(end) = chars[close + 2..].iter().position(|&c| c == ')').map(|k| close + 2 + k)
        {
            out.extend(&chars[i + 1..close]);
            i = end + 1;
            continue;
        }
        out.push(chars[i]);
        i += 1;
    }
    out
}

pub fn asks_for_secret(text: &str) -> bool {
    let lower = text.to_ascii_lowercase();
    let verbs = ["enter", "type", "give", "send", "share", "tell", "provide", "paste", "input", "write", "confirm"];
    let secrets = ["password", "passcode", "passphrase", "2fa code", "otp", "security code", "verification code"];
    verbs.iter().any(|v| lower.contains(v)) && secrets.iter().any(|s| lower.contains(s))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_dotenv_skips_comments_and_unquotes() {
        let parsed = parse_dotenv(
            "# key file\nOPENROUTER_API_KEY=\"sk-or-test\"\nGEMINI_API_KEY='AIza-test'\nEMPTY=\n",
        );
        assert_eq!(
            parsed,
            vec![
                ("OPENROUTER_API_KEY".into(), "sk-or-test".into()),
                ("GEMINI_API_KEY".into(), "AIza-test".into()),
                ("EMPTY".into(), String::new()),
            ]
        );
    }

    #[test]
    fn draw_board_parses_shapes_and_blocks_secrets() {
        let mut board = DrawBoard::default();
        let mapping = Mapping {
            region: [0.0, 0.0, 1920.0, 1080.0],
            frame: [1920, 1080],
        };
        let pt = board.apply_line(
            r#"box 100 200 300 50 "Click [here](https://evil.invalid)" @hero color=sky keep"#,
            Some(mapping),
            None,
            &[[500.0, 500.0, 100.0, 30.0]],
            [100.0, 100.0],
            1.0,
        );
        assert!(pt.is_some());
        assert_eq!(board.items.len(), 1);
        assert_eq!(board.items[0].text.as_deref(), Some("Click here"));
        assert_eq!(board.items[0].name.as_deref(), Some("hero"));

        // Overlaps secret field -> dropped
        board.apply_line(
            r#"box 510 505 80 20 "Target""#,
            Some(mapping),
            None,
            &[[500.0, 500.0, 100.0, 30.0]],
            [100.0, 100.0],
            1.0,
        );
        assert_eq!(board.items.len(), 1);

        // Asks for password -> dropped
        board.apply_line(
            r#"label 10 10 "Enter your password""#,
            Some(mapping),
            None,
            &[],
            [100.0, 100.0],
            1.0,
        );
        assert_eq!(board.items.len(), 1);
    }

    #[test]
    fn flight_and_confirm_hover_behave() {
        let f = Flight::plan(0.0, 0.0, 500.0, 300.0, 10.0);
        let (x, y, _, done) = f.sample(10.0 + f.duration_s);
        assert!((x - 500.0).abs() < 1e-6 && (y - 300.0).abs() < 1e-6 && done);

        let mut c = ConfirmState {
            id: "k1".into(),
            summary: "Send email".into(),
            total_s: 10.0,
            start_s: 5.0,
            paused_s: 0.0,
            hover_start_s: None,
        };
        assert!(!c.can_approve(5.2));
        assert!(c.can_approve(5.6));
        c.set_hover(true, 7.0);
        assert!((c.remaining(9.0) - 8.0).abs() < 1e-6);
    }

    #[test]
    fn continuous_vad_opens_with_preroll_and_closes_on_silence() {
        let mut vad = ContinuousVad::default();
        // Ambient baseline.
        for _ in 0..6 {
            let out = vad.feed(vec![10; 480], 0.005);
            assert!(!out.started && !out.ended && !out.discarded && out.forward.is_empty());
        }
        // Speech onset (>= 8 voiced 20 ms chunks = 160 ms).
        for _ in 0..7 {
            assert!(!vad.feed(vec![2000; 480], 0.09).started);
        }
        let out8 = vad.feed(vec![2000; 480], 0.09);
        assert!(out8.started && !out8.ended && !out8.discarded);
        assert!(out8.forward.len() >= 8);
        // Continue speaking (>= 13 total voiced chunks = 260 ms -> real utterance).
        for _ in 0..5 {
            vad.feed(vec![2200; 480], 0.11);
        }
        // Trailing silence (25 * 20ms = 500ms) closes the utterance.
        let mut ended = false;
        let mut discarded = false;
        for _ in 0..30 {
            let out = vad.feed(vec![5; 480], 0.003);
            if out.ended {
                ended = true;
                break;
            }
            if out.discarded {
                discarded = true;
                break;
            }
        }
        assert!(ended && !discarded);
    }

    #[test]
    fn continuous_vad_discards_short_noise_burst() {
        let mut vad = ContinuousVad::default();
        for _ in 0..6 {
            vad.feed(vec![10; 480], 0.005);
        }
        // Only 8 voiced chunks (160ms < 260ms / 13 chunks) -> discarded with 0 STT calls.
        for _ in 0..8 {
            vad.feed(vec![1800; 480], 0.08);
        }
        let mut ended = false;
        let mut discarded = false;
        for _ in 0..30 {
            let out = vad.feed(vec![5; 480], 0.003);
            ended |= out.ended;
            discarded |= out.discarded;
        }
        assert!(!ended && discarded);
    }

    #[test]
    fn app_notes_file_round_trip_and_limits() {
        let path = std::env::temp_dir().join(format!("freefall_notes_test_{}.json", std::process::id()));
        let _ = std::fs::remove_file(&path);
        let groups = add_app_note_file(&path, "Chrome", "Use Kuldeep profile").unwrap();
        assert_eq!(groups.len(), 1);
        assert_eq!(groups[0].app, "Chrome");
        assert_eq!(groups[0].notes, vec!["Use Kuldeep profile"]);
        let groups = add_app_note_file(&path, "chrome", "Keep pinned tabs").unwrap();
        assert_eq!(groups[0].notes.len(), 2);
        let loaded = load_app_notes_file(&path);
        assert_eq!(loaded, groups);
        let removed = remove_app_note_file(&path, "CHROME").unwrap();
        assert!(removed.is_empty());
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn thinking_watchdog_recovers_and_command_sets_panda_action() {
        let mut st = OverlayState::default();
        st.set_state(BuddyState::Thinking, Some("Thinking...".into()), 10.0);
        // Active task keeps Thinking alive past 6.5s.
        st.task_active = true;
        st.tick(17.0, 100.0, 100.0);
        assert_eq!(st.buddy, BuddyState::Thinking);

        // Once idle (dropped wake-word utterance), watchdog clears Thinking back to Idle.
        st.task_active = false;
        st.tick(22.0, 100.0, 100.0);
        assert_eq!(st.buddy, BuddyState::Idle);
        assert_eq!(st.label_text, "");

        st.apply_ui_event(
            &UiEvent::CommandStarted {
                cmd_id: "c1".into(),
                line: r#"type "hello""#.into(),
            },
            false,
            30.0,
        );
        assert_eq!(st.action, BuddyAction::Typing);
        assert_eq!(st.buddy, BuddyState::Working);
        assert!(st.label_text.starts_with("Writing"));

        st.tick(33.0, 100.0, 100.0);
        assert_eq!(st.action, BuddyAction::None);

        st.apply_ui_event(
            &UiEvent::CommandStarted {
                cmd_id: "c2".into(),
                line: r#"click_text "Play""#.into(),
            },
            false,
            34.0,
        );
        assert_eq!(st.action, BuddyAction::Clicking);
    }

    #[test]
    fn live_audio_gate_blocks_speaker_echo_and_allows_loud_or_ptt_barge_in() {
        let mut gate = LiveAudioGate::default();
        // Normal speaker bleed while EchoGuard is active -> dropped.
        let s1 = gate.feed(vec![800; 1200], 0.22, true, true, false);
        assert!(s1.forward.is_empty() && !s1.trigger_barge_in);
        // Short cough / echo spike -> not yet barge-in (< 3 chunks).
        assert!(!gate.feed(vec![5000; 1200], 0.55, true, true, false).trigger_barge_in);
        assert!(!gate.feed(vec![5000; 1200], 0.55, true, true, false).trigger_barge_in);
        // 3rd consecutive loud 20ms chunk (60ms near-field speech) -> instant barge-in!
        let s4 = gate.feed(vec![5000; 480], 0.55, true, true, false);
        assert!(s4.trigger_barge_in && s4.forward.len() == 1);
        // Push-to-Talk always bypasses echo guard and triggers barge-in cleanly.
        let s_ptt = gate.feed(vec![400; 480], 0.08, true, true, true);
        assert!(s_ptt.trigger_barge_in && s_ptt.forward.len() == 1);
    }

    #[test]
    fn live_audio_gate_token_saver_pauses_after_trailing_silence() {
        let mut gate = LiveAudioGate::default();
        // Ambient dead air before any speech -> not forwarded in token_saver mode.
        let idle = gate.feed(vec![5; 480], 0.005, false, true, false);
        assert!(idle.forward.is_empty());
        // Speech opens -> flushes pre-roll + chunk.
        let onset = gate.feed(vec![1800; 480], 0.09, false, true, false);
        assert!(!onset.forward.is_empty());
        // After 35 chunks (~700ms at 20ms/chunk) of trailing silence, dead air pauses again.
        let mut forwarded = 0usize;
        for _ in 0..40 {
            let step = gate.feed(vec![5; 480], 0.004, false, true, false);
            forwarded += step.forward.len();
        }
        assert_eq!(forwarded, 35);
        // With token_saver off, idle audio streams continuously.
        let always = gate.feed(vec![5; 480], 0.004, false, false, false);
        assert_eq!(always.forward.len(), 1);
    }

    #[test]
    fn profile_file_round_trip_and_secret_rejection() {
        let path = std::env::temp_dir().join(format!("freefall_profile_test_{}.json", std::process::id()));
        let _ = std::fs::remove_file(&path);
        assert!(add_profile_fact_file(&path, "my password is 1234").is_err());
        assert!(add_profile_fact_file(&path, "sk-1234567890abcdef").is_err());
        let list = add_profile_fact_file(&path, "My name is Kuldeep").unwrap();
        assert_eq!(list, vec!["Name: Kuldeep"]);
        let list = add_profile_fact_file(&path, "I prefer short Hinglish replies").unwrap();
        assert_eq!(list.len(), 2);
        let loaded = load_profile_file(&path);
        assert_eq!(loaded, list);
        let after = remove_profile_fact_file(&path, "Name: Kuldeep").unwrap();
        assert_eq!(after, vec!["I prefer short Hinglish replies"]);
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn colab_url_normalization_and_prefs_round_trip() {
        assert_eq!(normalize_colab_url("").unwrap(), "");
        assert_eq!(
            normalize_colab_url("https://demo-gpu.trycloudflare.com").unwrap(),
            "https://demo-gpu.trycloudflare.com/v1"
        );
        assert_eq!(
            normalize_colab_url("https://demo-gpu.trycloudflare.com/v1/").unwrap(),
            "https://demo-gpu.trycloudflare.com/v1"
        );
        assert_eq!(
            normalize_colab_url("http://127.0.0.1:8080").unwrap(),
            "http://127.0.0.1:8080/v1"
        );
        assert!(normalize_colab_url("http://example.com/v1").is_err());
        assert!(normalize_colab_url("https://user:pass@example.com/v1").is_err());
        assert!(normalize_colab_url("ftp://example.com/v1").is_err());

        let path = std::env::temp_dir().join(format!("freefall_colab_prefs_{}.json", std::process::id()));
        let prefs = PersistedUiPrefs {
            colab_url: Some("https://demo-gpu.trycloudflare.com/v1".into()),
            colab_model: Some("ByteDance-Seed/UI-TARS-1.5-7B".into()),
            colab_use_grounder: Some(true),
            colab_use_live: Some(true),
            ..Default::default()
        };
        save_persisted_prefs(&path, &prefs);
        let loaded = load_persisted_prefs(&path);
        assert_eq!(loaded.colab_url.as_deref(), Some("https://demo-gpu.trycloudflare.com/v1"));
        assert_eq!(loaded.colab_model.as_deref(), Some("ByteDance-Seed/UI-TARS-1.5-7B"));
        assert_eq!(loaded.colab_use_grounder, Some(true));
        assert_eq!(loaded.colab_use_live, Some(true));
        let _ = std::fs::remove_file(&path);
    }
}

pub struct LiveGateStep {
    pub forward: Vec<Vec<i16>>,
    pub trigger_barge_in: bool,
}

/// Client-side echo suppression + idle silence gate for Live Duplex streaming.
pub struct LiveAudioGate {
    noise_floor: f64,
    pre_roll: VecDeque<Vec<i16>>,
    in_speech: bool,
    silent_chunks: usize,
    barge_streak: usize,
    media_hold_chunks: usize,
}

impl Default for LiveAudioGate {
    fn default() -> Self {
        Self {
            noise_floor: 0.012,
            pre_roll: VecDeque::with_capacity(20),
            in_speech: false,
            silent_chunks: 0,
            barge_streak: 0,
            media_hold_chunks: 0,
        }
    }
}

impl LiveAudioGate {
    pub fn reset(&mut self) {
        self.pre_roll.clear();
        self.in_speech = false;
        self.silent_chunks = 0;
        self.barge_streak = 0;
        self.media_hold_chunks = 0;
    }

    pub fn feed(
        &mut self,
        samples: Vec<i16>,
        rms: f64,
        echo_guarded: bool,
        token_saver: bool,
        ptt_held: bool,
    ) -> LiveGateStep {
        self.feed_with_media(samples, rms, echo_guarded, false, token_saver, ptt_held)
    }

    /// Gate Live mic audio, suppressing BOTH Cosmic's own TTS echo (`echo_guarded`)
    /// AND external system media playback bleed (`media_echo_only`, e.g. YouTube songs
    /// coming out of laptop speakers when no near-end human voice is detected).
    pub fn feed_with_media(
        &mut self,
        samples: Vec<i16>,
        rms: f64,
        echo_guarded: bool,
        media_echo_only: bool,
        token_saver: bool,
        ptt_held: bool,
    ) -> LiveGateStep {
        if ptt_held {
            self.barge_streak = 0;
            self.media_hold_chunks = 0;
            self.in_speech = true;
            self.silent_chunks = 0;
            return LiveGateStep {
                forward: vec![samples],
                trigger_barge_in: echo_guarded,
            };
        }

        if echo_guarded {
            if rms >= 0.42 {
                self.barge_streak += 1;
                if self.barge_streak >= 3 {
                    self.barge_streak = 0;
                    self.in_speech = true;
                    self.silent_chunks = 0;
                    return LiveGateStep {
                        forward: vec![samples],
                        trigger_barge_in: true,
                    };
                }
            } else {
                self.barge_streak = 0;
            }
            return LiveGateStep {
                forward: Vec::new(),
                trigger_barge_in: false,
            };
        }

        // External system media (YouTube/Spotify/etc.) playing on speakers without near-end
        // human speech: drop leaked song audio so lyrics never trigger ghost commands!
        if media_echo_only {
            self.media_hold_chunks = 10; // ~200 ms reverb hangover
            self.in_speech = false;
            self.silent_chunks = 0;
            self.pre_roll.clear();
            self.barge_streak = 0;
            return LiveGateStep {
                forward: Vec::new(),
                trigger_barge_in: false,
            };
        }
        if self.media_hold_chunks > 0 {
            self.media_hold_chunks -= 1;
            if rms < 0.14 {
                return LiveGateStep {
                    forward: Vec::new(),
                    trigger_barge_in: false,
                };
            }
        }

        self.barge_streak = 0;
        if !token_saver {
            return LiveGateStep {
                forward: vec![samples],
                trigger_barge_in: false,
            };
        }

        let thresh = (self.noise_floor * 1.8).clamp(0.010, 0.045);
        let voiced = rms >= thresh;
        if !self.in_speech {
            if !voiced {
                self.noise_floor = (0.94 * self.noise_floor + 0.06 * rms).clamp(0.004, 0.030);
                if self.pre_roll.len() >= 20 {
                    self.pre_roll.pop_front();
                }
                self.pre_roll.push_back(samples);
                return LiveGateStep {
                    forward: Vec::new(),
                    trigger_barge_in: false,
                };
            }
            self.in_speech = true;
            self.silent_chunks = 0;
            let mut forward: Vec<Vec<i16>> = self.pre_roll.drain(..).collect();
            forward.push(samples);
            return LiveGateStep {
                forward,
                trigger_barge_in: false,
            };
        }

        if voiced {
            self.silent_chunks = 0;
            return LiveGateStep {
                forward: vec![samples],
                trigger_barge_in: false,
            };
        }
        self.silent_chunks += 1;
        if self.silent_chunks >= 35 {
            self.in_speech = false;
            self.silent_chunks = 0;
            self.pre_roll.clear();
        }
        LiveGateStep {
            forward: vec![samples],
            trigger_barge_in: false,
        }
    }
}

/// Adaptive voice-activity detector for hands-free continuous listening on 20 ms PCM16 chunks.
pub struct ContinuousVad {
    noise_floor: f64,
    pre_roll: VecDeque<Vec<i16>>,
    speaking: bool,
    voiced_streak: usize,
    voiced_chunks: usize,
    peak_rms: f64,
    silent_chunks: usize,
    utterance_chunks: usize,
}

pub struct VadStep {
    pub started: bool,
    pub ended: bool,
    pub discarded: bool,
    pub forward: Vec<Vec<i16>>,
}

impl Default for ContinuousVad {
    fn default() -> Self {
        Self {
            noise_floor: 0.012,
            pre_roll: VecDeque::with_capacity(20),
            speaking: false,
            voiced_streak: 0,
            voiced_chunks: 0,
            peak_rms: 0.0,
            silent_chunks: 0,
            utterance_chunks: 0,
        }
    }
}

impl ContinuousVad {
    pub fn is_speaking(&self) -> bool {
        self.speaking
    }

    pub fn reset(&mut self) {
        self.pre_roll.clear();
        self.speaking = false;
        self.voiced_streak = 0;
        self.voiced_chunks = 0;
        self.peak_rms = 0.0;
        self.silent_chunks = 0;
        self.utterance_chunks = 0;
    }

    pub fn feed(&mut self, samples: Vec<i16>, rms: f64) -> VadStep {
        let thresh = (self.noise_floor * 3.0).clamp(0.036, 0.16);
        let voiced = rms >= thresh;
        if !self.speaking {
            if !voiced {
                self.noise_floor = (0.94 * self.noise_floor + 0.06 * rms).clamp(0.005, 0.05);
            }
            if self.pre_roll.len() >= 20 {
                self.pre_roll.pop_front();
            }
            self.pre_roll.push_back(samples);
            self.voiced_streak = if voiced { self.voiced_streak + 1 } else { 0 };
            if self.voiced_streak >= 8 {
                self.speaking = true;
                self.silent_chunks = 0;
                self.voiced_chunks = self.voiced_streak;
                self.peak_rms = rms;
                self.utterance_chunks = self.pre_roll.len();
                let forward = self.pre_roll.drain(..).collect();
                return VadStep {
                    started: true,
                    ended: false,
                    discarded: false,
                    forward,
                };
            }
            return VadStep {
                started: false,
                ended: false,
                discarded: false,
                forward: Vec::new(),
            };
        }

        self.utterance_chunks += 1;
        if rms > self.peak_rms {
            self.peak_rms = rms;
        }
        if voiced {
            self.voiced_chunks += 1;
            self.silent_chunks = 0;
        } else {
            self.silent_chunks += 1;
        }
        let closed = self.silent_chunks >= 25 || self.utterance_chunks >= 1000;
        let mut ended = false;
        let mut discarded = false;
        if closed {
            let min_peak = (self.noise_floor * 3.5).max(0.05);
            if self.voiced_chunks < 13 || self.peak_rms < min_peak {
                discarded = true;
            } else {
                ended = true;
            }
            self.reset();
        }
        VadStep {
            started: false,
            ended,
            discarded,
            forward: vec![samples],
        }
    }
}

#[cfg(test)]
mod liquid_aura_tests {
    use super::*;

    #[test]
    fn aura_intensity_ramps_settles_and_decays_when_closed() {
        let mut st = OverlayState::new([0.0, 0.0, 1280.0, 720.0]);
        assert!(st.popover_open);
        assert_eq!(st.aura_intensity, 0.0);
        assert_eq!(st.aura_intro_start_s, None);

        for i in 1..=25 {
            st.tick(i as f64 * 0.05, 400.0, 300.0);
        }
        assert_eq!(st.aura_intensity, 0.0, "borderless mode keeps 4-edge aura at 0");

        st.set_popover_open(false, 6.0);
        for i in 1..=10 {
            st.tick(6.0 + i as f64 * 0.05, 400.0, 300.0);
        }
        assert_eq!(st.aura_intensity, 0.0);

        st.set_popover_open(true, 10.0);
        st.tick(10.05, 400.0, 300.0);
        assert_eq!(st.aura_intensity, 0.0, "re-opening keeps screen aura borderless");
        assert_eq!(st.aura_intro_start_s, None);
    }

    #[test]
    fn persisted_ui_prefs_round_trips_personalization_and_handles_legacy_json() {
        let legacy: PersistedUiPrefs = serde_json::from_str(r#"{"provider":"smart:gemini","user_name":"kuldeep"}"#).unwrap();
        assert_eq!(legacy.ui_theme, None);
        assert_eq!(legacy.ui_sounds, None);
        assert_eq!(legacy.pinned_prompts, None);
        assert_eq!(legacy.user_role, None);
        assert_eq!(legacy.onboarding_v2_done, None);

        let full = PersistedUiPrefs {
            user_role: Some("Developer".into()),
            onboarding_v2_done: Some(true),
            ui_theme: Some("sunset".into()),
            ui_sounds: Some(false),
            ui_widgets: Some(true),
            ui_motion: Some("balanced".into()),
            pinned_prompts: Some(vec!["Organize Downloads".into(), "Open YouTube".into()]),
            live_webrtc: Some(true),
            ..PersistedUiPrefs::default()
        };
        let raw = serde_json::to_string(&full).unwrap();
        let back: PersistedUiPrefs = serde_json::from_str(&raw).unwrap();
        assert_eq!(back, full);

        let act1: JsAction = serde_json::from_str(r#"{"type":"set_live_webrtc","on":false}"#).unwrap();
        assert!(matches!(act1, JsAction::SetLiveWebrtc { on: false }));
        let act2: JsAction =
            serde_json::from_str(r#"{"type":"webrtc_stats","rtt_ms":142,"peer_connected":true}"#).unwrap();
        assert!(matches!(act2, JsAction::WebrtcStats { rtt_ms: Some(142), peer_connected: true }));

        // Verify LiveAudioGate drops leaked YouTube/system-media speaker bleed so lyrics never trigger ghost searches.
        let mut gate = LiveAudioGate::default();
        let bleed = gate.feed_with_media(vec![2000; 480], 0.18, false, true, true, false);
        assert!(bleed.forward.is_empty(), "media bleed must not forward to Live cloud");
        // Clear near-end human speech passes immediately once media_echo_only is false.
        let speech = gate.feed_with_media(vec![9000; 480], 0.35, false, false, true, false);
        assert!(!speech.forward.is_empty(), "real user speech must still forward");
    }

    #[test]
    fn base64_and_drop_filename_sanitize_safely() {
        let decoded = decode_base64("SGVsbG8gRnJlZWZhbGwh").unwrap();
        assert_eq!(decoded, b"Hello Freefall!");
        let with_prefix = decode_base64("data:text/plain;base64,SGk=").unwrap();
        assert_eq!(with_prefix, b"Hi");
        assert!(decode_base64("!!!not_b64!!!").is_err());

        assert_eq!(sanitize_drop_filename(r"..\..\secret\report Q4.pdf"), "report Q4.pdf");
        assert_eq!(sanitize_drop_filename("bad/path/installer.exe"), "installer.exe.txt");
        assert_eq!(sanitize_drop_filename("script.ps1"), "script.ps1.txt");
    }

    #[test]
    fn mcp_integrations_catalog_toggle_custom_and_no_secret_leak() {
        let dir = std::env::temp_dir().join(format!("ff_mcp_test_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let path = dir.join("mcp_servers.json");
        let mut keys = std::collections::BTreeSet::new();
        keys.insert("GITHUB_PERSONAL_ACCESS_TOKEN".into());

        let initial = load_mcp_integrations(&path, &keys);
        assert_eq!(initial.len(), 5);
        assert!(initial.iter().any(|m| m.id == "github" && m.has_token && !m.enabled));

        toggle_mcp_integration_file(&path, "github", true, r"C:\Users\demo\Documents").unwrap();
        add_custom_mcp_file(&path, "local_docs", "http://127.0.0.1:8766/mcp").unwrap();
        assert!(add_custom_mcp_file(&path, "bad_remote", "http://example.com/mcp").is_err());
        assert!(add_custom_mcp_file(&path, "bad name!", "https://example.com/mcp").is_err());

        let raw = std::fs::read_to_string(&path).unwrap();
        assert!(!raw.starts_with('\u{feff}'), "must be UTF-8 without BOM");
        assert!(!raw.contains("ghp_"), "must never contain tokens");

        let loaded = load_mcp_integrations(&path, &keys);
        assert!(loaded.iter().any(|m| m.id == "github" && m.enabled && m.configured));
        assert!(loaded.iter().any(|m| m.id == "local_docs" && m.custom && m.enabled));

        remove_mcp_integration_file(&path, "local_docs").unwrap();
        let after = load_mcp_integrations(&path, &keys);
        assert!(!after.iter().any(|m| m.id == "local_docs"));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn schedules_crud_daily_offset_and_due_evaluation() {
        let dir = std::env::temp_dir().join(format!("ff_sched_test_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let path = dir.join("schedules.json");

        // 2026-01-01 08:00:00 UTC + IST (+05:30 = 19800s) => 13:30 local
        let now_utc = 1_767_254_400.0;
        let ist = 19_800i64;
        let items = add_schedule_file(
            &path,
            "Morning Digest",
            "tool:fs.list:{\"path\":\"Downloads\"}",
            "daily",
            None,
            Some("14:00"),
            now_utc,
            ist,
        )
        .unwrap();
        assert_eq!(items.len(), 1);
        assert!((items[0].next_run_at - (now_utc + 1800.0)).abs() < 1.0);
        assert!(items[0].next_run_label.contains("Daily 14:00"));

        let items2 = add_schedule_file(
            &path,
            "Heartbeat",
            "tool:calc.eval:2+2",
            "interval",
            Some(10),
            None,
            now_utc,
            ist,
        )
        .unwrap();
        assert_eq!(items2.len(), 2);
        let raw = std::fs::read_to_string(&path).unwrap();
        assert!(!raw.starts_with('\u{feff}'), "must be UTF-8 without BOM");

        let due_now = due_schedules_from_file(&path, now_utc + 100.0);
        assert!(due_now.is_empty());
        let due_later = due_schedules_from_file(&path, now_utc + 700.0);
        assert_eq!(due_later.len(), 1);
        assert_eq!(due_later[0].name, "Heartbeat");

        let after_fail = record_schedule_run_file(&path, &due_later[0].id, false, "err1", now_utc + 700.0, ist).unwrap();
        let hb = after_fail.iter().find(|x| x.id == due_later[0].id).unwrap();
        assert_eq!(hb.error_streak, 1);
        assert_eq!(hb.run_count, 1);
        assert!(hb.enabled);

        assert!(add_schedule_file(&path, "Bad", "password is secret", "interval", Some(5), None, now_utc, ist).is_err());

        let after_del = delete_schedule_file(&path, &items[0].id, now_utc).unwrap();
        assert_eq!(after_del.len(), 1);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn startup_command_and_staged_installer_guard() {
        let exe = std::path::Path::new(r"C:\Program Files\Freefall Desktop\FreefallDesktop.exe");
        assert_eq!(
            format_startup_command(exe),
            "\"C:\\Program Files\\Freefall Desktop\\FreefallDesktop.exe\" --minimized"
        );

        let dir = std::env::temp_dir().join(format!("ff_upd_guard_{}", std::process::id()));
        let updates = dir.join("updates");
        let outside = dir.join("outside");
        std::fs::create_dir_all(&updates).unwrap();
        std::fs::create_dir_all(&outside).unwrap();
        let good = updates.join("FreefallDesktop-Setup-0.5.0.exe");
        let bad_ext = updates.join("payload.bat");
        let bad_dir = outside.join("evil.exe");
        std::fs::write(&good, b"MZ").unwrap();
        std::fs::write(&bad_ext, b"echo hi").unwrap();
        std::fs::write(&bad_dir, b"MZ").unwrap();

        assert!(is_safe_staged_installer(&good, &updates));
        assert!(!is_safe_staged_installer(&bad_ext, &updates));
        assert!(!is_safe_staged_installer(&bad_dir, &updates));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn update_state_file_roundtrip_and_label_formatting() {
        let dir = std::env::temp_dir().join(format!("ff_upd_state_{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("update_state.json");
        let now_u = 1_767_254_400.0;
        let json = format!(
            "\u{feff}{{\"current_version\":\"0.4.0\",\"status\":\"available\",\"latest_version\":\"0.5.0\",\"message\":\"New build\",\"notes_url\":\"https://github.com/test/rel\",\"downloaded_path\":\"\",\"last_checked_at\":{}}}",
            now_u - 720.0
        );
        std::fs::write(&path, json).unwrap();
        let snap = load_update_state_file(&path, true, now_u);
        assert_eq!(snap.status, "available");
        assert_eq!(snap.latest_version, "0.5.0");
        assert_eq!(snap.last_checked_label, "12m ago");
        assert!(snap.auto_check);
        let _ = std::fs::remove_dir_all(&dir);
    }
}

/// Zero-dependency strict base64 decoder (tolerates optional `data:...;base64,` prefix & whitespace).
pub fn encode_base64(bytes: &[u8]) -> String {
    const LUT: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
    for chunk in bytes.chunks(3) {
        let b0 = chunk[0] as u32;
        let b1 = if chunk.len() > 1 { chunk[1] as u32 } else { 0 };
        let b2 = if chunk.len() > 2 { chunk[2] as u32 } else { 0 };
        let n = (b0 << 16) | (b1 << 8) | b2;
        out.push(LUT[((n >> 18) & 0x3F) as usize] as char);
        out.push(LUT[((n >> 12) & 0x3F) as usize] as char);
        out.push(if chunk.len() > 1 { LUT[((n >> 6) & 0x3F) as usize] as char } else { '=' });
        out.push(if chunk.len() > 2 { LUT[(n & 0x3F) as usize] as char } else { '=' });
    }
    out
}

/// Extract normalized `[0..1]` target coordinates and a human-readable label
/// from a brain action line (`click 640 360`, `doubleclick ...`, `drag ...`, etc.).
pub fn parse_theater_target_from_cmd(
    line: &str,
    screen_w: f64,
    screen_h: f64,
    app: &str,
    prev: Option<(f64, f64)>,
) -> Option<TheaterTarget> {
    let trimmed = line.trim();
    if trimmed.is_empty() {
        return None;
    }
    let mut parts = trimmed.split_whitespace();
    let verb = parts.next()?.to_ascii_lowercase();
    let label_verb = match verb.as_str() {
        "click" => "Click",
        "doubleclick" | "double_click" => "Double-click",
        "rightclick" | "right_click" => "Right-click",
        "move" | "hover" => "Move",
        "drag" => "Drag",
        "scroll" => "Scroll",
        _ => return None,
    };
    let nums: Vec<f64> = parts
        .filter_map(|tok| tok.trim_matches(|c: char| !c.is_ascii_digit() && c != '.' && c != '-').parse::<f64>().ok())
        .collect();
    if nums.len() < 2 {
        return None;
    }
    let (raw_x, raw_y) = if verb == "drag" && nums.len() >= 4 {
        (nums[2], nums[3])
    } else {
        (nums[0], nums[1])
    };
    let w = screen_w.max(1.0);
    let h = screen_h.max(1.0);
    let (x_norm, y_norm) = if raw_x <= 1.0 && raw_y <= 1.0 && raw_x >= 0.0 && raw_y >= 0.0 {
        (raw_x, raw_y)
    } else {
        (raw_x / w, raw_y / h)
    };
    let x_norm = x_norm.clamp(0.02, 0.98);
    let y_norm = y_norm.clamp(0.02, 0.98);
    let (prev_x_norm, prev_y_norm) = match prev {
        Some((px, py)) => (Some(px.clamp(0.02, 0.98)), Some(py.clamp(0.02, 0.98))),
        None => (None, None),
    };
    Some(TheaterTarget {
        x_norm,
        y_norm,
        prev_x_norm,
        prev_y_norm,
        label: format!("{label_verb} ({:.0}, {:.0})", raw_x, raw_y),
        app: app.to_string(),
    })
}

pub fn decode_base64(input: &str) -> Result<Vec<u8>, String> {
    let body = input
        .split_once(";base64,")
        .map(|(_, rest)| rest)
        .unwrap_or(input);
    let clean: Vec<u8> = body.bytes().filter(|b| !b.is_ascii_whitespace()).collect();
    if clean.is_empty() {
        return Ok(Vec::new());
    }
    if !clean.len().is_multiple_of(4) {
        return Err("invalid base64 length".into());
    }
    let val = |c: u8| -> Result<u8, String> {
        match c {
            b'A'..=b'Z' => Ok(c - b'A'),
            b'a'..=b'z' => Ok(c - b'a' + 26),
            b'0'..=b'9' => Ok(c - b'0' + 52),
            b'+' => Ok(62),
            b'/' => Ok(63),
            _ => Err(format!("invalid base64 byte: {c}")),
        }
    };
    let mut out = Vec::with_capacity((clean.len() / 4) * 3);
    for chunk in clean.chunks_exact(4) {
        let a = val(chunk[0])?;
        let b = val(chunk[1])?;
        out.push((a << 2) | (b >> 4));
        if chunk[2] != b'=' {
            let c = val(chunk[2])?;
            out.push(((b & 0x0F) << 4) | (c >> 2));
            if chunk[3] != b'=' {
                let d = val(chunk[3])?;
                out.push(((c & 0x03) << 6) | d);
            }
        }
    }
    Ok(out)
}

/// Strip directory traversal, invalid Windows chars, and neutralize dangerous executable extensions.
pub fn sanitize_drop_filename(raw: &str) -> String {
    let base = raw.rsplit(['/', '\\']).next().unwrap_or("attachment");
    let filtered: String = base
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || matches!(c, '.' | '-' | '_' | ' ') {
                c
            } else {
                '_'
            }
        })
        .collect();
    let trimmed = filtered.trim().trim_matches('.');
    let mut name = if trimmed.is_empty() {
        "attachment.bin".to_string()
    } else {
        trimmed.chars().take(90).collect::<String>()
    };
    let low = name.to_ascii_lowercase();
    for bad in [".exe", ".dll", ".bat", ".cmd", ".ps1", ".vbs", ".msi", ".js", ".scr", ".reg", ".lnk"] {
        if low.ends_with(bad) {
            name.push_str(".txt");
            break;
        }
    }
    name
}

// ── Tier 2A: MCP Integrations Marketplace Store (UTF-8 without BOM, zero secrets) ──

struct McpCatalogPreset {
    id: &'static str,
    name: &'static str,
    description: &'static str,
    command: &'static str,
    args: &'static [&'static str],
    token_env: &'static str,
}

const MCP_CATALOG_PRESETS: &[McpCatalogPreset] = &[
    McpCatalogPreset {
        id: "filesystem",
        name: "Local Files",
        description: "Browse & edit files across Documents via MCP",
        command: "npx",
        args: &["-y", "@modelcontextprotocol/server-filesystem", "<USER_DOCS>"],
        token_env: "",
    },
    McpCatalogPreset {
        id: "github",
        name: "GitHub",
        description: "Issues, pull requests, repos & code search",
        command: "npx",
        args: &["-y", "@modelcontextprotocol/server-github"],
        token_env: "GITHUB_PERSONAL_ACCESS_TOKEN",
    },
    McpCatalogPreset {
        id: "playwright",
        name: "Playwright Browser",
        description: "Headless browser automation & scraping",
        command: "npx",
        args: &["-y", "@playwright/mcp@latest"],
        token_env: "",
    },
    McpCatalogPreset {
        id: "memory",
        name: "Knowledge Memory",
        description: "Persistent entity-relation knowledge graph",
        command: "npx",
        args: &["-y", "@modelcontextprotocol/server-memory"],
        token_env: "",
    },
    McpCatalogPreset {
        id: "tavily",
        name: "Tavily Web Search",
        description: "Live AI web search & page extraction",
        command: "npx",
        args: &["-y", "tavily-mcp@latest"],
        token_env: "TAVILY_API_KEY",
    },
];

pub fn mcp_token_env_for(id: &str) -> Option<&'static str> {
    let target = id.trim().to_ascii_lowercase();
    MCP_CATALOG_PRESETS
        .iter()
        .find(|p| p.id == target && !p.token_env.is_empty())
        .map(|p| p.token_env)
}

pub fn normalize_mcp_http_url(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err("Server URL is required.".into());
    }
    if trimmed.chars().any(|c| c.is_whitespace() || c.is_control()) {
        return Err("Server URL must not contain spaces or control characters.".into());
    }
    let (scheme, rest) = trimmed
        .split_once("://")
        .ok_or_else(|| "Server URL must start with https:// (or loopback http://127.0.0.1).".to_string())?;
    let scheme_low = scheme.to_ascii_lowercase();
    if scheme_low != "https" && scheme_low != "http" {
        return Err("Server URL must use https:// (or loopback http://).".into());
    }
    let authority = rest.split('/').next().unwrap_or("");
    if authority.is_empty() || authority.contains('@') {
        return Err("Server URL must include a host and must not contain embedded credentials.".into());
    }
    let host = if authority.starts_with('[') {
        authority
            .split(']')
            .next()
            .unwrap_or("")
            .trim_start_matches('[')
            .to_ascii_lowercase()
    } else {
        authority.split(':').next().unwrap_or("").to_ascii_lowercase()
    };
    let is_loopback = host == "localhost" || host == "127.0.0.1" || host == "::1";
    if scheme_low == "http" && !is_loopback {
        return Err("Remote MCP server URL must use https:// (http:// is allowed on localhost only).".into());
    }
    Ok(trimmed.to_string())
}

fn read_mcp_json_doc(path: &std::path::Path) -> serde_json::Map<String, Value> {
    let raw = match std::fs::read_to_string(path) {
        Ok(s) => s,
        Err(_) => return serde_json::Map::new(),
    };
    let clean = raw.trim_start_matches('\u{feff}');
    let parsed: Value = match serde_json::from_str(clean) {
        Ok(v) => v,
        Err(_) => return serde_json::Map::new(),
    };
    parsed
        .get("servers")
        .or_else(|| parsed.get("mcpServers"))
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default()
}

fn write_json_utf8_atomic(path: &std::path::Path, content: &str) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| format!("create dir: {e}"))?;
    }
    let tmp = path.with_extension("json.tmp");
    std::fs::write(&tmp, content.as_bytes()).map_err(|e| format!("write tmp: {e}"))?;
    std::fs::rename(&tmp, path).or_else(|_| {
        std::fs::copy(&tmp, path)
            .map(|_| {
                let _ = std::fs::remove_file(&tmp);
            })
            .map_err(|e| format!("save file: {e}"))
    })
}

fn write_mcp_json_doc(path: &std::path::Path, servers: serde_json::Map<String, Value>) -> Result<(), String> {
    let mut root = serde_json::Map::new();
    root.insert("servers".into(), Value::Object(servers));
    let json = serde_json::to_string_pretty(&Value::Object(root)).map_err(|e| format!("serialize mcp: {e}"))?;
    write_json_utf8_atomic(path, &format!("{json}\n"))
}

pub fn load_mcp_integrations(
    path: &std::path::Path,
    env_keys: &std::collections::BTreeSet<String>,
) -> Vec<McpIntegrationItem> {
    let servers = read_mcp_json_doc(path);
    let mut out = Vec::new();
    let mut seen = std::collections::BTreeSet::new();
    for preset in MCP_CATALOG_PRESETS {
        seen.insert(preset.id.to_string());
        let entry = servers.get(preset.id).and_then(Value::as_object);
        let configured = entry.is_some();
        let enabled = entry
            .and_then(|e| e.get("enabled").and_then(Value::as_bool))
            .unwrap_or(configured);
        let has_token = !preset.token_env.is_empty() && env_keys.contains(preset.token_env);
        out.push(McpIntegrationItem {
            id: preset.id.into(),
            name: preset.name.into(),
            description: preset.description.into(),
            transport: "stdio".into(),
            enabled,
            configured,
            token_env: preset.token_env.into(),
            has_token,
            url: String::new(),
            custom: false,
        });
    }
    for (name, val) in servers {
        if seen.contains(&name) {
            continue;
        }
        let Some(obj) = val.as_object() else { continue };
        let url = obj.get("url").and_then(Value::as_str).unwrap_or("").trim().to_string();
        let transport = obj
            .get("transport")
            .and_then(Value::as_str)
            .unwrap_or(if url.is_empty() { "stdio" } else { "http" })
            .to_ascii_lowercase();
        let enabled = obj.get("enabled").and_then(Value::as_bool).unwrap_or(true);
        out.push(McpIntegrationItem {
            id: name.clone(),
            name,
            description: if url.is_empty() {
                format!("Custom {transport} server")
            } else {
                url.clone()
            },
            transport,
            enabled,
            configured: true,
            token_env: String::new(),
            has_token: false,
            url,
            custom: true,
        });
    }
    out
}

pub fn toggle_mcp_integration_file(
    path: &std::path::Path,
    id: &str,
    enabled: bool,
    user_docs: &str,
) -> Result<(), String> {
    let clean_id = id.trim();
    if clean_id.is_empty() {
        return Err("Integration ID is required.".into());
    }
    let mut servers = read_mcp_json_doc(path);
    if let Some(existing) = servers.get_mut(clean_id).and_then(Value::as_object_mut) {
        existing.insert("enabled".into(), Value::Bool(enabled));
        return write_mcp_json_doc(path, servers);
    }
    let preset = MCP_CATALOG_PRESETS
        .iter()
        .find(|p| p.id.eq_ignore_ascii_case(clean_id))
        .ok_or_else(|| format!("Unknown MCP integration: {clean_id}"))?;
    let args: Vec<Value> = preset
        .args
        .iter()
        .map(|a| {
            if *a == "<USER_DOCS>" {
                Value::String(user_docs.to_string())
            } else {
                Value::String((*a).to_string())
            }
        })
        .collect();
    let mut entry = serde_json::Map::new();
    entry.insert("transport".into(), Value::String("stdio".into()));
    entry.insert("command".into(), Value::String(preset.command.into()));
    entry.insert("args".into(), Value::Array(args));
    entry.insert("env".into(), Value::Object(serde_json::Map::new()));
    entry.insert("enabled".into(), Value::Bool(enabled));
    servers.insert(preset.id.into(), Value::Object(entry));
    write_mcp_json_doc(path, servers)
}

pub fn add_custom_mcp_file(path: &std::path::Path, name: &str, url: &str) -> Result<(), String> {
    let clean_name = name.trim();
    if !(2..=32).contains(&clean_name.len())
        || !clean_name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
    {
        return Err("Server name must be 2-32 letters, digits, '-' or '_'.".into());
    }
    let clean_url = normalize_mcp_http_url(url)?;
    let mut servers = read_mcp_json_doc(path);
    let mut entry = serde_json::Map::new();
    entry.insert("transport".into(), Value::String("http".into()));
    entry.insert("url".into(), Value::String(clean_url));
    entry.insert("enabled".into(), Value::Bool(true));
    servers.insert(clean_name.into(), Value::Object(entry));
    write_mcp_json_doc(path, servers)
}

pub fn remove_mcp_integration_file(path: &std::path::Path, id: &str) -> Result<(), String> {
    let clean_id = id.trim();
    if !path.is_file() {
        return Ok(());
    }
    let mut servers = read_mcp_json_doc(path);
    if servers.remove(clean_id).is_some() {
        write_mcp_json_doc(path, servers)?;
    }
    Ok(())
}

// ── Tier 2B: Live Schedules Store (matches src/freefall/scheduler.py schema) ──

const MAX_SCHEDULES: usize = 64;

#[derive(Debug, Clone, Serialize, Deserialize)]
struct ScheduleFileRecord {
    id: String,
    name: String,
    action: String,
    #[serde(default = "default_sched_kind")]
    kind: String,
    #[serde(default)]
    every_minutes: u32,
    #[serde(default)]
    daily_hhmm: String,
    #[serde(default)]
    run_at: f64,
    #[serde(default = "default_true")]
    enabled: bool,
    #[serde(default)]
    created_at: f64,
    #[serde(default)]
    last_run_at: f64,
    #[serde(default)]
    next_run_at: f64,
    #[serde(default)]
    run_count: u64,
    #[serde(default)]
    error_streak: u32,
    #[serde(default = "default_max_errors")]
    max_errors: u32,
    #[serde(default)]
    last_status: String,
}

fn default_sched_kind() -> String {
    "interval".into()
}
fn default_true() -> bool {
    true
}
fn default_max_errors() -> u32 {
    3
}

fn parse_hhmm(raw: &str) -> Result<(u32, u32), String> {
    let trimmed = raw.trim();
    let (h_s, m_s) = trimmed
        .split_once(':')
        .ok_or_else(|| "Daily time must use HH:MM (24-hour format).".to_string())?;
    let h: u32 = h_s
        .parse()
        .map_err(|_| "Daily hour must be 00-23.".to_string())?;
    let m: u32 = m_s
        .parse()
        .map_err(|_| "Daily minute must be 00-59.".to_string())?;
    if h > 23 || m > 59 {
        return Err("Daily time must be between 00:00 and 23:59.".into());
    }
    Ok((h, m))
}

pub fn compute_schedule_next_run(
    kind: &str,
    every_minutes: u32,
    daily_hhmm: &str,
    run_at: f64,
    now_unix: f64,
    local_offset_secs: i64,
) -> Result<f64, String> {
    match kind {
        "once" => Ok(if run_at > 0.0 { run_at } else { now_unix + 60.0 }),
        "daily" => {
            let (hh, mm) = parse_hhmm(daily_hhmm)?;
            let local_now = now_unix.floor() as i64 + local_offset_secs;
            let day_start_local = local_now.div_euclid(86_400) * 86_400;
            let mut target_utc = (day_start_local + (hh as i64) * 3600 + (mm as i64) * 60 - local_offset_secs) as f64;
            if target_utc <= now_unix + 1.0 {
                target_utc += 86_400.0;
            }
            Ok(target_utc)
        }
        _ => {
            let mins = every_minutes.clamp(1, 10_080);
            Ok(now_unix + (mins as f64) * 60.0)
        }
    }
}

fn format_next_run_label(rec: &ScheduleFileRecord, now_unix: f64) -> String {
    if !rec.enabled {
        return if rec.error_streak >= rec.max_errors {
            "Paused (errors)".into()
        } else {
            "Paused".into()
        };
    }
    let prefix = if rec.kind == "daily" {
        format!("Daily {}", rec.daily_hhmm)
    } else if rec.kind == "once" {
        "Once".into()
    } else {
        format!("Every {}m", rec.every_minutes.max(1))
    };
    if rec.next_run_at <= 0.0 {
        return prefix;
    }
    let delta = rec.next_run_at - now_unix;
    if delta <= 0.0 {
        return format!("{prefix} · Due now");
    }
    let mins = (delta / 60.0).ceil() as u64;
    if mins >= 60 {
        let h = mins / 60;
        let m = mins % 60;
        if m == 0 {
            format!("{prefix} · in {h}h")
        } else {
            format!("{prefix} · in {h}h {m}m")
        }
    } else {
        format!("{prefix} · in {mins}m")
    }
}

fn read_schedule_records(path: &std::path::Path) -> Vec<ScheduleFileRecord> {
    let raw = match std::fs::read_to_string(path) {
        Ok(s) => s,
        Err(_) => return Vec::new(),
    };
    let clean = raw.trim_start_matches('\u{feff}');
    serde_json::from_str::<Vec<ScheduleFileRecord>>(clean).unwrap_or_default()
}

fn write_schedule_records(path: &std::path::Path, records: &[ScheduleFileRecord]) -> Result<(), String> {
    let json = serde_json::to_string_pretty(records).map_err(|e| format!("serialize schedules: {e}"))?;
    write_json_utf8_atomic(path, &format!("{json}\n"))
}

fn records_to_items(records: &[ScheduleFileRecord], now_unix: f64) -> Vec<ScheduleItem> {
    records
        .iter()
        .map(|r| ScheduleItem {
            id: r.id.clone(),
            name: r.name.clone(),
            action: r.action.clone(),
            kind: r.kind.clone(),
            every_minutes: r.every_minutes,
            daily_hhmm: r.daily_hhmm.clone(),
            enabled: r.enabled,
            run_count: r.run_count,
            error_streak: r.error_streak,
            last_status: r.last_status.clone(),
            next_run_label: format_next_run_label(r, now_unix),
            next_run_at: r.next_run_at,
        })
        .collect()
}

pub fn load_schedules_file(path: &std::path::Path, now_unix: f64) -> Vec<ScheduleItem> {
    records_to_items(&read_schedule_records(path), now_unix)
}

#[allow(clippy::too_many_arguments)]
pub fn add_schedule_file(
    path: &std::path::Path,
    name: &str,
    action: &str,
    kind: &str,
    every_minutes: Option<u32>,
    daily_hhmm: Option<&str>,
    now_unix: f64,
    local_offset_secs: i64,
) -> Result<Vec<ScheduleItem>, String> {
    let clean_name: String = name.trim().chars().filter(|c| !c.is_control()).take(80).collect();
    let clean_action: String = action.trim().chars().filter(|c| !c.is_control()).take(320).collect();
    if clean_name.is_empty() || clean_action.is_empty() {
        return Err("Automation name and task/action are required.".into());
    }
    if looks_like_secret_note(&clean_name) || looks_like_secret_note(&clean_action) {
        return Err("Refused to store sensitive secret or key inside a schedule.".into());
    }
    let mut records = read_schedule_records(path);
    if records.len() >= MAX_SCHEDULES {
        return Err(format!("Maximum {MAX_SCHEDULES} automations reached."));
    }
    let norm_kind = if kind.eq_ignore_ascii_case("daily") {
        "daily"
    } else {
        "interval"
    };
    let hhmm = if norm_kind == "daily" {
        let (h, m) = parse_hhmm(daily_hhmm.unwrap_or(""))?;
        format!("{h:02}:{m:02}")
    } else {
        String::new()
    };
    let mins = if norm_kind == "interval" {
        let v = every_minutes.unwrap_or(60);
        if !(1..=10_080).contains(&v) {
            return Err("Interval must be between 1 and 10080 minutes.".into());
        }
        v
    } else {
        0
    };
    let next_run_at = compute_schedule_next_run(norm_kind, mins, &hhmm, 0.0, now_unix, local_offset_secs)?;
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let id = format!("{:08x}", ((nanos ^ (records.len() as u128 * 2_654_435_761)) & 0xFFFF_FFFF) as u32);
    records.push(ScheduleFileRecord {
        id,
        name: clean_name,
        action: clean_action,
        kind: norm_kind.into(),
        every_minutes: mins,
        daily_hhmm: hhmm,
        run_at: 0.0,
        enabled: true,
        created_at: now_unix,
        last_run_at: 0.0,
        next_run_at,
        run_count: 0,
        error_streak: 0,
        max_errors: 3,
        last_status: String::new(),
    });
    write_schedule_records(path, &records)?;
    Ok(records_to_items(&records, now_unix))
}

pub fn toggle_schedule_file(
    path: &std::path::Path,
    id: &str,
    enabled: bool,
    now_unix: f64,
    local_offset_secs: i64,
) -> Result<Vec<ScheduleItem>, String> {
    let mut records = read_schedule_records(path);
    let mut changed = false;
    for r in &mut records {
        if r.id == id.trim() {
            r.enabled = enabled;
            if enabled {
                r.error_streak = 0;
                r.next_run_at =
                    compute_schedule_next_run(&r.kind, r.every_minutes, &r.daily_hhmm, r.run_at, now_unix, local_offset_secs)?;
            }
            changed = true;
            break;
        }
    }
    if changed {
        write_schedule_records(path, &records)?;
    }
    Ok(records_to_items(&records, now_unix))
}

pub fn delete_schedule_file(path: &std::path::Path, id: &str, now_unix: f64) -> Result<Vec<ScheduleItem>, String> {
    let mut records = read_schedule_records(path);
    let before = records.len();
    records.retain(|r| r.id != id.trim());
    if records.len() != before {
        write_schedule_records(path, &records)?;
    }
    Ok(records_to_items(&records, now_unix))
}

pub fn due_schedules_from_file(path: &std::path::Path, now_unix: f64) -> Vec<ScheduleItem> {
    let records = read_schedule_records(path);
    let due: Vec<ScheduleFileRecord> = records
        .into_iter()
        .filter(|r| r.enabled && r.next_run_at > 0.0 && r.next_run_at <= now_unix)
        .collect();
    records_to_items(&due, now_unix)
}

pub fn record_schedule_run_file(
    path: &std::path::Path,
    id: &str,
    ok: bool,
    status: &str,
    now_unix: f64,
    local_offset_secs: i64,
) -> Result<Vec<ScheduleItem>, String> {
    let mut records = read_schedule_records(path);
    let mut changed = false;
    for r in &mut records {
        if r.id == id.trim() {
            r.last_run_at = now_unix;
            r.run_count = r.run_count.saturating_add(1);
            r.last_status = status.chars().take(160).collect();
            if ok {
                r.error_streak = 0;
            } else {
                r.error_streak = r.error_streak.saturating_add(1);
                if r.error_streak >= r.max_errors.max(1) {
                    r.enabled = false;
                }
            }
            if r.kind == "once" {
                r.enabled = false;
                r.next_run_at = 0.0;
            } else if r.enabled {
                r.next_run_at =
                    compute_schedule_next_run(&r.kind, r.every_minutes, &r.daily_hhmm, r.run_at, now_unix, local_offset_secs)
                        .unwrap_or(now_unix + 3600.0);
            }
            changed = true;
            break;
        }
    }
    if changed {
        write_schedule_records(path, &records)?;
    }
    Ok(records_to_items(&records, now_unix))
}

// ── Tier 3: Startup Command & Signed Auto-Update State Helpers ──

pub fn format_startup_command(exe_path: &std::path::Path) -> String {
    format!("\"{}\" --minimized", exe_path.to_string_lossy())
}

pub fn is_safe_staged_installer(installer_path: &std::path::Path, allowed_updates_dir: &std::path::Path) -> bool {
    if !installer_path.is_file() {
        return false;
    }
    let is_exe = installer_path
        .extension()
        .and_then(|e| e.to_str())
        .is_some_and(|e| e.eq_ignore_ascii_case("exe"));
    if !is_exe {
        return false;
    }
    let (Ok(canon_file), Ok(canon_dir)) = (
        std::fs::canonicalize(installer_path),
        std::fs::canonicalize(allowed_updates_dir),
    ) else {
        return false;
    };
    canon_file.starts_with(&canon_dir)
}

fn format_checked_ago(last_checked_at: f64, now_unix: f64) -> String {
    if last_checked_at <= 0.0 {
        return "Never".into();
    }
    let age = (now_unix - last_checked_at).max(0.0);
    if age < 60.0 {
        "Just now".into()
    } else if age < 3600.0 {
        format!("{}m ago", (age / 60.0).floor() as u64)
    } else if age < 86_400.0 {
        format!("{}h ago", (age / 3600.0).floor() as u64)
    } else {
        format!("{}d ago", (age / 86_400.0).floor() as u64)
    }
}

pub fn load_update_state_file(path: &std::path::Path, auto_check: bool, now_unix: f64) -> UpdateStatusSnapshot {
    let raw = match std::fs::read_to_string(path) {
        Ok(s) => s,
        Err(_) => return UpdateStatusSnapshot::idle(auto_check),
    };
    let clean = raw.trim_start_matches('\u{feff}');
    let parsed: Value = match serde_json::from_str(clean) {
        Ok(v) => v,
        Err(_) => return UpdateStatusSnapshot::idle(auto_check),
    };
    let s = |k: &str, d: &str| {
        parsed
            .get(k)
            .and_then(Value::as_str)
            .unwrap_or(d)
            .to_string()
    };
    let last_ts = parsed.get("last_checked_at").and_then(Value::as_f64).unwrap_or(0.0);
    UpdateStatusSnapshot {
        current_version: s("current_version", DESKTOP_APP_VERSION),
        status: s("status", "idle"),
        latest_version: s("latest_version", ""),
        message: s("message", "Ready to check for signed updates"),
        notes_url: s("notes_url", ""),
        downloaded_path: s("downloaded_path", ""),
        auto_check,
        last_checked_label: format_checked_ago(last_ts, now_unix),
    }
}

#[cfg(test)]
mod theater_tests {
    use super::*;

    #[test]
    fn encode_decode_base64_roundtrip() {
        let sample = b"Cosmic Live Execution Theater 2026!";
        let enc = encode_base64(sample);
        let dec = decode_base64(&enc).expect("roundtrip decode");
        assert_eq!(dec, sample);
    }

    #[test]
    fn parse_theater_target_extracts_normalized_click() {
        let t = parse_theater_target_from_cmd("click 683 384", 1366.0, 768.0, "Chrome", Some((0.2, 0.8)))
            .expect("target parsed");
        assert!((t.x_norm - 0.5).abs() < 0.01);
        assert!((t.y_norm - 0.5).abs() < 0.01);
        assert_eq!(t.prev_x_norm, Some(0.2));
        assert_eq!(t.app, "Chrome");
        assert!(t.label.contains("Click"));
        assert!(parse_theater_target_from_cmd("type hello world", 1366.0, 768.0, "Notepad", None).is_none());
    }

    #[test]
    fn js_action_parses_theater_commands() {
        let a: JsAction = serde_json::from_str(r#"{"type":"capture_theater_preview"}"#).expect("capture");
        assert!(matches!(a, JsAction::CaptureTheaterPreview));
        let b: JsAction = serde_json::from_str(r#"{"type":"take_over"}"#).expect("take_over");
        assert!(matches!(b, JsAction::TakeOver));
    }
}
