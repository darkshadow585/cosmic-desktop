//! Edge WebView2 floating Skydive-style Command HUD + Windows System Tray Icon.
//! Runs on an STA Win32 message thread (`COINIT_APARTMENTTHREADED`) and communicates
//! with the Freefall session worker via JSON `JsAction` / `PopoverSnapshot` channels.

use std::cell::RefCell;
use std::ffi::c_void;
use std::path::PathBuf;
use std::rc::Rc;
use std::sync::mpsc::Sender;

use webview2_com::Microsoft::Web::WebView2::Win32::{
    COREWEBVIEW2_COLOR, COREWEBVIEW2_HOST_RESOURCE_ACCESS_KIND_ALLOW, COREWEBVIEW2_PERMISSION_KIND_MICROPHONE,
    COREWEBVIEW2_PERMISSION_STATE_ALLOW, CreateCoreWebView2EnvironmentWithOptions, ICoreWebView2, ICoreWebView2_3,
    ICoreWebView2Controller, ICoreWebView2Controller2,
};
use webview2_com::{
    CreateCoreWebView2ControllerCompletedHandler, CreateCoreWebView2EnvironmentCompletedHandler,
    PermissionRequestedEventHandler, WebMessageReceivedEventHandler, take_pwstr,
};
use windows::Win32::Foundation::{COLORREF, HINSTANCE, HWND, LPARAM, LRESULT, POINT, RECT, WPARAM};
use windows::Win32::Graphics::Dwm::{
    DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_ROUND, DWMWINDOWATTRIBUTE, DwmSetWindowAttribute,
};

#[repr(C)]
struct DwmMargins {
    left: i32,
    right: i32,
    top: i32,
    bottom: i32,
}

#[link(name = "dwmapi")]
unsafe extern "system" {
    fn DwmExtendFrameIntoClientArea(hwnd: HWND, margins: *const DwmMargins) -> windows::core::HRESULT;
}
use windows::Win32::Graphics::Gdi::{
    BI_RGB, BITMAPINFO, BITMAPINFOHEADER, CreateCompatibleDC, CreateDIBSection, CreateEllipticRgn, CreateRoundRectRgn,
    DIB_RGB_COLORS, DeleteDC, DeleteObject, HGDIOBJ, SelectObject, SetWindowRgn,
};
use windows::Win32::System::DataExchange::{CloseClipboard, EmptyClipboard, OpenClipboard, SetClipboardData};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::Memory::{GMEM_MOVEABLE, GlobalAlloc, GlobalLock, GlobalUnlock};
use windows::Win32::UI::HiDpi::GetDpiForWindow;
use windows::Win32::UI::Input::KeyboardAndMouse::ReleaseCapture;
use windows::Win32::UI::Shell::{
    NIF_ICON, NIF_INFO, NIF_MESSAGE, NIF_TIP, NIIF_INFO, NIM_ADD, NIM_DELETE, NIM_MODIFY, NOTIFYICONDATAW,
    Shell_NotifyIconW,
};
use windows::Win32::UI::WindowsAndMessaging::{
    AppendMenuW, CS_HREDRAW, CS_VREDRAW, CreateIconIndirect, CreatePopupMenu, CreateWindowExW, DefWindowProcW,
    DestroyIcon, DestroyMenu, DestroyWindow, EnumWindows, GWLP_USERDATA, GetCursorPos, GetForegroundWindow,
    GetWindowLongPtrW, GetWindowRect, GetWindowTextLengthW, GetWindowThreadProcessId, HICON, HTCAPTION,
    HWND_NOTOPMOST, HWND_TOPMOST, ICON_BIG, ICON_SMALL, ICONINFO, IDC_ARROW, IsIconic, IsWindow, IsWindowVisible,
    LoadCursorW, MF_SEPARATOR, MF_STRING, RegisterClassW, SPI_GETWORKAREA, SW_HIDE, SW_MINIMIZE, SW_RESTORE,
    SW_SHOW, SWP_NOACTIVATE, SendMessageW, SetForegroundWindow, SetWindowDisplayAffinity, SetWindowLongPtrW,
    SetWindowPos, ShowWindow, SystemParametersInfoW, TPM_BOTTOMALIGN, TPM_LEFTALIGN, TPM_NONOTIFY, TPM_RETURNCMD,
    TrackPopupMenu, WA_INACTIVE, WDA_EXCLUDEFROMCAPTURE, WDA_NONE, WM_ACTIVATE, WM_CLOSE, WM_DESTROY,
    WM_LBUTTONDBLCLK, WM_LBUTTONUP, WM_NCCREATE, WM_NCDESTROY, WM_NCLBUTTONDOWN, WM_RBUTTONUP, WM_SETICON, WM_SIZE,
    WM_USER, WNDCLASSW, WS_CLIPCHILDREN, WS_EX_APPWINDOW, WS_MAXIMIZEBOX, WS_MINIMIZEBOX, WS_POPUP,
};
use windows::core::{BOOL, HSTRING, Interface, PCWSTR, PWSTR, w};

use crate::ui_state::{JsAction, PopoverSnapshot};

const POPOVER_HTML: &str = include_str!("popover.html");
const DEFAULT_HUD_W: i32 = 1020;
const DEFAULT_HUD_H: i32 = 660;
const MIN_HUD_W: i32 = 48;
const MAX_HUD_W: i32 = 1200;
const MIN_HUD_H: i32 = 38;
const MAX_HUD_H: i32 = 800;
const WM_TRAY: u32 = WM_USER + 101;
const TRAY_ID: u32 = 1;
const MENU_OPEN: isize = 1001;
const MENU_TALK: isize = 1002;
const MENU_STOP: isize = 1003;
const MENU_CLEAR: isize = 1004;
const MENU_QUIT: isize = 1099;

pub struct PopoverWindow {
    hwnd: HWND,
    tray_icon: HICON,
    visible: bool,
    capture_excluded: bool,
    size_dip: (i32, i32),
    maximized: bool,
    restore_rect: Option<(i32, i32, i32, i32)>,
    inner: Rc<RefCell<WebViewInner>>,
    action_tx: Sender<JsAction>,
    toggle_visibility: Rc<RefCell<bool>>,
    last_external_hwnd: Rc<RefCell<isize>>,
}

struct WebViewInner {
    controller: Option<ICoreWebView2Controller>,
    webview: Option<ICoreWebView2>,
    latest_snapshot: Option<PopoverSnapshot>,
    ready: bool,
}

struct PopoverWndCtx {
    hwnd: HWND,
    action_tx: Sender<JsAction>,
    inner: Rc<RefCell<WebViewInner>>,
    toggle_visibility: Rc<RefCell<bool>>,
    last_external_hwnd: Rc<RefCell<isize>>,
}

impl PopoverWindow {
    pub fn create(action_tx: Sender<JsAction>) -> Result<Self, String> {
        Self::create_with_visibility(action_tx, false)
    }

    pub fn create_with_visibility(action_tx: Sender<JsAction>, start_minimized: bool) -> Result<Self, String> {
        let class_name = w!("CosmicPopoverClass");
        let hinstance = unsafe { GetModuleHandleW(None).ok().map(|m| HINSTANCE(m.0)).unwrap_or_default() };
        let wc = WNDCLASSW {
            style: CS_HREDRAW | CS_VREDRAW,
            lpfnWndProc: Some(popover_wnd_proc),
            hInstance: hinstance,
            hCursor: unsafe { LoadCursorW(None, IDC_ARROW).unwrap_or_default() },
            lpszClassName: class_name,
            ..Default::default()
        };
        unsafe { RegisterClassW(&wc) };

        let inner = Rc::new(RefCell::new(WebViewInner {
            controller: None,
            webview: None,
            latest_snapshot: None,
            ready: false,
        }));
        let toggle_visibility = Rc::new(RefCell::new(!start_minimized));
        let last_external_hwnd = Rc::new(RefCell::new(0isize));

        let ctx_box = Box::new(PopoverWndCtx {
            hwnd: HWND::default(),
            action_tx: action_tx.clone(),
            inner: inner.clone(),
            toggle_visibility: toggle_visibility.clone(),
            last_external_hwnd: last_external_hwnd.clone(),
        });
        let ctx_ptr = Box::into_raw(ctx_box);

        let (x, y, w, h) = work_area_centered(DEFAULT_HUD_W, DEFAULT_HUD_H);
        let hwnd = unsafe {
            CreateWindowExW(
                WS_EX_APPWINDOW,
                class_name,
                w!("Cosmic"),
                WS_POPUP | WS_CLIPCHILDREN | WS_MINIMIZEBOX | WS_MAXIMIZEBOX,
                x,
                y,
                w,
                h,
                None,
                None,
                Some(hinstance),
                Some(ctx_ptr as *const c_void),
            )
        }
        .map_err(|e| {
            unsafe { drop(Box::from_raw(ctx_ptr)) };
            format!("CreateWindowExW popover: {e}")
        })?;

        let tray_icon = create_drop_icon()?;

        unsafe {
            (*ctx_ptr).hwnd = hwnd;
            let pref = DWMWCP_ROUND;
            let _ = DwmSetWindowAttribute(
                hwnd,
                DWMWA_WINDOW_CORNER_PREFERENCE,
                &pref as *const _ as *const c_void,
                size_of::<windows::Win32::Graphics::Dwm::DWM_WINDOW_CORNER_PREFERENCE>() as u32,
            );
            let border_none: u32 = 0xFFFF_FFFE; // DWMWA_COLOR_NONE
            let _ = DwmSetWindowAttribute(
                hwnd,
                DWMWINDOWATTRIBUTE(34),
                &border_none as *const _ as *const c_void,
                size_of::<u32>() as u32,
            );
            let margins = DwmMargins {
                left: -1,
                right: -1,
                top: -1,
                bottom: -1,
            };
            let _ = DwmExtendFrameIntoClientArea(hwnd, &margins);
            let dark_mode: i32 = 1;
            let _ = DwmSetWindowAttribute(
                hwnd,
                DWMWINDOWATTRIBUTE(20),
                &dark_mode as *const _ as *const c_void,
                size_of::<i32>() as u32,
            );
            let acrylic: i32 = 3; // DWMSBT_TRANSIENTWINDOW (Windows 11 Acrylic)
            let _ = DwmSetWindowAttribute(
                hwnd,
                DWMWINDOWATTRIBUTE(38),
                &acrylic as *const _ as *const c_void,
                size_of::<i32>() as u32,
            );
            let _ = SendMessageW(
                hwnd,
                WM_SETICON,
                Some(WPARAM(ICON_BIG as usize)),
                Some(LPARAM(tray_icon.0 as isize)),
            );
            let _ = SendMessageW(
                hwnd,
                WM_SETICON,
                Some(WPARAM(ICON_SMALL as usize)),
                Some(LPARAM(tray_icon.0 as isize)),
            );
            let _ = SetWindowDisplayAffinity(hwnd, WDA_NONE);
            apply_hud_region(hwnd, DEFAULT_HUD_W, DEFAULT_HUD_H, w, h);
            if !start_minimized {
                let _ = ShowWindow(hwnd, SW_SHOW);
                let _ = SetForegroundWindow(hwnd);
            }
        }

        install_tray_icon(hwnd, tray_icon);

        init_webview2(hwnd, inner.clone(), action_tx.clone(), !start_minimized)?;

        Ok(PopoverWindow {
            hwnd,
            tray_icon,
            visible: !start_minimized,
            capture_excluded: false,
            size_dip: (DEFAULT_HUD_W, DEFAULT_HUD_H),
            maximized: false,
            restore_rect: None,
            inner,
            action_tx,
            toggle_visibility,
            last_external_hwnd,
        })
    }

    pub fn start_drag(&self) {
        unsafe {
            let _ = ReleaseCapture();
            let _ = SendMessageW(
                self.hwnd,
                WM_NCLBUTTONDOWN,
                Some(WPARAM(HTCAPTION as usize)),
                Some(LPARAM(0)),
            );
        }
    }

    pub fn resize(&mut self, width_dip: i32, height_dip: i32) {
        let w_dip = width_dip.clamp(MIN_HUD_W, MAX_HUD_W);
        let h_dip = height_dip.clamp(MIN_HUD_H, MAX_HUD_H);
        if self.maximized && w_dip >= 900 {
            return;
        }
        if self.maximized && w_dip < 900 {
            self.maximized = false;
            self.set_corner_round(true);
        }
        if self.size_dip == (w_dip, h_dip) {
            return;
        }
        let prev_w = self.size_dip.0;
        self.size_dip = (w_dip, h_dip);
        unsafe {
            let dpi = GetDpiForWindow(self.hwnd);
            let scale = if dpi > 0 { dpi as f64 / 96.0 } else { 1.0 };
            let work = current_work_area();
            let max_w = (work.right - work.left - 16).max(56);
            let max_h = (work.bottom - work.top - 16).max(48);
            let cw = ((w_dip as f64 * scale).round() as i32).min(max_w);
            let ch = ((h_dip as f64 * scale).round() as i32).min(max_h);
            let mut cur = RECT::default();
            let _ = GetWindowRect(self.hwnd, &mut cur);
            // Anchor to right / bottom edge when anchored near right/bottom so expanding
            // from the floating Skydive orb opens cleanly inward & upward without drifting.
            let mid_x = (cur.left + cur.right) / 2;
            let mid_y = (cur.top + cur.bottom) / 2;
            let work_mid_x = (work.left + work.right) / 2;
            let work_mid_y = (work.top + work.bottom) / 2;
            let (raw_x, raw_y) = if w_dip >= 560 && w_dip <= 740 && h_dip <= 320 {
                // Center Alt+Space Spotlight bar cleanly in upper fifth of screen.
                let sx = work.left + (work.right - work.left - cw) / 2;
                let sy = work.top + ((work.bottom - work.top) as f64 * 0.18) as i32;
                (sx, sy)
            } else if w_dip <= 440 && prev_w >= 500 {
                // Dock floating Frosted Task Strip / Mini PiP cleanly to the bottom-right corner.
                (work.right - cw - 18, work.bottom - ch - 18)
            } else if w_dip >= 900 && prev_w < 900 {
                // Center Cosmic Studio cleanly on screen when expanding from Spotlight or Capsule/PiP.
                (work.left + (work.right - work.left - cw) / 2, work.top + (work.bottom - work.top - ch) / 2)
            } else {
                let rx = if (w_dip - prev_w).abs() > 40 && mid_x > work_mid_x {
                    cur.right - cw
                } else {
                    cur.left
                };
                let ry = if mid_y > work_mid_y {
                    cur.bottom - ch
                } else {
                    cur.top
                };
                (rx, ry)
            };
            let nx = raw_x.clamp(work.left + 8, (work.right - cw - 8).max(work.left + 8));
            let ny = raw_y.clamp(work.top + 8, (work.bottom - ch - 8).max(work.top + 8));
            // Only the compact capsule/PiP or Spotlight bar floats always-on-top; full Studio behaves normally.
            let is_spotlight = (560..=740).contains(&w_dip) && h_dip <= 320;
            let z_order = if w_dip <= 440 || is_spotlight { HWND_TOPMOST } else { HWND_NOTOPMOST };
            let is_orb_circle = (w_dip - h_dip).abs() <= 4 && w_dip <= 160;
            self.set_orb_chrome_mode(is_orb_circle);
            let _ = SetWindowPos(self.hwnd, Some(z_order), nx, ny, cw, ch, SWP_NOACTIVATE);
            apply_hud_region(self.hwnd, w_dip, h_dip, cw, ch);
        }
    }

    pub fn summon_for_spotlight(&mut self) {
        self.visible = true;
        *self.toggle_visibility.borrow_mut() = true;
        unsafe {
            if IsIconic(self.hwnd).as_bool() {
                let _ = ShowWindow(self.hwnd, SW_RESTORE);
            }
            let _ = ShowWindow(self.hwnd, SW_SHOW);
            let _ = SetForegroundWindow(self.hwnd);
            if let Some(ctrl) = &self.inner.borrow().controller {
                let _ = ctrl.SetIsVisible(true);
            }
        }
    }

    pub fn toggle_maximize(&mut self) {
        unsafe {
            let work = current_work_area();
            if self.maximized {
                self.maximized = false;
                self.set_corner_round(true);
                let (x, y, cw, ch) = self.restore_rect.take().unwrap_or_else(|| {
                    let (sw, sh) = scaled_size(self.hwnd, DEFAULT_HUD_W, DEFAULT_HUD_H);
                    let rx = work.left + ((work.right - work.left) - sw) / 2;
                    let ry = work.top + ((work.bottom - work.top) - sh) / 2;
                    (rx, ry, sw, sh)
                });
                let _ = SetWindowPos(self.hwnd, Some(HWND_NOTOPMOST), x, y, cw, ch, SWP_NOACTIVATE);
                apply_hud_region(self.hwnd, self.size_dip.0, self.size_dip.1, cw, ch);
            } else {
                let mut cur = RECT::default();
                let _ = GetWindowRect(self.hwnd, &mut cur);
                let cw_cur = (cur.right - cur.left).max(320);
                let ch_cur = (cur.bottom - cur.top).max(200);
                self.restore_rect = Some((cur.left, cur.top, cw_cur, ch_cur));
                self.maximized = true;
                self.set_corner_round(false);
                let fw = (work.right - work.left).max(640);
                let fh = (work.bottom - work.top).max(400);
                let _ = SetWindowPos(self.hwnd, Some(HWND_NOTOPMOST), work.left, work.top, fw, fh, SWP_NOACTIVATE);
                let _ = SetWindowRgn(self.hwnd, None, true);
            }
        }
    }

    fn set_orb_chrome_mode(&self, orb_circle: bool) {
        self.set_corner_round(!orb_circle);
        // Disable Windows 11 Acrylic backdrop + DWM non-client shadow while docked as the 58x58 orb,
        // otherwise DWM paints a rectangular frosted box ignoring CreateEllipticRgn!
        let backdrop: i32 = if orb_circle { 1 } else { 3 }; // 1=DWMSBT_NONE, 3=DWMSBT_TRANSIENTWINDOW
        let ncrp: i32 = if orb_circle { 1 } else { 2 }; // 1=DWMNCRP_DISABLED, 2=DWMNCRP_ENABLED
        let margins = if orb_circle {
            DwmMargins { left: 0, right: 0, top: 0, bottom: 0 }
        } else {
            DwmMargins { left: -1, right: -1, top: -1, bottom: -1 }
        };
        unsafe {
            let _ = DwmSetWindowAttribute(
                self.hwnd,
                DWMWINDOWATTRIBUTE(38),
                &backdrop as *const _ as *const c_void,
                size_of::<i32>() as u32,
            );
            let _ = DwmSetWindowAttribute(
                self.hwnd,
                DWMWINDOWATTRIBUTE(2), // DWMWA_NCRENDERING_POLICY
                &ncrp as *const _ as *const c_void,
                size_of::<i32>() as u32,
            );
            let _ = DwmExtendFrameIntoClientArea(self.hwnd, &margins);
        }
    }

    fn set_corner_round(&self, rounded: bool) {
        let pref = if rounded {
            DWMWCP_ROUND
        } else {
            windows::Win32::Graphics::Dwm::DWMWCP_DONOTROUND
        };
        unsafe {
            let _ = DwmSetWindowAttribute(
                self.hwnd,
                DWMWA_WINDOW_CORNER_PREFERENCE,
                &pref as *const _ as *const c_void,
                size_of::<windows::Win32::Graphics::Dwm::DWM_WINDOW_CORNER_PREFERENCE>() as u32,
            );
        }
    }

    pub fn minimize_to_taskbar(&self) {
        unsafe {
            let _ = ShowWindow(self.hwnd, SW_MINIMIZE);
        }
    }

    pub fn is_foreground_and_visible(&self) -> bool {
        if self.size_dip.0 < 300 {
            return false;
        }
        unsafe {
            IsWindowVisible(self.hwnd).as_bool()
                && !IsIconic(self.hwnd).as_bool()
                && GetForegroundWindow() == self.hwnd
        }
    }

    /// Return keyboard focus to the app window behind Freefall so typing and shortcuts
    /// reach that app while Freefall stays floating neatly above it.
    pub fn restore_underlying_focus(&self) {
        let saved = *self.last_external_hwnd.borrow();
        let own_pid = std::process::id();
        if saved != 0 {
            let h = HWND(saved as *mut c_void);
            if is_focusable_external(h, own_pid) {
                unsafe {
                    let _ = SetForegroundWindow(h);
                }
                return;
            }
        }
        if let Some(fallback) = find_top_external_window(own_pid) {
            *self.last_external_hwnd.borrow_mut() = fallback.0 as isize;
            unsafe {
                let _ = SetForegroundWindow(fallback);
            }
        }
    }

    pub fn set_visible(&mut self, show: bool) {
        self.visible = show;
        *self.toggle_visibility.borrow_mut() = show;
        unsafe {
            if show {
                let (cw, ch) = scaled_size(self.hwnd, self.size_dip.0, self.size_dip.1);
                let work = current_work_area();
                let mut cur = RECT::default();
                let _ = GetWindowRect(self.hwnd, &mut cur);
                let nx = cur.left.clamp(work.left + 8, (work.right - cw - 8).max(work.left + 8));
                let ny = cur.top.clamp(work.top + 8, (work.bottom - ch - 8).max(work.top + 8));
                let z_order = if self.size_dip.0 < 300 { HWND_TOPMOST } else { HWND_NOTOPMOST };
                if IsIconic(self.hwnd).as_bool() {
                    let _ = ShowWindow(self.hwnd, SW_RESTORE);
                }
                let _ = SetWindowPos(self.hwnd, Some(z_order), nx, ny, cw, ch, SWP_NOACTIVATE);
                let _ = ShowWindow(self.hwnd, SW_SHOW);
                let _ = SetForegroundWindow(self.hwnd);
            } else {
                let _ = ShowWindow(self.hwnd, SW_HIDE);
            }
            if let Some(ctrl) = &self.inner.borrow().controller {
                let _ = ctrl.SetIsVisible(show);
            }
        }
    }

    pub fn toggle(&mut self) {
        let now_vis = !self.visible;
        self.set_visible(now_vis);
    }

    /// Exclude the Popover from AI capture while a task/capture is active, while
    /// leaving it visible to user screenshots when idle.
    pub fn set_capture_excluded(&mut self, exclude: bool) {
        if self.capture_excluded == exclude {
            return;
        }
        self.capture_excluded = exclude;
        unsafe {
            let _ = SetWindowDisplayAffinity(
                self.hwnd,
                if exclude { WDA_EXCLUDEFROMCAPTURE } else { WDA_NONE },
            );
        }
    }

    pub fn push_snapshot(&self, snap: PopoverSnapshot) {
        let json = match serde_json::to_string(&snap) {
            Ok(s) => s,
            Err(_) => return,
        };
        let mut inner = self.inner.borrow_mut();
        inner.latest_snapshot = Some(snap);
        if inner.ready
            && let Some(wv) = &inner.webview
        {
            let hstr = HSTRING::from(json);
            unsafe {
                let _ = wv.PostWebMessageAsJson(&hstr);
            }
        }
    }

    pub fn show_menu(&self) {
        show_tray_menu(self.hwnd, &self.action_tx, &self.toggle_visibility);
    }

    pub fn show_balloon(&self, title: &str, body: &str) {
        let mut nid = NOTIFYICONDATAW {
            cbSize: size_of::<NOTIFYICONDATAW>() as u32,
            hWnd: self.hwnd,
            uID: TRAY_ID,
            uFlags: NIF_INFO,
            dwInfoFlags: NIIF_INFO,
            ..Default::default()
        };
        let clean_title: String = title.chars().take(60).collect();
        let clean_body: String = body.chars().take(240).collect();
        for (dst, ch) in nid.szInfoTitle.iter_mut().take(63).zip(clean_title.encode_utf16()) {
            *dst = ch;
        }
        for (dst, ch) in nid.szInfo.iter_mut().take(255).zip(clean_body.encode_utf16()) {
            *dst = ch;
        }
        unsafe {
            let _ = Shell_NotifyIconW(NIM_MODIFY, &nid);
        }
    }

    pub fn mark_ready(&self) {
        let (wv, snap) = {
            let mut inner = self.inner.borrow_mut();
            inner.ready = true;
            (inner.webview.clone(), inner.latest_snapshot.clone())
        };
        if let (Some(wv), Some(snap)) = (wv, snap)
            && let Ok(json) = serde_json::to_string(&snap)
        {
            unsafe {
                let _ = wv.PostWebMessageAsJson(&HSTRING::from(json));
            }
        }
    }
}

impl Drop for PopoverWindow {
    fn drop(&mut self) {
        remove_tray_icon(self.hwnd);
        if let Some(ctrl) = self.inner.borrow_mut().controller.take() {
            unsafe {
                let _ = ctrl.Close();
            }
        }
        unsafe {
            let _ = DestroyWindow(self.hwnd);
            if !self.tray_icon.0.is_null() {
                let _ = DestroyIcon(self.tray_icon);
            }
        }
    }
}

fn webview2_data_dir() -> PathBuf {
    let base = std::env::var_os("LOCALAPPDATA")
        .map(PathBuf::from)
        .unwrap_or_else(std::env::temp_dir);
    let dir = base.join("Freefall").join("webview2");
    let _ = std::fs::create_dir_all(&dir);
    dir
}

fn launch_media_dir() -> Option<PathBuf> {
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Ok(exe) = std::env::current_exe()
        && let Some(dir) = exe.parent()
    {
        candidates.push(dir.join("assets"));
        if let Some(parent) = dir.parent() {
            candidates.push(parent.join("assets"));
        }
    }
    if let Some(local) = std::env::var_os("LOCALAPPDATA") {
        candidates.push(PathBuf::from(local).join("Freefall").join("media"));
    }
    candidates
        .into_iter()
        .find(|d| d.join("cosmic_launch.mp4").is_file())
}

fn init_webview2(
    hwnd: HWND,
    inner: Rc<RefCell<WebViewInner>>,
    action_tx: Sender<JsAction>,
    initially_visible: bool,
) -> Result<(), String> {
    let data_dir = HSTRING::from(webview2_data_dir().to_string_lossy().as_ref());
    let env_handler = CreateCoreWebView2EnvironmentCompletedHandler::create(Box::new(move |res, env| {
        res?;
        let Some(env) = env else {
            return Ok(());
        };
        let inner_ctrl = inner.clone();
        let tx = action_tx.clone();
        let ctrl_handler = CreateCoreWebView2ControllerCompletedHandler::create(Box::new(move |res, ctrl| {
            res?;
            let Some(ctrl) = ctrl else {
                return Ok(());
            };
            unsafe {
                let mut rect = RECT::default();
                let _ = windows::Win32::UI::WindowsAndMessaging::GetClientRect(hwnd, &mut rect);
                let _ = ctrl.SetBounds(rect);
                let _ = ctrl.SetIsVisible(initially_visible);
                if let Ok(ctrl2) = ctrl.cast::<ICoreWebView2Controller2>() {
                    let _ = ctrl2.SetDefaultBackgroundColor(COREWEBVIEW2_COLOR {
                        A: 0,
                        R: 0,
                        G: 0,
                        B: 0,
                    });
                }
                if let Ok(wv) = ctrl.CoreWebView2() {
                    if let Ok(settings) = wv.Settings() {
                        let _ = settings.SetAreDefaultContextMenusEnabled(false);
                        let _ = settings.SetAreDevToolsEnabled(false);
                    }
                    let mut token = 0i64;
                    let tx_msg = tx.clone();
                    let msg_handler = WebMessageReceivedEventHandler::create(Box::new(move |_wv, args| {
                        let Some(args) = args else { return Ok(()) };
                        let mut pw = PWSTR::null();
                        if args.WebMessageAsJson(&mut pw).is_ok() {
                            let raw = take_pwstr(pw);
                            if let Ok(action) = serde_json::from_str::<JsAction>(&raw) {
                                let _ = tx_msg.send(action);
                            }
                        }
                        Ok(())
                    }));
                    let _ = wv.add_WebMessageReceived(&msg_handler, &mut token);
                    // Auto-allow microphone requests from our own trusted cosmic.media origin
                    // so fresh Windows installs don't silently fail SpeechRecognition during onboarding.
                    let mut perm_token = 0i64;
                    let perm_handler = PermissionRequestedEventHandler::create(Box::new(move |_wv, args| {
                        let Some(args) = args else { return Ok(()) };
                        let mut kind = webview2_com::Microsoft::Web::WebView2::Win32::COREWEBVIEW2_PERMISSION_KIND(0);
                        if args.PermissionKind(&mut kind).is_ok() && kind == COREWEBVIEW2_PERMISSION_KIND_MICROPHONE {
                            let mut uri_pw = PWSTR::null();
                            let uri_ok = if args.Uri(&mut uri_pw).is_ok() {
                                let u = take_pwstr(uri_pw);
                                u.starts_with("https://cosmic.media") || u.starts_with("about:") || u.is_empty()
                            } else {
                                false
                            };
                            if uri_ok {
                                let _ = args.SetState(COREWEBVIEW2_PERMISSION_STATE_ALLOW);
                            }
                        }
                        Ok(())
                    }));
                    let _ = wv.add_PermissionRequested(&perm_handler, &mut perm_token);
                    let mut navigated_virtual = false;
                    if let Some(media_dir) = launch_media_dir()
                        && let Ok(wv3) = wv.cast::<ICoreWebView2_3>()
                    {
                        let folder = HSTRING::from(media_dir.to_string_lossy().as_ref());
                        if wv3
                            .SetVirtualHostNameToFolderMapping(
                                w!("cosmic.media"),
                                &folder,
                                COREWEBVIEW2_HOST_RESOURCE_ACCESS_KIND_ALLOW,
                            )
                            .is_ok()
                        {
                            let rendered = POPOVER_HTML.replace(
                                "/*__COSMIC_LAUNCH_VIDEO_URL__*/",
                                "https://cosmic.media/cosmic_launch.mp4",
                            );
                            let ui_file = media_dir.join("cosmic_ui.html");
                            if std::fs::write(&ui_file, rendered.as_bytes()).is_ok() {
                                let _ = wv.Navigate(w!("https://cosmic.media/cosmic_ui.html"));
                                navigated_virtual = true;
                            }
                        }
                    }
                    if !navigated_virtual {
                        let rendered = POPOVER_HTML.replace("/*__COSMIC_LAUNCH_VIDEO_URL__*/", "");
                        let html = HSTRING::from(rendered);
                        let _ = wv.NavigateToString(&html);
                    }
                    let mut guard = inner_ctrl.borrow_mut();
                    guard.webview = Some(wv);
                    guard.controller = Some(ctrl);
                }
            }
            Ok(())
        }));
        unsafe { env.CreateCoreWebView2Controller(hwnd, &ctrl_handler) }
    }));

    unsafe {
        CreateCoreWebView2EnvironmentWithOptions(
            PCWSTR::null(),
            &data_dir,
            None,
            &env_handler,
        )
    }
    .map_err(|e| format!("WebView2 init failed (install Edge WebView2 Runtime): {e}"))
}

fn apply_hud_region(hwnd: HWND, w_dip: i32, h_dip: i32, cw: i32, ch: i32) {
    unsafe {
        if w_dip >= 500 {
            // Let Windows 11 DWM DWMWCP_ROUND + Acrylic backdrop render smooth antialiased corners.
            let _ = SetWindowRgn(hwnd, None, true);
            return;
        }
        if (w_dip - h_dip).abs() <= 4 && w_dip <= 160 {
            let rgn = CreateEllipticRgn(0, 0, cw + 1, ch + 1);
            if !rgn.is_invalid() && SetWindowRgn(hwnd, Some(rgn), true) == 0 {
                let _ = DeleteObject(HGDIOBJ(rgn.0));
            }
            return;
        }
        let rad = if h_dip <= 58 {
            ch + 2
        } else {
            let scale = cw as f64 / (w_dip.max(1) as f64);
            (14.0 * scale).round() as i32
        };
        let rgn = CreateRoundRectRgn(0, 0, cw + 1, ch + 1, rad, rad);
        if !rgn.is_invalid() && SetWindowRgn(hwnd, Some(rgn), true) == 0 {
            let _ = DeleteObject(HGDIOBJ(rgn.0));
        }
    }
}

fn scaled_size(hwnd: HWND, w_dip: i32, h_dip: i32) -> (i32, i32) {
    let dpi = unsafe { GetDpiForWindow(hwnd) };
    let scale = if dpi > 0 { dpi as f64 / 96.0 } else { 1.0 };
    let work = current_work_area();
    let max_w = (work.right - work.left - 16).max(320);
    let max_h = (work.bottom - work.top - 16).max(58);
    (
        ((w_dip as f64 * scale).round() as i32).min(max_w),
        ((h_dip as f64 * scale).round() as i32).min(max_h),
    )
}

fn current_work_area() -> RECT {
    let mut work = RECT {
        left: 0,
        top: 0,
        right: 1920,
        bottom: 1080,
    };
    unsafe {
        let _ = SystemParametersInfoW(SPI_GETWORKAREA, 0, Some(&mut work as *mut RECT as *mut c_void), Default::default());
    }
    work
}

fn work_area_centered(w: i32, h: i32) -> (i32, i32, i32, i32) {
    let work = current_work_area();
    let ww = (work.right - work.left).max(420);
    let wh = (work.bottom - work.top).max(200);
    let cw = w.min(ww - 16);
    let ch = h.min(wh - 16);
    let x = work.left + (ww - cw) / 2;
    let y = work.top + (wh - ch) / 2;
    (x, y, cw, ch)
}

#[allow(dead_code)]
fn work_area_bottom_right(w: i32, h: i32) -> (i32, i32, i32, i32) {
    let work = current_work_area();
    let ww = (work.right - work.left).max(420);
    let wh = (work.bottom - work.top).max(200);
    let cw = w.min(ww - 16);
    let ch = h.min(wh - 16);
    let x = work.right - cw - 24;
    let y = work.bottom - ch - 20;
    (x, y, cw, ch)
}

fn is_focusable_external(hwnd: HWND, own_pid: u32) -> bool {
    if hwnd.0.is_null() {
        return false;
    }
    unsafe {
        if !IsWindow(Some(hwnd)).as_bool() || !IsWindowVisible(hwnd).as_bool() || IsIconic(hwnd).as_bool() {
            return false;
        }
        let mut pid = 0u32;
        GetWindowThreadProcessId(hwnd, Some(&mut pid));
        if pid == 0 || pid == own_pid {
            return false;
        }
        GetWindowTextLengthW(hwnd) > 0
    }
}

fn find_top_external_window(own_pid: u32) -> Option<HWND> {
    struct Search {
        own_pid: u32,
        found: Option<HWND>,
    }
    unsafe extern "system" fn cb(hwnd: HWND, lparam: LPARAM) -> BOOL {
        let s = unsafe { &mut *(lparam.0 as *mut Search) };
        if is_focusable_external(hwnd, s.own_pid) {
            s.found = Some(hwnd);
            return BOOL(0);
        }
        BOOL(1)
    }
    let mut s = Search { own_pid, found: None };
    unsafe {
        let _ = EnumWindows(Some(cb), LPARAM(&mut s as *mut Search as isize));
    }
    s.found
}

unsafe extern "system" fn popover_wnd_proc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    use windows::Win32::UI::WindowsAndMessaging::CREATESTRUCTW;
    if msg == WM_NCCREATE {
        let cs = unsafe { &*(lparam.0 as *const CREATESTRUCTW) };
        unsafe { SetWindowLongPtrW(hwnd, GWLP_USERDATA, cs.lpCreateParams as isize) };
        return unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) };
    }
    let ptr = unsafe { GetWindowLongPtrW(hwnd, GWLP_USERDATA) } as *mut PopoverWndCtx;
    if msg == WM_NCDESTROY {
        if !ptr.is_null() {
            unsafe {
                SetWindowLongPtrW(hwnd, GWLP_USERDATA, 0);
                drop(Box::from_raw(ptr));
            }
        }
        return LRESULT(0);
    }
    if msg == WM_SIZE && !ptr.is_null() {
        let ctx = unsafe { &*ptr };
        if let Some(ctrl) = &ctx.inner.borrow().controller {
            let mut r = RECT::default();
            unsafe {
                let _ = windows::Win32::UI::WindowsAndMessaging::GetClientRect(hwnd, &mut r);
                let _ = ctrl.SetBounds(r);
            }
        }
        return LRESULT(0);
    }
    if msg == WM_ACTIVATE && !ptr.is_null() {
        let ctx = unsafe { &*ptr };
        if (wparam.0 & 0xFFFF) as u32 != WA_INACTIVE && lparam.0 != 0 {
            let prev = HWND(lparam.0 as *mut c_void);
            if is_focusable_external(prev, std::process::id()) {
                *ctx.last_external_hwnd.borrow_mut() = lparam.0;
            }
        }
        return unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) };
    }
    if msg == WM_CLOSE {
        if !ptr.is_null() {
            let ctx = unsafe { &*ptr };
            let _ = ctx.action_tx.send(JsAction::Quit);
        }
        return LRESULT(0);
    }
    if msg == WM_TRAY && !ptr.is_null() {
        let ctx = unsafe { &*ptr };
        let event = lparam.0 as u32;
        if event == WM_LBUTTONUP || event == WM_LBUTTONDBLCLK {
            let iconic = unsafe { IsIconic(hwnd).as_bool() };
            let next_vis = if iconic { true } else { !*ctx.toggle_visibility.borrow() };
            *ctx.toggle_visibility.borrow_mut() = next_vis;
            unsafe {
                if next_vis {
                    if iconic {
                        let _ = ShowWindow(hwnd, SW_RESTORE);
                    }
                    let _ = ShowWindow(hwnd, SW_SHOW);
                    let _ = SetForegroundWindow(hwnd);
                } else {
                    let _ = ShowWindow(hwnd, SW_HIDE);
                }
            }
            if let Some(ctrl) = &ctx.inner.borrow().controller {
                unsafe {
                    let _ = ctrl.SetIsVisible(next_vis);
                }
            }
            return LRESULT(0);
        }
        if event == WM_RBUTTONUP {
            show_tray_menu(hwnd, &ctx.action_tx, &ctx.toggle_visibility);
            return LRESULT(0);
        }
    }
    if msg == WM_DESTROY {
        remove_tray_icon(hwnd);
    }
    unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) }
}

fn show_tray_menu(hwnd: HWND, action_tx: &Sender<JsAction>, toggle_visibility: &Rc<RefCell<bool>>) {
    unsafe {
        let Ok(menu) = CreatePopupMenu() else { return };
        let _ = AppendMenuW(menu, MF_STRING, MENU_OPEN as usize, w!("Open Cosmic"));
        let _ = AppendMenuW(menu, MF_STRING, MENU_TALK as usize, w!("Talk (Ctrl+Space)"));
        let _ = AppendMenuW(menu, MF_STRING, MENU_STOP as usize, w!("Stop Task (Esc x2)"));
        let _ = AppendMenuW(menu, MF_STRING, MENU_CLEAR as usize, w!("Clear Overlay Ink (Esc)"));
        let _ = AppendMenuW(menu, MF_SEPARATOR, 0, PCWSTR::null());
        let _ = AppendMenuW(menu, MF_STRING, MENU_QUIT as usize, w!("Quit Cosmic (Ctrl+Shift+Q)"));

        let mut pt = POINT::default();
        let _ = GetCursorPos(&mut pt);
        let _ = SetForegroundWindow(hwnd);
        let chosen = TrackPopupMenu(
            menu,
            TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RETURNCMD | TPM_NONOTIFY,
            pt.x,
            pt.y,
            Some(0),
            hwnd,
            None,
        );
        let _ = DestroyMenu(menu);
        match chosen.0 as isize {
            MENU_OPEN => {
                *toggle_visibility.borrow_mut() = true;
                let _ = ShowWindow(hwnd, SW_SHOW);
                let _ = SetForegroundWindow(hwnd);
            }
            MENU_TALK => {
                let _ = action_tx.send(JsAction::StartTalk);
            }
            MENU_STOP => {
                let _ = action_tx.send(JsAction::StopTask);
            }
            MENU_CLEAR => {
                let _ = action_tx.send(JsAction::ClearDrawings);
            }
            MENU_QUIT => {
                let _ = action_tx.send(JsAction::Quit);
            }
            _ => {}
        }
    }
}

fn install_tray_icon(hwnd: HWND, hicon: HICON) {
    let mut nid = NOTIFYICONDATAW {
        cbSize: size_of::<NOTIFYICONDATAW>() as u32,
        hWnd: hwnd,
        uID: TRAY_ID,
        uFlags: NIF_MESSAGE | NIF_ICON | NIF_TIP,
        uCallbackMessage: WM_TRAY,
        hIcon: hicon,
        ..Default::default()
    };
    let tip = "Cosmic (Ctrl+Space to talk)";
    for (dst, ch) in nid.szTip.iter_mut().zip(tip.encode_utf16()) {
        *dst = ch;
    }
    unsafe {
        let _ = Shell_NotifyIconW(NIM_ADD, &nid);
    }
}

fn remove_tray_icon(hwnd: HWND) {
    let nid = NOTIFYICONDATAW {
        cbSize: size_of::<NOTIFYICONDATAW>() as u32,
        hWnd: hwnd,
        uID: TRAY_ID,
        ..Default::default()
    };
    unsafe {
        let _ = Shell_NotifyIconW(NIM_DELETE, &nid);
    }
}

/// Synthesize a crisp 64x64 ARGB Cosmic interlocking orbital rings icon.
fn create_drop_icon() -> Result<HICON, String> {
    const W: i32 = 64;
    unsafe {
        let hdc = windows::Win32::Graphics::Gdi::GetDC(None);
        let mem = CreateCompatibleDC(Some(hdc));
        let bmi = BITMAPINFO {
            bmiHeader: BITMAPINFOHEADER {
                biSize: size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: W,
                biHeight: -W,
                biPlanes: 1,
                biBitCount: 32,
                biCompression: BI_RGB.0,
                ..Default::default()
            },
            ..Default::default()
        };
        let mut bits: *mut c_void = std::ptr::null_mut();
        let color_bmp = CreateDIBSection(Some(mem), &bmi, DIB_RGB_COLORS, &mut bits, None, 0)
            .map_err(|e| format!("tray icon dib: {e}"))?;
        let old = SelectObject(mem, HGDIOBJ(color_bmp.0));
        super::overlay::OverlayWindow::paint_drop_icon_on_hdc(mem, W as f32);
        let _ = SelectObject(mem, old);
        let mask_bmp = windows::Win32::Graphics::Gdi::CreateBitmap(W, W, 1, 1, None);
        let info = ICONINFO {
            fIcon: true.into(),
            xHotspot: 0,
            yHotspot: 0,
            hbmMask: mask_bmp,
            hbmColor: color_bmp,
        };
        let icon = CreateIconIndirect(&info).map_err(|e| format!("CreateIconIndirect: {e}"))?;
        let _ = DeleteObject(HGDIOBJ(color_bmp.0));
        let _ = DeleteObject(HGDIOBJ(mask_bmp.0));
        let _ = DeleteDC(mem);
        let _ = windows::Win32::Graphics::Gdi::ReleaseDC(None, hdc);
        let _ = COLORREF(0);
        Ok(icon)
    }
}

pub fn copy_to_clipboard(text: &str) {
    let utf16: Vec<u16> = text.encode_utf16().chain(std::iter::once(0)).collect();
    unsafe {
        if OpenClipboard(None).is_ok() {
            let _ = EmptyClipboard();
            if let Ok(hmem) = GlobalAlloc(GMEM_MOVEABLE, utf16.len() * 2) {
                let ptr = GlobalLock(hmem) as *mut u16;
                if !ptr.is_null() {
                    std::ptr::copy_nonoverlapping(utf16.as_ptr(), ptr, utf16.len());
                    let _ = GlobalUnlock(hmem);
                    let _ = SetClipboardData(13, Some(windows::Win32::Foundation::HANDLE(hmem.0))); // CF_UNICODETEXT
                }
            }
            let _ = CloseClipboard();
        }
    }
}
