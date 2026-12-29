//! Input. Background mode: window messages posted to the bound target only
//! (the window under the point, or the target's focused window), checked
//! against the target's pid and start time; the pointer never moves.
//! Drive mode: SendInput records tagged with EVENT_TAG in dwExtraInfo,
//! refused while the user holds a modifier (keys the agent holds aside), kept
//! on the target's window in Private mode; what the agent holds is tracked
//! and released (`keys::drive`, `Input::release_all`).

use std::time::Duration;

use freefall_client_core::backend::Input;
use freefall_client_core::plan::{Held, PlannedEvent};
use freefall_client_core::privacy::TargetBinding;
use freefall_client_core::protocol::Mode;
use windows::Win32::Foundation::{HANDLE, HGLOBAL, HWND, LPARAM, POINT, WPARAM};
use windows::Win32::Graphics::Gdi::ScreenToClient;
use windows::Win32::System::DataExchange::{
    CloseClipboard, EmptyClipboard, GetClipboardData, OpenClipboard, SetClipboardData,
};
use windows::Win32::System::Memory::{GMEM_MOVEABLE, GlobalAlloc, GlobalLock, GlobalSize, GlobalUnlock};
use windows::Win32::UI::Input::KeyboardAndMouse::{
    GetAsyncKeyState, GetKeyboardLayout, HKL, INPUT, INPUT_0, INPUT_KEYBOARD, INPUT_MOUSE, KEYBD_EVENT_FLAGS,
    KEYBDINPUT, MAPVK_VK_TO_VSC, MOUSE_EVENT_FLAGS, MOUSEINPUT, MapVirtualKeyW, SendInput, VIRTUAL_KEY, VkKeyScanExW,
};
use windows::Win32::UI::WindowsAndMessaging::{
    GUITHREADINFO, GetCursorPos, GetForegroundWindow, GetGUIThreadInfo, GetSystemMetrics, GetWindowThreadProcessId,
    PostMessageW, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN, SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, WindowFromPoint,
};

use super::{monitor, probe};
use crate::background::{self, Msg};
use crate::keys::{self, EXTRA_INFO, Record};
use crate::winlist;

/// Holds what the agent holds down in drive mode, so the modifier guard
/// skips it and `release_all` lets go of it.
#[derive(Default)]
pub struct WinInput {
    held: Held,
    /// The layout the keys in `held` went down with (public #1561).
    held_layout: keys::HeldLayout<HKL>,
}

fn err(what: &'static str) -> impl Fn(windows::core::Error) -> String {
    move |e| format!("input: {what}: {e}")
}

/// The window is the bound instance's (same pid, same start time).
fn owned_by(h: HWND, target: TargetBinding) -> bool {
    !h.0.is_null() && probe::pid_of(h) == target.pid && probe::start_time(target.pid) == Some(target.start_time)
}

/// The target's control that takes keys: the thread's focus window; when
/// that is null (the app is in the background, so Windows reports no
/// focus), the caret's window, then the thread's active window, then the
/// topmost window. Each candidate must belong to the target.
fn focus_window(target: TargetBinding) -> Result<HWND, String> {
    let windows = probe::windows();
    let top = winlist::paint_order(&windows, target)
        .last()
        .map(|(h, _)| probe::hwnd(*h))
        .ok_or("off_target_window")?;
    // A Store app's input thread is its CoreWindow's, not the frame host's.
    let top = probe::hwnd(probe::owner_of(top).1);
    // SAFETY: plain queries on a window of the target.
    unsafe {
        let thread = GetWindowThreadProcessId(top, None);
        let mut gui = GUITHREADINFO {
            cbSize: size_of::<GUITHREADINFO>() as u32,
            ..Default::default()
        };
        let candidates = if GetGUIThreadInfo(thread, &mut gui).is_ok() {
            [gui.hwndFocus, gui.hwndCaret, gui.hwndActive].map(|h| h.0 as isize)
        } else {
            [0; 3]
        };
        let h = probe::hwnd(winlist::first_window(&candidates, top.0 as isize));
        if !owned_by(h, target) {
            return Err("off_target_window".into());
        }
        Ok(h)
    }
}

fn post(h: HWND, msg: u32, wparam: usize, lparam: isize) -> Result<(), String> {
    // SAFETY: PostMessageW copies the values; the window was checked to be the target's.
    unsafe { PostMessageW(Some(h), msg, WPARAM(wparam), LPARAM(lparam)) }.map_err(err("post"))
}

fn background(events: &[PlannedEvent], target: TargetBinding) -> Result<&'static str, String> {
    let msgs = background::messages(events)?;
    let mut focus: Option<HWND> = None;
    for m in msgs {
        match m {
            Msg::Mouse { msg, x, y, wparam } => {
                let screen = POINT {
                    x: x.floor() as i32,
                    y: y.floor() as i32,
                };
                // SAFETY: plain queries; the result is checked before use.
                let h = unsafe { WindowFromPoint(screen) };
                if !owned_by(h, target) {
                    return Err("off_target_window".into());
                }
                let mut client = screen;
                // SAFETY: valid window and out pointer.
                unsafe {
                    let _ = ScreenToClient(h, &mut client);
                }
                post(h, msg, wparam, background::point_lparam(client.x, client.y))?;
            }
            Msg::Wheel { msg, x, y, delta } => {
                let screen = POINT {
                    x: x.floor() as i32,
                    y: y.floor() as i32,
                };
                // SAFETY: as above.
                let h = unsafe { WindowFromPoint(screen) };
                if !owned_by(h, target) {
                    return Err("off_target_window".into());
                }
                post(
                    h,
                    msg,
                    ((delta as u16) as usize) << 16,
                    background::point_lparam(screen.x, screen.y),
                )?;
            }
            Msg::Key { msg, vk } => {
                let h = match focus {
                    Some(h) => h,
                    None => *focus.insert(focus_window(target)?),
                };
                // SAFETY: a pure mapping call.
                let scan = unsafe { MapVirtualKeyW(vk as u32, MAPVK_VK_TO_VSC) };
                let extended = keys::EXTENDED_VKS.contains(&vk);
                post(h, msg, vk as usize, background::key_lparam(msg, scan, extended))?;
            }
            Msg::Char { unit } => {
                let h = match focus {
                    Some(h) => h,
                    None => *focus.insert(focus_window(target)?),
                };
                post(h, background::WM_CHAR, unit as usize, 1)?;
            }
            Msg::Sleep { ms } => std::thread::sleep(Duration::from_millis(ms)),
        }
    }
    Ok("pid-events")
}

fn input(r: &Record) -> Option<INPUT> {
    Some(match *r {
        Record::Mouse { dx, dy, data, flags } => INPUT {
            r#type: INPUT_MOUSE,
            Anonymous: INPUT_0 {
                mi: MOUSEINPUT {
                    dx,
                    dy,
                    mouseData: data as u32,
                    dwFlags: MOUSE_EVENT_FLAGS(flags),
                    time: 0,
                    dwExtraInfo: EXTRA_INFO,
                },
            },
        },
        Record::Key { vk, scan, flags } => INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 {
                ki: KEYBDINPUT {
                    wVk: VIRTUAL_KEY(vk),
                    wScan: scan,
                    dwFlags: KEYBD_EVENT_FLAGS(flags),
                    time: 0,
                    dwExtraInfo: EXTRA_INFO,
                },
            },
        },
        Record::Sleep { .. } => return None,
    })
}

/// One SendInput call; returns how many records Windows accepted.
fn send(records: &[Record]) -> usize {
    let inputs: Vec<INPUT> = records.iter().filter_map(input).collect();
    if inputs.is_empty() {
        return records.len();
    }
    // SAFETY: a slice of fully initialized INPUT records.
    unsafe { SendInput(&inputs, size_of::<INPUT>() as i32) as usize }
}

/// The virtual screen and the foreground thread's keyboard layout.
fn screen_and_layout() -> (keys::VirtualScreen, HKL) {
    // SAFETY: system metrics and the foreground thread's layout are plain reads.
    unsafe {
        let screen = [
            GetSystemMetrics(SM_XVIRTUALSCREEN),
            GetSystemMetrics(SM_YVIRTUALSCREEN),
            GetSystemMetrics(SM_CXVIRTUALSCREEN),
            GetSystemMetrics(SM_CYVIRTUALSCREEN),
        ];
        let thread = GetWindowThreadProcessId(GetForegroundWindow(), None);
        (screen, GetKeyboardLayout(thread))
    }
}

fn layout_fn(layout: HKL) -> impl Fn(char) -> Option<i16> {
    move |c| {
        let mut units = [0u16; 2];
        // SAFETY: VkKeyScanExW is a pure lookup in the layout.
        (c.encode_utf16(&mut units).len() == 1).then(|| unsafe { VkKeyScanExW(units[0], layout) })
    }
}

pub(crate) fn glide_curve_point(sx: f64, sy: f64, tx: f64, ty: f64, u: f64) -> (f64, f64) {
    let u = u.clamp(0.0, 1.0);
    // Quartic ease-out: snappy takeoff, silky soft deceleration into the target.
    let t = 1.0 - (1.0 - u).powi(4);
    let dx = tx - sx;
    let dy = ty - sy;
    let dist = (dx * dx + dy * dy).sqrt();
    if dist <= 40.0 {
        return (sx + dx * t, sy + dy * t);
    }
    let arc = (dist * 0.045).clamp(4.0, 26.0);
    let nx = -dy / dist;
    let ny = dx / dist;
    let cx = (sx + tx) * 0.5 + nx * arc;
    let cy = (sy + ty) * 0.5 + ny * arc;
    let inv = 1.0 - t;
    let x = inv * inv * sx + 2.0 * inv * t * cx + t * t * tx;
    let y = inv * inv * sy + 2.0 * inv * t * cy + t * t * ty;
    (x, y)
}

fn spin_wait_us(us: u64) {
    let target = std::time::Instant::now() + Duration::from_micros(us);
    while std::time::Instant::now() < target {
        std::hint::spin_loop();
    }
}

fn smooth_glide_first_move(events: &[PlannedEvent], screen: keys::VirtualScreen) {
    let Some((tx, ty)) = events.iter().find_map(|e| match e {
        PlannedEvent::MouseMove { x, y } => Some((*x, *y)),
        _ => None,
    }) else {
        return;
    };
    let mut cur = POINT::default();
    if unsafe { GetCursorPos(&mut cur) }.is_err() {
        return;
    }
    let sx = cur.x as f64;
    let sy = cur.y as f64;
    let dist = ((tx - sx).powi(2) + (ty - sy).powi(2)).sqrt();
    if dist <= 16.0 {
        return;
    }
    let before = monitor::user_input_count();
    // Ultra-snappy 3-5 step ease-out glide (~9-11 ms total instead of 125+ ms OS sleep ticks).
    let steps = ((dist / 240.0).round() as usize).clamp(3, 5);
    for i in 1..steps {
        if monitor::user_input_count() != before {
            return;
        }
        let u = (i as f64) / (steps as f64);
        let (nx, ny) = glide_curve_point(sx, sy, tx, ty, u);
        if let Ok(recs) = keys::records(&[PlannedEvent::MouseMove { x: nx, y: ny }], screen) {
            let _ = send(&recs);
        }
        spin_wait_us(2_200);
    }
}

/// Concatenate pure typing batches (`Unicode`, `return`, `tab`) when long
/// enough or multi-line to benefit from fast clipboard paste in Drive mode.
fn extract_long_typing_text(events: &[PlannedEvent]) -> Option<String> {
    if events.is_empty() {
        return None;
    }
    let mut out = String::new();
    let mut saw_unicode = false;
    for ev in events {
        match ev {
            PlannedEvent::Unicode { text } => {
                saw_unicode = true;
                out.push_str(text);
            }
            PlannedEvent::KeyDown { key } if key.eq_ignore_ascii_case("return") || key.eq_ignore_ascii_case("enter") => {
                out.push('\n');
            }
            PlannedEvent::KeyUp { key } if key.eq_ignore_ascii_case("return") || key.eq_ignore_ascii_case("enter") => {}
            PlannedEvent::KeyDown { key } if key.eq_ignore_ascii_case("tab") => {
                out.push('\t');
            }
            PlannedEvent::KeyUp { key } if key.eq_ignore_ascii_case("tab") => {}
            _ => return None,
        }
    }
    if saw_unicode && (out.chars().count() >= 12 || out.contains('\n')) {
        Some(out)
    } else {
        None
    }
}

fn to_crlf(text: &str) -> String {
    let mut out = String::with_capacity(text.len() + 8);
    let mut prev = '\0';
    for ch in text.chars() {
        if ch == '\n' && prev != '\r' {
            out.push('\r');
        }
        out.push(ch);
        prev = ch;
    }
    out
}

unsafe fn write_clipboard_utf16(utf16: &[u16]) -> bool {
    let Ok(hmem) = (unsafe { GlobalAlloc(GMEM_MOVEABLE, utf16.len() * 2) }) else {
        return false;
    };
    let ptr = unsafe { GlobalLock(hmem) } as *mut u16;
    if ptr.is_null() {
        return false;
    }
    unsafe {
        std::ptr::copy_nonoverlapping(utf16.as_ptr(), ptr, utf16.len());
        let _ = GlobalUnlock(hmem);
        SetClipboardData(13, Some(HANDLE(hmem.0))).is_ok()
    }
}

unsafe fn read_clipboard_utf16() -> Option<Vec<u16>> {
    let handle = unsafe { GetClipboardData(13) }.ok()?;
    let hglobal = HGLOBAL(handle.0);
    let bytes = unsafe { GlobalSize(hglobal) };
    if bytes < 2 {
        return None;
    }
    let ptr = unsafe { GlobalLock(hglobal) } as *const u16;
    if ptr.is_null() {
        return None;
    }
    let units = bytes / 2;
    let slice = unsafe { std::slice::from_raw_parts(ptr, units) };
    let end = slice.iter().position(|&c| c == 0).unwrap_or(units);
    let mut out = slice[..end].to_vec();
    out.push(0);
    unsafe {
        let _ = GlobalUnlock(hglobal);
    }
    Some(out)
}

fn try_clipboard_paste(text: &str) -> bool {
    const VK_LCONTROL: u16 = 0xA2;
    const VK_V: u16 = 0x56;
    let crlf = to_crlf(text);
    let payload: Vec<u16> = crlf.encode_utf16().chain(std::iter::once(0)).collect();
    // SAFETY: Clipboard open/close balanced on this thread; Ctrl+V tagged with EXTRA_INFO.
    let saved = unsafe {
        if OpenClipboard(None).is_err() {
            return false;
        }
        let prev = read_clipboard_utf16();
        let _ = EmptyClipboard();
        let ok = write_clipboard_utf16(&payload);
        let _ = CloseClipboard();
        if !ok {
            return false;
        }
        prev
    };
    let paste = [
        Record::Key { vk: VK_LCONTROL, scan: 0x1D, flags: 0 },
        Record::Key { vk: VK_V, scan: 0x2F, flags: 0 },
        Record::Key { vk: VK_V, scan: 0x2F, flags: keys::KEYEVENTF_KEYUP },
        Record::Key { vk: VK_LCONTROL, scan: 0x1D, flags: keys::KEYEVENTF_KEYUP },
    ];
    let sent = send(&paste);
    std::thread::sleep(Duration::from_millis(18));
    if let Some(prev) = saved {
        unsafe {
            if OpenClipboard(None).is_ok() {
                let _ = EmptyClipboard();
                let _ = write_clipboard_utf16(&prev);
                let _ = CloseClipboard();
            }
        }
    }
    sent == paste.len()
}

impl WinInput {
    fn drive(&mut self, events: &[PlannedEvent], target: Option<TargetBinding>) -> Result<&'static str, String> {
        // SAFETY: GetAsyncKeyState only reads key state.
        keys::modifier_guard(
            &|vk| unsafe { GetAsyncKeyState(vk as i32) } < 0,
            &keys::held_vks(&self.held),
        )?;
        if let Some(target) = target {
            // Private mode: the pointer and the keys stay on the bound app,
            // as in background mode. Checked before anything is sent.
            let mut cursor = POINT::default();
            // SAFETY: plain reads; results are checked before use.
            let (cursor, front) = unsafe {
                let _ = GetCursorPos(&mut cursor);
                (cursor, GetForegroundWindow())
            };
            let on_target = |x: f64, y: f64| {
                // SAFETY: a plain query; the window is checked against the target.
                owned_by(
                    unsafe {
                        WindowFromPoint(POINT {
                            x: x.floor() as i32,
                            y: y.floor() as i32,
                        })
                    },
                    target,
                )
            };
            keys::require_on_target(
                events,
                (cursor.x as f64, cursor.y as f64),
                &on_target,
                owned_by(front, target),
            )?;
        }
        if target.is_none() && self.held.is_empty()
            && let Some(text) = extract_long_typing_text(events)
            && try_clipboard_paste(&text)
        {
            return Ok("hid-events");
        }
        let (screen, front_layout) = screen_and_layout();
        let layout = self.held_layout.for_batch(front_layout);
        if target.is_none() {
            smooth_glide_first_move(events, screen);
        }
        // Checked again before each typed character after the first (#939
        // review): Esc, a takeover, a held modifier or another window in
        // front stops the line within one pause.
        let user_input = monitor::user_input_count;
        // SAFETY: GetAsyncKeyState only reads key state.
        let modifiers =
            |held: &Held| keys::modifier_guard(&|vk| unsafe { GetAsyncKeyState(vk as i32) } < 0, &keys::held_vks(held));
        // SAFETY: a plain read.
        let front = || unsafe { GetForegroundWindow() }.0 as isize;
        let on_target = |w: isize| target.is_none_or(|t| owned_by(HWND(w as *mut _), t));
        let mut watch = keys::TypingWatch::new(&user_input, &modifiers, &front, &on_target);
        let driven = keys::drive(
            events,
            screen,
            &layout_fn(layout),
            &mut self.held,
            &mut send,
            &mut |ms| std::thread::sleep(Duration::from_millis(ms)),
            &mut |ms, held| {
                std::thread::sleep(Duration::from_millis(ms));
                watch.check(held)
            },
        );
        self.held_layout.after_batch(&self.held, layout);
        driven?;
        Ok("hid-events")
    }
}

impl Input for WinInput {
    fn name(&self) -> &'static str {
        "win32"
    }

    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        match mode {
            Mode::Background => background(events, target.ok_or("no_target_app")?),
            Mode::Drive => self.drive(events, target),
            Mode::DryRun | Mode::Guide => Err("bad_command: nothing is posted in this mode".into()),
        }
    }

    fn open(
        &mut self,
        target: &str,
        mode: Mode,
        scope: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        open_target::execute(target, mode, scope)
    }

    fn held(&self) -> Vec<String> {
        self.held.names()
    }

    fn release_all(&mut self) -> Result<Vec<String>, String> {
        self.release_with(keys::release_records)
    }

    fn let_go(&mut self) -> Result<Vec<String>, String> {
        self.release_with(keys::let_go_records)
    }
}

mod open_target {
    use std::path::{Path, PathBuf};

    use freefall_client_core::privacy::TargetBinding;
    use freefall_client_core::protocol::Mode;
    use windows::Win32::Foundation::{HWND, LPARAM};
    use windows::Win32::UI::Shell::ShellExecuteW;
    use windows::Win32::UI::WindowsAndMessaging::{
        EnumWindows, GetWindowTextLengthW, GetWindowTextW, GetWindowThreadProcessId, IsIconic,
        IsWindowVisible, SW_RESTORE, SW_SHOWNOACTIVATE, SW_SHOWNORMAL, SetForegroundWindow,
        ShowWindow,
    };
    use windows::core::{BOOL, PCWSTR};

    #[derive(Debug, Clone, PartialEq, Eq)]
    pub enum TargetKind {
        Url(String),
        AllowlistedUri(String),
        Lookup(String),
    }

    pub fn classify(raw: &str) -> Result<TargetKind, String> {
        let trimmed = raw.trim();
        if trimmed.is_empty() || trimmed.chars().any(|c| c == '\0' || c == '\r' || c == '\n') {
            return Err("bad_command: invalid open target".into());
        }
        if trimmed.starts_with("\\\\") {
            return Err("open_scheme_refused".into());
        }
        let lower = trimmed.to_ascii_lowercase();
        if lower.starts_with("https://") || lower.starts_with("http://") || lower.starts_with("mailto:") {
            if trimmed.chars().any(char::is_whitespace) {
                return Err("bad_command: malformed url".into());
            }
            return Ok(TargetKind::Url(trimmed.to_string()));
        }
        if let Some(colon) = trimmed.find(':') {
            let prefix = &trimmed[..colon];
            // Single ASCII letter before colon is a Windows drive path like C:\...
            let is_drive = prefix.len() == 1 && prefix.as_bytes()[0].is_ascii_alphabetic();
            let looks_like_scheme = !prefix.is_empty()
                && !is_drive
                && prefix
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'+' | b'-' | b'.'));
            if looks_like_scheme {
                return Err("open_scheme_refused".into());
            }
        }
        match lower.as_str() {
            "settings" | "windows settings" | "system settings" => {
                return Ok(TargetKind::AllowlistedUri("ms-settings:".to_string()));
            }
            "mouse settings" | "mouse pointer" | "mouse pointer and touch" => {
                return Ok(TargetKind::AllowlistedUri(
                    "ms-settings:easeofaccess-mousepointer".to_string(),
                ));
            }
            "display settings" => {
                return Ok(TargetKind::AllowlistedUri("ms-settings:display".to_string()));
            }
            "sound settings" => {
                return Ok(TargetKind::AllowlistedUri("ms-settings:sound".to_string()));
            }
            "bluetooth settings" => {
                return Ok(TargetKind::AllowlistedUri("ms-settings:bluetooth".to_string()));
            }
            "wifi settings" | "network settings" => {
                return Ok(TargetKind::AllowlistedUri("ms-settings:network-wifi".to_string()));
            }
            "personalization settings" | "theme settings" => {
                return Ok(TargetKind::AllowlistedUri(
                    "ms-settings:personalization".to_string(),
                ));
            }
            "apps settings" | "installed apps" => {
                return Ok(TargetKind::AllowlistedUri("ms-settings:appsfeatures".to_string()));
            }
            "microphone settings" | "privacy microphone" => {
                return Ok(TargetKind::AllowlistedUri(
                    "ms-settings:privacy-microphone".to_string(),
                ));
            }
            "windows update" => {
                return Ok(TargetKind::AllowlistedUri(
                    "ms-settings:windowsupdate".to_string(),
                ));
            }
            "microsoft store" | "store" => {
                return Ok(TargetKind::AllowlistedUri("ms-windows-store:".to_string()));
            }
            "camera" => {
                return Ok(TargetKind::AllowlistedUri(
                    "microsoft.windows.camera:".to_string(),
                ));
            }
            "whatsapp" | "whatsapp desktop" => {
                return Ok(TargetKind::AllowlistedUri("whatsapp:".to_string()));
            }
            _ => {}
        }
        Ok(TargetKind::Lookup(trimmed.to_string()))
    }

    pub fn is_blocked_extension(path: &Path) -> bool {
        let Some(ext) = path.extension().and_then(|s| s.to_str()) else {
            return false;
        };
        matches!(
            ext.to_ascii_lowercase().as_str(),
            "bat" | "cmd" | "ps1" | "psm1" | "vbs" | "vbe" | "js" | "jse" | "wsf" | "wsh" | "hta" | "reg" | "inf" | "scr"
        )
    }

    pub fn app_candidates(name: &str) -> (Vec<&'static str>, Vec<String>) {
        let mut clean = name.trim().to_ascii_lowercase();
        for suffix in [" app", " application"] {
            if clean.ends_with(suffix) {
                clean = clean[..clean.len() - suffix.len()].trim().to_string();
            }
        }
        let exes: Vec<&'static str> = match clean.as_str() {
            "chrome" | "google chrome" | "chrome.exe" => vec!["chrome.exe"],
            "edge" | "microsoft edge" | "msedge" | "msedge.exe" => vec!["msedge.exe"],
            "firefox" | "mozilla firefox" | "firefox.exe" => vec!["firefox.exe"],
            "brave" | "brave browser" | "brave.exe" => vec!["brave.exe"],
            "notepad" | "notepad.exe" => vec!["notepad.exe"],
            "calculator" | "calc" | "calc.exe" => vec!["calc.exe"],
            "explorer" | "file explorer" | "files" | "finder" | "explorer.exe" => {
                vec!["explorer.exe"]
            }
            "paint" | "mspaint" | "mspaint.exe" => vec!["mspaint.exe"],
            "cmd" | "command prompt" | "cmd.exe" => vec!["cmd.exe"],
            "powershell" | "windows powershell" | "powershell.exe" | "pwsh" => {
                vec!["pwsh.exe", "powershell.exe"]
            }
            "terminal" | "windows terminal" | "wt" | "wt.exe" => vec!["wt.exe"],
            "code" | "vscode" | "vs code" | "visual studio code" | "code.exe" => vec!["Code.exe"],
            "snipping tool" | "snip" => vec!["SnippingTool.exe"],
            "task manager" | "taskmgr" => vec!["Taskmgr.exe"],
            "word" | "microsoft word" => vec!["WINWORD.EXE"],
            "excel" | "microsoft excel" => vec!["EXCEL.EXE"],
            "powerpoint" | "microsoft powerpoint" => vec!["POWERPNT.EXE"],
            "spotify" => vec!["Spotify.exe"],
            "vlc" | "vlc media player" => vec!["vlc.exe"],
            "telegram" | "telegram desktop" => vec!["Telegram.exe"],
            "discord" => vec!["Discord.exe"],
            "zoom" | "zoom workplace" => vec!["Zoom.exe"],
            "obs" | "obs studio" => vec!["obs64.exe"],
            "whatsapp" | "whatsapp desktop" => vec!["WhatsApp.exe"],
            _ => Vec::new(),
        };
        let mut names = vec![clean.clone()];
        match clean.as_str() {
            "chrome" => names.push("google chrome".into()),
            "edge" => names.push("microsoft edge".into()),
            "code" | "vscode" | "vs code" => names.push("visual studio code".into()),
            "explorer" | "files" | "finder" => names.push("file explorer".into()),
            "calc" => names.push("calculator".into()),
            "terminal" | "wt" => names.push("windows terminal".into()),
            "word" => names.push("microsoft word".into()),
            "excel" => names.push("microsoft excel".into()),
            "powerpoint" => names.push("microsoft powerpoint".into()),
            "obs" => names.push("obs studio".into()),
            "whatsapp desktop" => names.push("whatsapp".into()),
            _ => {}
        }
        (exes, names)
    }

    fn normalize_key(s: &str) -> String {
        s.chars()
            .filter(|c| c.is_ascii_alphanumeric())
            .map(|c| c.to_ascii_lowercase())
            .collect()
    }

    fn resolve_known_folder(name: &str) -> Option<PathBuf> {
        let lower = name.trim().to_ascii_lowercase();
        let profile = std::env::var_os("USERPROFILE").map(PathBuf::from)?;
        if lower == "~" || lower == "home" {
            return profile.is_dir().then_some(profile);
        }
        if let Some(rest) = name.trim().strip_prefix("~/").or_else(|| name.trim().strip_prefix("~\\")) {
            let p = profile.join(rest);
            return p.exists().then_some(p);
        }
        let sub = match lower.as_str() {
            "desktop" => "Desktop",
            "downloads" => "Downloads",
            "documents" => "Documents",
            "pictures" => "Pictures",
            "music" => "Music",
            "videos" => "Videos",
            _ => return None,
        };
        for base in [
            Some(profile.clone()),
            std::env::var_os("OneDrive").map(PathBuf::from),
            Some(profile.join("OneDrive")),
        ]
        .into_iter()
        .flatten()
        {
            let p = base.join(sub);
            if p.is_dir() {
                return Some(p);
            }
        }
        None
    }

    fn walk_shortcuts(dir: &Path, depth: usize, names: &[String], best: &mut Option<(u8, PathBuf)>) {
        if depth > 4 || !dir.is_dir() {
            return;
        }
        let Ok(entries) = std::fs::read_dir(dir) else {
            return;
        };
        for entry in entries.flatten() {
            let path = entry.path();
            if path.is_dir() {
                walk_shortcuts(&path, depth + 1, names, best);
                continue;
            }
            let Some(ext) = path.extension().and_then(|e| e.to_str()) else {
                continue;
            };
            if !matches!(
                ext.to_ascii_lowercase().as_str(),
                "lnk" | "appref-ms" | "url" | "exe"
            ) {
                continue;
            }
            let Some(stem) = path.file_stem().and_then(|s| s.to_str()) else {
                continue;
            };
            let stem_low = stem.to_ascii_lowercase();
            if stem_low.contains("uninstall") || stem_low.contains("help") {
                continue;
            }
            let stem_norm = normalize_key(&stem_low);
            let mut rank: u8 = 0;
            for n in names {
                let n_norm = normalize_key(n);
                if stem_low == *n {
                    rank = rank.max(4);
                } else if !n_norm.is_empty() && stem_norm == n_norm {
                    rank = rank.max(3);
                } else if stem_low.starts_with(n) || (!n_norm.is_empty() && stem_norm.starts_with(&n_norm) && n_norm.len() >= 3) {
                    rank = rank.max(2);
                } else if n_norm.len() >= 4 && stem_norm.contains(&n_norm) {
                    rank = rank.max(1);
                }
            }
            if rank > 0 {
                let better = match best {
                    None => true,
                    Some((cur, cur_p)) => {
                        rank > *cur
                            || (rank == *cur && path.to_string_lossy().len() < cur_p.to_string_lossy().len())
                    }
                };
                if better {
                    *best = Some((rank, path));
                }
            }
        }
    }

    fn find_in_path_or_dirs(exe: &str) -> Option<PathBuf> {
        if let Some(paths) = std::env::var_os("PATH") {
            for dir in std::env::split_paths(&paths) {
                let cand = dir.join(exe);
                if cand.is_file() {
                    return Some(cand);
                }
            }
        }
        let mut bases: Vec<PathBuf> = Vec::new();
        for env_key in ["LocalAppData", "ProgramFiles", "ProgramFiles(x86)"] {
            if let Some(v) = std::env::var_os(env_key) {
                bases.push(PathBuf::from(v));
            }
        }
        if let Some(local) = std::env::var_os("LocalAppData") {
            let local_p = PathBuf::from(local);
            bases.push(local_p.join("Programs"));
            bases.push(local_p.join("Microsoft").join("WindowsApps"));
        }
        for base in bases {
            let direct = base.join(exe);
            if direct.is_file() {
                return Some(direct);
            }
            if let Ok(entries) = std::fs::read_dir(&base) {
                for e in entries.flatten() {
                    let sub = e.path();
                    if sub.is_dir() {
                        let p1 = sub.join(exe);
                        if p1.is_file() {
                            return Some(p1);
                        }
                        let p2 = sub.join("Application").join(exe);
                        if p2.is_file() {
                            return Some(p2);
                        }
                    }
                }
            }
        }
        None
    }

    fn try_focus_running_window(names: &[String], exes: &[&str], scope: Option<TargetBinding>) -> bool {
        struct Search {
            names: Vec<String>,
            exes: Vec<String>,
            own_pid: u32,
            scope_pid: Option<u32>,
            found: Option<HWND>,
        }
        unsafe extern "system" fn enum_cb(hwnd: HWND, lparam: LPARAM) -> BOOL {
            let s = unsafe { &mut *(lparam.0 as *mut Search) };
            if !unsafe { IsWindowVisible(hwnd) }.as_bool() {
                return BOOL(1);
            }
            let mut pid: u32 = 0;
            unsafe { GetWindowThreadProcessId(hwnd, Some(&mut pid)) };
            if pid == 0 || pid == s.own_pid {
                return BOOL(1);
            }
            if let Some(sp) = s.scope_pid {
                if pid != sp {
                    return BOOL(1);
                }
            }
            let len = unsafe { GetWindowTextLengthW(hwnd) };
            if len <= 0 {
                return BOOL(1);
            }
            let mut buf = vec![0u16; (len as usize) + 2];
            let read = unsafe { GetWindowTextW(hwnd, &mut buf) };
            if read <= 0 {
                return BOOL(1);
            }
            let title = String::from_utf16_lossy(&buf[..read as usize]).to_ascii_lowercase();
            let title_norm = normalize_key(&title);
            let matched_name = s.names.iter().any(|n| {
                let n_norm = normalize_key(n);
                !n_norm.is_empty() && (title.contains(n) || title_norm.contains(&n_norm))
            });
            let matched_exe = s.exes.iter().any(|e| {
                let stem = e.trim_end_matches(".exe").to_ascii_lowercase();
                !stem.is_empty() && title.contains(&stem)
            });
            if matched_name || matched_exe {
                s.found = Some(hwnd);
                return BOOL(0);
            }
            BOOL(1)
        }

        let mut search = Search {
            names: names.to_vec(),
            exes: exes.iter().map(|s| s.to_ascii_lowercase()).collect(),
            own_pid: std::process::id(),
            scope_pid: scope.map(|b| b.pid),
            found: None,
        };
        unsafe {
            let _ = EnumWindows(Some(enum_cb), LPARAM(&mut search as *mut Search as isize));
        }
        if let Some(hwnd) = search.found {
            unsafe {
                if IsIconic(hwnd).as_bool() {
                    let _ = ShowWindow(hwnd, SW_RESTORE);
                }
                let _ = SetForegroundWindow(hwnd);
            }
            return true;
        }
        false
    }

    fn shell_open(target: &str, activate: bool) -> Result<(), String> {
        let verb: Vec<u16> = "open".encode_utf16().chain(std::iter::once(0)).collect();
        let file: Vec<u16> = target.encode_utf16().chain(std::iter::once(0)).collect();
        let show = if activate { SW_SHOWNORMAL } else { SW_SHOWNOACTIVATE };
        let hinst = unsafe {
            ShellExecuteW(
                None,
                PCWSTR(verb.as_ptr()),
                PCWSTR(file.as_ptr()),
                PCWSTR::null(),
                PCWSTR::null(),
                show,
            )
        };
        let code = hinst.0 as isize;
        if code > 32 {
            Ok(())
        } else {
            Err(format!("open_failed: ShellExecuteW error {code}"))
        }
    }

    pub fn execute(
        target: &str,
        mode: Mode,
        scope: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        let kind = classify(target)?;
        match mode {
            Mode::DryRun | Mode::Guide => {
                return Err("bad_command: nothing is posted in this mode".into());
            }
            Mode::Drive | Mode::Background => {}
        }
        let activate = mode == Mode::Drive;
        match kind {
            TargetKind::Url(url) => {
                shell_open(&url, activate)?;
                Ok("url")
            }
            TargetKind::AllowlistedUri(uri) => {
                shell_open(&uri, activate)?;
                Ok("shell")
            }
            TargetKind::Lookup(name) => {
                if let Some(folder) = resolve_known_folder(&name) {
                    shell_open(&folder.to_string_lossy(), activate)?;
                    return Ok("folder");
                }
                let explicit = PathBuf::from(&name);
                if (explicit.is_absolute() || name.contains('\\') || name.contains('/'))
                    && explicit.exists()
                {
                    if is_blocked_extension(&explicit) {
                        return Err("open_scheme_refused".into());
                    }
                    let kind = if explicit.is_dir() { "folder" } else { "shell" };
                    shell_open(&explicit.to_string_lossy(), activate)?;
                    return Ok(kind);
                }

                let (exes, names) = app_candidates(&name);
                if activate && try_focus_running_window(&names, &exes, scope) {
                    return Ok("window");
                }

                // Prefer installed .exe or Start Menu / Desktop shortcuts.
                for exe in &exes {
                    if let Some(p) = find_in_path_or_dirs(exe) {
                        shell_open(&p.to_string_lossy(), activate)?;
                        return Ok("shell");
                    }
                }
                if !name.contains(' ') {
                    let exe_guess = if name.to_ascii_lowercase().ends_with(".exe") {
                        name.clone()
                    } else {
                        format!("{name}.exe")
                    };
                    if let Some(p) = find_in_path_or_dirs(&exe_guess) {
                        if !is_blocked_extension(&p) {
                            shell_open(&p.to_string_lossy(), activate)?;
                            return Ok("shell");
                        }
                    }
                }

                let mut shortcut_dirs: Vec<PathBuf> = Vec::new();
                for key in ["AppData", "ProgramData"] {
                    if let Some(v) = std::env::var_os(key) {
                        shortcut_dirs.push(
                            PathBuf::from(v)
                                .join("Microsoft")
                                .join("Windows")
                                .join("Start Menu")
                                .join("Programs"),
                        );
                    }
                }
                if let Some(profile) = std::env::var_os("USERPROFILE") {
                    let p = PathBuf::from(profile);
                    shortcut_dirs.push(p.join("Desktop"));
                    shortcut_dirs.push(p.join("OneDrive").join("Desktop"));
                }
                if let Some(pub_dir) = std::env::var_os("PUBLIC") {
                    shortcut_dirs.push(PathBuf::from(pub_dir).join("Desktop"));
                }

                let mut best: Option<(u8, PathBuf)> = None;
                for dir in &shortcut_dirs {
                    walk_shortcuts(dir, 0, &names, &mut best);
                }
                if let Some((_, path)) = best {
                    shell_open(&path.to_string_lossy(), activate)?;
                    return Ok("shell");
                }

                // Some Store/registered apps only resolve through ShellExecuteW via bare alias exe.
                for exe in exes {
                    if shell_open(exe, activate).is_ok() {
                        return Ok("shell");
                    }
                }

                // Famous web destinations open instantly in default browser when no local app matches.
                if activate {
                    let clean = name.trim().to_ascii_lowercase();
                    let web_url = match clean.as_str() {
                        "youtube" | "yt" => Some("https://www.youtube.com"),
                        "gmail" => Some("https://mail.google.com"),
                        "google" => Some("https://www.google.com"),
                        "chatgpt" | "skydive" => Some("https://chatgpt.com"),
                        "gemini" | "google gemini" | "gymni" | "gemni" => Some("https://gemini.google.com"),
                        "openrouter" | "open router" => Some("https://openrouter.ai"),
                        "github" => Some("https://github.com"),
                        "whatsapp web" => Some("https://web.whatsapp.com"),
                        _ => None,
                    };
                    if let Some(url) = web_url {
                        shell_open(url, true)?;
                        return Ok("url");
                    }
                }

                Err("open_not_found".into())
            }
        }
    }

    #[cfg(test)]
    mod tests {
        use super::*;

        #[test]
        fn classify_accepts_https_and_mailto_and_refuses_other_schemes() {
            assert_eq!(
                classify("https://youtube.com").unwrap(),
                TargetKind::Url("https://youtube.com".into())
            );
            assert_eq!(
                classify("mailto:me@example.org?subject=Hi").unwrap(),
                TargetKind::Url("mailto:me@example.org?subject=Hi".into())
            );
            assert_eq!(
                classify("Settings").unwrap(),
                TargetKind::AllowlistedUri("ms-settings:".into())
            );
            assert_eq!(
                classify("WhatsApp").unwrap(),
                TargetKind::AllowlistedUri("whatsapp:".into())
            );
            assert_eq!(classify("Chrome").unwrap(), TargetKind::Lookup("Chrome".into()));
            assert_eq!(
                classify(r"C:\Windows\notepad.exe").unwrap(),
                TargetKind::Lookup(r"C:\Windows\notepad.exe".into())
            );
            assert_eq!(classify("file:///etc/passwd").unwrap_err(), "open_scheme_refused");
            assert_eq!(classify(r"\\server\share\x").unwrap_err(), "open_scheme_refused");
        }

        #[test]
        fn blocked_extensions_refuse_scripts() {
            assert!(is_blocked_extension(Path::new("run.bat")));
            assert!(is_blocked_extension(Path::new("evil.PS1")));
            assert!(!is_blocked_extension(Path::new("notepad.exe")));
            assert!(!is_blocked_extension(Path::new("Chrome.lnk")));
        }

        #[test]
        fn common_windows_app_names_map_to_executables() {
            let (exes, names) = app_candidates("Google Chrome");
            assert_eq!(exes, vec!["chrome.exe"]);
            assert!(names.contains(&"google chrome".to_string()));
            let (exes, _) = app_candidates("Calculator");
            assert_eq!(exes, vec!["calc.exe"]);
        }

        #[test]
        fn nonexistent_app_returns_open_not_found() {
            let err = execute("DefinitelyMissingApp998877", Mode::Drive, None).unwrap_err();
            assert_eq!(err, "open_not_found");
        }

        #[test]
        fn long_or_multiline_typing_uses_clipboard_paste() {
            use crate::win::input::{extract_long_typing_text, to_crlf};
            use freefall_client_core::plan::PlannedEvent;
            let short = vec![PlannedEvent::Unicode { text: "hello world".into() }];
            assert_eq!(extract_long_typing_text(&short), None);

            let long_line = vec![PlannedEvent::Unicode { text: "a".repeat(60) }];
            assert_eq!(extract_long_typing_text(&long_line).as_deref().map(str::len), Some(60));

            let multiline = vec![
                PlannedEvent::Unicode { text: "line 1".into() },
                PlannedEvent::KeyDown { key: "return".into() },
                PlannedEvent::KeyUp { key: "return".into() },
                PlannedEvent::Unicode { text: "line 2".into() },
            ];
            assert_eq!(extract_long_typing_text(&multiline).as_deref(), Some("line 1\nline 2"));
            assert_eq!(to_crlf("a\nb\r\nc"), "a\r\nb\r\nc");
        }

        #[test]
        fn glide_curve_is_smooth_bezier_with_exact_endpoints() {
            use crate::win::input::glide_curve_point;
            let (x0, y0) = glide_curve_point(100.0, 200.0, 900.0, 200.0, 0.0);
            let (x1, y1) = glide_curve_point(100.0, 200.0, 900.0, 200.0, 1.0);
            assert!((x0 - 100.0).abs() < 1e-6 && (y0 - 200.0).abs() < 1e-6);
            assert!((x1 - 900.0).abs() < 1e-6 && (y1 - 200.0).abs() < 1e-6);

            let (xm1, ym1) = glide_curve_point(100.0, 200.0, 900.0, 200.0, 0.25);
            let (xm2, _) = glide_curve_point(100.0, 200.0, 900.0, 200.0, 0.75);
            assert!(xm1 > 100.0 && xm2 > xm1 && xm2 < 900.0);
            // Gentle vertical arc on a long horizontal move.
            assert!((ym1 - 200.0).abs() > 1.0 && (ym1 - 200.0).abs() < 26.0);
        }
    }
}

type Records = fn(&Held, keys::VirtualScreen, &dyn Fn(char) -> Option<i16>) -> Vec<keys::Record>;

impl WinInput {
    fn release_with(&mut self, records_for: Records) -> Result<Vec<String>, String> {
        if self.held.is_empty() {
            return Ok(Vec::new());
        }
        let names = self.held.names();
        let (screen, front_layout) = screen_and_layout();
        let layout = self.held_layout.for_release(front_layout);
        let records = records_for(&self.held, screen, &layout_fn(layout));
        // Forget them either way: retrying a blocked release would only repeat.
        self.held.clear();
        if send(&records) < records.len() {
            return Err(format!("input: Windows blocked releasing {}", names.join(", ")));
        }
        Ok(names)
    }
}
