//! The user-input monitor: WH_KEYBOARD_LL and WH_MOUSE_LL on a thread of its
//! own with a message loop. Every event is passed on (CallNextHookEx); a copy
//! goes to the session through a channel, via [`crate::hooks`]. Esc twice
//! stops everything; other user input while the agent works takes over.

use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{Receiver, Sender, channel};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use freefall_client_core::safety::{EVENT_TAG, UserEvent};
use windows::Win32::Foundation::{HINSTANCE, LPARAM, LRESULT, WPARAM};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::Threading::GetCurrentThreadId;
use windows::Win32::UI::Input::KeyboardAndMouse::{
    GetAsyncKeyState, VK_CONTROL, VK_LCONTROL, VK_MENU, VK_RCONTROL, VK_SPACE,
};
use windows::Win32::UI::WindowsAndMessaging::{
    CallNextHookEx, DispatchMessageW, GetMessageW, HC_ACTION, KBDLLHOOKSTRUCT, MSG, MSLLHOOKSTRUCT, PostThreadMessageW,
    SetWindowsHookExW, TranslateMessage, UnhookWindowsHookEx, WH_KEYBOARD_LL, WH_MOUSE_LL, WM_QUIT,
};

use crate::hooks::{self, Pumped, VK_ESCAPE, WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP};

/// Global Push-to-Talk (`Ctrl+Space`) and single-Esc draw-clear notifications
/// used only when a GUI session attaches a feedback sender.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HookFeedback {
    PttDown,
    PttUp,
    SingleEscape,
    ToggleSpotlight,
    QuitApp,
}

static SINK: OnceLock<Mutex<Option<Sender<UserEvent>>>> = OnceLock::new();
static FEEDBACK_SINK: OnceLock<Mutex<Option<Sender<HookFeedback>>>> = OnceLock::new();
static PTT_ACTIVE: AtomicBool = AtomicBool::new(false);
static SPOTLIGHT_DOWN: AtomicBool = AtomicBool::new(false);
static ESC_DOWN: AtomicBool = AtomicBool::new(false);
static QUIT_SENT: AtomicBool = AtomicBool::new(false);
/// Set when GetMessageW fails on the hook thread (the hooks are gone).
static LOST: AtomicBool = AtomicBool::new(false);
static CLOCK: OnceLock<Instant> = OnceLock::new();

fn now() -> f64 {
    CLOCK.get_or_init(Instant::now).elapsed().as_secs_f64()
}

/// Key or button presses and scrolls by the user (not the agent's own
/// tagged input), counted on the hook thread. Drive mode reads it between
/// typed characters to stop a long line at once (`keys::TypingWatch`); the
/// events still go to the session, which decides Esc twice or a takeover.
static USER_INPUT: AtomicU64 = AtomicU64::new(0);

/// The user-input count; `u64::MAX` once the hooks are lost (Esc twice can
/// no longer be seen, so typing stops).
pub fn user_input_count() -> u64 {
    if LOST.load(Ordering::SeqCst) {
        return u64::MAX;
    }
    USER_INPUT.load(Ordering::SeqCst)
}

fn forward(e: Option<UserEvent>) {
    if let Some(e) = &e
        && hooks::counts_as_user_input(e)
    {
        USER_INPUT.fetch_add(1, Ordering::SeqCst);
    }
    if let (Some(e), Some(sink)) = (e, SINK.get())
        && let Ok(guard) = sink.lock()
        && let Some(tx) = guard.as_ref()
    {
        let _ = tx.send(e);
    }
}

fn send_feedback(ev: HookFeedback) {
    if let Some(sink) = FEEDBACK_SINK.get()
        && let Ok(guard) = sink.lock()
        && let Some(tx) = guard.as_ref()
    {
        let _ = tx.send(ev);
    }
}

fn check_ui_hotkeys(msg: u32, vk: u32, extra: usize) {
    if extra as i64 == EVENT_TAG {
        return;
    }
    let has_feedback = FEEDBACK_SINK
        .get()
        .and_then(|s| s.lock().ok())
        .is_some_and(|g| g.is_some());
    if !has_feedback {
        return;
    }
    let down = matches!(msg, WM_KEYDOWN | WM_SYSKEYDOWN);
    let up = matches!(msg, WM_KEYUP | WM_SYSKEYUP);
    if vk == VK_SPACE.0 as u32 && down {
        // SAFETY: side-neutral GetAsyncKeyState checks on VK_CONTROL and VK_MENU (Alt).
        let ctrl_held = unsafe { GetAsyncKeyState(i32::from(VK_CONTROL.0)) } < 0;
        let alt_held = unsafe { GetAsyncKeyState(i32::from(VK_MENU.0)) } < 0;
        if ctrl_held && !PTT_ACTIVE.swap(true, Ordering::AcqRel) {
            send_feedback(HookFeedback::PttDown);
        } else if alt_held && !ctrl_held && !SPOTLIGHT_DOWN.swap(true, Ordering::AcqRel) {
            send_feedback(HookFeedback::ToggleSpotlight);
        }
    } else if up
        && (vk == VK_SPACE.0 as u32 || vk == VK_MENU.0 as u32)
        && SPOTLIGHT_DOWN.swap(false, Ordering::AcqRel)
    {
        // Released Alt+Space chord; no release feedback needed.
    }
    if up
        && (vk == VK_SPACE.0 as u32 || vk == VK_LCONTROL.0 as u32 || vk == VK_RCONTROL.0 as u32)
        && PTT_ACTIVE.swap(false, Ordering::AcqRel)
    {
        send_feedback(HookFeedback::PttUp);
    } else if vk == VK_ESCAPE {
        if down && !ESC_DOWN.swap(true, Ordering::AcqRel) {
            send_feedback(HookFeedback::SingleEscape);
        } else if up {
            ESC_DOWN.store(false, Ordering::Release);
        }
    } else if vk == 0x51 && down {
        // Ctrl+Shift+Q quits Freefall cleanly from anywhere without Task Manager.
        let ctrl = unsafe { GetAsyncKeyState(i32::from(VK_CONTROL.0)) } < 0;
        let shift = unsafe { GetAsyncKeyState(0x10) } < 0;
        if ctrl && shift && !QUIT_SENT.swap(true, Ordering::AcqRel) {
            send_feedback(HookFeedback::QuitApp);
        }
    }
}

unsafe extern "system" fn keyboard(code: i32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    if code == HC_ACTION as i32 {
        // SAFETY: for HC_ACTION, lparam points to a KBDLLHOOKSTRUCT.
        let k = unsafe { &*(lparam.0 as *const KBDLLHOOKSTRUCT) };
        check_ui_hotkeys(wparam.0 as u32, k.vkCode, k.dwExtraInfo);
        forward(hooks::keyboard(wparam.0 as u32, k.vkCode, k.dwExtraInfo, now()));
    }
    // SAFETY: always pass the event on; the monitor never swallows input.
    unsafe { CallNextHookEx(None, code, wparam, lparam) }
}

static LAST_MOVE_VALID: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);
static LAST_MOVE_X: std::sync::atomic::AtomicI32 = std::sync::atomic::AtomicI32::new(0);
static LAST_MOVE_Y: std::sync::atomic::AtomicI32 = std::sync::atomic::AtomicI32::new(0);

const MOVE_DEADZONE_PX: i32 = 6;

fn should_forward_mouse_event(ev: &UserEvent, x: i32, y: i32) -> bool {
    use std::sync::atomic::Ordering;
    if matches!(ev.kind, freefall_client_core::safety::UserEventKind::MouseMove) {
        if LAST_MOVE_VALID.load(Ordering::Relaxed) {
            let dx = (x - LAST_MOVE_X.load(Ordering::Relaxed)).abs();
            let dy = (y - LAST_MOVE_Y.load(Ordering::Relaxed)).abs();
            if dx <= MOVE_DEADZONE_PX && dy <= MOVE_DEADZONE_PX {
                return false;
            }
        }
    }
    LAST_MOVE_X.store(x, Ordering::Relaxed);
    LAST_MOVE_Y.store(y, Ordering::Relaxed);
    LAST_MOVE_VALID.store(true, Ordering::Relaxed);
    true
}

unsafe extern "system" fn mouse(code: i32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    if code == HC_ACTION as i32 {
        // SAFETY: for HC_ACTION, lparam points to an MSLLHOOKSTRUCT.
        let m = unsafe { &*(lparam.0 as *const MSLLHOOKSTRUCT) };
        let ev = hooks::mouse(wparam.0 as u32, m.dwExtraInfo, now());
        match ev {
            Some(ref e) if !should_forward_mouse_event(e, m.pt.x, m.pt.y) => {}
            Some(_) => forward(ev),
            None => {
                // Keep anchor synced with agent's own tagged moves so tiny post-move settle doesn't interrupt.
                use std::sync::atomic::Ordering;
                LAST_MOVE_X.store(m.pt.x, Ordering::Relaxed);
                LAST_MOVE_Y.store(m.pt.y, Ordering::Relaxed);
                LAST_MOVE_VALID.store(true, Ordering::Relaxed);
            }
        }
    }
    // SAFETY: as above.
    unsafe { CallNextHookEx(None, code, wparam, lparam) }
}

pub struct Monitor {
    rx: Receiver<UserEvent>,
    thread: u32,
}

impl Monitor {
    /// Install both hooks. One monitor per process.
    pub fn start() -> Result<Monitor, String> {
        let fb = FEEDBACK_SINK.get_or_init(|| Mutex::new(None));
        *fb.lock().map_err(|_| "monitor: poisoned")? = None;
        PTT_ACTIVE.store(false, Ordering::Release);
        ESC_DOWN.store(false, Ordering::Release);
        Self::start_inner()
    }

    /// Install both hooks plus UI feedback for `Ctrl+Space` Push-to-Talk & `Esc`.
    pub fn start_with_feedback(feedback_tx: Sender<HookFeedback>) -> Result<Monitor, String> {
        let fb = FEEDBACK_SINK.get_or_init(|| Mutex::new(None));
        *fb.lock().map_err(|_| "monitor: poisoned")? = Some(feedback_tx);
        PTT_ACTIVE.store(false, Ordering::Release);
        ESC_DOWN.store(false, Ordering::Release);
        Self::start_inner()
    }

    fn start_inner() -> Result<Monitor, String> {
        let (tx, rx) = channel();
        let sink = SINK.get_or_init(|| Mutex::new(None));
        *sink.lock().map_err(|_| "monitor: poisoned")? = Some(tx);
        now();
        let (ready_tx, ready_rx) = channel::<Result<u32, String>>();
        std::thread::Builder::new()
            .name("freefall-input-monitor".into())
            .spawn(move || {
                // SAFETY: hooks are installed and removed on this thread, which
                // runs the message loop they need.
                unsafe {
                    let module = GetModuleHandleW(None).ok().map(|m| HINSTANCE(m.0));
                    let kb = SetWindowsHookExW(WH_KEYBOARD_LL, Some(keyboard), module, 0);
                    let ms = SetWindowsHookExW(WH_MOUSE_LL, Some(mouse), module, 0);
                    let (kb, ms) = match (kb, ms) {
                        (Ok(kb), Ok(ms)) => (kb, ms),
                        (kb, ms) => {
                            if let Ok(h) = kb {
                                let _ = UnhookWindowsHookEx(h);
                            }
                            if let Ok(h) = ms {
                                let _ = UnhookWindowsHookEx(h);
                            }
                            let _ = ready_tx.send(Err("monitor: cannot install the low-level hooks".into()));
                            return;
                        }
                    };
                    let _ = ready_tx.send(Ok(GetCurrentThreadId()));
                    let mut msg = MSG::default();
                    loop {
                        match hooks::pumped(GetMessageW(&mut msg, None, 0, 0).0) {
                            Pumped::Message => {
                                let _ = TranslateMessage(&msg);
                                DispatchMessageW(&msg);
                            }
                            Pumped::Quit => break,
                            Pumped::Failed => {
                                // Never spin on -1: end the loop and stop the session.
                                LOST.store(true, Ordering::SeqCst);
                                break;
                            }
                        }
                    }
                    let _ = UnhookWindowsHookEx(kb);
                    let _ = UnhookWindowsHookEx(ms);
                }
            })
            .map_err(|e| format!("monitor: {e}"))?;
        let thread = ready_rx
            .recv_timeout(Duration::from_secs(5))
            .map_err(|_| "monitor: hook thread did not start")??;
        Ok(Monitor { rx, thread })
    }

    /// Everything the user did since the last call. If the hook thread died,
    /// Esc twice can no longer be seen: report it as pressed (fail-safe).
    pub fn drain(&self) -> Vec<UserEvent> {
        let mut events: Vec<UserEvent> = self.rx.try_iter().collect();
        if LOST.swap(false, Ordering::SeqCst) {
            events.extend(hooks::hooks_lost(now()));
        }
        events
    }
}

impl Drop for Monitor {
    fn drop(&mut self) {
        if let Some(sink) = SINK.get()
            && let Ok(mut g) = sink.lock()
        {
            *g = None;
        }
        if let Some(fb) = FEEDBACK_SINK.get()
            && let Ok(mut g) = fb.lock()
        {
            *g = None;
        }
        PTT_ACTIVE.store(false, Ordering::Release);
        ESC_DOWN.store(false, Ordering::Release);
        // SAFETY: ends the hook thread's message loop; it unhooks itself.
        unsafe {
            let _ = PostThreadMessageW(self.thread, WM_QUIT, WPARAM(0), LPARAM(0));
        }
    }
}
