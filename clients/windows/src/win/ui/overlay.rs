//! Click-through transparent layered GDI+ overlay replicating Freefall's
//! macOS Drop Buddy, floating Pills, Confirmation Pill, and Screen Markup (`x-draw`).
//!
//! Uses `WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE`
//! and `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` so Freefall's overlay
//! never steals focus and never leaks into AI screenshots.

use std::cell::RefCell;
use std::ffi::c_void;
use std::rc::Rc;
use std::sync::mpsc::Sender;

use windows::Win32::Foundation::{COLORREF, HINSTANCE, HWND, LPARAM, LRESULT, POINT, SIZE, WPARAM};
use windows::Win32::Graphics::Gdi::{
    AC_SRC_ALPHA, AC_SRC_OVER, BI_RGB, BITMAPINFO, BITMAPINFOHEADER, BLENDFUNCTION, CreateCompatibleDC,
    CreateDIBSection, DIB_RGB_COLORS, DeleteDC, DeleteObject, HBITMAP, HDC, HGDIOBJ, SelectObject,
};
use windows::Win32::Graphics::GdiPlus::{
    DashStyleDash, DashStyleSolid, FillModeWinding, GdipAddPathArc, GdipAddPathBezier, GdipAddPathLine,
    GdipClosePathFigure, GdipCreateFont, GdipCreateFontFamilyFromName, GdipCreateFromHDC, GdipCreateLineBrush,
    GdipCreatePath, GdipCreatePen1, GdipCreateSolidFill, GdipCreateStringFormat, GdipDeleteBrush, GdipDeleteFont,
    GdipDeleteFontFamily, GdipDeleteGraphics, GdipDeletePath, GdipDeletePen, GdipDeleteStringFormat, GdipDrawEllipse,
    GdipDrawLine, GdipDrawLines, GdipDrawPath, GdipDrawString, GdipFillEllipse, GdipFillPath, GdipFillPolygon,
    GdipFillRectangle, GdipGraphicsClear, GdipMeasureString, GdipResetWorldTransform, GdipSetPenDashStyle,
    GdipSetSmoothingMode, GdipSetStringFormatAlign, GdipSetStringFormatLineAlign, GdipSetTextRenderingHint,
    GdiplusShutdown, GdiplusStartup, GdiplusStartupInput, GpBrush, GpFont, GpFontFamily,
    GpGraphics, GpLineGradient, GpPath, GpPen, GpSolidFill, GpStringFormat, PointF, RectF,
    SmoothingModeAntiAlias, StringAlignmentCenter, StringAlignmentNear, TextRenderingHintAntiAliasGridFit, UnitPixel,
    WrapModeTileFlipXY,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::UI::WindowsAndMessaging::{
    CS_HREDRAW, CS_VREDRAW, CreateWindowExW, DefWindowProcW, DestroyWindow, GWL_EXSTYLE, GetSystemMetrics,
    GetWindowLongPtrW, HWND_TOPMOST, LoadCursorW, RegisterClassW, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN,
    SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SW_SHOWNOACTIVATE, SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOSIZE,
    SetWindowDisplayAffinity, SetWindowLongPtrW, SetWindowPos, ShowWindow, ULW_ALPHA, UpdateLayeredWindow,
    WDA_EXCLUDEFROMCAPTURE, WDA_NONE, WM_LBUTTONDOWN, WNDCLASSW, WS_EX_LAYERED, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST, WS_EX_TRANSPARENT, WS_POPUP,
};
use windows::core::{PCWSTR, w};

use crate::ui_state::{
    BUDDY_SIZE, BuddyAction, BuddyState, DrawShape, HitKind, InteractiveTarget, OverlayState, PILL_GAP,
};

pub struct OverlayWindow {
    hwnd: HWND,
    gdiplus_token: usize,
    hdc_screen: HDC,
    hdc_mem: HDC,
    dib: HBITMAP,
    old_obj: HGDIOBJ,
    origin_x: i32,
    origin_y: i32,
    width: i32,
    height: i32,
    transparent_mouse: bool,
    visible_to_capture: bool,
    font_family: *mut GpFontFamily,
    font_label: *mut GpFont,
    font_mono: *mut GpFont,
    font_card: *mut GpFont,
    fmt_center: *mut GpStringFormat,
    fmt_left: *mut GpStringFormat,
    state: Rc<RefCell<OverlayState>>,
}

impl OverlayWindow {
    pub fn create(
        state: Rc<RefCell<OverlayState>>,
        hit_tx: Sender<HitKind>,
    ) -> Result<Self, String> {
        // SAFETY: process-lifetime GDI+ initialization paired with GdiplusShutdown in Drop.
        let mut token = 0usize;
        let input = GdiplusStartupInput {
            GdiplusVersion: 1,
            ..Default::default()
        };
        unsafe {
            let st = GdiplusStartup(&mut token, &input, std::ptr::null_mut());
            if st.0 != 0 {
                return Err(format!("GdiplusStartup failed: {}", st.0));
            }
        }

        // Virtual desktop bounds (physical pixels under PerMonitorV2 DPI).
        let (vx, vy, vw, vh) = unsafe {
            (
                GetSystemMetrics(SM_XVIRTUALSCREEN),
                GetSystemMetrics(SM_YVIRTUALSCREEN),
                GetSystemMetrics(SM_CXVIRTUALSCREEN).max(1280),
                GetSystemMetrics(SM_CYVIRTUALSCREEN).max(720),
            )
        };

        state.borrow_mut().screen_bounds = [vx as f64, vy as f64, vw as f64, vh as f64];

        let class_name = w!("CosmicOverlayClass");
        let hinstance = unsafe { GetModuleHandleW(None).ok().map(|m| HINSTANCE(m.0)).unwrap_or_default() };
        let wc = WNDCLASSW {
            style: CS_HREDRAW | CS_VREDRAW,
            lpfnWndProc: Some(overlay_wnd_proc),
            hInstance: hinstance,
            hCursor: unsafe { LoadCursorW(None, windows::Win32::UI::WindowsAndMessaging::IDC_ARROW).unwrap_or_default() },
            lpszClassName: class_name,
            ..Default::default()
        };
        unsafe { RegisterClassW(&wc) };

        let ctx_box = Box::new(OverlayWndCtx {
            state: state.clone(),
            hit_tx,
            origin_x: vx as f64,
            origin_y: vy as f64,
        });
        let ctx_ptr = Box::into_raw(ctx_box);

        let hwnd = unsafe {
            CreateWindowExW(
                WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
                class_name,
                w!("Cosmic Overlay"),
                WS_POPUP,
                vx,
                vy,
                vw,
                vh,
                None,
                None,
                Some(hinstance),
                Some(ctx_ptr as *const c_void),
            )
        }
        .map_err(|e| {
            // Reclaim boxed context if window creation failed.
            unsafe { drop(Box::from_raw(ctx_ptr)) };
            format!("CreateWindowExW overlay: {e}")
        })?;

        unsafe {
            let _ = SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE);
            let _ = ShowWindow(hwnd, SW_SHOWNOACTIVATE);
        }

        let (hdc_screen, hdc_mem, dib, old_obj) = create_dib_surface(vw, vh)?;
        let (font_family, font_label, font_mono, font_card, fmt_center, fmt_left) = create_fonts()?;

        Ok(OverlayWindow {
            hwnd,
            gdiplus_token: token,
            hdc_screen,
            hdc_mem,
            dib,
            old_obj,
            origin_x: vx,
            origin_y: vy,
            width: vw,
            height: vh,
            transparent_mouse: true,
            visible_to_capture: false,
            font_family,
            font_label,
            font_mono,
            font_card,
            fmt_center,
            fmt_left,
            state,
        })
    }

    pub fn hwnd(&self) -> HWND {
        self.hwnd
    }

    pub fn set_visible_to_capture(&mut self, on: bool) {
        if self.visible_to_capture == on {
            return;
        }
        self.visible_to_capture = on;
        self.state.borrow_mut().visible_to_capture = on;
        unsafe {
            let _ = SetWindowDisplayAffinity(
                self.hwnd,
                if on { WDA_NONE } else { WDA_EXCLUDEFROMCAPTURE },
            );
        }
    }

    /// Advance animation state to `now_s`, sync mouse pass-through for interactive
    /// pill buttons, and upload a fresh 32-bit ARGB frame via `UpdateLayeredWindow`.
    pub fn render(&mut self, now_s: f64) {
        let mut cursor = POINT::default();
        unsafe {
            let _ = windows::Win32::UI::WindowsAndMessaging::GetCursorPos(&mut cursor);
        }
        let cx = cursor.x as f64;
        let cy = cursor.y as f64;

        let wants_clicks = {
            let mut st = self.state.borrow_mut();
            st.tick(now_s, cx, cy);
            st.hit_test(cx, cy).is_some()
        };
        self.set_click_through(!wants_clicks);

        let st = &mut *self.state.borrow_mut();
        st.interactive_rects.clear();
        self.paint_frame(st, now_s);
    }

    fn set_click_through(&mut self, transparent: bool) {
        if self.transparent_mouse == transparent {
            return;
        }
        self.transparent_mouse = transparent;
        unsafe {
            let ex = GetWindowLongPtrW(self.hwnd, GWL_EXSTYLE);
            let next = if transparent {
                ex | (WS_EX_TRANSPARENT.0 as isize)
            } else {
                ex & !(WS_EX_TRANSPARENT.0 as isize)
            };
            SetWindowLongPtrW(self.hwnd, GWL_EXSTYLE, next);
            let _ = SetWindowPos(
                self.hwnd,
                Some(HWND_TOPMOST),
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            );
        }
    }

    fn paint_frame(&self, st: &mut OverlayState, now_s: f64) {
        let mut g: *mut GpGraphics = std::ptr::null_mut();
        unsafe {
            if GdipCreateFromHDC(self.hdc_mem, &mut g).0 != 0 || g.is_null() {
                return;
            }
            let _ = GdipSetSmoothingMode(g, SmoothingModeAntiAlias);
            let _ = GdipSetTextRenderingHint(g, TextRenderingHintAntiAliasGridFit);
            let _ = GdipGraphicsClear(g, 0x0000_0000);
        }

        let ox = self.origin_x as f32;
        let oy = self.origin_y as f32;

        // 0. Full-screen perimeter glow border disabled for a calm, uncluttered desktop.
        let _ = st.aura_intensity;

        // 1. DrawBoard primitives (`box`, `circle`, `arrow`, `step`, `label`, `card`, `answer`).
        for item in &st.board.items {
            let op = item.opacity(now_s);
            if op <= 0.01 {
                continue;
            }
            let argb = scale_alpha(item.argb, op);
            self.draw_board_item(g, item, argb, ox, oy);
        }

        // 2. Refined Cosmic Comet Tail (quadratic-smoothed 4-layer ribbon + twinkling star-dust).
        let t_len = st.trail.len();
        if t_len >= 2 {
            let n_seg = (t_len - 1) as f32;
            for i in 0..(t_len - 1) {
                let d0 = &st.trail[i];
                let d1 = &st.trail[i + 1];
                let d_prev = if i > 0 { &st.trail[i - 1] } else { d0 };
                let d_next = if i + 2 < t_len { &st.trail[i + 2] } else { d1 };
                let t0 = i as f32 / n_seg;
                let t1 = (i as f32 + 1.0) / n_seg;
                let a_base = ((d0.alpha + d1.alpha) * 0.5).clamp(0.0, 1.0) as f32;

                // 3-step smooth Catmull-Rom interpolation per segment (eliminates kinks on fast turns).
                let steps = 3usize;
                for s in 0..steps {
                    let u0 = s as f32 / steps as f32;
                    let u1 = (s + 1) as f32 / steps as f32;
                    let t = t0 + (t1 - t0) * u1;
                    let rgb = if t < 0.48 {
                        lerp_rgb(0x00EA_B865, 0x003B_82F6, t / 0.48)
                    } else {
                        lerp_rgb(0x003B_82F6, 0x00A8_DCFF, (t - 0.48) / 0.52)
                    };
                    let [sx0, sy0] = catmull_point(
                        [d_prev.x as f32 - ox, d_prev.y as f32 - oy],
                        [d0.x as f32 - ox, d0.y as f32 - oy],
                        [d1.x as f32 - ox, d1.y as f32 - oy],
                        [d_next.x as f32 - ox, d_next.y as f32 - oy],
                        u0,
                    );
                    let [sx1, sy1] = catmull_point(
                        [d_prev.x as f32 - ox, d_prev.y as f32 - oy],
                        [d0.x as f32 - ox, d0.y as f32 - oy],
                        [d1.x as f32 - ox, d1.y as f32 - oy],
                        [d_next.x as f32 - ox, d_next.y as f32 - oy],
                        u1,
                    );
                    // Layer 1: Wide velvet ambient glow.
                    let a_glow = (a_base * t * t * 62.0).clamp(0.0, 80.0) as u32;
                    if a_glow > 2 {
                        draw_line(g, sx0, sy0, sx1, sy1, (a_glow << 24) | rgb, 2.0 + 14.0 * t);
                    }
                    // Layer 2: Primary silky tapered comet ribbon.
                    let a_mid = (a_base * (0.14 + 0.78 * t) * 224.0).clamp(0.0, 238.0) as u32;
                    if a_mid > 3 {
                        draw_line(g, sx0, sy0, sx1, sy1, (a_mid << 24) | rgb, 1.1 + 6.4 * t);
                    }
                    // Layer 3: Crisp luminous specular inner filament.
                    if t > 0.28 {
                        let kc = (t - 0.28) / 0.72;
                        let a_core = (a_base * kc * 228.0).clamp(0.0, 240.0) as u32;
                        let core_rgb = lerp_rgb(0x00BF_DBFE, 0x00FF_FFFF, kc);
                        draw_line(g, sx0, sy0, sx1, sy1, (a_core << 24) | core_rgb, 0.8 + 1.9 * kc);
                    }
                }
                // Layer 4: Twinkling sparse star-dust specks drifting cleanly along tail arc.
                if i % 2 == 1 && a_base > 0.14 {
                    let x0 = (d0.x as f32) - ox;
                    let y0 = (d0.y as f32) - oy;
                    let x1 = (d1.x as f32) - ox;
                    let y1 = (d1.y as f32) - oy;
                    let dx = x1 - x0;
                    let dy = y1 - y0;
                    let dist = (dx * dx + dy * dy).sqrt().max(1.0);
                    let off_s = if (i / 2) % 2 == 0 { 1.0f32 } else { -1.0f32 };
                    let drift = (5.0 + 7.5 * (1.0 - t1)) * off_s + ((now_s * 3.0 + i as f64).sin() as f32) * 1.8;
                    let px = x0 - (dy / dist) * drift;
                    let py = y0 + (dx / dist) * drift;
                    let sd_sz = 1.4 + 2.1 * t1;
                    let sd_rgb = if i % 4 == 1 { 0x00F5_C77A } else { 0x00A8_DCFF };
                    let sd_a = (a_base * (0.30 + 0.60 * t1) * 215.0).clamp(0.0, 230.0) as u32;
                    fill_ellipse(g, px - sd_sz * 0.5, py - sd_sz * 0.5, sd_sz, sd_sz, (sd_a << 24) | sd_rgb);
                }
            }
        } else if let Some(dot) = st.trail.back() {
            let a = ((dot.alpha * 140.0).clamp(0.0, 255.0)) as u32;
            let sz = dot.size as f32;
            fill_ellipse(
                g,
                (dot.x as f32) - ox - sz * 0.5,
                (dot.y as f32) - oy - sz * 0.5,
                sz,
                sz,
                (a << 24) | 0x007D_D3FC,
            );
        }
        if let Some([rx, ry, r_start]) = st.reticle {
            let age = (now_s - r_start).clamp(0.0, 1.25);
            let fade = 1.0 - (age / 1.25);
            if fade > 0.02 {
                let cx = (rx as f32) - ox;
                let cy = (ry as f32) - oy;
                let col = match st.buddy {
                    BuddyState::Done => 0x0010_B981,
                    BuddyState::Error => 0x00EF_4444,
                    _ => 0x00F5_9E0B,
                };
                let b_a = ((fade * 0.92 * 255.0) as u32) << 24;
                let half = 13.0 + (age as f32) * 3.0;
                let arm = 5.5;
                let bc = b_a | col;
                // 4-corner L-brackets.
                draw_line(g, cx - half, cy - half, cx - half + arm, cy - half, bc, 1.8);
                draw_line(g, cx - half, cy - half, cx - half, cy - half + arm, bc, 1.8);
                draw_line(g, cx + half - arm, cy - half, cx + half, cy - half, bc, 1.8);
                draw_line(g, cx + half, cy - half, cx + half, cy - half + arm, bc, 1.8);
                draw_line(g, cx - half, cy + half, cx - half + arm, cy + half, bc, 1.8);
                draw_line(g, cx - half, cy + half - arm, cx - half, cy + half, bc, 1.8);
                draw_line(g, cx + half - arm, cy + half, cx + half, cy + half, bc, 1.8);
                draw_line(g, cx + half, cy + half - arm, cx + half, cy + half, bc, 1.8);
            }
        }
        if let Some([rx, ry, start]) = st.ripple {
            // Smooth concentric sapphire + champagne-gold precision click rings.
            let k = ((now_s - start) / 0.58).clamp(0.0, 1.0) as f32;
            let rad1 = 7.0 + 24.0 * k;
            let a1 = ((0.88 * (1.0 - k)).clamp(0.0, 1.0) * 255.0) as u32;
            stroke_ellipse(g, (rx as f32) - ox - rad1, (ry as f32) - oy - rad1, rad1 * 2.0, rad1 * 2.0, (a1 << 24) | 0x007D_D3FC, 1.8);
            if k < 0.72 {
                let k2 = k / 0.72;
                let rad2 = 4.0 + 14.0 * k2;
                let a2 = ((0.82 * (1.0 - k2)).clamp(0.0, 1.0) * 255.0) as u32;
                stroke_ellipse(g, (rx as f32) - ox - rad2, (ry as f32) - oy - rad2, rad2 * 2.0, rad2 * 2.0, (a2 << 24) | 0x00EA_B865, 1.4);
            }
        }
        if let Some(bs) = st.burst_start
            && now_s - bs < 0.60
        {
            let k = ((now_s - bs) / 0.60).clamp(0.0, 1.0) as f32;
            let half = 10.0 + 20.0 * k;
            let alpha = ((0.78 * (1.0 - k)).clamp(0.0, 1.0) * 255.0) as u32;
            let bx = (st.tip_x as f32) - ox;
            let by = (st.tip_y as f32) - oy;
            stroke_rounded_rect(g, [bx - half, by - half, half * 2.0, half * 2.0], 5.0, (alpha << 24) | 0x0010_B981, 2.0);
        }

        // 3. Machined Micro Telemetry Chip (hidden while idle so screen stays clean).
        if st.visible {
            let active_mode = st.buddy != BuddyState::Idle
                || st.flight.is_some()
                || st.hold_until.is_some_and(|u| now_s < u)
                || st.action != BuddyAction::None
                || st.bubble.is_some()
                || st.confirm.is_some();
            if active_mode {
                let tx = (st.tip_x as f32) - ox;
                let ty = (st.tip_y as f32) - oy;
                let clicking = st.action == BuddyAction::Clicking || st.ripple.is_some();
                let typing = st.action == BuddyAction::Typing;
                let drift_y = if typing {
                    ((now_s * 10.0).sin() as f32) * 1.0
                } else {
                    -(st.breath as f32) * 1.2
                };
                let chip_x = tx + 14.0;
                let chip_y = ty + 14.0 + drift_y;

                // Keep the screen completely quiet while simply listening (no "LIVE" / "Listening" clutter).
                let show_pointer = st.buddy != BuddyState::Listening
                    || st.flight.is_some()
                    || clicking
                    || typing
                    || st.confirm.is_some()
                    || st.bubble.is_some();
                if show_pointer {
                    if matches!(st.buddy, BuddyState::Thinking | BuddyState::Working) {
                        let spin = ((now_s * 240.0) % 360.0) as f32;
                        stroke_ellipse(g, tx - 10.5, ty - 10.5, 21.0, 21.0, 0x30A1_A1AA, 1.0);
                        stroke_arc(g, [tx - 10.5, ty - 10.5, 21.0, 21.0], spin, 110.0, 0xEEF5_9E0B, 1.8);
                    }
                    self.draw_ai_pointer(g, tx, ty, st);
                    self.draw_telemetry_chip(g, chip_x, chip_y, tx, ty, st, now_s, clicking, typing);
                }

                if let Some(b) = &st.bubble {
                    let op = b.opacity(now_s);
                    if op > 0.02 {
                        self.draw_speech_bubble(g, [chip_x + 31.0, chip_y + 11.0, ox], b, now_s, op, st.screen_bounds);
                    }
                }

                let pill_cy = (st.tip_y + 24.0 + PILL_GAP + 14.0) as f32;
                let pill_cx = (st.tip_x + 32.0) as f32;
                let mut hits = Vec::new();
                if let Some(c) = &st.confirm {
                    self.draw_confirm_pill(g, [pill_cx - ox, pill_cy - oy, ox, oy], c, now_s, &mut hits);
                } else if !matches!(st.buddy, BuddyState::Idle | BuddyState::Listening) && !st.label_text.is_empty() {
                    self.draw_label_pill(g, [pill_cx - ox, pill_cy - oy, ox, oy], st, now_s, &mut hits);
                }
                st.interactive_rects.extend(hits);
            }
        }

        unsafe {
            let _ = GdipDeleteGraphics(g);
            let pt_dst = POINT {
                x: self.origin_x,
                y: self.origin_y,
            };
            let pt_src = POINT { x: 0, y: 0 };
            let sz = SIZE {
                cx: self.width,
                cy: self.height,
            };
            let blend = BLENDFUNCTION {
                BlendOp: AC_SRC_OVER as u8,
                BlendFlags: 0,
                SourceConstantAlpha: 255,
                AlphaFormat: AC_SRC_ALPHA as u8,
            };
            let _ = UpdateLayeredWindow(
                self.hwnd,
                Some(self.hdc_screen),
                Some(&pt_dst),
                Some(&sz),
                Some(self.hdc_mem),
                Some(&pt_src),
                COLORREF(0),
                Some(&blend),
                ULW_ALPHA,
            );
        }
    }

    #[allow(dead_code)]
    fn draw_liquid_screen_aura(&self, g: *mut GpGraphics, st: &OverlayState, now_s: f64) {
        let w = self.width as f32;
        let h = self.height as f32;
        if w < 64.0 || h < 64.0 {
            return;
        }
        let intensity = st.aura_intensity.clamp(0.0, 1.0) as f32;
        let intro_k = st
            .aura_intro_start_s
            .map(|t0| {
                let age = (now_s - t0).max(0.0) as f32;
                if age < 2.8 {
                    let s = age / 2.8;
                    (1.0 - s) * (1.0 - s * 0.25)
                } else {
                    0.0
                }
            })
            .unwrap_or(0.0);
        let depth = 14.0 + 18.0 * intro_k + if st.buddy == BuddyState::Listening { 8.0 } else { 0.0 };
        let base_a = ((42.0 + 88.0 * intensity + 34.0 * intro_k).clamp(0.0, 175.0)) as u32;

        let palette: [u32; 4] = if st.buddy == BuddyState::Listening {
            [0x002D_D4BF, 0x0038_BDF8, 0x0034_D399, 0x0081_8CF8]
        } else if matches!(st.buddy, BuddyState::Thinking | BuddyState::Working) {
            [0x0038_BDF8, 0x00F5_9E0B, 0x0081_8CF8, 0x002D_D4BF]
        } else {
            [0x0038_BDF8, 0x002D_D4BF, 0x0081_8CF8, 0x00C0_84FC]
        };

        let p = (now_s * 1.15) as f32;
        let c_top = palette[0];
        let c_right = palette[1];
        let c_bot = palette[2];
        let c_left = palette[3];

        let top_col = (base_a << 24) | lerp_rgb(c_top, c_right, (p.sin() * 0.5) + 0.5);
        let right_col = (base_a << 24) | lerp_rgb(c_right, c_bot, ((p + 1.5).sin() * 0.5) + 0.5);
        let bot_col = (base_a << 24) | lerp_rgb(c_bot, c_left, ((p + 3.0).sin() * 0.5) + 0.5);
        let left_col = (base_a << 24) | lerp_rgb(c_left, c_top, ((p + 4.5).sin() * 0.5) + 0.5);

        // Soft feathered inward linear gradients on all 4 edges.
        fill_gradient_rect(g, 0.0, 0.0, w, depth, 0.0, 0.0, 0.0, depth, top_col, 0x0000_0000);
        fill_gradient_rect(g, 0.0, h - depth, w, depth, 0.0, h, 0.0, h - depth, bot_col, 0x0000_0000);
        fill_gradient_rect(g, 0.0, 0.0, depth, h, 0.0, 0.0, depth, 0.0, left_col, 0x0000_0000);
        fill_gradient_rect(g, w - depth, 0.0, depth, h, w, 0.0, w - depth, 0.0, right_col, 0x0000_0000);

        // Crisp flowing liquid prism highlight ribbons drifting along each edge.
        let bloom_a = ((40.0 + 78.0 * intensity).clamp(0.0, 130.0)) as u32;
        let core_a = ((110.0 + 135.0 * intensity).clamp(0.0, 240.0)) as u32;
        let ribbon_w = w * 0.34;
        let ribbon_h = h * 0.38;
        let tx = ((p * 0.65).sin() * 0.5 + 0.5) * (w - ribbon_w);
        let bx = ((p * 0.65 + 3.14).sin() * 0.5 + 0.5) * (w - ribbon_w);
        let ly = ((p * 0.58 + 1.2).sin() * 0.5 + 0.5) * (h - ribbon_h);
        let ry = ((p * 0.58 + 4.3).sin() * 0.5 + 0.5) * (h - ribbon_h);

        // Outer soft bloom ribbons
        draw_line(g, tx, 2.0, tx + ribbon_w, 2.0, (bloom_a << 24) | c_top, 7.0);
        draw_line(g, bx, h - 2.0, bx + ribbon_w, h - 2.0, (bloom_a << 24) | c_bot, 7.0);
        draw_line(g, 2.0, ly, 2.0, ly + ribbon_h, (bloom_a << 24) | c_left, 7.0);
        draw_line(g, w - 2.0, ry, w - 2.0, ry + ribbon_h, (bloom_a << 24) | c_right, 7.0);

        // Sharp inner liquid sheen ribbons
        let s_pad = 0.22;
        draw_line(g, tx + ribbon_w * s_pad, 1.5, tx + ribbon_w * (1.0 - s_pad), 1.5, (core_a << 24) | c_top, 2.2);
        draw_line(g, bx + ribbon_w * s_pad, h - 1.5, bx + ribbon_w * (1.0 - s_pad), h - 1.5, (core_a << 24) | c_bot, 2.2);
        draw_line(g, 1.5, ly + ribbon_h * s_pad, 1.5, ly + ribbon_h * (1.0 - s_pad), (core_a << 24) | c_left, 2.2);
        draw_line(g, w - 1.5, ry + ribbon_h * s_pad, w - 1.5, ry + ribbon_h * (1.0 - s_pad), (core_a << 24) | c_right, 2.2);
    }

    fn draw_ai_pointer(&self, g: *mut GpGraphics, tx: f32, ty: f32, st: &OverlayState) {
        // Aerodynamic sapphire-obsidian chevron aligned smoothly along trail flight vector.
        let (dir_x, dir_y) = if st.trail.len() >= 2 {
            let prev = &st.trail[st.trail.len() - 2];
            let dx = (st.tip_x - prev.x) as f32;
            let dy = (st.tip_y - prev.y) as f32;
            let len = (dx * dx + dy * dy).sqrt();
            if len > 1.5 {
                (dx / len, dy / len)
            } else {
                (-0.62_f32, -0.78_f32)
            }
        } else {
            (-0.62_f32, -0.78_f32)
        };
        let norm_len = (dir_x * dir_x + dir_y * dir_y).sqrt().max(0.001);
        let ux = dir_x / norm_len;
        let uy = dir_y / norm_len;
        let px = -uy;
        let py = ux;

        let len_wing = 24.0_f32;
        let half_w = 11.2_f32;
        let notch_back = 14.2_f32;

        // Soft ice-blue halo glow anchored at the exact click tip.
        let accent = match st.buddy {
            BuddyState::Done => 0x0010_B981,
            BuddyState::Error => 0x00EF_4444,
            _ => 0x007D_D3FC,
        };
        fill_ellipse(g, tx - 9.0, ty - 9.0, 18.0, 18.0, 0x2600_0000 | accent);

        let pts = [
            PointF { X: tx, Y: ty },
            PointF {
                X: tx - ux * len_wing + px * half_w,
                Y: ty - uy * len_wing + py * half_w,
            },
            PointF {
                X: tx - ux * notch_back,
                Y: ty - uy * notch_back,
            },
            PointF {
                X: tx - ux * len_wing - px * half_w,
                Y: ty - uy * len_wing - py * half_w,
            },
        ];

        // Subtle grounded drop shadow.
        let sh_pts = [
            PointF { X: pts[0].X + 1.0, Y: pts[0].Y + 2.2 },
            PointF { X: pts[1].X + 1.0, Y: pts[1].Y + 2.2 },
            PointF { X: pts[2].X + 1.0, Y: pts[2].Y + 2.2 },
            PointF { X: pts[3].X + 1.0, Y: pts[3].Y + 2.2 },
        ];

        unsafe {
            let mut sh_brush: *mut GpSolidFill = std::ptr::null_mut();
            if GdipCreateSolidFill(0x4604_0914, &mut sh_brush).0 == 0 && !sh_brush.is_null() {
                let _ = GdipFillPolygon(g, sh_brush as *mut GpBrush, sh_pts.as_ptr(), 4, FillModeWinding);
                let _ = GdipDeleteBrush(sh_brush as *mut GpBrush);
            }

            // Dual-tone sculpted faceted wings (left deep sapphire-obsidian, right lighter slate-navy).
            let left_wing = [pts[0], pts[1], pts[2]];
            let right_wing = [pts[0], pts[2], pts[3]];
            let mut fill_l: *mut GpSolidFill = std::ptr::null_mut();
            if GdipCreateSolidFill(0xF208_1326, &mut fill_l).0 == 0 && !fill_l.is_null() {
                let _ = GdipFillPolygon(g, fill_l as *mut GpBrush, left_wing.as_ptr(), 3, FillModeWinding);
                let _ = GdipDeleteBrush(fill_l as *mut GpBrush);
            }
            let mut fill_r: *mut GpSolidFill = std::ptr::null_mut();
            if GdipCreateSolidFill(0xF215_2847, &mut fill_r).0 == 0 && !fill_r.is_null() {
                let _ = GdipFillPolygon(g, fill_r as *mut GpBrush, right_wing.as_ptr(), 3, FillModeWinding);
                let _ = GdipDeleteBrush(fill_r as *mut GpBrush);
            }

            // Gleaming ice-blue rim outline via closed path.
            let mut path: *mut GpPath = std::ptr::null_mut();
            if GdipCreatePath(FillModeWinding, &mut path).0 == 0 && !path.is_null() {
                let _ = GdipAddPathLine(path, pts[0].X, pts[0].Y, pts[1].X, pts[1].Y);
                let _ = GdipAddPathLine(path, pts[1].X, pts[1].Y, pts[2].X, pts[2].Y);
                let _ = GdipAddPathLine(path, pts[2].X, pts[2].Y, pts[3].X, pts[3].Y);
                let _ = GdipClosePathFigure(path);
                let mut pen: *mut GpPen = std::ptr::null_mut();
                if GdipCreatePen1(0xF200_0000 | accent, 1.7, UnitPixel, &mut pen).0 == 0 && !pen.is_null() {
                    let _ = GdipDrawPath(g, pen, path);
                    let _ = GdipDeletePen(pen);
                }
                let _ = GdipDeletePath(path);
            }
        }

        // Inner specular wing glint & precision tip spark.
        draw_line(
            g,
            pts[0].X,
            pts[0].Y,
            pts[2].X,
            pts[2].Y,
            0x66BF_DBFE,
            0.9,
        );
        fill_ellipse(g, tx - 1.8, ty - 1.8, 3.6, 3.6, 0xF0E0_F2FE);
    }

    #[allow(clippy::too_many_arguments)]
    fn draw_telemetry_chip(
        &self,
        g: *mut GpGraphics,
        x: f32,
        y: f32,
        tx: f32,
        ty: f32,
        st: &OverlayState,
        now_s: f64,
        clicking: bool,
        typing: bool,
    ) {
        let _ = BUDDY_SIZE;
        let accent = st.buddy.accent_rgb();
        let rim = 0xD000_0000 | accent;
        let chip_w = 64.0f32;
        let chip_h = 22.0f32;

        let tag = if typing {
            "TYPE"
        } else if clicking {
            "CLICK"
        } else {
            match st.buddy {
                BuddyState::Listening => "LIVE",
                BuddyState::Thinking => "THINK",
                BuddyState::Working => "RUN",
                BuddyState::Done => "DONE",
                BuddyState::Waiting | BuddyState::Paused => "WAIT",
                BuddyState::Error => "ERR",
                BuddyState::Idle => "READY",
            }
        };

        unsafe {
            let _ = GdipResetWorldTransform(g);
            // Machined graphite drop shadow & anodized chassis.
            fill_rounded_rect(g, x + 1.0, y + 2.0, chip_w, chip_h, 6.0, 0x5500_0000);
            fill_rounded_rect(g, x, y, chip_w, chip_h, 6.0, 0xF211_1113);
            stroke_rounded_rect(g, [x, y, chip_w, chip_h], 6.0, rim, 1.15);

            // Status LED dot on left.
            let pulse = if matches!(st.buddy, BuddyState::Listening | BuddyState::Working) {
                (0.55 + 0.45 * (now_s * 6.0).sin()).clamp(0.3, 1.0)
            } else {
                1.0
            };
            fill_ellipse(
                g,
                x + 7.5,
                y + 8.0,
                6.0,
                6.0,
                scale_alpha(0xFF00_0000 | accent, pulse),
            );

            // Micro telemetry label.
            self.draw_text(
                g,
                self.font_mono,
                self.fmt_left,
                tag,
                [x + 17.5, y + 4.0, chip_w - 22.0, 14.0],
                0xFFF4_F4F5,
            );

            // Tightening 4-corner brackets on click.
            if clicking {
                let k = (now_s * 14.0).sin().abs() as f32;
                let h = 7.0 + k * 3.0;
                let a = 3.5;
                let bc = 0xE6F5_9E0B;
                draw_line(g, tx - h, ty - h, tx - h + a, ty - h, bc, 1.5);
                draw_line(g, tx - h, ty - h, tx - h, ty - h + a, bc, 1.5);
                draw_line(g, tx + h - a, ty - h, tx + h, ty - h, bc, 1.5);
                draw_line(g, tx + h, ty - h, tx + h, ty - h + a, bc, 1.5);
                draw_line(g, tx - h, ty + h, tx - h + a, ty + h, bc, 1.5);
                draw_line(g, tx - h, ty + h - a, tx - h, ty + h, bc, 1.5);
                draw_line(g, tx + h - a, ty + h, tx + h, ty + h, bc, 1.5);
                draw_line(g, tx + h, ty + h - a, tx + h, ty + h, bc, 1.5);
            } else if typing {
                // Crisp amber vertical caret at target + 3 tiny cadence bars along chip bottom.
                let caret_on = ((now_s * 4.5) as u64).is_multiple_of(2);
                if caret_on {
                    draw_line(g, tx, ty - 7.0, tx, ty + 7.0, 0xFFF5_9E0B, 1.8);
                }
                for i in 0..3 {
                    let phase = ((now_s * 8.0 - i as f64 * 1.1).sin() * 0.5 + 0.5) as f32;
                    let bw = 8.0 + phase * 6.0;
                    let bx = x + 6.0 + i as f32 * 18.0;
                    fill_rect(g, bx, y + chip_h - 2.5, bw, 2.0, 0xFFF5_9E0B);
                }
            }
        }
    }

    /// Paint Cosmic's obsidian rounded-squircle badge with interlocking ice-blue & champagne-gold orbital rings.
    pub(crate) fn paint_drop_icon_on_hdc(hdc: HDC, size: f32) {
        let mut g: *mut GpGraphics = std::ptr::null_mut();
        unsafe {
            if GdipCreateFromHDC(hdc, &mut g).0 != 0 || g.is_null() {
                return;
            }
            let _ = GdipSetSmoothingMode(g, SmoothingModeAntiAlias);
            let _ = GdipGraphicsClear(g, 0x0000_0000);
            let pad = (size * 0.06).max(1.5);
            let d = size - pad * 2.0;
            let rad = (d * 0.25).max(4.0);
            if let Some(bg_path) = build_rounded_rect(pad, pad, d, d, rad) {
                let p1 = PointF { X: pad, Y: pad };
                let p2 = PointF { X: pad + d, Y: pad + d };
                let mut grad: *mut GpLineGradient = std::ptr::null_mut();
                if GdipCreateLineBrush(&p1, &p2, 0xFF0F_1522, 0xFF08_0B10, WrapModeTileFlipXY, &mut grad).0 == 0
                    && !grad.is_null()
                {
                    let _ = GdipFillPath(g, grad as *mut GpBrush, bg_path);
                    let _ = GdipDeleteBrush(grad as *mut GpBrush);
                } else {
                    fill_path_solid(g, bg_path, 0xFF0A_0D12);
                }
                let _ = GdipDeletePath(bg_path);
            }
            stroke_rounded_rect(g, [pad, pad, d, d], rad, 0x4A7D_D3FC, (d * 0.028).max(1.0));

            let cx = size * 0.5;
            let cy = size * 0.5;
            let rx = d * 0.37;
            let ry = d * 0.14;
            let sw = (d * 0.068).max(1.6);

            // Soft centered ice-blue + champagne-gold ambient glow.
            fill_ellipse(g, cx - d * 0.22, cy - d * 0.22, d * 0.44, d * 0.44, 0x287D_D3FC);
            fill_ellipse(g, cx - d * 0.14, cy - d * 0.14, d * 0.28, d * 0.28, 0x22F5_C77A);

            let sample_ellipse = |rot_deg: f32, start_deg: f32, end_deg: f32, steps: usize| -> Vec<PointF> {
                let rot = rot_deg.to_radians();
                let (sr, cr) = rot.sin_cos();
                let mut pts = Vec::with_capacity(steps + 1);
                for i in 0..=steps {
                    let t = (start_deg + (end_deg - start_deg) * (i as f32 / steps as f32)).to_radians();
                    let lx = rx * t.cos();
                    let ly = ry * t.sin();
                    pts.push(PointF {
                        X: cx + lx * cr - ly * sr,
                        Y: cy + lx * sr + ly * cr,
                    });
                }
                pts
            };
            let draw_poly = |pts: &[PointF], argb: u32, width: f32| {
                let mut pen: *mut GpPen = std::ptr::null_mut();
                if GdipCreatePen1(argb, width, UnitPixel, &mut pen).0 == 0 && !pen.is_null() {
                    let _ = GdipDrawLines(g, pen, pts.as_ptr(), pts.len() as i32);
                    let _ = GdipDeletePen(pen);
                }
            };

            let ring_a = sample_ellipse(28.0, 0.0, 360.0, 72);
            draw_poly(&ring_a, 0x3C7D_D3FC, sw * 1.9);
            draw_poly(&ring_a, 0xFF7D_D3FC, sw);

            let ring_b = sample_ellipse(-28.0, 0.0, 360.0, 72);
            draw_poly(&ring_b, 0x38F5_C77A, sw * 1.9);
            draw_poly(&ring_b, 0xFFF5_C77A, sw);

            // Interlocking crossover: upper-right arc of Ring A cleanly passes over Ring B.
            let over_arc = sample_ellipse(28.0, -55.0, 15.0, 18);
            draw_poly(&over_arc, 0xFF0A_0E15, sw * 2.0);
            draw_poly(&over_arc, 0xFFE0_F2FE, sw);

            // Pure-white radiant core sphere (zero stars).
            let cr_halo = (d * 0.105).max(2.4);
            fill_ellipse(g, cx - cr_halo, cy - cr_halo, cr_halo * 2.0, cr_halo * 2.0, 0x55E0_F2FE);
            let cr_core = (d * 0.068).max(1.6);
            fill_ellipse(g, cx - cr_core, cy - cr_core, cr_core * 2.0, cr_core * 2.0, 0xFFF8_FBFF);
            let _ = GdipDeleteGraphics(g);
        }
    }

    fn draw_speech_bubble(
        &self,
        g: *mut GpGraphics,
        coords: [f32; 3], // [cx, cy, ox]
        bubble: &crate::ui_state::BubbleState,
        now_s: f64,
        op: f64,
        screen: [f64; 4],
    ) {
        let [cx, cy, ox] = coords;
        let count = bubble.visible_chars(now_s);
        let text: String = bubble.text.chars().take(count).collect();
        if text.is_empty() {
            return;
        }
        let max_w = 250.0f32;
        let (tw, th) = self.measure_text(g, self.font_card, &text, max_w - 22.0);
        let w = (tw + 22.0).clamp(80.0, max_w);
        let h = (th + 14.0).clamp(28.0, 120.0);
        let flip = (cx + ox + 22.0 + w) as f64 > screen[0] + screen[2] - 12.0;
        let rx = if flip { cx - 20.0 - w } else { cx + 20.0 };
        let ry = (cy - h * 0.5).clamp(10.0, self.height as f32 - h - 10.0);

        let bg = scale_alpha(0xF411_1113, op);
        let rim = scale_alpha(0x36F4_F4F5, op);
        let fg = scale_alpha(0xFFF4_F4F5, op);
        fill_rounded_rect(g, rx, ry, w, h, 8.0, bg);
        stroke_rounded_rect(g, [rx, ry, w, h], 8.0, rim, 1.0);
        self.draw_text(g, self.font_card, self.fmt_left, &text, [rx + 11.0, ry + 7.0, w - 22.0, h - 14.0], fg);
    }

    fn draw_label_pill(
        &self,
        g: *mut GpGraphics,
        coords: [f32; 4], // [cx, cy, ox, oy]
        st: &OverlayState,
        now_s: f64,
        hits: &mut Vec<InteractiveTarget>,
    ) {
        let [cx, cy, ox, oy] = coords;
        let show_caret = st.action == BuddyAction::Typing && ((now_s * 3.0) as u64).is_multiple_of(2);
        let display = if show_caret {
            format!("{}|", st.label_text)
        } else {
            st.label_text.clone()
        };
        let (tw, _) = self.measure_text(g, self.font_label, &display, 220.0);
        let w = (tw + 52.0).clamp(110.0, 290.0);
        let h = 28.0f32;
        let px = (cx - w * 0.5).clamp(8.0, (self.width as f32) - w - 8.0);
        let py = (cy - h * 0.5).clamp(8.0, (self.height as f32) - h - 8.0);

        fill_rounded_rect(g, px, py + 2.0, w, h, 8.0, 0x4200_0000);
        fill_rounded_rect(g, px, py, w, h, 8.0, 0xF411_1113);
        stroke_rounded_rect(g, [px, py, w, h], 8.0, 0x52F5_9E0B, 1.1);

        let pulse = if st.buddy == BuddyState::Listening {
            0.55 + 0.45 * (2.0 * std::f64::consts::PI * now_s / 1.2).cos()
        } else {
            1.0
        };
        let dot_rgb = if st.buddy == BuddyState::Listening {
            0x0038_BDF8
        } else {
            st.buddy.accent_rgb()
        };
        let dot_col = scale_alpha(0xFF00_0000 | dot_rgb, pulse);
        fill_ellipse(g, px + 10.0, py + (h - 7.0) * 0.5, 7.0, 7.0, dot_col);

        self.draw_text(
            g,
            self.font_label,
            self.fmt_left,
            &display,
            [px + 22.0, py + 5.0, w - 48.0, 20.0],
            0xFFF4_F4F5,
        );

        // Stop square button on right edge.
        let bx = px + w - 23.0;
        let by = py + 5.0;
        fill_rounded_rect(g, bx, by, 18.0, 18.0, 5.0, 0x22F4_F4F5);
        fill_rect(g, bx + 5.5, by + 5.5, 7.0, 7.0, 0xFFEF_4444);
        hits.push(InteractiveTarget {
            rect: [(bx + ox - 3.0) as f64, (by + oy - 3.0) as f64, 24.0, 24.0],
            kind: HitKind::Stop,
        });
    }

    fn draw_confirm_pill(
        &self,
        g: *mut GpGraphics,
        coords: [f32; 4], // [cx, cy, ox, oy]
        c: &crate::ui_state::ConfirmState,
        now_s: f64,
        hits: &mut Vec<InteractiveTarget>,
    ) {
        let [cx, cy, ox, oy] = coords;
        let secs = c.remaining(now_s).ceil().max(0.0) as u64;
        let label = format!("{} (in {}s)", c.summary, secs);
        let (tw, _) = self.measure_text(g, self.font_label, &label, 240.0);
        let w = (tw + 158.0).clamp(240.0, 460.0);
        let h = 34.0f32;
        let px = (cx - w * 0.5).clamp(8.0, (self.width as f32) - w - 8.0);
        let py = (cy - h * 0.5).clamp(8.0, (self.height as f32) - h - 8.0);

        fill_rounded_rect(g, px, py + 3.0, w, h, 8.0, 0x4800_0000);
        fill_rounded_rect(g, px, py, w, h, 8.0, 0xF418_181B);
        stroke_rounded_rect(g, [px, py, w, h], 8.0, 0x70F5_9E0B, 1.2);

        // Countdown ring.
        let rx = px + 8.0;
        let ry = py + 6.0;
        stroke_ellipse(g, rx, ry, 22.0, 22.0, 0x33F4_F4F5, 2.2);
        let frac = if c.total_s > 0.0 {
            (c.remaining(now_s) / c.total_s).clamp(0.0, 1.0) as f32
        } else {
            0.0
        };
        if frac > 0.02 {
            stroke_arc(g, [rx, ry, 22.0, 22.0], -90.0, 360.0 * frac, 0xFFF5_9E0B, 2.4);
        }
        self.draw_text(g, self.font_mono, self.fmt_center, &secs.to_string(), [rx, ry + 3.5, 22.0, 16.0], 0xFFF4_F4F5);

        self.draw_text(g, self.font_label, self.fmt_left, &label, [px + 36.0, py + 8.0, w - 160.0, 20.0], 0xFFF4_F4F5);

        let cancel_x = px + w - 116.0;
        let btn_y = py + 6.0;
        fill_rounded_rect(g, cancel_x, btn_y, 58.0, 22.0, 6.0, 0x20F4_F4F5);
        self.draw_text(g, self.font_label, self.fmt_center, "Cancel", [cancel_x, btn_y + 3.0, 58.0, 18.0], 0xFFF4_F4F5);
        hits.push(InteractiveTarget {
            rect: [(cancel_x + ox) as f64, (btn_y + oy) as f64, 58.0, 22.0],
            kind: HitKind::ConfirmCancel,
        });

        let now_x = px + w - 53.0;
        fill_rounded_rect(g, now_x, btn_y, 46.0, 22.0, 6.0, 0xFFF5_9E0B);
        self.draw_text(g, self.font_label, self.fmt_center, "Now", [now_x, btn_y + 3.0, 46.0, 18.0], 0xFF11_1113);
        hits.push(InteractiveTarget {
            rect: [(now_x + ox) as f64, (btn_y + oy) as f64, 46.0, 22.0],
            kind: HitKind::ConfirmApprove,
        });
    }

    fn draw_board_item(&self, g: *mut GpGraphics, item: &crate::ui_state::DrawItem, argb: u32, ox: f32, oy: f32) {
        match &item.shape {
            DrawShape::Box { rect, highlight } => {
                let [x, y, w, h] = *rect;
                let rx = (x as f32) - ox;
                let ry = (y as f32) - oy;
                if *highlight {
                    fill_rounded_rect(g, rx - 3.0, ry - 3.0, (w as f32) + 6.0, (h as f32) + 6.0, 6.0, scale_alpha(argb, 0.16));
                    stroke_rounded_rect(g, [rx - 3.0, ry - 3.0, (w as f32) + 6.0, (h as f32) + 6.0], 6.0, argb, item.width);
                } else {
                    fill_rounded_rect(g, rx, ry, w as f32, h as f32, 6.0, scale_alpha(argb, 0.10));
                    stroke_rounded_rect(g, [rx, ry, w as f32, h as f32], 6.0, argb, item.width);
                }
                if let Some(lbl) = &item.text {
                    self.draw_label_tag(g, rx + (w as f32) * 0.5, ry + (h as f32) + 12.0, lbl, argb);
                }
            }
            DrawShape::Ellipse { rect } => {
                let [x, y, w, h] = *rect;
                stroke_ellipse(g, (x as f32) - ox, (y as f32) - oy, w as f32, h as f32, argb, item.width);
                if let Some(lbl) = &item.text {
                    self.draw_label_tag(g, (x as f32) - ox + (w as f32) * 0.5, (y as f32) - oy + (h as f32) + 12.0, lbl, argb);
                }
            }
            DrawShape::Circle { cx, cy, r } => {
                let x = (*cx - *r) as f32 - ox;
                let y = (*cy - *r) as f32 - oy;
                let d = (*r * 2.0) as f32;
                stroke_ellipse(g, x, y, d, d, argb, item.width);
                if let Some(lbl) = &item.text {
                    self.draw_label_tag(g, (*cx as f32) - ox, (*cy as f32) - oy + (*r as f32) + 12.0, lbl, argb);
                }
            }
            DrawShape::Line { x1, y1, x2, y2 } => {
                draw_line(g, (*x1 as f32) - ox, (*y1 as f32) - oy, (*x2 as f32) - ox, (*y2 as f32) - oy, argb, item.width);
            }
            DrawShape::Arrow { x1, y1, x2, y2, straight } => {
                draw_arrow(
                    g,
                    [(*x1 as f32) - ox, (*y1 as f32) - oy, (*x2 as f32) - ox, (*y2 as f32) - oy],
                    *straight,
                    argb,
                    item.width.max(2.6),
                );
                if let Some(lbl) = &item.text {
                    self.draw_label_tag(g, ((*x1 + *x2) * 0.5) as f32 - ox, ((*y1 + *y2) * 0.5) as f32 - oy - 14.0, lbl, argb);
                }
            }
            DrawShape::Stroke { points, wide } => {
                if points.len() >= 2 {
                    let pts: Vec<PointF> = points
                        .iter()
                        .map(|p| PointF {
                            X: (p[0] as f32) - ox,
                            Y: (p[1] as f32) - oy,
                        })
                        .collect();
                    let col = if *wide { scale_alpha(argb, 0.45) } else { argb };
                    let w = if *wide { item.width.max(12.0) } else { item.width };
                    unsafe {
                        let mut pen: *mut GpPen = std::ptr::null_mut();
                        if GdipCreatePen1(col, w, UnitPixel, &mut pen).0 == 0 && !pen.is_null() {
                            let _ = GdipDrawLines(g, pen, pts.as_ptr(), pts.len() as i32);
                            let _ = GdipDeletePen(pen);
                        }
                    }
                }
            }
            DrawShape::Step { number, x, y } => {
                let cx = (*x as f32) - ox;
                let cy = (*y as f32) - oy;
                fill_ellipse(g, cx - 13.0, cy - 13.0, 26.0, 26.0, argb);
                stroke_ellipse(g, cx - 13.0, cy - 13.0, 26.0, 26.0, 0xF0FF_FFFF, 1.4);
                self.draw_text(g, self.font_label, self.fmt_center, &number.to_string(), [cx - 13.0, cy - 8.5, 26.0, 20.0], 0xFFFF_FFFF);
                if let Some(lbl) = &item.text {
                    self.draw_label_tag(g, cx, cy + 20.0, lbl, argb);
                }
            }
            DrawShape::Label { rect } => {
                if let Some(lbl) = &item.text {
                    self.draw_label_tag(g, (rect[0] + rect[2] * 0.5) as f32 - ox, (rect[1] + rect[3] * 0.5) as f32 - oy, lbl, argb);
                }
            }
            DrawShape::Card { rect, is_answer } => {
                if let Some(body) = &item.text {
                    let rx = (rect[0] as f32) - ox;
                    let ry = (rect[1] as f32) - oy;
                    let w = rect[2] as f32;
                    let h = rect[3] as f32;
                    fill_rounded_rect(g, rx, ry + 3.0, w, h, 12.0, 0x4500_0000);
                    fill_rounded_rect(g, rx, ry, w, h, 12.0, 0xEE1D_1F26);
                    let border = if *is_answer { 0x60FF_7246 } else { 0x35FF_FFFF };
                    stroke_rounded_rect(g, [rx, ry, w, h], 12.0, border, 1.2);
                    let clean = body.replace("\\n", "\n");
                    self.draw_text(g, self.font_card, self.fmt_left, &clean, [rx + 12.0, ry + 10.0, w - 24.0, h - 20.0], 0xFFF3_F4F7);
                }
            }
            DrawShape::Text { x, y } => {
                if let Some(t) = &item.text {
                    let rx = (*x as f32) - ox;
                    let ry = (*y as f32) - oy;
                    self.draw_text(g, self.font_label, self.fmt_left, t, [rx + 1.0, ry + 1.0, 320.0, 40.0], 0xAA00_0000);
                    self.draw_text(g, self.font_label, self.fmt_left, t, [rx, ry, 320.0, 40.0], argb);
                }
            }
        }
    }

    fn draw_label_tag(&self, g: *mut GpGraphics, cx: f32, cy: f32, text: &str, bg_argb: u32) {
        if text.is_empty() {
            return;
        }
        let (tw, _) = self.measure_text(g, self.font_label, text, 280.0);
        let w = (tw + 20.0).clamp(48.0, 300.0);
        let h = 24.0f32;
        let rx = (cx - w * 0.5).clamp(6.0, (self.width as f32) - w - 6.0);
        let ry = (cy - h * 0.5).clamp(6.0, (self.height as f32) - h - 6.0);
        fill_rounded_rect(g, rx, ry, w, h, h * 0.5, bg_argb);
        self.draw_text(g, self.font_label, self.fmt_center, text, [rx + 4.0, ry + 3.5, w - 8.0, 18.0], 0xFFFF_FFFF);
    }

    fn measure_text(&self, g: *mut GpGraphics, font: *mut GpFont, text: &str, max_w: f32) -> (f32, f32) {
        let wide: Vec<u16> = text.encode_utf16().collect();
        let layout = RectF {
            X: 0.0,
            Y: 0.0,
            Width: max_w,
            Height: 400.0,
        };
        let mut out = RectF::default();
        unsafe {
            let _ = GdipMeasureString(
                g,
                PCWSTR(wide.as_ptr()),
                wide.len() as i32,
                font,
                &layout,
                self.fmt_left,
                &mut out,
                std::ptr::null_mut(),
                std::ptr::null_mut(),
            );
        }
        (out.Width, out.Height)
    }

    fn draw_text(
        &self,
        g: *mut GpGraphics,
        font: *mut GpFont,
        fmt: *mut GpStringFormat,
        text: &str,
        rect_arr: [f32; 4],
        argb: u32,
    ) {
        let wide: Vec<u16> = text.encode_utf16().collect();
        let rect = RectF {
            X: rect_arr[0],
            Y: rect_arr[1],
            Width: rect_arr[2],
            Height: rect_arr[3],
        };
        unsafe {
            let mut brush: *mut GpSolidFill = std::ptr::null_mut();
            if GdipCreateSolidFill(argb, &mut brush).0 == 0 && !brush.is_null() {
                let _ = GdipDrawString(
                    g,
                    PCWSTR(wide.as_ptr()),
                    wide.len() as i32,
                    font,
                    &rect,
                    fmt,
                    brush as *const GpBrush,
                );
                let _ = GdipDeleteBrush(brush as *mut GpBrush);
            }
        }
    }
}

impl Drop for OverlayWindow {
    fn drop(&mut self) {
        unsafe {
            if !self.font_label.is_null() {
                let _ = GdipDeleteFont(self.font_label);
            }
            if !self.font_mono.is_null() {
                let _ = GdipDeleteFont(self.font_mono);
            }
            if !self.font_card.is_null() {
                let _ = GdipDeleteFont(self.font_card);
            }
            if !self.font_family.is_null() {
                let _ = GdipDeleteFontFamily(self.font_family);
            }
            if !self.fmt_center.is_null() {
                let _ = GdipDeleteStringFormat(self.fmt_center);
            }
            if !self.fmt_left.is_null() {
                let _ = GdipDeleteStringFormat(self.fmt_left);
            }
            let _ = SelectObject(self.hdc_mem, self.old_obj);
            let _ = DeleteObject(HGDIOBJ(self.dib.0));
            let _ = DeleteDC(self.hdc_mem);
            let _ = windows::Win32::Graphics::Gdi::ReleaseDC(None, self.hdc_screen);
            let _ = DestroyWindow(self.hwnd);
            if self.gdiplus_token != 0 {
                GdiplusShutdown(self.gdiplus_token);
            }
        }
    }
}

struct OverlayWndCtx {
    state: Rc<RefCell<OverlayState>>,
    hit_tx: Sender<HitKind>,
    origin_x: f64,
    origin_y: f64,
}

unsafe extern "system" fn overlay_wnd_proc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    use windows::Win32::UI::WindowsAndMessaging::{
        CREATESTRUCTW, GWLP_USERDATA, WM_NCCREATE, WM_NCDESTROY,
    };
    if msg == WM_NCCREATE {
        let cs = unsafe { &*(lparam.0 as *const CREATESTRUCTW) };
        unsafe { SetWindowLongPtrW(hwnd, GWLP_USERDATA, cs.lpCreateParams as isize) };
        return unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) };
    }
    let ptr = unsafe { GetWindowLongPtrW(hwnd, GWLP_USERDATA) } as *mut OverlayWndCtx;
    if msg == WM_NCDESTROY {
        if !ptr.is_null() {
            unsafe {
                SetWindowLongPtrW(hwnd, GWLP_USERDATA, 0);
                drop(Box::from_raw(ptr));
            }
        }
        return LRESULT(0);
    }
    if msg == WM_LBUTTONDOWN && !ptr.is_null() {
        let ctx = unsafe { &*ptr };
        let lx = (lparam.0 as i32 & 0xFFFF) as i16 as f64;
        let ly = ((lparam.0 as i32 >> 16) & 0xFFFF) as i16 as f64;
        if let Some(kind) = ctx.state.borrow().hit_test(ctx.origin_x + lx, ctx.origin_y + ly) {
            let _ = ctx.hit_tx.send(kind);
            return LRESULT(0);
        }
    }
    unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) }
}

fn create_dib_surface(w: i32, h: i32) -> Result<(HDC, HDC, HBITMAP, HGDIOBJ), String> {
    unsafe {
        let hdc_screen = windows::Win32::Graphics::Gdi::GetDC(None);
        let hdc_mem = CreateCompatibleDC(Some(hdc_screen));
        let bmi = BITMAPINFO {
            bmiHeader: BITMAPINFOHEADER {
                biSize: size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: w,
                biHeight: -h,
                biPlanes: 1,
                biBitCount: 32,
                biCompression: BI_RGB.0,
                ..Default::default()
            },
            ..Default::default()
        };
        let mut bits: *mut c_void = std::ptr::null_mut();
        let dib = CreateDIBSection(Some(hdc_mem), &bmi, DIB_RGB_COLORS, &mut bits, None, 0)
            .map_err(|e| format!("CreateDIBSection: {e}"))?;
        let old = SelectObject(hdc_mem, HGDIOBJ(dib.0));
        Ok((hdc_screen, hdc_mem, dib, old))
    }
}

fn create_fonts() -> Result<
    (
        *mut GpFontFamily,
        *mut GpFont,
        *mut GpFont,
        *mut GpFont,
        *mut GpStringFormat,
        *mut GpStringFormat,
    ),
    String,
> {
    unsafe {
        let mut family: *mut GpFontFamily = std::ptr::null_mut();
        if GdipCreateFontFamilyFromName(w!("Segoe UI"), std::ptr::null_mut(), &mut family).0 != 0
            || family.is_null()
        {
            let _ = GdipCreateFontFamilyFromName(w!("Arial"), std::ptr::null_mut(), &mut family);
        }
        if family.is_null() {
            return Err("GDI+ font family failed".into());
        }
        let mut f_label: *mut GpFont = std::ptr::null_mut();
        let mut f_mono: *mut GpFont = std::ptr::null_mut();
        let mut f_card: *mut GpFont = std::ptr::null_mut();
        let _ = GdipCreateFont(family, 13.0, 1, UnitPixel, &mut f_label);
        let _ = GdipCreateFont(family, 11.5, 1, UnitPixel, &mut f_mono);
        let _ = GdipCreateFont(family, 13.0, 0, UnitPixel, &mut f_card);

        let mut fmt_center: *mut GpStringFormat = std::ptr::null_mut();
        let mut fmt_left: *mut GpStringFormat = std::ptr::null_mut();
        let _ = GdipCreateStringFormat(0, 0, &mut fmt_center);
        let _ = GdipCreateStringFormat(0, 0, &mut fmt_left);
        let _ = GdipSetStringFormatAlign(fmt_center, StringAlignmentCenter);
        let _ = GdipSetStringFormatLineAlign(fmt_center, StringAlignmentCenter);
        let _ = GdipSetStringFormatAlign(fmt_left, StringAlignmentNear);
        Ok((family, f_label, f_mono, f_card, fmt_center, fmt_left))
    }
}

fn build_rounded_rect(x: f32, y: f32, w: f32, h: f32, radius: f32) -> Option<*mut GpPath> {
    let r = radius.min(w * 0.5).min(h * 0.5).max(1.0);
    let d = r * 2.0;
    unsafe {
        let mut path: *mut GpPath = std::ptr::null_mut();
        if GdipCreatePath(FillModeWinding, &mut path).0 != 0 || path.is_null() {
            return None;
        }
        let _ = GdipAddPathArc(path, x, y, d, d, 180.0, 90.0);
        let _ = GdipAddPathArc(path, x + w - d, y, d, d, 270.0, 90.0);
        let _ = GdipAddPathArc(path, x + w - d, y + h - d, d, d, 0.0, 90.0);
        let _ = GdipAddPathArc(path, x, y + h - d, d, d, 90.0, 90.0);
        let _ = GdipClosePathFigure(path);
        Some(path)
    }
}

fn fill_path_solid(g: *mut GpGraphics, path: *mut GpPath, argb: u32) {
    unsafe {
        let mut brush: *mut GpSolidFill = std::ptr::null_mut();
        if GdipCreateSolidFill(argb, &mut brush).0 == 0 && !brush.is_null() {
            let _ = GdipFillPath(g, brush as *mut GpBrush, path);
            let _ = GdipDeleteBrush(brush as *mut GpBrush);
        }
    }
}

fn fill_rounded_rect(g: *mut GpGraphics, x: f32, y: f32, w: f32, h: f32, r: f32, argb: u32) {
    if let Some(p) = build_rounded_rect(x, y, w, h, r) {
        fill_path_solid(g, p, argb);
        unsafe {
            let _ = GdipDeletePath(p);
        }
    }
}

fn stroke_rounded_rect(g: *mut GpGraphics, rect: [f32; 4], r: f32, argb: u32, width: f32) {
    if let Some(p) = build_rounded_rect(rect[0], rect[1], rect[2], rect[3], r) {
        unsafe {
            let mut pen: *mut GpPen = std::ptr::null_mut();
            if GdipCreatePen1(argb, width, UnitPixel, &mut pen).0 == 0 && !pen.is_null() {
                let _ = GdipSetPenDashStyle(pen, DashStyleSolid);
                let _ = GdipDrawPath(g, pen, p);
                let _ = GdipDeletePen(pen);
            }
            let _ = GdipDeletePath(p);
        }
    }
}

fn fill_rect(g: *mut GpGraphics, x: f32, y: f32, w: f32, h: f32, argb: u32) {
    fill_rounded_rect(g, x, y, w, h, 1.5, argb);
}

fn fill_ellipse(g: *mut GpGraphics, x: f32, y: f32, w: f32, h: f32, argb: u32) {
    unsafe {
        let mut brush: *mut GpSolidFill = std::ptr::null_mut();
        if GdipCreateSolidFill(argb, &mut brush).0 == 0 && !brush.is_null() {
            let _ = GdipFillEllipse(g, brush as *mut GpBrush, x, y, w, h);
            let _ = GdipDeleteBrush(brush as *mut GpBrush);
        }
    }
}

fn stroke_ellipse(g: *mut GpGraphics, x: f32, y: f32, w: f32, h: f32, argb: u32, width: f32) {
    unsafe {
        let mut pen: *mut GpPen = std::ptr::null_mut();
        if GdipCreatePen1(argb, width, UnitPixel, &mut pen).0 == 0 && !pen.is_null() {
            let _ = GdipDrawEllipse(g, pen, x, y, w, h);
            let _ = GdipDeletePen(pen);
        }
    }
}

fn stroke_arc(g: *mut GpGraphics, rect: [f32; 4], start: f32, sweep: f32, argb: u32, width: f32) {
    unsafe {
        let mut path: *mut GpPath = std::ptr::null_mut();
        if GdipCreatePath(FillModeWinding, &mut path).0 == 0 && !path.is_null() {
            let _ = GdipAddPathArc(path, rect[0], rect[1], rect[2], rect[3], start, sweep);
            let mut pen: *mut GpPen = std::ptr::null_mut();
            if GdipCreatePen1(argb, width, UnitPixel, &mut pen).0 == 0 && !pen.is_null() {
                let _ = GdipDrawPath(g, pen, path);
                let _ = GdipDeletePen(pen);
            }
            let _ = GdipDeletePath(path);
        }
    }
}

fn draw_line(g: *mut GpGraphics, x1: f32, y1: f32, x2: f32, y2: f32, argb: u32, width: f32) {
    unsafe {
        let mut pen: *mut GpPen = std::ptr::null_mut();
        if GdipCreatePen1(argb, width, UnitPixel, &mut pen).0 == 0 && !pen.is_null() {
            let _ = GdipSetPenDashStyle(pen, DashStyleDash);
            let _ = GdipSetPenDashStyle(pen, DashStyleSolid);
            let _ = GdipDrawLine(g, pen, x1, y1, x2, y2);
            let _ = GdipDeletePen(pen);
        }
    }
}

fn draw_arrow(g: *mut GpGraphics, pts: [f32; 4], straight: bool, argb: u32, width: f32) {
    let [x1, y1, x2, y2] = pts;
    let head = 13.0f32;
    let dx = x2 - x1;
    let dy = y2 - y1;
    let dist = (dx * dx + dy * dy).sqrt().max(1.0);
    let angle = dy.atan2(dx);
    let line_end_x = x2 - angle.cos() * head * 0.65;
    let line_end_y = y2 - angle.sin() * head * 0.65;

    unsafe {
        let mut pen: *mut GpPen = std::ptr::null_mut();
        if GdipCreatePen1(argb, width, UnitPixel, &mut pen).0 == 0 && !pen.is_null() {
            let mut path: *mut GpPath = std::ptr::null_mut();
            if GdipCreatePath(FillModeWinding, &mut path).0 == 0 && !path.is_null() {
                if straight {
                    let _ = GdipAddPathLine(path, x1, y1, line_end_x, line_end_y);
                } else {
                    let mid_x = (x1 + line_end_x) * 0.5 - (dy / dist) * (dist * 0.14).min(45.0);
                    let mid_y = (y1 + line_end_y) * 0.5 + (dx / dist) * (dist * 0.14).min(45.0);
                    let _ = GdipAddPathBezier(path, x1, y1, mid_x, mid_y, mid_x, mid_y, line_end_x, line_end_y);
                }
                let _ = GdipDrawPath(g, pen, path);
                let _ = GdipDeletePath(path);
            }
            let _ = GdipDeletePen(pen);
        }

        let spread = std::f32::consts::PI / 7.0;
        let pts = [
            PointF { X: x2, Y: y2 },
            PointF {
                X: x2 - (angle - spread).cos() * head,
                Y: y2 - (angle - spread).sin() * head,
            },
            PointF {
                X: x2 - (angle + spread).cos() * head,
                Y: y2 - (angle + spread).sin() * head,
            },
        ];
        let mut brush: *mut GpSolidFill = std::ptr::null_mut();
        if GdipCreateSolidFill(argb, &mut brush).0 == 0 && !brush.is_null() {
            let _ = GdipFillPolygon(g, brush as *mut GpBrush, pts.as_ptr(), 3, FillModeWinding);
            let _ = GdipDeleteBrush(brush as *mut GpBrush);
        }
    }
}

fn catmull_point(p0: [f32; 2], p1: [f32; 2], p2: [f32; 2], p3: [f32; 2], t: f32) -> [f32; 2] {
    let t2 = t * t;
    let t3 = t2 * t;
    let x = 0.5
        * ((2.0 * p1[0])
            + (-p0[0] + p2[0]) * t
            + (2.0 * p0[0] - 5.0 * p1[0] + 4.0 * p2[0] - p3[0]) * t2
            + (-p0[0] + 3.0 * p1[0] - 3.0 * p2[0] + p3[0]) * t3);
    let y = 0.5
        * ((2.0 * p1[1])
            + (-p0[1] + p2[1]) * t
            + (2.0 * p0[1] - 5.0 * p1[1] + 4.0 * p2[1] - p3[1]) * t2
            + (-p0[1] + 3.0 * p1[1] - 3.0 * p2[1] + p3[1]) * t3);
    [x, y]
}

fn lerp_rgb(a: u32, b: u32, t: f32) -> u32 {
    let k = t.clamp(0.0, 1.0);
    let ar = ((a >> 16) & 0xFF) as f32;
    let ag = ((a >> 8) & 0xFF) as f32;
    let ab = (a & 0xFF) as f32;
    let br = ((b >> 16) & 0xFF) as f32;
    let bg = ((b >> 8) & 0xFF) as f32;
    let bb = (b & 0xFF) as f32;
    let r = (ar + (br - ar) * k).round() as u32;
    let g = (ag + (bg - ag) * k).round() as u32;
    let bl = (ab + (bb - ab) * k).round() as u32;
    (r << 16) | (g << 8) | bl
}

#[allow(clippy::too_many_arguments)]
#[allow(dead_code)]
fn fill_gradient_rect(
    g: *mut GpGraphics,
    x: f32,
    y: f32,
    w: f32,
    h: f32,
    x1: f32,
    y1: f32,
    x2: f32,
    y2: f32,
    c1: u32,
    c2: u32,
) {
    unsafe {
        let p1 = PointF { X: x1, Y: y1 };
        let p2 = PointF { X: x2, Y: y2 };
        let mut brush: *mut GpLineGradient = std::ptr::null_mut();
        if GdipCreateLineBrush(&p1, &p2, c1, c2, WrapModeTileFlipXY, &mut brush).0 == 0 && !brush.is_null() {
            let _ = GdipFillRectangle(g, brush as *mut GpBrush, x, y, w, h);
            let _ = GdipDeleteBrush(brush as *mut GpBrush);
        }
    }
}

fn scale_alpha(argb: u32, factor: f64) -> u32 {
    let base_a = ((argb >> 24) & 0xFF) as f64;
    let new_a = (base_a * factor.clamp(0.0, 1.0)).round() as u32;
    (new_a << 24) | (argb & 0x00FF_FFFF)
}
