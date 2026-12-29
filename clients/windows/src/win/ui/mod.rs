//! Native Windows GUI entry point: orchestrates the 60 Hz click-through
//! Drop Buddy overlay, Edge WebView2 Tray Popover, Push-to-Talk (`Ctrl+Space`),
//! 24 kHz microphone capture, and the owned Freefall brain worker.

pub mod aec;
pub mod audio;
pub mod overlay;
pub mod popover;
pub mod startup;

use std::cell::RefCell;
use std::rc::Rc;
use std::sync::{Arc, Mutex};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{Receiver, Sender, TryRecvError, channel};
use std::time::{Duration, Instant};

use freefall_client_core::backend::Capture;
use freefall_client_core::owner;
use freefall_client_core::privacy::{CapturePlan, CaptureScope, TargetBinding};
use freefall_client_core::protocol::{Mode, Point};
use freefall_client_core::session::{Client, ClientConfig, UiEvent};
use freefall_client_core::transport::WsTransport;
use windows::Win32::System::Com::{COINIT_APARTMENTTHREADED, CoInitializeEx};
use windows::Win32::System::Console::{FreeConsole, GetConsoleProcessList};
use windows::Win32::UI::HiDpi::{DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, SetProcessDpiAwarenessContext};
use windows::Win32::UI::WindowsAndMessaging::{
    DispatchMessageW, FindWindowW, MSG, PM_REMOVE, PeekMessageW, SW_RESTORE, SW_SHOW, SetForegroundWindow,
    ShowWindow, TranslateMessage, WM_QUIT,
};
use windows::core::{PCWSTR, w};

use self::aec::{LoopbackCapture, NlmsAec};
use self::audio::{AudioChunk, EchoGuard, MicRecorder, SpeakerCmd, SpeakerPlayer};
use self::overlay::OverlayWindow;
use self::popover::{PopoverWindow, copy_to_clipboard};
use super::monitor::{HookFeedback, Monitor};
use super::probe;
use crate::CLIENT_NAME;
use crate::brain::{self, StartedBrain};
use crate::ui_state::{
    AppNoteGroup, AttachedFileInfo, BgJobItem, BuddyState, ContinuousVad, DESKTOP_APP_VERSION, HitKind, JsAction,
    LiveAudioGate, McpIntegrationItem, ModelOption, OverlayState, PersistedUiPrefs, PopoverSnapshot, PopoverStep,
    PopoverTask, SavedSkillItem, ScheduleItem, TheaterTarget, UiConfirmSnapshot, UpdateStatusSnapshot, add_app_note_file,
    add_custom_mcp_file, add_profile_fact_file, add_schedule_file, decode_base64, default_decider_options,
    default_models, default_stt_options, delete_schedule_file, due_schedules_from_file, encode_base64,
    is_safe_staged_installer, load_app_notes_file, load_mcp_integrations, load_persisted_prefs, load_profile_file,
    load_schedules_file, load_update_state_file, mcp_token_env_for, mode_from_str, normalize_colab_url,
    parse_theater_target_from_cmd, record_schedule_run_file, remove_app_note_file, remove_mcp_integration_file,
    remove_profile_fact_file, sanitize_drop_filename, save_persisted_prefs, toggle_mcp_integration_file,
    toggle_schedule_file,
};

enum WorkerCmd {
    Action(JsAction),
    Shutdown,
}

enum WorkerToUi {
    Ui(UiEvent, bool), // (event, listening)
    Snapshot(PopoverSnapshot),
    ClearDrawings,
    MicLevel(f64),
    ListeningChanged(bool),
    CaptureExcluded(bool),
    RestoreUnderlyingFocus,
    SummonSpotlight,
    Notify { title: String, body: String },
    QuitRequested,
    Error(String),
}

fn install_panic_hook() {
    let default_hook = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| {
        if let Some(root) = std::env::var_os("LOCALAPPDATA").filter(|v| !v.is_empty()) {
            let dir = std::path::PathBuf::from(root).join("Freefall");
            let _ = std::fs::create_dir_all(&dir);
            let _ = std::fs::write(dir.join("ui_panic.log"), format!("{info}\n"));
        }
        default_hook(info);
    }));
}

pub fn run_ui(
    initial_model: Option<String>,
    initial_stt: Option<String>,
    initial_lang: Option<String>,
    start_minimized: bool,
) -> Result<(), String> {
    install_panic_hook();
    // Bring an already-open Popover forward if launched again from the Desktop shortcut.
    unsafe {
        if let Ok(existing) = FindWindowW(w!("CosmicPopoverClass"), PCWSTR::null())
            && !existing.0.is_null()
        {
            let _ = ShowWindow(existing, SW_RESTORE);
            let _ = ShowWindow(existing, SW_SHOW);
            let _ = SetForegroundWindow(existing);
            return Ok(());
        }
        // Detach the console window when launched standalone (e.g. Desktop shortcut) so
        // no blank black console button sits on the taskbar.
        let mut pids = [0u32; 4];
        if GetConsoleProcessList(&mut pids) == 1 {
            let _ = FreeConsole();
        }
    }

    // SAFETY: UI thread requires STA for Edge WebView2 COM; worker thread uses MTA for UIA/D3D11 capture.
    unsafe {
        let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
        let hr = CoInitializeEx(None, COINIT_APARTMENTTHREADED);
        if hr.is_err() {
            return Err(format!("UI STA COM init: {}", windows::core::Error::from(hr)));
        }
    }

    let overlay_state = Rc::new(RefCell::new(OverlayState::default()));
    let (action_tx, action_rx) = channel::<JsAction>();
    let (hit_tx, hit_rx) = channel::<HitKind>();
    let (worker_cmd_tx, worker_cmd_rx) = channel::<WorkerCmd>();
    let (ui_tx, ui_rx) = channel::<WorkerToUi>();

    let mut overlay = OverlayWindow::create(overlay_state.clone(), hit_tx)?;
    overlay_state.borrow_mut().set_popover_open(!start_minimized, 0.0);
    let mut popover = PopoverWindow::create_with_visibility(action_tx, start_minimized)?;

    let ui_worker_tx = ui_tx.clone();
    let shutdown_flag = Arc::new(AtomicBool::new(false));
    let worker_shutdown = shutdown_flag.clone();
    let worker_handle = std::thread::Builder::new()
        .name("freefall-ui-worker".into())
        .spawn(move || {
            if let Err(e) = worker_main(
                worker_cmd_rx,
                ui_worker_tx.clone(),
                worker_shutdown,
                initial_model,
                initial_stt,
                initial_lang,
            ) {
                let _ = ui_worker_tx.send(WorkerToUi::Error(e));
            }
        })
        .map_err(|e| format!("spawn worker: {e}"))?;

    let start = Instant::now();
    let mut last_answer: Option<String> = None;
    let mut last_snap_push = Instant::now();
    let mut idle_cleared = false;
    let mut needs_redraw = true;
    let mut allow_capture_ui = false;
    let mut continuous_ui = false;
    let mut last_fg = !start_minimized;

    let mut msg = MSG::default();
    'ui_loop: loop {
        while unsafe { PeekMessageW(&mut msg, None, 0, 0, PM_REMOVE).as_bool() } {
            if msg.message == WM_QUIT {
                break 'ui_loop;
            }
            unsafe {
                let _ = TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
        }

        // Route clicks on overlay pill buttons back to actions.
        while let Ok(hit) = hit_rx.try_recv() {
            let act = match hit {
                HitKind::Stop => JsAction::StopTask,
                HitKind::ConfirmCancel => {
                    let id = overlay_state
                        .borrow()
                        .confirm
                        .as_ref()
                        .map(|c| c.id.clone())
                        .unwrap_or_default();
                    JsAction::ConfirmReply { id, approved: false }
                }
                HitKind::ConfirmApprove => {
                    let now_s = start.elapsed().as_secs_f64();
                    let ok_id = overlay_state
                        .borrow()
                        .confirm
                        .as_ref()
                        .filter(|c| c.can_approve(now_s))
                        .map(|c| c.id.clone());
                    if let Some(id) = ok_id {
                        JsAction::ConfirmReply { id, approved: true }
                    } else {
                        continue;
                    }
                }
            };
            let _ = worker_cmd_tx.send(WorkerCmd::Action(act));
        }

        // Drain JS & tray actions.
        while let Ok(act) = action_rx.try_recv() {
            match &act {
                JsAction::Ready => popover.mark_ready(),
                JsAction::ToggleMaximize => {
                    popover.toggle_maximize();
                }
                JsAction::Minimize => {
                    overlay_state
                        .borrow_mut()
                        .set_popover_open(false, start.elapsed().as_secs_f64());
                    popover.minimize_to_taskbar();
                }
                JsAction::Quit => {
                    let _ = worker_cmd_tx.send(WorkerCmd::Action(JsAction::SetLiveMode {
                        on: false,
                        speak: None,
                    }));
                    std::thread::sleep(Duration::from_millis(160));
                    break 'ui_loop;
                }
                JsAction::ShowOrbMenu => popover.show_menu(),
                JsAction::StartDrag => popover.start_drag(),
                JsAction::Resize { width, height } => {
                    overlay_state
                        .borrow_mut()
                        .set_popover_open(*width >= 500, start.elapsed().as_secs_f64());
                    popover.resize(*width, *height);
                }
                JsAction::CopyAnswer => {
                    if let Some(ans) = &last_answer {
                        copy_to_clipboard(ans);
                    }
                }
                JsAction::DismissAnswer => {
                    last_answer = None;
                    overlay_state.borrow_mut().board.erase_name("answer_card");
                    needs_redraw = true;
                    let _ = worker_cmd_tx.send(WorkerCmd::Action(act));
                }
                JsAction::ClearDrawings => {
                    overlay_state.borrow_mut().board.clear();
                    needs_redraw = true;
                    let _ = worker_cmd_tx.send(WorkerCmd::Action(act));
                }
                JsAction::SetVisibleToCapture { on } => {
                    allow_capture_ui = *on;
                    overlay.set_visible_to_capture(*on);
                    if *on {
                        popover.set_capture_excluded(false);
                    }
                    let _ = worker_cmd_tx.send(WorkerCmd::Action(act));
                }
                JsAction::Ask { .. } | JsAction::StartTalk | JsAction::SetContinuousListen { on: true } => {
                    if !allow_capture_ui {
                        popover.set_capture_excluded(true);
                    }
                    let _ = worker_cmd_tx.send(WorkerCmd::Action(act));
                }
                _ => {
                    let _ = worker_cmd_tx.send(WorkerCmd::Action(act));
                }
            }
        }

        // Drain worker state / protocol events.
        while let Ok(ev) = ui_rx.try_recv() {
            needs_redraw = true;
            match ev {
                WorkerToUi::Ui(event, is_listening) => {
                    if let UiEvent::Say { text } = &event {
                        last_answer = Some(text.clone());
                    }
                    let now_s = start.elapsed().as_secs_f64();
                    let mut st = overlay_state.borrow_mut();
                    if continuous_ui
                        && matches!(&event, UiEvent::Error(e) if e.message.contains("No speech heard"))
                    {
                        if !st.task_active {
                            st.set_state(BuddyState::Idle, Some(String::new()), now_s);
                        }
                    } else {
                        st.apply_ui_event(&event, is_listening, now_s);
                    }
                }
                WorkerToUi::Snapshot(snap) => {
                    continuous_ui = snap.continuous_listen;
                    overlay_state.borrow_mut().task_active = snap.active_task.is_some();
                    last_answer = snap.answer_text.clone();
                    popover.push_snapshot(snap);
                    last_snap_push = Instant::now();
                }
                WorkerToUi::ClearDrawings => {
                    overlay_state.borrow_mut().board.clear();
                }
                WorkerToUi::MicLevel(lv) => {
                    overlay_state.borrow_mut().mic_level = lv;
                }
                WorkerToUi::ListeningChanged(is_on) => {
                    if is_on && !allow_capture_ui {
                        popover.set_capture_excluded(true);
                    }
                    let now_s = start.elapsed().as_secs_f64();
                    let mut st = overlay_state.borrow_mut();
                    if is_on {
                        st.set_state(BuddyState::Listening, Some("Listening...".into()), now_s);
                    } else if st.buddy == BuddyState::Listening {
                        st.set_state(BuddyState::Thinking, Some("Thinking...".into()), now_s);
                    }
                }
                WorkerToUi::CaptureExcluded(exclude) => {
                    if !allow_capture_ui {
                        popover.set_capture_excluded(exclude);
                    }
                }
                WorkerToUi::RestoreUnderlyingFocus => {
                    popover.restore_underlying_focus();
                }
                WorkerToUi::SummonSpotlight => {
                    popover.summon_for_spotlight();
                    overlay_state
                        .borrow_mut()
                        .set_popover_open(true, start.elapsed().as_secs_f64());
                }
                WorkerToUi::Notify { title, body } => {
                    popover.show_balloon(&title, &body);
                }
                WorkerToUi::QuitRequested => break 'ui_loop,
                WorkerToUi::Error(msg) => {
                    let now_s = start.elapsed().as_secs_f64();
                    overlay_state.borrow_mut().set_state(BuddyState::Error, Some(msg), now_s);
                }
            }
        }

        let now_s = start.elapsed().as_secs_f64();
        let fg = popover.is_foreground_and_visible();
        if fg != last_fg {
            last_fg = fg;
            overlay_state.borrow_mut().set_popover_open(fg, now_s);
        }
        let (active_visual, high_fps_visual) = {
            let st = overlay_state.borrow();
            let core_active = st.buddy != BuddyState::Idle
                || st.action != crate::ui_state::BuddyAction::None
                || st.bubble.is_some()
                || !st.board.items.is_empty()
                || st.confirm.is_some()
                || !st.trail.is_empty()
                || st.ripple.is_some()
                || st.reticle.is_some();
            let intro_active = st.aura_intro_start_s.is_some_and(|t| now_s - t < 2.8);
            let aura_active = st.aura_intensity > 0.008;
            (core_active || aura_active, core_active || intro_active)
        };
        if active_visual {
            overlay.render(now_s);
            needs_redraw = true;
            idle_cleared = false;
        } else if needs_redraw || !idle_cleared {
            overlay.render(now_s);
            needs_redraw = false;
            idle_cleared = true;
        }

        let _ = last_snap_push;
        std::thread::sleep(Duration::from_millis(if high_fps_visual {
            16
        } else if active_visual {
            33
        } else {
            35
        }));
    }

    shutdown_flag.store(true, Ordering::SeqCst);
    let _ = worker_cmd_tx.send(WorkerCmd::Shutdown);
    drop(overlay);
    drop(popover);
    std::thread::spawn(|| {
        std::thread::sleep(Duration::from_millis(1200));
        std::process::exit(0);
    });
    let _ = worker_handle.join();
    Ok(())
}

struct WorkerPrefs {
    mode: Mode,
    private_app: String,
    drive_consent: bool,
    visible_to_capture: bool,
    confirmations: bool,
    provider: String,
    decider: String,
    stt: String,
    language: String,
    thinking_mode: String,
    continuous_listen: bool,
    wake_word_only: bool,
    token_saver: bool,
    live_speak: bool,
    live_webrtc: bool,
    memory_text: String,
    colab_url: String,
    colab_model: String,
    colab_token: String,
    colab_use_grounder: bool,
    colab_use_live: bool,
    has_openrouter: bool,
    has_gemini: bool,
    has_openai: bool,
    user_name: String,
    user_age: Option<u8>,
    user_role: String,
    onboarding_v2_done: bool,
    ui_theme: String,
    ui_sounds: bool,
    ui_widgets: bool,
    ui_motion: String,
    pinned_prompts: Vec<String>,
    auto_update_check: bool,
}

fn default_pinned_prompts() -> Vec<String> {
    vec![
        "Organize my Downloads folder by file type".into(),
        "Open YouTube and play lofi study music".into(),
        "Create a playable neon HTML game and open it in Chrome".into(),
        "Summarize any CSV or document files in my Downloads folder".into(),
    ]
}

fn valid_ui_theme(t: &str) -> bool {
    matches!(t, "cosmic" | "aurora" | "ocean" | "sunset" | "emerald" | "frost")
}

fn valid_ui_motion(m: &str) -> bool {
    matches!(m, "calm" | "balanced" | "vivid")
}

#[repr(C)]
#[derive(Clone, Copy, Default)]
struct WinFileTime {
    low: u32,
    high: u32,
}

impl WinFileTime {
    fn as_u64(self) -> u64 {
        ((self.high as u64) << 32) | (self.low as u64)
    }
}

#[repr(C)]
#[derive(Clone, Copy)]
struct WinMemoryStatusEx {
    dw_length: u32,
    dw_memory_load: u32,
    ull_total_phys: u64,
    ull_avail_phys: u64,
    ull_total_page_file: u64,
    ull_avail_page_file: u64,
    ull_total_virtual: u64,
    ull_avail_virtual: u64,
    ull_avail_extended_virtual: u64,
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn GetSystemTimes(
        idle: *mut WinFileTime,
        kernel: *mut WinFileTime,
        user: *mut WinFileTime,
    ) -> i32;
    fn GlobalMemoryStatusEx(buf: *mut WinMemoryStatusEx) -> i32;
    fn GetSystemTimeAsFileTime(ft: *mut WinFileTime);
    fn FileTimeToLocalFileTime(utc: *const WinFileTime, local: *mut WinFileTime) -> i32;
}

fn now_unix_secs() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn local_utc_offset_secs() -> i64 {
    unsafe {
        let mut utc = WinFileTime::default();
        let mut local = WinFileTime::default();
        GetSystemTimeAsFileTime(&mut utc);
        if FileTimeToLocalFileTime(&utc, &mut local) != 0 {
            let diff_100ns = (local.as_u64() as i128) - (utc.as_u64() as i128);
            return (diff_100ns / 10_000_000) as i64;
        }
    }
    0
}

struct BgJobSlot {
    item: BgJobItem,
    started: Instant,
    child_pid: Option<u32>,
    cancelled: Arc<AtomicBool>,
}

const MAX_BG_JOBS: usize = 3;
const MAX_BG_HISTORY: usize = 16;

struct SystemPulse {
    prev_idle: u64,
    prev_kernel: u64,
    prev_user: u64,
    has_prev: bool,
    last_sample: Instant,
    cpu_pct: u8,
    ram_pct: u8,
    ram_used_gb: f32,
    ram_total_gb: f32,
}

impl SystemPulse {
    fn new() -> Self {
        Self {
            prev_idle: 0,
            prev_kernel: 0,
            prev_user: 0,
            has_prev: false,
            last_sample: Instant::now() - Duration::from_secs(10),
            cpu_pct: 0,
            ram_pct: 0,
            ram_used_gb: 0.0,
            ram_total_gb: 0.0,
        }
    }

    fn sample(&mut self) -> (u8, u8, f32, f32) {
        if self.last_sample.elapsed() < Duration::from_millis(1600) && self.has_prev {
            return (self.cpu_pct, self.ram_pct, self.ram_used_gb, self.ram_total_gb);
        }
        self.last_sample = Instant::now();
        unsafe {
            let mut idle = WinFileTime::default();
            let mut kernel = WinFileTime::default();
            let mut user = WinFileTime::default();
            if GetSystemTimes(&mut idle, &mut kernel, &mut user) != 0 {
                let i = idle.as_u64();
                let k = kernel.as_u64();
                let u = user.as_u64();
                if self.has_prev {
                    let di = i.saturating_sub(self.prev_idle);
                    let dk = k.saturating_sub(self.prev_kernel);
                    let du = u.saturating_sub(self.prev_user);
                    let total = dk.saturating_add(du);
                    if total > 0 {
                        let busy = total.saturating_sub(di);
                        self.cpu_pct = ((busy as f64 * 100.0) / total as f64).round().clamp(0.0, 100.0) as u8;
                    }
                }
                self.prev_idle = i;
                self.prev_kernel = k;
                self.prev_user = u;
                self.has_prev = true;
            }
            let mut mem = WinMemoryStatusEx {
                dw_length: size_of::<WinMemoryStatusEx>() as u32,
                dw_memory_load: 0,
                ull_total_phys: 0,
                ull_avail_phys: 0,
                ull_total_page_file: 0,
                ull_avail_page_file: 0,
                ull_total_virtual: 0,
                ull_avail_virtual: 0,
                ull_avail_extended_virtual: 0,
            };
            if GlobalMemoryStatusEx(&mut mem) != 0 && mem.ull_total_phys > 0 {
                let total_gb = mem.ull_total_phys as f64 / (1024.0 * 1024.0 * 1024.0);
                let used_gb = mem.ull_total_phys.saturating_sub(mem.ull_avail_phys) as f64 / (1024.0 * 1024.0 * 1024.0);
                self.ram_pct = mem.dw_memory_load.min(100) as u8;
                self.ram_used_gb = (used_gb * 10.0).round() as f32 / 10.0;
                self.ram_total_gb = (total_gb * 10.0).round() as f32 / 10.0;
            }
        }
        (self.cpu_pct, self.ram_pct, self.ram_used_gb, self.ram_total_gb)
    }

    fn global_sample() -> (u8, u8, f32, f32) {
        static PULSE: std::sync::OnceLock<Mutex<SystemPulse>> = std::sync::OnceLock::new();
        let lock = PULSE.get_or_init(|| Mutex::new(SystemPulse::new()));
        lock.lock().map(|mut p| p.sample()).unwrap_or((0, 0, 0.0, 0.0))
    }
}

struct RuntimeHistory {
    active: Option<(PopoverTask, Instant)>,
    recent: Vec<PopoverTask>,
    answer_text: Option<String>,
    error_note: Option<String>,
    pending_confirm: Option<ConfirmTracker>,
    connected: bool,
    owner_verified: bool,
    mic_level: f64,
    status_word: String,
    status_color: String,
    live_active: bool,
    live_provider: String,
    webrtc_bridge_port: Option<u16>,
    webrtc_bridge_token: Option<String>,
    webrtc_peer_connected: bool,
    webrtc_rtt_ms: Option<u32>,
    live_user_text: Option<String>,
    live_agent_text: Option<String>,
    live_user_speaking: bool,
    live_agent_speaking: bool,
    live_fps: f64,
    colab_switching: Option<String>,
    spotlight_seq: u64,
    attached_file: Option<AttachedFileInfo>,
    mcp_integrations: Vec<McpIntegrationItem>,
    schedules: Vec<ScheduleItem>,
    bg_jobs: Arc<Mutex<Vec<BgJobSlot>>>,
    launch_on_startup: bool,
    update_status: Arc<Mutex<UpdateStatusSnapshot>>,
    theater_preview_b64: Option<String>,
    theater_preview_app: String,
    theater_target: Option<TheaterTarget>,
    theater_screen_size: (f64, f64),
    has_agy_cli: bool,
    has_codex_cli: bool,
    has_ollama_cli: bool,
    onboarding_reply_seq: u64,
    onboarding_reply_json: Option<String>,
}

struct ConfirmTracker {
    id: String,
    summary: String,
    deadline: Instant,
}

fn worker_main(
    cmd_rx: Receiver<WorkerCmd>,
    ui_tx: Sender<WorkerToUi>,
    shutdown_flag: Arc<AtomicBool>,
    init_model: Option<String>,
    init_stt: Option<String>,
    init_lang: Option<String>,
) -> Result<(), String> {
    super::init()?;

    let exe = std::env::current_exe().unwrap_or_default();
    let (python, repo) = brain::resolve_python_and_repo(&exe).ok_or_else(|| {
        "Python Cosmic brain (.venv/Scripts/python.exe or bundled brain) not found".to_string()
    })?;

    let env_keys_init = collect_env_keys(repo.as_deref());
    let has_openrouter = env_keys_init.contains("OPENROUTER_API_KEY");
    let has_gemini = env_keys_init.contains("GEMINI_API_KEY");
    let has_openai = env_keys_init.contains("OPENAI_API_KEY");

    let prefs_path = ui_prefs_path();
    let saved = prefs_path.as_deref().map(load_persisted_prefs).unwrap_or_default();

    let default_provider = init_model
        .or_else(|| saved.provider.filter(|p| !p.contains("nemotron")))
        .unwrap_or_else(|| {
            if has_openrouter {
                "openrouter:deepseek/deepseek-v4.1-flash-1214".into()
            } else if has_gemini {
                "gemini:gemini-3.1-flash-lite".into()
            } else {
                "ollama:qwen3-vl:2b-instruct".into()
            }
        });
    let default_decider = saved
        .decider
        .unwrap_or_else(|| {
            if has_gemini {
                "gemini:gemini-decision-2".into()
            } else {
                "local".into()
            }
        });
    let default_stt = init_stt
        .or(saved.stt)
        .unwrap_or_else(|| {
            if has_gemini {
                "gemini:gemini-3.5-flash-lite".into()
            } else {
                "whisper:small".into()
            }
        });
    let default_mode = saved
        .mode
        .as_deref()
        .and_then(mode_from_str)
        .unwrap_or(Mode::Drive);

    let mut prefs = WorkerPrefs {
        mode: default_mode,
        private_app: String::new(),
        drive_consent: true,
        visible_to_capture: false,
        confirmations: saved.confirmations.unwrap_or(true),
        provider: default_provider,
        decider: default_decider,
        stt: default_stt,
        language: init_lang.or(saved.language).unwrap_or_else(|| "auto".into()),
        thinking_mode: saved
            .thinking_mode
            .filter(|m| matches!(m.as_str(), "fast" | "balanced" | "ultra"))
            .unwrap_or_else(|| "ultra".into()),
        continuous_listen: saved.continuous_listen.unwrap_or(false),
        wake_word_only: saved.wake_word_only.unwrap_or(true),
        token_saver: saved.token_saver.unwrap_or(true),
        live_speak: saved.live_speak.unwrap_or(false),
        live_webrtc: saved.live_webrtc.unwrap_or(true),
        memory_text: saved
            .memory_text
            .unwrap_or_else(|| "Session working memory active".into()),
        colab_url: saved.colab_url.unwrap_or_default(),
        colab_model: saved
            .colab_model
            .filter(|m| !m.trim().is_empty())
            .unwrap_or_else(|| "ByteDance-Seed/UI-TARS-1.5-7B".into()),
        colab_token: String::new(),
        colab_use_grounder: saved.colab_use_grounder.unwrap_or(false),
        colab_use_live: saved.colab_use_live.unwrap_or(false),
        has_openrouter,
        has_gemini,
        has_openai,
        user_name: saved.user_name.unwrap_or_default(),
        user_age: saved.user_age,
        user_role: saved.user_role.unwrap_or_default(),
        onboarding_v2_done: saved.onboarding_v2_done.unwrap_or(false),
        ui_theme: saved
            .ui_theme
            .filter(|t| valid_ui_theme(t))
            .unwrap_or_else(|| "frost".into()),
        ui_sounds: saved.ui_sounds.unwrap_or(true),
        ui_widgets: saved.ui_widgets.unwrap_or(true),
        ui_motion: saved
            .ui_motion
            .filter(|m| valid_ui_motion(m))
            .unwrap_or_else(|| "vivid".into()),
        pinned_prompts: saved
            .pinned_prompts
            .filter(|v| !v.is_empty())
            .unwrap_or_else(default_pinned_prompts),
        auto_update_check: saved.auto_update_check.unwrap_or(true),
    };

    let mcp_path = mcp_servers_path();
    let schedules_file_path = schedules_path();
    let user_docs = user_documents_dir();
    let bg_jobs_slot: Arc<Mutex<Vec<BgJobSlot>>> = Arc::new(Mutex::new(Vec::new()));
    let bg_dirty = Arc::new(AtomicBool::new(false));
    let upd_state_path = update_state_path();
    let init_upd = upd_state_path
        .as_deref()
        .map(|p| load_update_state_file(p, prefs.auto_update_check, now_unix_secs()))
        .unwrap_or_else(|| UpdateStatusSnapshot::idle(prefs.auto_update_check));
    let update_status_slot = Arc::new(Mutex::new(init_upd));
    let update_dirty = Arc::new(AtomicBool::new(false));
    let update_in_flight = Arc::new(AtomicBool::new(false));
    let update_boot_at = Instant::now();
    let mut initial_update_checked = false;
    let mut last_update_tick = Instant::now();
    let init_env_keys = collect_env_keys(repo.as_deref());
    let init_mcp = mcp_path
        .as_deref()
        .map(|p| load_mcp_integrations(p, &init_env_keys))
        .unwrap_or_default();
    let init_schedules = schedules_file_path
        .as_deref()
        .map(|p| load_schedules_file(p, now_unix_secs()))
        .unwrap_or_default();

    let mut rt = RuntimeHistory {
        active: None,
        recent: Vec::new(),
        answer_text: None,
        error_note: None,
        pending_confirm: None,
        connected: false,
        owner_verified: false,
        mic_level: 0.0,
        status_word: "Starting".into(),
        status_color: "#F59E0B".into(),
        live_active: false,
        live_provider: String::new(),
        webrtc_bridge_port: None,
        webrtc_bridge_token: None,
        webrtc_peer_connected: false,
        webrtc_rtt_ms: None,
        live_user_text: None,
        live_agent_text: None,
        live_user_speaking: false,
        live_agent_speaking: false,
        live_fps: 1.0,
        colab_switching: None,
        spotlight_seq: 0,
        attached_file: None,
        mcp_integrations: init_mcp,
        schedules: init_schedules,
        bg_jobs: bg_jobs_slot.clone(),
        launch_on_startup: startup::is_launch_on_startup_enabled(),
        update_status: update_status_slot.clone(),
        theater_preview_b64: None,
        theater_preview_app: String::new(),
        theater_target: None,
        theater_screen_size: (1366.0, 768.0),
        has_agy_cli: detect_cli("agy"),
        has_codex_cli: detect_cli("codex"),
        has_ollama_cli: detect_cli("ollama"),
        onboarding_reply_seq: 0,
        onboarding_reply_json: None,
    };

    let (fb_tx, fb_rx) = channel::<HookFeedback>();
    let monitor = Monitor::start_with_feedback(fb_tx)?;
    let monitor_events = Rc::new(monitor);
    let listening_flag = Arc::new(AtomicBool::new(false));

    let (audio_tx, audio_rx) = channel::<AudioChunk>();
    let mut mic: Option<MicRecorder> = None;
    let loopback = LoopbackCapture::start().ok();
    let mut aec = NlmsAec::new();
    let mut speaker: Option<SpeakerPlayer> = None;
    let mut echo_guard: Option<EchoGuard> = None;
    let speaker_tx_slot: Arc<Mutex<Option<Sender<SpeakerCmd>>>> = Arc::new(Mutex::new(None));
    let mut ptt_held = false;
    let mut vad = ContinuousVad::default();
    let mut live_gate = LiveAudioGate::default();

    let notes_path = app_notes_path();
    let mut app_notes_cache: Vec<AppNoteGroup> = notes_path.as_deref().map(load_app_notes_file).unwrap_or_default();
    let profile_path = user_profile_path();
    let mut profile_cache: Vec<String> = profile_path.as_deref().map(load_profile_file).unwrap_or_default();
    let skills_cache: Arc<Mutex<Vec<SavedSkillItem>>> = Arc::new(Mutex::new(Vec::new()));
    let colab_switch_state: Arc<Mutex<Option<String>>> = Arc::new(Mutex::new(None));
    let colab_switch_err: Arc<Mutex<Option<String>>> = Arc::new(Mutex::new(None));
    let colab_switch_restart = Arc::new(AtomicBool::new(false));
    let ob_reply_slot: Arc<Mutex<Option<(u64, String)>>> = Arc::new(Mutex::new(None));
    let ob_reply_dirty = Arc::new(AtomicBool::new(false));
    let cached_skills = |cache: &Arc<Mutex<Vec<SavedSkillItem>>>| -> Vec<SavedSkillItem> {
        cache.lock().map(|g| g.clone()).unwrap_or_default()
    };
    refresh_skills_async(python.clone(), repo.clone(), skills_cache.clone());

    let apps_cache = Arc::new(Mutex::new(Vec::<String>::new()));
    let apps_stop = Arc::new(AtomicBool::new(false));
    let apps_cache_bg = apps_cache.clone();
    let apps_stop_bg = apps_stop.clone();
    let apps_thread = std::thread::Builder::new()
        .name("freefall-apps-scanner".into())
        .spawn(move || {
            while !apps_stop_bg.load(Ordering::Relaxed) {
                let list = probe::visible_app_names();
                if let Ok(mut guard) = apps_cache_bg.lock() {
                    *guard = list;
                }
                for _ in 0..25 {
                    if apps_stop_bg.load(Ordering::Relaxed) {
                        break;
                    }
                    std::thread::sleep(Duration::from_millis(100));
                }
            }
        })
        .ok();
    let cached_apps = |cache: &Arc<Mutex<Vec<String>>>| -> Vec<String> {
        cache.lock().map(|g| g.clone()).unwrap_or_default()
    };

    let (mut brain_proc, mut session_client) =
        match launch_brain_and_session(
            &python,
            repo.as_deref(),
            &prefs,
            &monitor_events,
            &ui_tx,
            &listening_flag,
            &shutdown_flag,
            &speaker_tx_slot,
            &mut rt,
        ) {
            Ok((b, s)) => (b, s),
            Err(e) => {
                rt.status_word = "Error".into();
                rt.status_color = "#FF5577".into();
                rt.error_note = Some(e);
                (None, None)
            }
        };

    let is_speaking = |flag: &Arc<AtomicBool>| flag.load(Ordering::Relaxed);
    let emit_snap = |tx: &Sender<WorkerToUi>,
                     p: &WorkerPrefs,
                     r: &RuntimeHistory,
                     listening: bool,
                     apps: Vec<String>,
                     sk: &Arc<Mutex<Vec<SavedSkillItem>>>,
                     notes: &[AppNoteGroup],
                     profile: &[String]| {
        push_snapshot(tx, p, r, listening, apps, cached_skills(sk), notes.to_vec(), profile.to_vec());
    };
    emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
    let mut last_frame = Instant::now();
    let mut last_state_sync = Instant::now();
    let mut last_apps_scan = Instant::now();
    let mut last_snap_tick = Instant::now();
    let mut last_schedule_tick = Instant::now();
    let mut capture_live = false;
    let mut idle_capture_since: Option<Instant> = None;
    let mut dirty_confirm_reconnect = false;
    let mut restart_brain = false;
    let mut reconnect_session = false;
    let mut vad_cooldown_until: Option<Instant> = None;

    loop {
        if shutdown_flag.load(Ordering::Relaxed) {
            apps_stop.store(true, Ordering::Relaxed);
            drop(session_client.take());
            drop(brain_proc.take());
            return Ok(());
        }
        {
            let mut dirty_switch = false;
            if let Ok(mut g) = colab_switch_err.lock()
                && let Some(err) = g.take()
            {
                rt.error_note = Some(err);
                dirty_switch = true;
            }
            if let Ok(g) = colab_switch_state.lock()
                && rt.colab_switching != *g
            {
                rt.colab_switching = g.clone();
                dirty_switch = true;
            }
            if dirty_switch {
                emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
            }
            if colab_switch_restart.swap(false, Ordering::AcqRel) {
                restart_brain = true;
            }
        }
        if bg_dirty.swap(false, Ordering::AcqRel) {
            if let Some(sp) = schedules_file_path.as_deref() {
                rt.schedules = load_schedules_file(sp, now_unix_secs());
            }
            emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
        }
        if update_dirty.swap(false, Ordering::AcqRel) {
            emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
        }
        if ob_reply_dirty.swap(false, Ordering::AcqRel)
            && let Ok(mut slot) = ob_reply_slot.lock()
            && let Some((seq, json)) = slot.take()
        {
            rt.onboarding_reply_seq = seq;
            rt.onboarding_reply_json = Some(json);
            emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
        }
        if prefs.continuous_listen && prefs.stt != "off" && mic.is_none() {
            match MicRecorder::start(audio_tx.clone()) {
                Ok(rec) => {
                    mic = Some(rec);
                    vad.reset();
                }
                Err(e) => {
                    prefs.continuous_listen = false;
                    rt.error_note = Some(e);
                    emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                }
            }
        }
        // 1. Drain controller actions.

        loop {
            match cmd_rx.try_recv() {
                Ok(WorkerCmd::Shutdown) | Err(TryRecvError::Disconnected) => {
                    apps_stop.store(true, Ordering::Relaxed);
                    if let Some(t) = apps_thread {
                        let _ = t.join();
                    }
                    return Ok(());
                }
                Err(TryRecvError::Empty) => break,
                Ok(WorkerCmd::Action(act)) => match act {
                    JsAction::Ready | JsAction::RefreshLibrary => {
                        refresh_skills_async(python.clone(), repo.clone(), skills_cache.clone());
                        if let Some(np) = notes_path.as_deref() {
                            app_notes_cache = load_app_notes_file(np);
                        }
                        if let Some(pp) = profile_path.as_deref() {
                            profile_cache = load_profile_file(pp);
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::AddProfileFact { text } => {
                        if let Some(pp) = profile_path.as_deref() {
                            match add_profile_fact_file(pp, &text) {
                                Ok(list) => {
                                    profile_cache = list;
                                    rt.error_note = None;
                                }
                                Err(e) => rt.error_note = Some(e),
                            }
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::RemoveProfileFact { text } => {
                        if let Some(pp) = profile_path.as_deref() {
                            match remove_profile_fact_file(pp, &text) {
                                Ok(list) => {
                                    profile_cache = list;
                                    rt.error_note = None;
                                }
                                Err(e) => rt.error_note = Some(e),
                            }
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::DeleteSkill { id } => {
                        delete_skill_async(python.clone(), repo.clone(), id, skills_cache.clone());
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::AddAppNote { app, text } => {
                        if let Some(np) = notes_path.as_deref() {
                            match add_app_note_file(np, &app, &text) {
                                Ok(groups) => {
                                    app_notes_cache = groups;
                                    rt.error_note = None;
                                }
                                Err(e) => rt.error_note = Some(e),
                            }
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::RemoveAppNote { app } => {
                        if let Some(np) = notes_path.as_deref() {
                            match remove_app_note_file(np, &app) {
                                Ok(groups) => {
                                    app_notes_cache = groups;
                                    rt.error_note = None;
                                }
                                Err(e) => rt.error_note = Some(e),
                            }
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::SetLiveWebrtc { on } => {
                        prefs.live_webrtc = on;
                        persist_worker_prefs(prefs_path.as_deref(), &prefs);
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::WebrtcStats { rtt_ms, peer_connected } => {
                        let changed = rt.webrtc_peer_connected != peer_connected || rt.webrtc_rtt_ms != rtt_ms;
                        rt.webrtc_peer_connected = peer_connected;
                        rt.webrtc_rtt_ms = rtt_ms;
                        if changed {
                            emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                        }
                    }
                    JsAction::SetLiveMode { on, speak } => {
                        if let Some(sp) = speak {
                            prefs.live_speak = sp;
                            persist_worker_prefs(prefs_path.as_deref(), &prefs);
                        }
                        if on {
                            let has_colab_live = !prefs.colab_url.is_empty() && prefs.colab_use_live;
                            if !prefs.has_gemini && !has_colab_live {
                                rt.error_note = Some("Gemini API key (GEMINI_API_KEY) or linked Colab Omni GPU is required for Live Duplex mode.".into());
                            } else if let Some(c) = session_client.as_mut() {
                                rt.error_note = None;
                                let want_webrtc = prefs.live_webrtc
                                    && prefs.live_speak
                                    && prefs.has_gemini
                                    && !has_colab_live
                                    && rt.webrtc_peer_connected;
                                if want_webrtc {
                                    // WebView2 Chromium WebRTC owns mic + speaker directly (AEC3 + Opus UDP).
                                    if let Some(m) = mic.take() {
                                        m.stop();
                                    }
                                    if let Some(sp) = speaker.as_ref() {
                                        sp.clear();
                                    }
                                } else {
                                    if prefs.live_speak && speaker.is_none() {
                                        match SpeakerPlayer::start() {
                                            Ok(p) => {
                                                if let Ok(mut slot) = speaker_tx_slot.lock() {
                                                    *slot = Some(p.sender());
                                                }
                                                echo_guard = Some(p.echo_guard());
                                                speaker = Some(p);
                                            }
                                            Err(e) => rt.error_note = Some(e),
                                        }
                                    }
                                }
                                live_gate.reset();
                                if prefs.continuous_listen {
                                    prefs.continuous_listen = false;
                                    vad.reset();
                                    vad_cooldown_until = None;
                                    persist_worker_prefs(prefs_path.as_deref(), &prefs);
                                }
                                if !want_webrtc && mic.is_none() {
                                    start_ptt(&mut mic, &audio_tx, &ui_tx, &listening_flag, &mut rt, &prefs);
                                }
                                c.reset_stopped();
                                let (pt, fg) = current_client_state();
                                let _ = c.send_state(Vec::new(), pt, fg);
                                if matches!(c.capture_once(), Ok(true)) {
                                    capture_live = true;
                                }
                                let live_opt = if !prefs.colab_url.is_empty() && prefs.colab_use_live {
                                    Some(format!("colab-omni:{}", prefs.colab_model))
                                } else if want_webrtc {
                                    Some("gemini-webrtc:gemini-live-duplex-1".to_string())
                                } else if !prefs.live_speak && prefs.has_gemini {
                                    Some("gemini-stt:gemini-3.5-transcribe-live".to_string())
                                } else {
                                    None
                                };
                                if let Err(e) = c.send_live_start(live_opt.as_deref(), prefs.live_speak) {
                                    rt.error_note = Some(e);
                                } else {
                                    rt.live_active = true;
                                    rt.live_user_text = None;
                                    rt.live_agent_text = None;
                                    rt.live_user_speaking = false;
                                    rt.live_agent_speaking = false;
                                    listening_flag.store(false, Ordering::Relaxed);
                                    last_frame = Instant::now();
                                }
                            } else {
                                rt.error_note = Some("Brain session not connected yet.".into());
                            }
                        } else {
                            if let Some(c) = session_client.as_mut() {
                                let _ = c.send_live_stop();
                                c.release_capture();
                            }
                            capture_live = false;
                            idle_capture_since = None;
                            let _ = ui_tx.send(WorkerToUi::CaptureExcluded(false));
                            if let Some(sp) = speaker.as_ref() {
                                sp.clear();
                            }
                            live_gate.reset();
                            rt.live_active = false;
                            rt.webrtc_rtt_ms = None;
                            rt.live_user_text = None;
                            rt.live_agent_text = None;
                            rt.live_user_speaking = false;
                            rt.live_agent_speaking = false;
                            if !prefs.continuous_listen && !ptt_held {
                                if let Some(m) = mic.take() {
                                    m.stop();
                                }
                                listening_flag.store(false, Ordering::Relaxed);
                                let _ = ui_tx.send(WorkerToUi::ListeningChanged(false));
                            }
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::StartDrag | JsAction::Resize { .. } | JsAction::ToggleMaximize | JsAction::CopyAnswer | JsAction::ShowOrbMenu | JsAction::Quit => {}
                    JsAction::Minimize => {
                        if rt.active.is_none()
                            && !is_speaking(&listening_flag)
                            && capture_live
                            && let Some(c) = session_client.as_mut()
                        {
                            c.release_capture();
                            capture_live = false;
                            idle_capture_since = None;
                            let _ = ui_tx.send(WorkerToUi::CaptureExcluded(false));
                        }
                    }
                    JsAction::DismissAnswer => {
                        rt.answer_text = None;
                        rt.live_user_text = None;
                        rt.live_agent_text = None;
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::ClearDrawings => {
                        if let Some(c) = session_client.as_mut() {
                            let _ = c.send_draw_event("cleared", None, "user");
                        }
                    }
                    JsAction::SetVisibleToCapture { on } => {
                        prefs.visible_to_capture = on;
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::SetConfirmations { on } => {
                        prefs.confirmations = on;
                        persist_worker_prefs(prefs_path.as_deref(), &prefs);
                        if let Some(p) = rt.pending_confirm.take()
                            && !on
                            && let Some(c) = session_client.as_mut()
                        {
                            let _ = c.reply_confirm(&p.id, true);
                        }
                        if rt.active.is_none() {
                            reconnect_session = true;
                            dirty_confirm_reconnect = false;
                        } else {
                            dirty_confirm_reconnect = true;
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::SetMemory { text } => {
                        prefs.memory_text = text.trim().to_string();
                        persist_worker_prefs(prefs_path.as_deref(), &prefs);
                        if let Some(c) = session_client.as_mut() {
                            let _ = c.send_memory(&prefs.memory_text);
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::SetDriveConsent { approved } => {
                        prefs.drive_consent = approved;
                        if let Some(c) = session_client.as_mut() {
                            c.set_drive_consent(approved);
                        }
                        reconnect_session = true;
                    }
                    JsAction::SetMode { mode } => {
                        if let Some(m) = mode_from_str(&mode)
                            && prefs.mode != m
                        {
                            prefs.mode = m;
                            rt.error_note = None;
                            if prefs.mode == Mode::Drive {
                                prefs.private_app.clear();
                            }
                            persist_worker_prefs(prefs_path.as_deref(), &prefs);
                            reconnect_session = true;
                        }
                    }
                    JsAction::SetPrivateApp { app } => {
                        prefs.private_app = app;
                        reconnect_session = true;
                    }
                    JsAction::SetModel { provider } => {
                        prefs.provider = provider;
                        rt.error_note = None;
                        persist_worker_prefs(prefs_path.as_deref(), &prefs);
                        restart_brain = true;
                    }
                    JsAction::SetColabConfig {
                        url,
                        model,
                        token,
                        use_grounder,
                        use_live,
                        switch_now,
                    } => {
                        match normalize_colab_url(&url) {
                            Err(msg) => {
                                rt.error_note = Some(msg);
                                emit_snap(
                                    &ui_tx,
                                    &prefs,
                                    &rt,
                                    is_speaking(&listening_flag),
                                    cached_apps(&apps_cache),
                                    &skills_cache,
                                    &app_notes_cache,
                                    &profile_cache,
                                );
                            }
                            Ok(clean_url) => {
                                prefs.colab_url = clean_url.clone();
                                prefs.colab_model = if model.trim().is_empty() {
                                    "ByteDance-Seed/UI-TARS-1.5-7B".into()
                                } else {
                                    model.trim().into()
                                };
                                prefs.colab_use_grounder = use_grounder;
                                if let Some(lv) = use_live {
                                    prefs.colab_use_live = lv;
                                }
                                if clean_url.is_empty() {
                                    prefs.colab_token.clear();
                                    prefs.colab_use_live = false;
                                    if prefs.provider.starts_with("openai-compatible:") {
                                        prefs.provider = if prefs.has_gemini {
                                            "smart:gemini".into()
                                        } else if prefs.has_openrouter {
                                            "openrouter:deepseek/deepseek-v4.1-flash-1214".into()
                                        } else {
                                            "ollama:qwen3-vl:2b-instruct".into()
                                        };
                                    }
                                } else {
                                    if let Some(tok) = token
                                        && !tok.trim().is_empty()
                                    {
                                        prefs.colab_token = tok.trim().into();
                                    }
                                    if switch_now {
                                        prefs.provider = format!("openai-compatible:{}", prefs.colab_model);
                                    }
                                }
                                rt.error_note = None;
                                persist_worker_prefs(prefs_path.as_deref(), &prefs);
                                restart_brain = true;
                            }
                        }
                    }
                    JsAction::CompleteOnboarding {
                        name,
                        age,
                        vendor,
                        api_key,
                        role,
                        language,
                        mode,
                        live_speak,
                        launch_on_startup,
                        auto_update_check,
                        theme,
                        motion,
                        sounds,
                        pinned_prompts,
                    } => {
                        let clean_name = name.trim().chars().take(60).collect::<String>();
                        let valid_age = age.filter(|a| (5..=120).contains(a));
                        if clean_name.is_empty() || valid_age.is_none() {
                            rt.error_note = Some("Please enter your name and a valid age (5-120).".into());
                        } else {
                            prefs.user_name = clean_name.clone();
                            prefs.user_age = valid_age;
                            prefs.onboarding_v2_done = true;
                            if let Some(r) = role.as_deref() {
                                let cr: String = r.trim().chars().filter(|c| !c.is_control()).take(40).collect();
                                if !cr.is_empty() {
                                    prefs.user_role = cr;
                                }
                            }
                            if let Some(lang) = language.as_deref() {
                                let cl = lang.trim().to_ascii_lowercase();
                                if matches!(cl.as_str(), "auto" | "hi" | "en") && prefs.language != cl {
                                    prefs.language = cl;
                                    restart_brain = true;
                                }
                            }
                            if let Some(m_str) = mode.as_deref()
                                && let Some(m) = mode_from_str(m_str)
                                && prefs.mode != m
                            {
                                prefs.mode = m;
                                if prefs.mode == Mode::Drive {
                                    prefs.private_app.clear();
                                }
                                reconnect_session = true;
                            }
                            if let Some(sp) = live_speak {
                                prefs.live_speak = sp;
                            }
                            if let Some(au) = auto_update_check {
                                prefs.auto_update_check = au;
                                if let Ok(mut st) = update_status_slot.lock() {
                                    st.auto_check = au;
                                }
                            }
                            if let Some(t) = theme.as_deref() {
                                let ct = t.trim().to_ascii_lowercase();
                                if valid_ui_theme(&ct) {
                                    prefs.ui_theme = ct;
                                }
                            }
                            if let Some(mt) = motion.as_deref() {
                                let cm = mt.trim().to_ascii_lowercase();
                                if valid_ui_motion(&cm) {
                                    prefs.ui_motion = cm;
                                }
                            }
                            if let Some(sn) = sounds {
                                prefs.ui_sounds = sn;
                            }
                            if let Some(list) = pinned_prompts {
                                let cleaned: Vec<String> = list
                                    .into_iter()
                                    .map(|s| s.trim().chars().take(140).collect::<String>())
                                    .filter(|s| !s.is_empty())
                                    .take(6)
                                    .collect();
                                if !cleaned.is_empty() {
                                    prefs.pinned_prompts = cleaned;
                                }
                            }
                            if let Some(on) = launch_on_startup
                                && let Ok(enabled) = startup::set_launch_on_startup(on)
                            {
                                rt.launch_on_startup = enabled;
                            }
                            persist_worker_prefs(prefs_path.as_deref(), &prefs);
                            if let Some(pp) = profile_path.as_deref() {
                                let role_part = if prefs.user_role.is_empty() {
                                    String::new()
                                } else {
                                    format!(", primary focus: {}", prefs.user_role)
                                };
                                let fact = format!(
                                    "User's name is {} and age is {}{}",
                                    clean_name,
                                    valid_age.unwrap(),
                                    role_part
                                );
                                if let Ok(list) = add_profile_fact_file(pp, &fact) {
                                    profile_cache = list;
                                }
                            }
                            if let Some(raw_key) = api_key.as_deref().map(str::trim).filter(|k| !k.is_empty()) {
                                let v = vendor.as_deref().unwrap_or("gemini").trim().to_ascii_lowercase();
                                let var_name = match v.as_str() {
                                    "gemini" => Some("GEMINI_API_KEY"),
                                    "openrouter" => Some("OPENROUTER_API_KEY"),
                                    "openai" => Some("OPENAI_API_KEY"),
                                    _ => None,
                                };
                                if let Some(env_var) = var_name
                                    && upsert_local_env_var(env_var, raw_key)
                                {
                                    if env_var == "GEMINI_API_KEY" {
                                        prefs.has_gemini = true;
                                    } else if env_var == "OPENROUTER_API_KEY" {
                                        prefs.has_openrouter = true;
                                    }
                                    restart_brain = true;
                                }
                            }
                            rt.error_note = None;
                        }
                        emit_snap(
                            &ui_tx,
                            &prefs,
                            &rt,
                            is_speaking(&listening_flag),
                            cached_apps(&apps_cache),
                            &skills_cache,
                            &app_notes_cache,
                            &profile_cache,
                        );
                    }
                    JsAction::SetUiPersonalization {
                        theme,
                        sounds,
                        widgets,
                        motion,
                        pinned_prompts,
                    } => {
                        if let Some(t) = theme.as_deref() {
                            let clean = t.trim().to_ascii_lowercase();
                            if valid_ui_theme(&clean) {
                                prefs.ui_theme = clean;
                            }
                        }
                        if let Some(on) = sounds {
                            prefs.ui_sounds = on;
                        }
                        if let Some(on) = widgets {
                            prefs.ui_widgets = on;
                        }
                        if let Some(m) = motion.as_deref() {
                            let clean = m.trim().to_ascii_lowercase();
                            if valid_ui_motion(&clean) {
                                prefs.ui_motion = clean;
                            }
                        }
                        if let Some(list) = pinned_prompts {
                            let cleaned: Vec<String> = list
                                .into_iter()
                                .map(|s| s.trim().chars().take(140).collect::<String>())
                                .filter(|s| !s.is_empty())
                                .take(6)
                                .collect();
                            if !cleaned.is_empty() {
                                prefs.pinned_prompts = cleaned;
                            }
                        }
                        persist_worker_prefs(prefs_path.as_deref(), &prefs);
                        emit_snap(
                            &ui_tx,
                            &prefs,
                            &rt,
                            is_speaking(&listening_flag),
                            cached_apps(&apps_cache),
                            &skills_cache,
                            &app_notes_cache,
                            &profile_cache,
                        );
                    }
                    JsAction::AttachDroppedFile { name, mime, data_b64 } => {
                        match decode_base64(&data_b64) {
                            Ok(bytes) if bytes.len() <= 12 * 1024 * 1024 => {
                                let safe = sanitize_drop_filename(&name);
                                let base_dir = std::env::var_os("USERPROFILE")
                                    .or_else(|| std::env::var_os("HOME"))
                                    .map(std::path::PathBuf::from)
                                    .unwrap_or_else(std::env::temp_dir)
                                    .join("Documents")
                                    .join("Freefall")
                                    .join("Drops");
                                let _ = std::fs::create_dir_all(&base_dir);
                                let ts = std::time::SystemTime::now()
                                    .duration_since(std::time::UNIX_EPOCH)
                                    .map(|d| d.as_millis())
                                    .unwrap_or(0);
                                let dst = base_dir.join(format!("{ts}_{safe}"));
                                if std::fs::write(&dst, &bytes).is_ok() {
                                    let kind = if mime.starts_with("image/") {
                                        "image"
                                    } else if safe.to_ascii_lowercase().ends_with(".pdf") {
                                        "pdf"
                                    } else if safe.to_ascii_lowercase().ends_with(".csv")
                                        || safe.to_ascii_lowercase().ends_with(".xlsx")
                                    {
                                        "sheet"
                                    } else {
                                        "file"
                                    };
                                    rt.attached_file = Some(AttachedFileInfo {
                                        name: safe,
                                        path: dst.to_string_lossy().to_string(),
                                        size_kb: ((bytes.len() as u64).saturating_add(1023)) / 1024,
                                        kind: kind.into(),
                                    });
                                    rt.error_note = None;
                                } else {
                                    rt.error_note = Some("Could not save dropped file.".into());
                                }
                            }
                            Ok(_) => {
                                rt.error_note = Some("Dropped file is larger than the 12 MB limit.".into());
                            }
                            Err(e) => {
                                rt.error_note = Some(format!("Invalid file upload: {e}"));
                            }
                        }
                        emit_snap(
                            &ui_tx,
                            &prefs,
                            &rt,
                            is_speaking(&listening_flag),
                            cached_apps(&apps_cache),
                            &skills_cache,
                            &app_notes_cache,
                            &profile_cache,
                        );
                    }
                    JsAction::ClearAttachment => {
                        rt.attached_file = None;
                        emit_snap(
                            &ui_tx,
                            &prefs,
                            &rt,
                            is_speaking(&listening_flag),
                            cached_apps(&apps_cache),
                            &skills_cache,
                            &app_notes_cache,
                            &profile_cache,
                        );
                    }
                    JsAction::ToggleMcpIntegration { id, enabled, token } => {
                        if let Some(raw_tok) = token.as_deref().map(str::trim).filter(|k| !k.is_empty())
                            && let Some(env_var) = mcp_token_env_for(&id)
                        {
                            if upsert_local_env_var(env_var, raw_tok) {
                                restart_brain = true;
                            } else {
                                rt.error_note = Some("Invalid token format (single line, at least 8 characters).".into());
                            }
                        }
                        if let Some(mp) = mcp_path.as_deref() {
                            match toggle_mcp_integration_file(mp, &id, enabled, &user_docs) {
                                Ok(()) => {
                                    let keys = collect_env_keys(repo.as_deref());
                                    rt.mcp_integrations = load_mcp_integrations(mp, &keys);
                                    rt.error_note = None;
                                    let _ = ui_tx.send(WorkerToUi::Notify {
                                        title: "Cosmic Integration".into(),
                                        body: format!(
                                            "{} {}",
                                            id,
                                            if enabled { "enabled" } else { "paused" }
                                        ),
                                    });
                                }
                                Err(e) => rt.error_note = Some(e),
                            }
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::AddCustomMcp { name, url } => {
                        if let Some(mp) = mcp_path.as_deref() {
                            match add_custom_mcp_file(mp, &name, &url) {
                                Ok(()) => {
                                    let keys = collect_env_keys(repo.as_deref());
                                    rt.mcp_integrations = load_mcp_integrations(mp, &keys);
                                    rt.error_note = None;
                                }
                                Err(e) => rt.error_note = Some(e),
                            }
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::RemoveMcpIntegration { id } => {
                        if let Some(mp) = mcp_path.as_deref() {
                            match remove_mcp_integration_file(mp, &id) {
                                Ok(()) => {
                                    let keys = collect_env_keys(repo.as_deref());
                                    rt.mcp_integrations = load_mcp_integrations(mp, &keys);
                                    rt.error_note = None;
                                }
                                Err(e) => rt.error_note = Some(e),
                            }
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::AddSchedule {
                        name,
                        action,
                        kind,
                        every_minutes,
                        daily_hhmm,
                    } => {
                        if let Some(sp) = schedules_file_path.as_deref() {
                            match add_schedule_file(
                                sp,
                                &name,
                                &action,
                                &kind,
                                every_minutes,
                                daily_hhmm.as_deref(),
                                now_unix_secs(),
                                local_utc_offset_secs(),
                            ) {
                                Ok(list) => {
                                    rt.schedules = list;
                                    rt.error_note = None;
                                }
                                Err(e) => rt.error_note = Some(e),
                            }
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::ToggleSchedule { id, enabled } => {
                        if let Some(sp) = schedules_file_path.as_deref() {
                            match toggle_schedule_file(sp, &id, enabled, now_unix_secs(), local_utc_offset_secs()) {
                                Ok(list) => {
                                    rt.schedules = list;
                                    rt.error_note = None;
                                }
                                Err(e) => rt.error_note = Some(e),
                            }
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::DeleteSchedule { id } => {
                        if let Some(sp) = schedules_file_path.as_deref() {
                            match delete_schedule_file(sp, &id, now_unix_secs()) {
                                Ok(list) => {
                                    rt.schedules = list;
                                    rt.error_note = None;
                                }
                                Err(e) => rt.error_note = Some(e),
                            }
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::RunScheduleNow { id } => {
                        if let Some(job) = rt.schedules.iter().find(|s| s.id == id).cloned() {
                            if let Some(sp) = schedules_file_path.as_deref()
                                && let Ok(updated) = record_schedule_run_file(
                                    sp,
                                    &job.id,
                                    true,
                                    "Running...",
                                    now_unix_secs(),
                                    local_utc_offset_secs(),
                                )
                            {
                                rt.schedules = updated;
                            }
                            let _ = ui_tx.send(WorkerToUi::Notify {
                                title: format!("Automation: {}", job.name),
                                body: job.action.clone(),
                            });
                            if let Err(e) = spawn_bg_job(
                                python.clone(),
                                repo.clone(),
                                format!("Auto: {}", job.name),
                                job.action.clone(),
                                Some(job.id.clone()),
                                bg_jobs_slot.clone(),
                                schedules_file_path.clone(),
                                ui_tx.clone(),
                                bg_dirty.clone(),
                            ) {
                                rt.error_note = Some(e);
                            }
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::RunBackgroundTask { text } => {
                        let req = text.trim().to_string();
                        if !req.is_empty() {
                            let label: String = req.chars().take(48).collect();
                            match spawn_bg_job(
                                python.clone(),
                                repo.clone(),
                                label,
                                req,
                                None,
                                bg_jobs_slot.clone(),
                                schedules_file_path.clone(),
                                ui_tx.clone(),
                                bg_dirty.clone(),
                            ) {
                                Ok(()) => rt.error_note = None,
                                Err(e) => rt.error_note = Some(e),
                            }
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::CancelBgJob { id } => {
                        let pid_to_kill = if let Ok(mut list) = bg_jobs_slot.lock() {
                            let mut pid = None;
                            for slot in list.iter_mut() {
                                if slot.item.id == id && slot.item.status == "running" {
                                    slot.cancelled.store(true, Ordering::SeqCst);
                                    slot.item.status = "cancelled".into();
                                    slot.item.summary = "Cancelled by user".into();
                                    slot.item.elapsed_s = slot.started.elapsed().as_secs();
                                    pid = slot.child_pid;
                                    break;
                                }
                            }
                            pid
                        } else {
                            None
                        };
                        if let Some(pid) = pid_to_kill {
                            kill_process_tree(pid);
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::ClearBgJobs => {
                        if let Ok(mut list) = bg_jobs_slot.lock() {
                            list.retain(|s| s.item.status == "running");
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::SetLaunchOnStartup { on } => {
                        match startup::set_launch_on_startup(on) {
                            Ok(enabled) => {
                                rt.launch_on_startup = enabled;
                                rt.error_note = None;
                                let _ = ui_tx.send(WorkerToUi::Notify {
                                    title: "Cosmic Startup".into(),
                                    body: if enabled {
                                        "Cosmic will launch quietly in the tray when Windows starts.".into()
                                    } else {
                                        "Removed Cosmic from Windows startup.".into()
                                    },
                                });
                            }
                            Err(e) => rt.error_note = Some(e),
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::SetAutoUpdateCheck { on } => {
                        prefs.auto_update_check = on;
                        persist_worker_prefs(prefs_path.as_deref(), &prefs);
                        if let Ok(mut st) = update_status_slot.lock() {
                            st.auto_check = on;
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::CheckForUpdates => {
                        spawn_update_task(
                            python.clone(),
                            repo.clone(),
                            "check",
                            true,
                            prefs.auto_update_check,
                            update_status_slot.clone(),
                            update_in_flight.clone(),
                            update_dirty.clone(),
                            ui_tx.clone(),
                        );
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::DownloadUpdate => {
                        spawn_update_task(
                            python.clone(),
                            repo.clone(),
                            "download",
                            true,
                            prefs.auto_update_check,
                            update_status_slot.clone(),
                            update_in_flight.clone(),
                            update_dirty.clone(),
                            ui_tx.clone(),
                        );
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::InstallStagedUpdate => {
                        let staged = update_status_slot
                            .lock()
                            .ok()
                            .map(|s| s.downloaded_path.clone())
                            .unwrap_or_default();
                        let allowed_dir = updates_dir();
                        if let (false, Some(dir)) = (staged.is_empty(), allowed_dir.as_deref()) {
                            let path = std::path::PathBuf::from(&staged);
                            if is_safe_staged_installer(&path, dir) {
                                let launched = std::process::Command::new(&path)
                                    .arg("/silent")
                                    .spawn();
                                match launched {
                                    Ok(_) => {
                                        shutdown_flag.store(true, Ordering::SeqCst);
                                        let _ = ui_tx.send(WorkerToUi::QuitRequested);
                                    }
                                    Err(e) => rt.error_note = Some(format!("Could not launch updater: {e}")),
                                }
                            } else {
                                rt.error_note = Some("Refused staged installer outside Cosmic updates folder.".into());
                            }
                        } else {
                            rt.error_note = Some("No verified update installer is ready yet.".into());
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::SaveApiKey { vendor, key } => {
                        let v = vendor.trim().to_ascii_lowercase();
                        let var_name = match v.as_str() {
                            "gemini" => Some("GEMINI_API_KEY"),
                            "openrouter" => Some("OPENROUTER_API_KEY"),
                            "openai" => Some("OPENAI_API_KEY"),
                            _ => None,
                        };
                        let clean_key = key.trim();
                        if let Some(env_var) = var_name
                            && clean_key.len() >= 8
                            && !clean_key.contains('\n')
                            && !clean_key.contains('\r')
                        {
                            if let Some(local_app) = std::env::var_os("LOCALAPPDATA").filter(|x| !x.is_empty()) {
                                let dir = std::path::PathBuf::from(local_app).join("Freefall");
                                let _ = std::fs::create_dir_all(&dir);
                                let env_path = dir.join(".env");
                                let mut lines: Vec<String> = std::fs::read_to_string(&env_path)
                                    .unwrap_or_default()
                                    .lines()
                                    .map(|l| l.trim_start_matches('\u{feff}').to_string())
                                    .collect();
                                let prefix = format!("{env_var}=");
                                let mut replaced = false;
                                for line in &mut lines {
                                    if line.trim_start().starts_with(&prefix) {
                                        *line = format!("{env_var}={clean_key}");
                                        replaced = true;
                                    }
                                }
                                if !replaced {
                                    lines.push(format!("{env_var}={clean_key}"));
                                }
                                let body = format!("{}\n", lines.join("\n"));
                                if std::fs::write(&env_path, body.as_bytes()).is_ok() {
                                    lock_env_file_acl(&env_path);
                                    if env_var == "GEMINI_API_KEY" {
                                        prefs.has_gemini = true;
                                    } else if env_var == "OPENROUTER_API_KEY" {
                                        prefs.has_openrouter = true;
                                    } else if env_var == "OPENAI_API_KEY" {
                                        prefs.has_openai = true;
                                    }
                                    rt.error_note = None;
                                    restart_brain = true;
                                }
                            }
                        } else {
                            rt.error_note = Some("Invalid API key format (at least 8 single-line characters).".into());
                        }
                        emit_snap(
                            &ui_tx,
                            &prefs,
                            &rt,
                            is_speaking(&listening_flag),
                            cached_apps(&apps_cache),
                            &skills_cache,
                            &app_notes_cache,
                            &profile_cache,
                        );
                    }
                    JsAction::OnboardingTurn { seq, step, text, state_json } => {
                        let py = python.clone();
                        let repo_opt = repo.clone();
                        let slot = ob_reply_slot.clone();
                        let dirty = ob_reply_dirty.clone();
                        let clean_text = text.chars().take(400).collect::<String>();
                        let state_val = serde_json::from_str::<serde_json::Value>(&state_json)
                            .unwrap_or_else(|_| serde_json::json!({}));
                        let payload = serde_json::json!({
                            "seq": seq,
                            "step": step,
                            "text": clean_text,
                            "state": state_val,
                        })
                        .to_string();
                        let _ = std::thread::Builder::new()
                            .name("cosmic-ob-turn".into())
                            .spawn(move || {
                                let out = run_onboarding_turn_py(&py, repo_opt.as_deref(), &payload)
                                    .unwrap_or_else(|| format!("{{\"ok\":false,\"seq\":{seq},\"error\":\"timeout\"}}"));
                                if let Ok(mut g) = slot.lock() {
                                    *g = Some((seq, out));
                                }
                                dirty.store(true, Ordering::Release);
                            });
                    }
                    JsAction::SwitchColabModel { model } => {
                        let target = model.trim().to_string();
                        if target == "cloud" {
                            if let Ok(mut g) = colab_switch_state.lock() {
                                *g = None;
                            }
                            rt.colab_switching = None;
                            prefs.colab_use_live = false;
                            prefs.provider = if prefs.has_gemini {
                                "smart:gemini".into()
                            } else if prefs.has_openrouter {
                                "openrouter:deepseek/deepseek-v4.1-flash-1214".into()
                            } else {
                                "ollama:qwen3-vl:2b-instruct".into()
                            };
                            rt.error_note = None;
                            persist_worker_prefs(prefs_path.as_deref(), &prefs);
                            restart_brain = true;
                        } else if !target.is_empty() {
                            prefs.colab_model = target.clone();
                            if target.contains("UI-TARS") {
                                prefs.colab_use_live = false;
                            }
                            rt.error_note = None;
                            if !prefs.colab_url.is_empty() {
                                prefs.provider = format!("openai-compatible:{target}");
                                persist_worker_prefs(prefs_path.as_deref(), &prefs);
                                restart_brain = true;
                                let short_name = target.rsplit('/').next().unwrap_or(&target).to_string();
                                let msg = format!("Hot-switching Colab L4 → {short_name} (Cloud fallback active)...");
                                if let Ok(mut g) = colab_switch_state.lock() {
                                    *g = Some(msg.clone());
                                }
                                rt.colab_switching = Some(msg);
                                spawn_colab_switch_thread(
                                    python.clone(),
                                    repo.clone(),
                                    prefs.colab_url.clone(),
                                    prefs.colab_token.clone(),
                                    target,
                                    colab_switch_state.clone(),
                                    colab_switch_err.clone(),
                                    colab_switch_restart.clone(),
                                    shutdown_flag.clone(),
                                );
                            } else {
                                persist_worker_prefs(prefs_path.as_deref(), &prefs);
                            }
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::SetDecider { decider } => {
                        prefs.decider = decider;
                        rt.error_note = None;
                        persist_worker_prefs(prefs_path.as_deref(), &prefs);
                        restart_brain = true;
                    }
                    JsAction::SetStt { stt } => {
                        prefs.stt = stt;
                        rt.error_note = None;
                        persist_worker_prefs(prefs_path.as_deref(), &prefs);
                        restart_brain = true;
                    }
                    JsAction::SetLanguage { lang } => {
                        prefs.language = lang;
                        persist_worker_prefs(prefs_path.as_deref(), &prefs);
                        restart_brain = true;
                    }
                    JsAction::SetThinkingMode { mode } => {
                        if matches!(mode.as_str(), "fast" | "balanced" | "ultra") && prefs.thinking_mode != mode {
                            prefs.thinking_mode = mode;
                            persist_worker_prefs(prefs_path.as_deref(), &prefs);
                            restart_brain = true;
                            emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                        }
                    }
                    JsAction::SetContinuousListen { on } => {
                        if on && prefs.stt == "off" {
                            rt.error_note = Some("Speech-to-text is Off in Settings; pick Gemini or Whisper first.".into());
                            prefs.continuous_listen = false;
                        } else {
                            if on && rt.live_active {
                                rt.live_active = false;
                                live_gate.reset();
                                if let Some(sp) = speaker.as_ref() {
                                    sp.clear();
                                }
                                if let Some(c) = session_client.as_mut() {
                                    let _ = c.send_live_stop();
                                }
                            }
                            let changed = prefs.continuous_listen != on;
                            prefs.continuous_listen = on;
                            vad.reset();
                            vad_cooldown_until = None;
                            if !on && !ptt_held {
                                if let Some(m) = mic.take() {
                                    m.stop();
                                }
                                listening_flag.store(false, Ordering::Relaxed);
                                let _ = ui_tx.send(WorkerToUi::ListeningChanged(false));
                            }
                            if changed && prefs.wake_word_only {
                                restart_brain = true;
                            }
                            persist_worker_prefs(prefs_path.as_deref(), &prefs);
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::SetWakeWordOnly { on } => {
                        if prefs.wake_word_only != on {
                            prefs.wake_word_only = on;
                            persist_worker_prefs(prefs_path.as_deref(), &prefs);
                            restart_brain = true;
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::SetTokenSaver { on } => {
                        if prefs.token_saver != on {
                            prefs.token_saver = on;
                            persist_worker_prefs(prefs_path.as_deref(), &prefs);
                            restart_brain = true;
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::Ask { text, replay } => {
                        let req = text.trim().to_string();
                        if !req.is_empty() {
                            if prefs.mode == Mode::Drive && !prefs.drive_consent {
                                rt.error_note = Some("Enable Drive consent before running Drive tasks.".into());
                                let _ = ui_tx.send(WorkerToUi::CaptureExcluded(false));
                            } else if let Some(c) = session_client.as_mut() {
                                rt.error_note = None;
                                rt.answer_text = None;
                                if let Some((mut prev, started)) = rt.active.take() {
                                    let _ = c.stop_by_user();
                                    prev.state = "stopped".into();
                                    prev.elapsed_s = started.elapsed().as_secs();
                                    rt.recent.insert(0, prev);
                                    rt.recent.truncate(12);
                                    let wait_until = Instant::now() + Duration::from_millis(220);
                                    while Instant::now() < wait_until {
                                        if let Ok(Some(ev)) = c.pump(Duration::from_millis(15)) {
                                            track_runtime_event(&ev, &mut rt, &prefs, &ui_tx, is_speaking(&listening_flag));
                                            if matches!(
                                                ev,
                                                freefall_client_core::protocol::BrainEvent::TaskUpdated(ref t)
                                                    if t.state == "stopped" || t.state == "done"
                                            ) {
                                                break;
                                            }
                                        }
                                    }
                                }
                                c.reset_stopped();
                                if prefs.mode == Mode::Drive {
                                    let _ = ui_tx.send(WorkerToUi::RestoreUnderlyingFocus);
                                    std::thread::sleep(Duration::from_millis(35));
                                }
                                let (pt, fg) = current_client_state();
                                let _ = c.send_state(Vec::new(), pt, fg);
                                match c.capture_once() {
                                    Ok(sent) => {
                                        capture_live |= sent;
                                        idle_capture_since = None;
                                        if let Err(e) = c.send_text_opts(&req, replay.unwrap_or(false), false) {
                                            rt.error_note = Some(e);
                                            c.release_capture();
                                            capture_live = false;
                                            let _ = ui_tx.send(WorkerToUi::CaptureExcluded(false));
                                        }
                                    }
                                    Err(e) => {
                                        rt.error_note = Some(e);
                                        c.release_capture();
                                        capture_live = false;
                                        let _ = ui_tx.send(WorkerToUi::CaptureExcluded(false));
                                    }
                                }
                                last_frame = Instant::now();
                                last_state_sync = Instant::now();
                            } else {
                                rt.error_note = Some("Brain session not connected yet.".into());
                                let _ = ui_tx.send(WorkerToUi::CaptureExcluded(false));
                            }
                        } else {
                            let _ = ui_tx.send(WorkerToUi::CaptureExcluded(false));
                        }
                        push_snapshot(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), cached_skills(&skills_cache), app_notes_cache.clone(), profile_cache.clone());
                    }
                    JsAction::StartTalk => {
                        ptt_held = true;
                        vad.reset();
                        if mic.is_none() {
                            start_ptt(&mut mic, &audio_tx, &ui_tx, &listening_flag, &mut rt, &prefs);
                        } else {
                            listening_flag.store(true, Ordering::Relaxed);
                            let _ = ui_tx.send(WorkerToUi::ListeningChanged(true));
                        }
                        if let Some(c) = session_client.as_mut()
                            && !capture_live
                        {
                            let (pt, fg) = current_client_state();
                            let _ = c.send_state(Vec::new(), pt, fg);
                            if matches!(c.capture_once(), Ok(true)) {
                                capture_live = true;
                            }
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::StopTalk => {
                        ptt_held = false;
                        if mic.is_some() {
                            let keep_open = prefs.continuous_listen && prefs.stt != "off";
                            if finish_utterance(
                                &mut mic,
                                keep_open,
                                &audio_rx,
                                session_client.as_mut(),
                                &ui_tx,
                                &listening_flag,
                            ) {
                                capture_live = true;
                                idle_capture_since = Some(Instant::now());
                            }
                            emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                        }
                    }
                    JsAction::StopTask => {
                        ptt_held = false;
                        vad.reset();
                        if rt.live_active {
                            rt.live_active = false;
                            if let Some(sp) = speaker.as_ref() {
                                sp.clear();
                            }
                            if let Some(c) = session_client.as_mut() {
                                let _ = c.send_live_stop();
                            }
                        }
                        if !prefs.continuous_listen
                            && let Some(m) = mic.take()
                        {
                            m.stop();
                        }
                        listening_flag.store(false, Ordering::Relaxed);
                        let _ = ui_tx.send(WorkerToUi::ListeningChanged(false));
                        if let Some(c) = session_client.as_mut() {
                            let _ = c.stop_by_user();
                            c.release_capture();
                        }
                        capture_live = false;
                        idle_capture_since = None;
                        let _ = ui_tx.send(WorkerToUi::CaptureExcluded(false));
                        rt.pending_confirm = None;
                        if let Some((mut task, started)) = rt.active.take() {
                            task.state = "stopped".into();
                            task.elapsed_s = started.elapsed().as_secs();
                            rt.recent.insert(0, task);
                            rt.recent.truncate(12);
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::CaptureTheaterPreview => {
                        let _ = ui_tx.send(WorkerToUi::CaptureExcluded(true));
                        std::thread::sleep(Duration::from_millis(55));
                        if let Some((b64, app_label, sz)) = capture_theater_preview_once() {
                            rt.theater_preview_b64 = Some(b64);
                            rt.theater_preview_app = app_label;
                            rt.theater_screen_size = sz;
                        }
                        if !capture_live {
                            let _ = ui_tx.send(WorkerToUi::CaptureExcluded(false));
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::TakeOver => {
                        ptt_held = false;
                        vad.reset();
                        if rt.live_active {
                            rt.live_active = false;
                            if let Some(sp) = speaker.as_ref() {
                                sp.clear();
                            }
                            if let Some(c) = session_client.as_mut() {
                                let _ = c.send_live_stop();
                            }
                        }
                        if !prefs.continuous_listen
                            && let Some(m) = mic.take()
                        {
                            m.stop();
                        }
                        listening_flag.store(false, Ordering::Relaxed);
                        let _ = ui_tx.send(WorkerToUi::ListeningChanged(false));
                        if let Some(pending) = rt.pending_confirm.take()
                            && let Some(c) = session_client.as_mut()
                        {
                            let _ = c.reply_confirm(&pending.id, false);
                        }
                        if let Some(c) = session_client.as_mut() {
                            let _ = c.stop_by_user();
                            c.release_capture();
                        }
                        capture_live = false;
                        idle_capture_since = None;
                        let _ = ui_tx.send(WorkerToUi::CaptureExcluded(false));
                        if let Some((mut task, started)) = rt.active.take() {
                            task.state = "stopped".into();
                            task.elapsed_s = started.elapsed().as_secs();
                            rt.recent.insert(0, task);
                            rt.recent.truncate(12);
                        }
                        rt.status_word = "Handed over".into();
                        rt.status_color = "#F59E0B".into();
                        let _ = ui_tx.send(WorkerToUi::RestoreUnderlyingFocus);
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                    JsAction::ConfirmReply { id, approved } => {
                        if let Some(c) = session_client.as_mut() {
                            let _ = c.reply_confirm(&id, approved);
                        }
                        rt.pending_confirm = None;
                        let _ = ui_tx.send(WorkerToUi::Ui(
                            UiEvent::Label {
                                label: if approved { "Working" } else { "Paused" }.into(),
                                detail: None,
                            },
                            is_speaking(&listening_flag),
                        ));
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                },
            }
        }

        // 2. Drain global Push-to-Talk (`Ctrl+Space`) & single Esc hotkeys.
        while let Ok(fb) = fb_rx.try_recv() {
            match fb {
                HookFeedback::PttDown => {
                    ptt_held = true;
                    vad.reset();
                    if mic.is_none() {
                        start_ptt(&mut mic, &audio_tx, &ui_tx, &listening_flag, &mut rt, &prefs);
                    } else {
                        listening_flag.store(true, Ordering::Relaxed);
                        let _ = ui_tx.send(WorkerToUi::ListeningChanged(true));
                    }
                    if let Some(c) = session_client.as_mut()
                        && !capture_live
                    {
                        let (pt, fg) = current_client_state();
                        let _ = c.send_state(Vec::new(), pt, fg);
                        if matches!(c.capture_once(), Ok(true)) {
                            capture_live = true;
                        }
                    }
                    emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                }
                HookFeedback::PttUp => {
                    ptt_held = false;
                    if mic.is_some() {
                        let keep_open = prefs.continuous_listen && prefs.stt != "off";
                        if finish_utterance(
                            &mut mic,
                            keep_open,
                            &audio_rx,
                            session_client.as_mut(),
                            &ui_tx,
                            &listening_flag,
                        ) {
                            capture_live = true;
                            idle_capture_since = Some(Instant::now());
                        }
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                    }
                }
                HookFeedback::SingleEscape => {
                    let _ = ui_tx.send(WorkerToUi::ClearDrawings);
                    if let Some(c) = session_client.as_mut() {
                        let _ = c.send_draw_event("cleared", None, "user");
                    }
                }
                HookFeedback::ToggleSpotlight => {
                    rt.spotlight_seq = rt.spotlight_seq.wrapping_add(1);
                    let _ = ui_tx.send(WorkerToUi::SummonSpotlight);
                    emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                }
                HookFeedback::QuitApp => {
                    shutdown_flag.store(true, Ordering::SeqCst);
                    apps_stop.store(true, Ordering::Relaxed);
                    drop(session_client.take());
                    drop(brain_proc.take());
                    let _ = ui_tx.send(WorkerToUi::QuitRequested);
                    return Ok(());
                }
            }
        }

        // 3. Apply config changes or reconnects.
        if restart_brain {
            restart_brain = false;
            reconnect_session = false;
            rt.live_active = false;
            if let Some(sp) = speaker.as_ref() {
                sp.clear();
            }
            drop(session_client.take());
            drop(brain_proc.take());
            match launch_brain_and_session(
                &python,
                repo.as_deref(),
                &prefs,
                &monitor_events,
                &ui_tx,
                &listening_flag,
                &shutdown_flag,
                &speaker_tx_slot,
                &mut rt,
            ) {
                Ok((b, s)) => {
                    brain_proc = b;
                    session_client = s;
                }
                Err(e) => rt.error_note = Some(e),
            }
            emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
        } else if reconnect_session {
            reconnect_session = false;
            rt.live_active = false;
            if let Some(sp) = speaker.as_ref() {
                sp.clear();
            }
            drop(session_client.take());
            if let Some(b) = &brain_proc {
                match open_ui_session(
                    &b.0,
                    Some(&b.1),
                    &prefs,
                    &monitor_events,
                    &ui_tx,
                    &listening_flag,
                    &speaker_tx_slot,
                    &mut rt,
                ) {
                    Ok(s) => session_client = Some(s),
                    Err(e) => rt.error_note = Some(e),
                }
            }
            emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
        }

        // 4. Stream captured audio chunks while talking (Live Duplex, PTT, or continuous VAD).
        while let Ok(mut chunk) = audio_rx.try_recv() {
            let mut media_echo_only = false;
            if let Some(lb) = loopback.as_ref()
                && lb.reference().is_active()
            {
                let ref_slice = lb.reference().drain_aligned(chunk.samples.len());
                let aec_out = aec.process_detailed(&mut chunk.samples, &ref_slice);
                chunk.rms_level = aec_out.rms_level;
                media_echo_only = aec_out.speaker_active && !aec_out.near_end_speech;
            }
            rt.mic_level = if media_echo_only { 0.0 } else { chunk.rms_level };
            let _ = ui_tx.send(WorkerToUi::MicLevel(rt.mic_level));
            if rt.live_active {
                let guarded = echo_guard.as_ref().is_some_and(EchoGuard::is_active);
                if rt.live_agent_speaking != guarded {
                    rt.live_agent_speaking = guarded;
                    emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                }
                let step = live_gate.feed_with_media(
                    chunk.samples,
                    chunk.rms_level,
                    guarded,
                    media_echo_only,
                    prefs.token_saver,
                    ptt_held,
                );
                if step.trigger_barge_in
                    && let Some(sp) = speaker.as_ref()
                {
                    sp.clear();
                }
                if !step.forward.is_empty()
                    && let Some(c) = session_client.as_mut()
                {
                    for buf in step.forward {
                        let _ = c.send_audio_pcm(&buf);
                    }
                }
            } else if ptt_held {
                if let Some(c) = session_client.as_mut() {
                    let _ = c.send_audio_pcm(&chunk.samples);
                }
            } else if prefs.continuous_listen {
                if vad_cooldown_until.is_some_and(|t| Instant::now() < t) {
                    continue;
                }
                let step = vad.feed(chunk.samples, chunk.rms_level);
                if step.started {
                    listening_flag.store(true, Ordering::Relaxed);
                    let _ = ui_tx.send(WorkerToUi::ListeningChanged(true));
                    if let Some(c) = session_client.as_mut() {
                        c.reset_stopped();
                        if !capture_live {
                            let (pt, fg) = current_client_state();
                            let _ = c.send_state(Vec::new(), pt, fg);
                            if matches!(c.capture_once(), Ok(true)) {
                                capture_live = true;
                            }
                        }
                    }
                    emit_snap(&ui_tx, &prefs, &rt, true, cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                }
                if !step.forward.is_empty()
                    && let Some(c) = session_client.as_mut()
                {
                    for buf in step.forward {
                        let _ = c.send_audio_pcm(&buf);
                    }
                }
                if step.discarded {
                    // Acoustic noise guard dropped a short click/cough/thump with 0 cloud STT calls.
                    listening_flag.store(false, Ordering::Relaxed);
                    let _ = ui_tx.send(WorkerToUi::Ui(
                        UiEvent::Label {
                            label: "Listening".into(),
                            detail: None,
                        },
                        false,
                    ));
                    vad_cooldown_until = Some(Instant::now() + Duration::from_millis(180));
                    emit_snap(&ui_tx, &prefs, &rt, false, cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                } else if step.ended {
                    listening_flag.store(false, Ordering::Relaxed);
                    let _ = ui_tx.send(WorkerToUi::ListeningChanged(false));
                    if let Some(c) = session_client.as_mut() {
                        c.reset_stopped();
                        let (pt, fg) = current_client_state();
                        let _ = c.send_state(Vec::new(), pt, fg);
                        if matches!(c.capture_once(), Ok(true)) {
                            capture_live = true;
                        }
                        idle_capture_since = Some(Instant::now());
                        let _ = c.send_audio_end();
                    }
                    vad_cooldown_until = Some(Instant::now() + Duration::from_millis(320));
                    emit_snap(&ui_tx, &prefs, &rt, false, cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                }
            }
        }
        if !is_speaking(&listening_flag) && rt.mic_level > 0.0 {
            rt.mic_level = 0.0;
        }

        // 5. Auto-expire overdue pending confirmations safely -> Deny.
        if let Some(pending) = &rt.pending_confirm
            && Instant::now() >= pending.deadline
        {
            let id = pending.id.clone();
            rt.pending_confirm = None;
            if let Some(c) = session_client.as_mut() {
                let _ = c.reply_confirm(&id, false);
            }
            emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
        }

        // 6. Pump brain session WebSocket & run commands / captures.
        let mut drop_client = false;
        if let Some(c) = session_client.as_mut() {
            if let Err(e) = c.poll_user() {
                rt.error_note = Some(e);
            }
            // Micro-batch up to 32 queued brain events per tick so burst commands & transcripts stay smooth.
            for pump_idx in 0..32 {
                let wait = if pump_idx == 0 {
                    Duration::from_millis(8)
                } else {
                    Duration::from_millis(0)
                };
                match c.pump(wait) {
                    Ok(Some(ev)) => {
                        use freefall_client_core::protocol::BrainEvent;
                        let was_active = rt.active.is_some();
                        let speaking_now = is_speaking(&listening_flag);
                        track_runtime_event(&ev, &mut rt, &prefs, &ui_tx, speaking_now);
                        if let BrainEvent::LiveState(ls) = &ev {
                            let is_webrtc = ls
                                .provider
                                .as_deref()
                                .unwrap_or("")
                                .starts_with("gemini-webrtc:");
                            if ls.on {
                                if is_webrtc {
                                    if let Some(m) = mic.take() {
                                        m.stop();
                                    }
                                    if let Some(sp) = speaker.as_ref() {
                                        sp.clear();
                                    }
                                } else {
                                    // Automatic fallback to WebSocket Live: ensure Stage 2 WASAPI audio is active.
                                    if prefs.live_speak && speaker.is_none() {
                                        match SpeakerPlayer::start() {
                                            Ok(p) => {
                                                if let Ok(mut slot) = speaker_tx_slot.lock() {
                                                    *slot = Some(p.sender());
                                                }
                                                echo_guard = Some(p.echo_guard());
                                                speaker = Some(p);
                                            }
                                            Err(e) => rt.error_note = Some(e),
                                        }
                                    }
                                    if mic.is_none() {
                                        start_ptt(&mut mic, &audio_tx, &ui_tx, &listening_flag, &mut rt, &prefs);
                                        listening_flag.store(false, Ordering::Relaxed);
                                    }
                                }
                            } else {
                                rt.webrtc_rtt_ms = None;
                                if let Some(sp) = speaker.as_ref() {
                                    sp.clear();
                                }
                                if !prefs.continuous_listen && !ptt_held {
                                    if let Some(m) = mic.take() {
                                        m.stop();
                                    }
                                    listening_flag.store(false, Ordering::Relaxed);
                                    let _ = ui_tx.send(WorkerToUi::ListeningChanged(false));
                                }
                            }
                        }
                        let became_idle = matches!(
                            &ev,
                            BrainEvent::Error(_)
                                | BrainEvent::Label(_)
                        ) && rt.active.is_none()
                            && !speaking_now;
                        if ((was_active && rt.active.is_none()) || became_idle) && !speaking_now && !rt.live_active {
                            c.release_capture();
                            capture_live = false;
                            idle_capture_since = None;
                            let _ = ui_tx.send(WorkerToUi::CaptureExcluded(false));
                            if dirty_confirm_reconnect && rt.active.is_none() {
                                dirty_confirm_reconnect = false;
                                reconnect_session = true;
                            }
                        }
                        if was_active && rt.active.is_none() {
                            refresh_skills_async(python.clone(), repo.clone(), skills_cache.clone());
                            if let Some(pp) = profile_path.as_deref() {
                                profile_cache = load_profile_file(pp);
                            }
                        }
                        let is_partial_tx = matches!(
                            &ev,
                            BrainEvent::LiveTranscript(lt) if lt.is_final != Some(true)
                        );
                        if !is_partial_tx || last_snap_tick.elapsed() >= Duration::from_millis(90) {
                            emit_snap(&ui_tx, &prefs, &rt, speaking_now, cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                            last_snap_tick = Instant::now();
                        }
                    }
                    Ok(None) => break,
                    Err(e) => {
                        rt.connected = false;
                        rt.status_word = "Disconnected".into();
                        rt.status_color = "#FF5577".into();
                        rt.error_note = Some(e);
                        emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                        drop_client = true;
                        break;
                    }
                }
            }

            let live_interval_ms = ((1000.0 / rt.live_fps.clamp(0.5, 2.0)) as u64).max(500);
            if !drop_client && rt.live_active && rt.active.is_none() {
                if last_frame.elapsed() >= Duration::from_millis(live_interval_ms) {
                    let (pt, fg) = current_client_state();
                    let _ = c.send_state(Vec::new(), pt, fg);
                    if matches!(c.capture_once(), Ok(true)) {
                        capture_live = true;
                    }
                    last_frame = Instant::now();
                }
            }
            // Push fresh frames and foreground app state while active so settle delays stay low.
            if !drop_client && rt.active.is_some() {
                idle_capture_since = None;
                if last_state_sync.elapsed() >= Duration::from_millis(200) {
                    let (pt, fg) = current_client_state();
                    let _ = c.send_state(Vec::new(), pt, fg);
                    last_state_sync = Instant::now();
                }
                if last_frame.elapsed() >= Duration::from_millis(200) {
                    // Prioritize queued mic PCM ahead of D3D11/WIC frame capture.
                    while let Ok(mut chunk) = audio_rx.try_recv() {
                        let mut media_echo_only = false;
                        if let Some(lb) = loopback.as_ref()
                            && lb.reference().is_active()
                        {
                            let ref_slice = lb.reference().drain_aligned(chunk.samples.len());
                            let aec_out = aec.process_detailed(&mut chunk.samples, &ref_slice);
                            chunk.rms_level = aec_out.rms_level;
                            media_echo_only = aec_out.speaker_active && !aec_out.near_end_speech;
                        }
                        rt.mic_level = if media_echo_only { 0.0 } else { chunk.rms_level };
                        let _ = ui_tx.send(WorkerToUi::MicLevel(rt.mic_level));
                        if rt.live_active {
                            let guarded = echo_guard.as_ref().is_some_and(EchoGuard::is_active);
                            if rt.live_agent_speaking != guarded {
                                rt.live_agent_speaking = guarded;
                                emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
                            }
                            let step = live_gate.feed_with_media(
                                chunk.samples,
                                chunk.rms_level,
                                guarded,
                                media_echo_only,
                                prefs.token_saver,
                                ptt_held,
                            );
                            if step.trigger_barge_in
                                && let Some(sp) = speaker.as_ref()
                            {
                                sp.clear();
                            }
                            for buf in step.forward {
                                let _ = c.send_audio_pcm(&buf);
                            }
                        } else if ptt_held {
                            let _ = c.send_audio_pcm(&chunk.samples);
                        } else if prefs.continuous_listen
                            && !vad_cooldown_until.is_some_and(|t| Instant::now() < t)
                        {
                            let step = vad.feed(chunk.samples, chunk.rms_level);
                            if step.started {
                                listening_flag.store(true, Ordering::Relaxed);
                                let _ = ui_tx.send(WorkerToUi::ListeningChanged(true));
                                c.reset_stopped();
                            }
                            for buf in step.forward {
                                let _ = c.send_audio_pcm(&buf);
                            }
                            if step.discarded {
                                listening_flag.store(false, Ordering::Relaxed);
                                let _ = ui_tx.send(WorkerToUi::Ui(
                                    UiEvent::Label {
                                        label: "Listening".into(),
                                        detail: None,
                                    },
                                    false,
                                ));
                                vad_cooldown_until = Some(Instant::now() + Duration::from_millis(180));
                            } else if step.ended {
                                listening_flag.store(false, Ordering::Relaxed);
                                let _ = ui_tx.send(WorkerToUi::ListeningChanged(false));
                                let _ = c.send_audio_end();
                                vad_cooldown_until = Some(Instant::now() + Duration::from_millis(320));
                            }
                        }
                    }
                    if matches!(c.capture_once(), Ok(true)) {
                        capture_live = true;
                    }
                    last_frame = Instant::now();
                }
            } else if !drop_client && capture_live && rt.active.is_none() && !is_speaking(&listening_flag) && !rt.live_active {
                let since = *idle_capture_since.get_or_insert_with(Instant::now);
                if since.elapsed() >= Duration::from_millis(900) {
                    c.release_capture();
                    capture_live = false;
                    idle_capture_since = None;
                    let _ = ui_tx.send(WorkerToUi::CaptureExcluded(false));
                }
            }
        } else {
            std::thread::sleep(Duration::from_millis(25));
        }
        if drop_client {
            session_client = None;
        }

        // Live Background Scheduler Daemon (checks every 15s for due automations)
        if last_schedule_tick.elapsed() >= Duration::from_secs(15) {
            last_schedule_tick = Instant::now();
            if let Some(sp) = schedules_file_path.as_deref() {
                let now_u = now_unix_secs();
                let off_s = local_utc_offset_secs();
                let due = due_schedules_from_file(sp, now_u);
                for job in due {
                    let _ = record_schedule_run_file(sp, &job.id, true, "Running...", now_u, off_s);
                    let _ = ui_tx.send(WorkerToUi::Notify {
                        title: format!("Automation: {}", job.name),
                        body: job.action.clone(),
                    });
                    if job.action.to_ascii_lowercase().starts_with("tool:")
                        || rt.active.is_some()
                        || rt.live_active
                    {
                        let _ = spawn_bg_job(
                            python.clone(),
                            repo.clone(),
                            format!("Auto: {}", job.name),
                            job.action.clone(),
                            Some(job.id.clone()),
                            bg_jobs_slot.clone(),
                            schedules_file_path.clone(),
                            ui_tx.clone(),
                            bg_dirty.clone(),
                        );
                    } else if let Some(c) = session_client.as_mut()
                        && (prefs.mode != Mode::Drive || prefs.drive_consent)
                    {
                        c.reset_stopped();
                        let (pt, fg) = current_client_state();
                        let _ = c.send_state(Vec::new(), pt, fg);
                        let _ = c.capture_once();
                        let _ = c.send_text_opts(&job.action, false, false);
                        let _ = record_schedule_run_file(sp, &job.id, true, "Dispatched to desktop", now_u, off_s);
                    } else {
                        let _ = spawn_bg_job(
                            python.clone(),
                            repo.clone(),
                            format!("Auto: {}", job.name),
                            job.action.clone(),
                            Some(job.id.clone()),
                            bg_jobs_slot.clone(),
                            schedules_file_path.clone(),
                            ui_tx.clone(),
                            bg_dirty.clone(),
                        );
                    }
                }
                rt.schedules = load_schedules_file(sp, now_u);
            }
        }

        // Background Auto-Updater Daemon (runs once 45s after launch, then every 6 hours)
        if prefs.auto_update_check
            && ((!initial_update_checked && update_boot_at.elapsed() >= Duration::from_secs(45))
                || last_update_tick.elapsed() >= Duration::from_secs(21_600))
        {
            initial_update_checked = true;
            last_update_tick = Instant::now();
            spawn_update_task(
                python.clone(),
                repo.clone(),
                "check",
                false,
                prefs.auto_update_check,
                update_status_slot.clone(),
                update_in_flight.clone(),
                update_dirty.clone(),
                ui_tx.clone(),
            );
        }

        // Periodic UI refresh (elapsed timer + cached open windows list).
        if (rt.active.is_some() || has_running_bg_jobs(&bg_jobs_slot)) && last_snap_tick.elapsed() >= Duration::from_millis(500) {
            emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
            last_snap_tick = Instant::now();
        } else if last_apps_scan.elapsed() >= Duration::from_secs(2) {
            emit_snap(&ui_tx, &prefs, &rt, is_speaking(&listening_flag), cached_apps(&apps_cache), &skills_cache, &app_notes_cache, &profile_cache);
            last_apps_scan = Instant::now();
        }
    }
}

fn start_ptt(
    mic: &mut Option<MicRecorder>,
    audio_tx: &Sender<AudioChunk>,
    ui_tx: &Sender<WorkerToUi>,
    listening_flag: &Arc<AtomicBool>,
    rt: &mut RuntimeHistory,
    prefs: &WorkerPrefs,
) {
    if prefs.stt == "off" {
        rt.error_note = Some("Speech-to-text is set to Off in Settings.".into());
        return;
    }
    match MicRecorder::start(audio_tx.clone()) {
        Ok(rec) => {
            *mic = Some(rec);
            listening_flag.store(true, Ordering::Relaxed);
            rt.error_note = None;
            let _ = ui_tx.send(WorkerToUi::ListeningChanged(true));
        }
        Err(e) => {
            rt.error_note = Some(e);
        }
    }
}

fn finish_utterance(
    mic: &mut Option<MicRecorder>,
    keep_mic_open: bool,
    audio_rx: &Receiver<AudioChunk>,
    mut client: Option<&mut Client<WsTransport>>,
    ui_tx: &Sender<WorkerToUi>,
    listening_flag: &Arc<AtomicBool>,
) -> bool {
    if !keep_mic_open
        && let Some(m) = mic.take()
    {
        m.stop();
    }
    listening_flag.store(false, Ordering::Relaxed);
    while let Ok(chunk) = audio_rx.try_recv() {
        if let Some(c) = client.as_deref_mut() {
            let _ = c.send_audio_pcm(&chunk.samples);
        }
    }
    let _ = ui_tx.send(WorkerToUi::ListeningChanged(false));
    let mut captured = false;
    if let Some(c) = client {
        c.reset_stopped();
        let (pt, fg) = current_client_state();
        let _ = c.send_state(Vec::new(), pt, fg);
        captured = matches!(c.capture_once(), Ok(true));
        let _ = c.send_audio_end();
    }
    captured
}

fn current_client_state() -> (Point, Option<TargetBinding>) {
    let (cx, cy) = probe::cursor_pos();
    let fg = probe::foreground_window().and_then(|hwnd| {
        let pid = probe::pid_of(hwnd);
        if pid == 0 || pid == std::process::id() {
            return None;
        }
        probe::start_time(pid).map(|start_time| TargetBinding { pid, start_time })
    });
    (Point { x: cx, y: cy }, fg)
}

#[allow(clippy::type_complexity)]
fn launch_brain_and_session(
    python: &std::path::Path,
    repo: Option<&std::path::Path>,
    prefs: &WorkerPrefs,
    monitor: &Rc<Monitor>,
    ui_tx: &Sender<WorkerToUi>,
    listening_flag: &Arc<AtomicBool>,
    shutdown_flag: &Arc<AtomicBool>,
    speaker_tx_slot: &Arc<Mutex<Option<Sender<SpeakerCmd>>>>,
    rt: &mut RuntimeHistory,
) -> Result<(Option<(String, String, StartedBrain)>, Option<Client<WsTransport>>), String> {
    rt.connected = false;
    rt.status_word = "Starting".into();
    rt.status_color = "#F59E0B".into();
    let addr = brain::free_loopback_port()?;
    let token = owner::random_hex()?;
    let local_only = prefs.provider.starts_with("ollama:")
        && (prefs.stt == "off" || prefs.stt.starts_with("whisper"))
        && prefs.decider == "local";
    let decider_arg = if local_only { "local" } else { prefs.decider.as_str() };
    let wake_word = if prefs.wake_word_only {
        "cosmic,freefall,skydive,panda"
    } else {
        ""
    };
    let colab_grounder = if !prefs.colab_url.is_empty() && prefs.colab_use_grounder {
        format!("openai-compatible:{}", prefs.colab_model)
    } else if prefs.has_gemini && !local_only {
        "gemini:gemini-3.5-flash-lite".into()
    } else {
        String::new()
    };
    let fallback_provider = if local_only {
        ""
    } else if prefs.provider.starts_with("openai-compatible:") {
        if prefs.has_openrouter {
            "openrouter:deepseek/deepseek-v4.1-flash-1214"
        } else if prefs.has_gemini {
            "smart:gemini"
        } else {
            ""
        }
    } else if prefs.provider.starts_with("smart:")
        || prefs.provider.starts_with("gemini:")
        || prefs.provider.starts_with("gemini-computer-use:")
    {
        if prefs.has_openrouter {
            "openrouter:deepseek/deepseek-v4.1-flash-1214"
        } else if prefs.has_gemini && prefs.provider != "gemini:gemini-3.5-flash-lite" {
            "gemini:gemini-3.5-flash-lite"
        } else {
            ""
        }
    } else {
        ""
    };
    let fallback_grounder = if !colab_grounder.is_empty()
        && colab_grounder != "gemini:gemini-3.5-flash-lite"
        && prefs.has_gemini
        && !local_only
    {
        "gemini:gemini-3.5-flash-lite"
    } else {
        ""
    };
    let colab_live_provider = if !prefs.colab_url.is_empty() && prefs.colab_use_live && !local_only {
        format!("colab-omni:{}", prefs.colab_model)
    } else {
        String::new()
    };
    let fallback_live_provider = if !colab_live_provider.is_empty() && prefs.has_gemini && !local_only {
        "gemini-live:gemini-live-1"
    } else {
        ""
    };
    let mut cmd = brain::ui_serve_command(
        python,
        repo,
        addr,
        &token,
        &prefs.provider,
        decider_arg,
        &prefs.stt,
        &prefs.language,
        &prefs.thinking_mode,
        wake_word,
        prefs.token_saver,
        local_only,
        &prefs.colab_url,
        &prefs.colab_token,
        &colab_grounder,
        fallback_provider,
        fallback_grounder,
        &colab_live_provider,
        fallback_live_provider,
    );
    if !local_only
        && let (Ok(w_addr), Ok(w_token)) = (brain::free_loopback_port(), owner::random_hex())
    {
        brain::attach_webrtc_bridge(&mut cmd, w_addr.port(), &w_token);
        rt.webrtc_bridge_port = Some(w_addr.port());
        rt.webrtc_bridge_token = Some(w_token);
        rt.webrtc_peer_connected = false;
        rt.webrtc_rtt_ms = None;
    } else {
        rt.webrtc_bridge_port = None;
        rt.webrtc_bridge_token = None;
        rt.webrtc_peer_connected = false;
        rt.webrtc_rtt_ms = None;
    }
    let started = StartedBrain::start_cancellable(cmd, addr, brain::START_WAIT, shutdown_flag)?;
    let url = owner::url(addr);
    let client = open_ui_session(&url, Some(&token), prefs, monitor, ui_tx, listening_flag, speaker_tx_slot, rt)?;
    Ok((Some((url, token, started)), Some(client)))
}

fn open_ui_session(
    url: &str,
    token: Option<&str>,
    prefs: &WorkerPrefs,
    monitor: &Rc<Monitor>,
    ui_tx: &Sender<WorkerToUi>,
    listening_flag: &Arc<AtomicBool>,
    speaker_tx_slot: &Arc<Mutex<Option<Sender<SpeakerCmd>>>>,
    rt: &mut RuntimeHistory,
) -> Result<Client<WsTransport>, String> {
    let target = if prefs.mode == Mode::Background && !prefs.private_app.is_empty() {
        Some(super::find_target(&prefs.private_app)?)
    } else if !prefs.private_app.is_empty() {
        super::find_target(&prefs.private_app).ok()
    } else {
        None
    };

    let max_edge = if prefs.token_saver {
        crate::frame::UI_TOKEN_SAVER_MAX_EDGE
    } else {
        crate::frame::MAX_EDGE
    };
    let backends = super::backends_with_edge(target, prefs.mode == Mode::Background, max_edge)?;
    let mut cfg = ClientConfig::new(CLIENT_NAME);
    cfg.owner_token = token.map(str::to_string);
    cfg.mode = prefs.mode;
    cfg.drive_consent = prefs.mode == Mode::Drive && prefs.drive_consent;
    cfg.confirmations = Some(prefs.confirmations);
    cfg.interactive_confirm = true;
    cfg.foreground_ax = prefs.mode == Mode::Drive && prefs.drive_consent;
    cfg.extra_capabilities = vec!["draw".into(), "live".into(), "voice.out".into()];

    if let Some(binding) = target
        && !prefs.private_app.is_empty()
    {
        cfg.scope = CaptureScope::Private {
            display: 1,
            binding,
            name: prefs.private_app.clone(),
        };
    }

    let transport = WsTransport::connect(url, Duration::from_secs(5))?;
    let mut client = Client::new(cfg, transport, backends);
    let mon = monitor.clone();
    client.set_user_monitor(Box::new(move || mon.drain()));
    let sink_tx = ui_tx.clone();
    let listen_flag = listening_flag.clone();
    let spk_slot = speaker_tx_slot.clone();
    client.set_ui_sink(Box::new(move |ev| {
        match &ev {
            UiEvent::VoiceOut { pcm } => {
                if let Ok(guard) = spk_slot.lock()
                    && let Some(tx) = guard.as_ref()
                {
                    let _ = tx.send(SpeakerCmd::Play(pcm.clone()));
                }
                return;
            }
            UiEvent::LiveActivity(la) if la.interrupted == Some(true) => {
                if let Ok(guard) = spk_slot.lock()
                    && let Some(tx) = guard.as_ref()
                {
                    let _ = tx.send(SpeakerCmd::Clear);
                }
            }
            _ => {}
        }
        let _ = sink_tx.send(WorkerToUi::Ui(ev, listen_flag.load(Ordering::Relaxed)));
    }));
    let created = client.start(Duration::from_secs(5))?;
    if !prefs.memory_text.is_empty() {
        let _ = client.send_memory(&prefs.memory_text);
    }
    rt.connected = true;
    rt.owner_verified = created.owner_proof.is_some();
    rt.status_word = "Ready".into();
    rt.status_color = "#10B981".into();
    Ok(client)
}

fn track_runtime_event(
    event: &freefall_client_core::protocol::BrainEvent,
    rt: &mut RuntimeHistory,
    prefs: &WorkerPrefs,
    _ui_tx: &Sender<WorkerToUi>,
    listening: bool,
) {
    use freefall_client_core::protocol::BrainEvent;
    match event {
        BrainEvent::Label(l) => {
            let st = if l.label == "Listening" && !listening {
                BuddyState::Idle
            } else {
                BuddyState::from_label(&l.label)
            };
            rt.status_word = if st == BuddyState::Idle {
                "Ready".into()
            } else {
                st.word().into()
            };
            rt.status_color = format!("#{:06X}", if st == BuddyState::Idle { 0x10B981 } else { st.accent_rgb() });
        }
        BrainEvent::Say(s) => {
            rt.answer_text = Some(s.text.clone());
        }
        BrainEvent::Error(e) => {
            if !(prefs.continuous_listen && e.message.contains("No speech heard")) {
                rt.error_note = Some(e.message.clone());
            }
        }
        BrainEvent::ConfirmRequest(c) => {
            rt.pending_confirm = Some(ConfirmTracker {
                id: c.confirm_id.clone(),
                summary: c.summary.clone(),
                deadline: Instant::now() + Duration::from_secs_f64(c.countdown_s.clamp(1.0, 60.0)),
            });
        }
        BrainEvent::Commands(batch) => {
            if let Some((task, _)) = &mut rt.active {
                for cmd in &batch.cmds {
                    task.steps.push(PopoverStep {
                        id: cmd.cmd_id.clone(),
                        text: cmd.line.clone(),
                        status: "done".into(),
                    });
                    let prev_xy = rt.theater_target.as_ref().map(|t| (t.x_norm, t.y_norm));
                    if let Some(t) = parse_theater_target_from_cmd(
                        &cmd.line,
                        rt.theater_screen_size.0,
                        rt.theater_screen_size.1,
                        &rt.theater_preview_app,
                        prev_xy,
                    ) {
                        rt.theater_target = Some(t);
                    }
                }
            }
        }
        BrainEvent::TaskUpdated(t) => {
            let id = t.task_id.to_string();
            if t.state == "done" || t.state == "stopped" {
                let mut finished = rt.active.take().map(|(mut cur, st)| {
                    cur.state = t.state.clone();
                    cur.elapsed_s = st.elapsed().as_secs();
                    cur
                }).unwrap_or_else(|| PopoverTask {
                    id,
                    title: t.title.clone(),
                    state: t.state.clone(),
                    elapsed_s: 0,
                    mode: prefs.mode.as_str().into(),
                    steps: Vec::new(),
                });
                finished.state = t.state.clone();
                rt.recent.insert(0, finished);
                rt.recent.truncate(12);
                rt.status_word = "Ready".into();
                rt.status_color = "#10B981".into();
            } else if rt.active.as_ref().is_some_and(|(cur, _)| cur.id == id) {
                if let Some((cur, _)) = &mut rt.active {
                    cur.title = t.title.clone();
                    cur.state = t.state.clone();
                }
            } else {
                rt.active = Some((
                    PopoverTask {
                        id,
                        title: t.title.clone(),
                        state: t.state.clone(),
                        elapsed_s: 0,
                        mode: prefs.mode.as_str().into(),
                        steps: Vec::new(),
                    },
                    Instant::now(),
                ));
            }
        }
        BrainEvent::LiveState(ls) => {
            rt.live_active = ls.on;
            rt.live_provider = ls.provider.clone().unwrap_or_default();
            if !ls.on {
                rt.live_user_text = None;
                rt.live_agent_text = None;
                rt.live_user_speaking = false;
                rt.live_agent_speaking = false;
            }
            if let Some(fps) = ls.fps {
                rt.live_fps = fps.clamp(0.5, 2.0);
            }
            if let Some(err) = &ls.error {
                rt.error_note = Some(err.clone());
            }
            rt.status_word = if ls.on { "Live".into() } else { "Ready".into() };
            rt.status_color = if ls.on { "#38BDF8".into() } else { "#10B981".into() };
        }
        BrainEvent::LiveTranscript(lt) if !lt.text.is_empty() => {
            if lt.role == "user" {
                rt.live_user_text = Some(lt.text.clone());
            } else if lt.role == "agent" {
                rt.live_agent_text = Some(lt.text.clone());
                rt.answer_text = Some(lt.text.clone());
            }
        }
        BrainEvent::LiveActivity(la) => {
            if la.who == "user" {
                rt.live_user_speaking = la.active;
                if la.active {
                    rt.live_user_text = None;
                }
            } else if la.interrupted == Some(true) {
                rt.live_agent_text = None;
                rt.live_agent_speaking = false;
            }
        }
        _ => {}
    }
}

fn push_snapshot(
    ui_tx: &Sender<WorkerToUi>,
    prefs: &WorkerPrefs,
    rt: &RuntimeHistory,
    listening: bool,
    open_apps: Vec<String>,
    saved_skills: Vec<SavedSkillItem>,
    app_notes: Vec<AppNoteGroup>,
    profile_facts: Vec<String>,
) {
    let active_task = rt.active.as_ref().map(|(t, started)| {
        let mut copy = t.clone();
        copy.elapsed_s = started.elapsed().as_secs();
        copy
    });
    let pending_confirm = rt.pending_confirm.as_ref().map(|c| UiConfirmSnapshot {
        id: c.id.clone(),
        summary: c.summary.clone(),
        remaining_s: c.deadline.saturating_duration_since(Instant::now()).as_secs(),
    });
    let mut models = default_models();
    if !prefs.colab_url.is_empty() {
        models.insert(
            0,
            ModelOption {
                id: format!("openai-compatible:{}", prefs.colab_model),
                label: format!("Colab GPU · {}", prefs.colab_model),
                hint: "0-quota remote GPU via HTTPS tunnel".into(),
                local: false,
            },
        );
    }
    let snap = PopoverSnapshot {
        connected: rt.connected,
        owner_verified: rt.owner_verified,
        status_word: if listening { "Listening".into() } else { rt.status_word.clone() },
        status_color: if listening { "#38BDF8".into() } else { rt.status_color.clone() },
        mode: prefs.mode.as_str().into(),
        private_app: prefs.private_app.clone(),
        drive_consent: prefs.drive_consent,
        visible_to_capture: prefs.visible_to_capture,
        confirmations: prefs.confirmations,
        listening,
        continuous_listen: prefs.continuous_listen,
        wake_word_only: prefs.wake_word_only,
        token_saver: prefs.token_saver,
        live_active: rt.live_active,
        live_speak: prefs.live_speak,
        live_webrtc: prefs.live_webrtc,
        live_provider: rt.live_provider.clone(),
        webrtc_bridge_port: rt.webrtc_bridge_port,
        webrtc_bridge_token: rt.webrtc_bridge_token.clone(),
        webrtc_rtt_ms: rt.webrtc_rtt_ms,
        live_user_text: rt.live_user_text.clone(),
        live_agent_text: rt.live_agent_text.clone(),
        live_user_speaking: rt.live_user_speaking,
        live_agent_speaking: rt.live_agent_speaking,
        thinking_mode: prefs.thinking_mode.clone(),
        mic_level: rt.mic_level,
        brain_provider: prefs.provider.clone(),
        brain_decider: prefs.decider.clone(),
        brain_stt: prefs.stt.clone(),
        stt_language: prefs.language.clone(),
        has_openrouter_key: prefs.has_openrouter,
        has_gemini_key: prefs.has_gemini,
        user_name: prefs.user_name.clone(),
        user_age: prefs.user_age,
        user_role: prefs.user_role.clone(),
        onboarding_v2_done: prefs.onboarding_v2_done,
        onboarding_needed: !prefs.onboarding_v2_done || prefs.user_name.trim().is_empty() || prefs.user_age.is_none(),
        ui_theme: prefs.ui_theme.clone(),
        ui_sounds: prefs.ui_sounds,
        ui_widgets: prefs.ui_widgets,
        ui_motion: prefs.ui_motion.clone(),
        pinned_prompts: prefs.pinned_prompts.clone(),
        sys_cpu_pct: SystemPulse::global_sample().0,
        sys_ram_pct: SystemPulse::global_sample().1,
        sys_ram_used_gb: SystemPulse::global_sample().2,
        sys_ram_total_gb: SystemPulse::global_sample().3,
        spotlight_seq: rt.spotlight_seq,
        attached_file: rt.attached_file.clone(),
        colab_url: prefs.colab_url.clone(),
        colab_model: prefs.colab_model.clone(),
        colab_use_grounder: prefs.colab_use_grounder,
        colab_use_live: prefs.colab_use_live,
        colab_has_token: !prefs.colab_token.is_empty(),
        colab_switching: rt.colab_switching.clone(),
        fallback_summary: if prefs.provider.starts_with("smart:") {
            "Dual-Brain: Helium + 3.5 Flash (1.5s) · DeepSeek shield".into()
        } else if (prefs.provider.starts_with("gemini:")
            || prefs.provider.starts_with("gemini-computer-use:"))
            && prefs.has_openrouter
        {
            "Auto-fallback → DeepSeek V4.1 ready (503/429 shield)".into()
        } else {
            match (prefs.has_openrouter, prefs.has_gemini) {
                (true, true) => "Auto-fallback → DeepSeek + Gemini Live ready".into(),
                (true, false) => "Auto-fallback → DeepSeek ready".into(),
                (false, true) => "Auto-fallback → Gemini Helium + Live ready".into(),
                (false, false) => "No cloud fallback key detected".into(),
            }
        },
        memory_text: prefs.memory_text.clone(),
        answer_text: rt.answer_text.clone(),
        error_note: rt.error_note.clone(),
        pending_confirm,
        active_task,
        recent_tasks: rt.recent.clone(),
        open_apps,
        saved_skills,
        app_notes,
        profile_facts,
        models,
        decider_options: default_decider_options(),
        stt_options: default_stt_options(),
        mcp_integrations: rt.mcp_integrations.clone(),
        schedules: rt.schedules.clone(),
        bg_jobs: snapshot_bg_jobs(&rt.bg_jobs),
        launch_on_startup: rt.launch_on_startup,
        update_status: rt
            .update_status
            .lock()
            .map(|s| s.clone())
            .unwrap_or_else(|_| UpdateStatusSnapshot::idle(prefs.auto_update_check)),
        theater_preview_b64: rt.theater_preview_b64.clone(),
        theater_preview_app: rt.theater_preview_app.clone(),
        theater_target: rt.theater_target.clone(),
        has_agy_cli: rt.has_agy_cli,
        has_codex_cli: rt.has_codex_cli,
        has_ollama_cli: rt.has_ollama_cli,
        has_openai_key: prefs.has_openai,
        onboarding_reply_seq: rt.onboarding_reply_seq,
        onboarding_reply_json: rt.onboarding_reply_json.clone(),
    };
    let _ = ui_tx.send(WorkerToUi::Snapshot(snap));
}

fn capture_theater_preview_once() -> Option<(String, String, (f64, f64))> {
    let mut cap = crate::win::capture::WinCapture::with_max_edge(None, 760).ok()?;
    cap.refresh();
    let bounds = cap.display_bounds(1)?;
    let my_pid = std::process::id();
    let app_label = probe::windows()
        .into_iter()
        .find_map(|(raw_hwnd, w)| {
            if !w.on_screen {
                return None;
            }
            let pid = probe::pid_of(probe::hwnd(raw_hwnd));
            if pid == 0 || pid == my_pid {
                return None;
            }
            let title_s = probe::title(raw_hwnd);
            let title = title_s.trim();
            let app_s = probe::image_path(pid)
                .and_then(|p| std::path::Path::new(&p).file_stem().map(|s| s.to_string_lossy().into_owned()))
                .unwrap_or_default();
            let app = app_s.trim();
            let app_lc = app.to_ascii_lowercase();
            if matches!(
                app_lc.as_str(),
                "windhawk"
                    | "textinputhost"
                    | "searchhost"
                    | "shellexperiencehost"
                    | "startmenuexperiencehost"
                    | "lockapp"
                    | "widgets"
            ) {
                return None;
            }
            if title.is_empty() && app.is_empty() {
                None
            } else if !title.is_empty() && !app.is_empty() && !title.eq_ignore_ascii_case(app) {
                Some(format!("{app} — {title}"))
            } else {
                Some(if !title.is_empty() { title.to_string() } else { app.to_string() })
            }
        })
        .unwrap_or_else(|| "Windows Desktop".into());
    let plan = CapturePlan {
        region: bounds,
        keep: None,
        windows: None,
    };
    let frame = cap.grab(1, &plan).ok()?;
    Some((encode_base64(&frame.jpeg), app_label, (bounds[2], bounds[3])))
}

fn ui_prefs_path() -> Option<std::path::PathBuf> {
    std::env::var_os("LOCALAPPDATA")
        .filter(|v| !v.is_empty())
        .map(|root| std::path::PathBuf::from(root).join("Freefall").join("ui_prefs.json"))
}

fn persist_worker_prefs(path: Option<&std::path::Path>, prefs: &WorkerPrefs) {
    if let Some(p) = path {
        save_persisted_prefs(
            p,
            &PersistedUiPrefs {
                provider: Some(prefs.provider.clone()),
                decider: Some(prefs.decider.clone()),
                stt: Some(prefs.stt.clone()),
                language: Some(prefs.language.clone()),
                thinking_mode: Some(prefs.thinking_mode.clone()),
                continuous_listen: Some(prefs.continuous_listen),
                wake_word_only: Some(prefs.wake_word_only),
                token_saver: Some(prefs.token_saver),
                live_speak: Some(prefs.live_speak),
                live_webrtc: Some(prefs.live_webrtc),
                mode: Some(prefs.mode.as_str().to_string()),
                confirmations: Some(prefs.confirmations),
                memory_text: Some(prefs.memory_text.clone()),
                colab_url: Some(prefs.colab_url.clone()),
                colab_model: Some(prefs.colab_model.clone()),
                colab_use_grounder: Some(prefs.colab_use_grounder),
                colab_use_live: Some(prefs.colab_use_live),
                user_name: if prefs.user_name.trim().is_empty() {
                    None
                } else {
                    Some(prefs.user_name.clone())
                },
                user_age: prefs.user_age,
                user_role: if prefs.user_role.trim().is_empty() {
                    None
                } else {
                    Some(prefs.user_role.clone())
                },
                onboarding_v2_done: Some(prefs.onboarding_v2_done),
                ui_theme: Some(prefs.ui_theme.clone()),
                ui_sounds: Some(prefs.ui_sounds),
                ui_widgets: Some(prefs.ui_widgets),
                ui_motion: Some(prefs.ui_motion.clone()),
                pinned_prompts: Some(prefs.pinned_prompts.clone()),
                auto_update_check: Some(prefs.auto_update_check),
            },
        );
    }
}

fn collect_env_status(repo: Option<&std::path::Path>) -> (bool, bool) {
    let keys = collect_env_keys(repo);
    (keys.contains("OPENROUTER_API_KEY"), keys.contains("GEMINI_API_KEY"))
}

fn collect_env_keys(repo: Option<&std::path::Path>) -> std::collections::BTreeSet<String> {
    let dotenv = brain::dotenv_env(repo);
    let mut keys = std::collections::BTreeSet::new();
    for (k, v) in dotenv {
        if !v.is_empty() {
            keys.insert(k);
        }
    }
    for (k, v) in std::env::vars() {
        if !v.is_empty() {
            keys.insert(k);
        }
    }
    keys
}

fn upsert_local_env_var(var_name: &str, value: &str) -> bool {
    let clean_val = value.trim();
    if clean_val.len() < 8 || clean_val.contains('\n') || clean_val.contains('\r') {
        return false;
    }
    let Some(local_app) = std::env::var_os("LOCALAPPDATA").filter(|x| !x.is_empty()) else {
        return false;
    };
    let dir = std::path::PathBuf::from(local_app).join("Freefall");
    let _ = std::fs::create_dir_all(&dir);
    let env_path = dir.join(".env");
    let mut lines: Vec<String> = std::fs::read_to_string(&env_path)
        .unwrap_or_default()
        .lines()
        .map(|l| l.trim_start_matches('\u{feff}').to_string())
        .collect();
    let prefix = format!("{var_name}=");
    let mut replaced = false;
    for line in &mut lines {
        if line.trim_start().starts_with(&prefix) {
            *line = format!("{var_name}={clean_val}");
            replaced = true;
        }
    }
    if !replaced {
        lines.push(format!("{var_name}={clean_val}"));
    }
    let body = format!("{}\n", lines.join("\n"));
    let ok = std::fs::write(&env_path, body.as_bytes()).is_ok();
    if ok {
        lock_env_file_acl(&env_path);
    }
    ok
}

fn run_onboarding_turn_py(
    python: &std::path::Path,
    repo: Option<&std::path::Path>,
    payload: &str,
) -> Option<String> {
    use std::io::Write;
    use std::os::windows::process::CommandExt;
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    let mut cmd = std::process::Command::new(python);
    cmd.args(["-m", "freefall.onboarding_chat"])
        .creation_flags(CREATE_NO_WINDOW)
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::null());
    if let Some(r) = repo {
        cmd.current_dir(r);
        let src = r.join("src");
        if src.is_dir() {
            cmd.env("PYTHONPATH", src);
        }
    }
    let mut child = cmd.spawn().ok()?;
    if let Some(mut stdin) = child.stdin.take() {
        let _ = stdin.write_all(payload.as_bytes());
    }
    let out = child.wait_with_output().ok()?;
    if !out.status.success() {
        return None;
    }
    let txt = String::from_utf8(out.stdout).ok()?;
    let trimmed = txt.trim();
    if trimmed.starts_with('{') {
        Some(trimmed.to_string())
    } else {
        None
    }
}

fn lock_env_file_acl(path: &std::path::Path) {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        let Some(user) = std::env::var("USERNAME").ok().filter(|u| !u.trim().is_empty()) else {
            return;
        };
        let grant = format!("{}:(F)", user.trim());
        let _ = std::process::Command::new("icacls")
            .arg(path)
            .args(["/inheritance:r", "/grant:r", &grant])
            .creation_flags(CREATE_NO_WINDOW)
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status();
    }
    #[cfg(not(windows))]
    {
        let _ = path;
    }
}

fn detect_cli(name: &str) -> bool {
    let candidates = [format!("{name}.exe"), format!("{name}.cmd"), name.to_string()];
    if let Some(path_var) = std::env::var_os("PATH") {
        for dir in std::env::split_paths(&path_var) {
            for c in &candidates {
                if dir.join(c).is_file() {
                    return true;
                }
            }
        }
    }
    if let Some(local) = std::env::var_os("LOCALAPPDATA").filter(|x| !x.is_empty()) {
        let local_pb = std::path::PathBuf::from(local);
        match name {
            "agy" => {
                if local_pb.join("Programs").join("Antigravity").join("bin").join("agy.cmd").is_file()
                    || local_pb.join("Programs").join("Antigravity").join("agy.exe").is_file()
                {
                    return true;
                }
                let pkgs = local_pb.join("Microsoft").join("WinGet").join("Packages");
                if let Ok(entries) = std::fs::read_dir(pkgs) {
                    for entry in entries.flatten() {
                        let fname = entry.file_name().to_string_lossy().to_ascii_lowercase();
                        if fname.starts_with("google.antigravitycli") && entry.path().join("agy.exe").is_file() {
                            return true;
                        }
                    }
                }
            }
            "ollama" => {
                if local_pb.join("Programs").join("Ollama").join("ollama.exe").is_file() {
                    return true;
                }
            }
            "codex" => {
                if local_pb.join("Programs").join("codex").join("codex.exe").is_file() {
                    return true;
                }
            }
            _ => {}
        }
    }
    if name == "codex"
        && let Some(appdata) = std::env::var_os("APPDATA").filter(|x| !x.is_empty())
    {
        let p = std::path::PathBuf::from(appdata).join("npm").join("codex.cmd");
        if p.is_file() {
            return true;
        }
    }
    false
}

fn mcp_servers_path() -> Option<std::path::PathBuf> {
    std::env::var_os("LOCALAPPDATA")
        .filter(|v| !v.is_empty())
        .map(|root| std::path::PathBuf::from(root).join("Freefall").join("mcp_servers.json"))
}

fn schedules_path() -> Option<std::path::PathBuf> {
    std::env::var_os("LOCALAPPDATA")
        .filter(|v| !v.is_empty())
        .map(|root| std::path::PathBuf::from(root).join("Freefall").join("schedules.json"))
}

fn update_state_path() -> Option<std::path::PathBuf> {
    std::env::var_os("LOCALAPPDATA")
        .filter(|v| !v.is_empty())
        .map(|root| std::path::PathBuf::from(root).join("Freefall").join("update_state.json"))
}

fn updates_dir() -> Option<std::path::PathBuf> {
    std::env::var_os("LOCALAPPDATA")
        .filter(|v| !v.is_empty())
        .map(|root| std::path::PathBuf::from(root).join("Freefall").join("updates"))
}

#[allow(clippy::too_many_arguments)]
fn spawn_update_task(
    python: std::path::PathBuf,
    repo: Option<std::path::PathBuf>,
    action: &'static str,
    force: bool,
    auto_check: bool,
    slot: Arc<Mutex<UpdateStatusSnapshot>>,
    in_flight: Arc<AtomicBool>,
    dirty: Arc<AtomicBool>,
    ui_tx: Sender<WorkerToUi>,
) {
    if in_flight
        .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
        .is_err()
    {
        return;
    }
    if let Ok(mut st) = slot.lock() {
        st.status = if action == "download" {
            "downloading".into()
        } else {
            "checking".into()
        };
        st.message = if action == "download" {
            "Downloading & verifying signed update...".into()
        } else {
            "Checking for signed updates...".into()
        };
        st.auto_check = auto_check;
    }
    dirty.store(true, Ordering::Release);

    let _ = std::thread::Builder::new()
        .name("freefall-updater".into())
        .spawn(move || {
            use std::os::windows::process::CommandExt;
            const CREATE_NO_WINDOW: u32 = 0x0800_0000;
            let mut cmd = std::process::Command::new(&python);
            cmd.args(["-I", "-B", "-m", "freefall.updater_daemon", action, "--json", "--current", DESKTOP_APP_VERSION]);
            if force && action == "check" {
                cmd.arg("--force");
            }
            if let Some(r) = repo.as_deref() {
                cmd.current_dir(r);
            }
            cmd.creation_flags(CREATE_NO_WINDOW);

            let mut cached = false;
            let next_snap = match cmd.output() {
                Ok(out) => {
                    let stdout = String::from_utf8_lossy(&out.stdout);
                    let line = stdout.lines().rev().find(|l| !l.trim().is_empty()).unwrap_or("");
                    if let Ok(val) = serde_json::from_str::<serde_json::Value>(line) {
                        cached = val.get("cached").and_then(|v| v.as_bool()).unwrap_or(false);
                        let s = |k: &str, d: &str| val.get(k).and_then(|v| v.as_str()).unwrap_or(d).to_string();
                        UpdateStatusSnapshot {
                            current_version: s("current_version", DESKTOP_APP_VERSION),
                            status: s("status", if out.status.success() { "up_to_date" } else { "error" }),
                            latest_version: s("latest_version", ""),
                            message: s("message", "Up to date"),
                            notes_url: s("notes_url", ""),
                            downloaded_path: s("downloaded_path", ""),
                            auto_check,
                            last_checked_label: "Just now".into(),
                        }
                    } else {
                        UpdateStatusSnapshot {
                            current_version: DESKTOP_APP_VERSION.into(),
                            status: "error".into(),
                            latest_version: String::new(),
                            message: "Could not read updater response.".into(),
                            notes_url: String::new(),
                            downloaded_path: String::new(),
                            auto_check,
                            last_checked_label: "Just now".into(),
                        }
                    }
                }
                Err(e) => UpdateStatusSnapshot {
                    current_version: DESKTOP_APP_VERSION.into(),
                    status: "error".into(),
                    latest_version: String::new(),
                    message: format!("Updater launch error: {e}"),
                    notes_url: String::new(),
                    downloaded_path: String::new(),
                    auto_check,
                    last_checked_label: "Just now".into(),
                },
            };

            if !cached && (next_snap.status == "available" || next_snap.status == "ready") {
                let _ = ui_tx.send(WorkerToUi::Notify {
                    title: if next_snap.status == "ready" {
                        format!("Cosmic {} Ready to Install", next_snap.latest_version)
                    } else {
                        format!("Cosmic {} Available", next_snap.latest_version)
                    },
                    body: next_snap.message.clone(),
                });
            }
            if let Ok(mut st) = slot.lock() {
                *st = next_snap;
            }
            in_flight.store(false, Ordering::Release);
            dirty.store(true, Ordering::Release);
        });
}

fn user_documents_dir() -> String {
    std::env::var_os("USERPROFILE")
        .or_else(|| std::env::var_os("HOME"))
        .map(|h| std::path::PathBuf::from(h).join("Documents").to_string_lossy().to_string())
        .unwrap_or_else(|| "Documents".into())
}

fn has_running_bg_jobs(slot: &Arc<Mutex<Vec<BgJobSlot>>>) -> bool {
    slot.lock()
        .map(|list| list.iter().any(|s| s.item.status == "running"))
        .unwrap_or(false)
}

fn snapshot_bg_jobs(slot: &Arc<Mutex<Vec<BgJobSlot>>>) -> Vec<BgJobItem> {
    let Ok(list) = slot.lock() else {
        return Vec::new();
    };
    list.iter()
        .rev()
        .map(|s| {
            let mut copy = s.item.clone();
            if copy.status == "running" {
                copy.elapsed_s = s.started.elapsed().as_secs();
            }
            copy
        })
        .collect()
}

fn kill_process_tree(pid: u32) {
    use std::os::windows::process::CommandExt;
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    let _ = std::process::Command::new("taskkill")
        .args(["/PID", &pid.to_string(), "/T", "/F"])
        .creation_flags(CREATE_NO_WINDOW)
        .status();
}

#[allow(clippy::too_many_arguments)]
fn spawn_bg_job(
    python: std::path::PathBuf,
    repo: Option<std::path::PathBuf>,
    label: String,
    spec: String,
    schedule_id: Option<String>,
    bg_jobs_slot: Arc<Mutex<Vec<BgJobSlot>>>,
    sched_path: Option<std::path::PathBuf>,
    ui_tx: Sender<WorkerToUi>,
    bg_dirty: Arc<AtomicBool>,
) -> Result<(), String> {
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let job_id = format!("bg{:06x}", (nanos & 0xFF_FFFF) as u32);
    let cancelled = Arc::new(AtomicBool::new(false));
    {
        let mut list = bg_jobs_slot.lock().map_err(|_| "bg job lock failed".to_string())?;
        let active = list.iter().filter(|s| s.item.status == "running").count();
        if active >= MAX_BG_JOBS {
            return Err(format!("Maximum {MAX_BG_JOBS} parallel background jobs are already running."));
        }
        list.push(BgJobSlot {
            item: BgJobItem {
                id: job_id.clone(),
                label: label.clone(),
                status: "running".into(),
                summary: "Running in background...".into(),
                elapsed_s: 0,
            },
            started: Instant::now(),
            child_pid: None,
            cancelled: cancelled.clone(),
        });
        while list.len() > MAX_BG_HISTORY {
            if let Some(pos) = list.iter().position(|s| s.item.status != "running") {
                list.remove(pos);
            } else {
                break;
            }
        }
    }
    bg_dirty.store(true, Ordering::Release);

    let thread_id = job_id.clone();
    std::thread::Builder::new()
        .name(format!("freefall-bg-{thread_id}"))
        .spawn(move || {
            use std::os::windows::process::CommandExt;
            const CREATE_NO_WINDOW: u32 = 0x0800_0000;
            let mut cmd = std::process::Command::new(&python);
            cmd.args(["-I", "-B", "-m", "freefall.bg_jobs", "--run-spec", &spec]);
            cmd.stdout(std::process::Stdio::piped());
            cmd.stderr(std::process::Stdio::piped());
            for (k, v) in brain::dotenv_env(repo.as_deref()) {
                cmd.env(k, v);
            }
            if let Some(r) = repo.as_deref() {
                cmd.current_dir(r);
            }
            cmd.creation_flags(CREATE_NO_WINDOW);

            let (ok, summary) = match cmd.spawn() {
                Ok(child) => {
                    let pid = child.id();
                    if let Ok(mut list) = bg_jobs_slot.lock()
                        && let Some(s) = list.iter_mut().find(|s| s.item.id == job_id)
                    {
                        s.child_pid = Some(pid);
                    }
                    match child.wait_with_output() {
                        Ok(out) => {
                            let stdout = String::from_utf8_lossy(&out.stdout);
                            let line = stdout.lines().rev().find(|l| !l.trim().is_empty()).unwrap_or("");
                            if let Ok(val) = serde_json::from_str::<serde_json::Value>(line) {
                                let is_ok = val.get("ok").and_then(|v| v.as_bool()).unwrap_or(out.status.success());
                                let msg = val
                                    .get("summary")
                                    .and_then(|v| v.as_str())
                                    .unwrap_or(if is_ok { "Done" } else { "Failed" })
                                    .to_string();
                                (is_ok, msg)
                            } else {
                                let fallback = String::from_utf8_lossy(&out.stderr);
                                let msg = if !fallback.trim().is_empty() {
                                    fallback.trim().chars().take(220).collect::<String>()
                                } else {
                                    format!("Exited with status {}", out.status)
                                };
                                (out.status.success(), msg)
                            }
                        }
                        Err(e) => (false, format!("Wait error: {e}")),
                    }
                }
                Err(e) => (false, format!("Launch error: {e}")),
            };

            let was_cancelled = cancelled.load(Ordering::SeqCst);
            let final_status = if was_cancelled {
                "cancelled"
            } else if ok {
                "done"
            } else {
                "error"
            };
            let clean_summary: String = summary.chars().take(320).collect();
            if let Ok(mut list) = bg_jobs_slot.lock()
                && let Some(s) = list.iter_mut().find(|s| s.item.id == job_id)
            {
                s.item.status = final_status.into();
                s.item.summary = if was_cancelled {
                    "Cancelled by user".into()
                } else {
                    clean_summary.clone()
                };
                s.item.elapsed_s = s.started.elapsed().as_secs();
                s.child_pid = None;
            }
            if let (Some(sid), Some(sp)) = (schedule_id.as_deref(), sched_path.as_deref()) {
                let _ = record_schedule_run_file(
                    sp,
                    sid,
                    ok && !was_cancelled,
                    &clean_summary,
                    now_unix_secs(),
                    local_utc_offset_secs(),
                );
            }
            if !was_cancelled {
                let _ = ui_tx.send(WorkerToUi::Notify {
                    title: if ok {
                        format!("Done: {label}")
                    } else {
                        format!("Issue: {label}")
                    },
                    body: clean_summary,
                });
            }
            bg_dirty.store(true, Ordering::Release);
        })
        .map_err(|e| format!("spawn bg job: {e}"))?;
    Ok(())
}

fn app_notes_path() -> Option<std::path::PathBuf> {
    std::env::var_os("USERPROFILE")
        .or_else(|| std::env::var_os("HOME"))
        .filter(|v| !v.is_empty())
        .map(|home| std::path::PathBuf::from(home).join(".freefall").join("app-notes.json"))
}

fn user_profile_path() -> Option<std::path::PathBuf> {
    std::env::var_os("USERPROFILE")
        .or_else(|| std::env::var_os("HOME"))
        .filter(|v| !v.is_empty())
        .map(|home| std::path::PathBuf::from(home).join(".freefall").join("profile.json"))
}

fn run_skills_cli(
    python: &std::path::Path,
    repo: Option<&std::path::Path>,
    args: &[&str],
) -> Option<String> {
    use std::os::windows::process::CommandExt;
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    let mut cmd = std::process::Command::new(python);
    cmd.args(["-m", "freefall.cli", "skills", "--json"]);
    cmd.args(args);
    if let Some(r) = repo {
        cmd.current_dir(r);
    }
    cmd.creation_flags(CREATE_NO_WINDOW);
    let out = cmd.output().ok()?;
    String::from_utf8(out.stdout).ok()
}

fn refresh_skills_async(
    python: std::path::PathBuf,
    repo: Option<std::path::PathBuf>,
    cache: Arc<Mutex<Vec<SavedSkillItem>>>,
) {
    let _ = std::thread::Builder::new()
        .name("freefall-skills-refresh".into())
        .spawn(move || {
            let Some(stdout) = run_skills_cli(&python, repo.as_deref(), &["list"]) else {
                return;
            };
            #[derive(serde::Deserialize)]
            struct SkillsListResp {
                #[serde(default)]
                skills: Vec<SavedSkillItem>,
            }
            if let Ok(parsed) = serde_json::from_str::<SkillsListResp>(&stdout)
                && let Ok(mut guard) = cache.lock()
            {
                *guard = parsed.skills;
            }
        });
}

fn delete_skill_async(
    python: std::path::PathBuf,
    repo: Option<std::path::PathBuf>,
    id: i64,
    cache: Arc<Mutex<Vec<SavedSkillItem>>>,
) {
    if let Ok(mut guard) = cache.lock() {
        guard.retain(|s| s.id != id);
    }
    let _ = std::thread::Builder::new()
        .name("freefall-skills-delete".into())
        .spawn(move || {
            let id_s = id.to_string();
            let _ = run_skills_cli(&python, repo.as_deref(), &["delete", &id_s]);
        });
}

fn run_colab_ctl(
    python: &std::path::Path,
    repo: Option<&std::path::Path>,
    colab_url: &str,
    colab_token: &str,
    args: &[&str],
) -> Option<serde_json::Value> {
    use std::os::windows::process::CommandExt;
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    let mut cmd = std::process::Command::new(python);
    cmd.args(["-I", "-B", "-m", "freefall.colab_ctl"]);
    cmd.args(args);
    cmd.env("FREEFALL_OPENAI_COMPATIBLE_BASE_URL", colab_url);
    if !colab_token.is_empty() {
        cmd.env("OPENAI_COMPATIBLE_API_KEY", colab_token);
    }
    if let Some(r) = repo {
        cmd.current_dir(r);
    }
    cmd.creation_flags(CREATE_NO_WINDOW);
    let out = cmd.output().ok()?;
    let stdout = String::from_utf8(out.stdout).ok()?;
    serde_json::from_str::<serde_json::Value>(stdout.trim()).ok()
}

#[allow(clippy::too_many_arguments)]
fn spawn_colab_switch_thread(
    python: std::path::PathBuf,
    repo: Option<std::path::PathBuf>,
    colab_url: String,
    colab_token: String,
    target_model: String,
    state_slot: Arc<Mutex<Option<String>>>,
    err_slot: Arc<Mutex<Option<String>>>,
    restart_flag: Arc<AtomicBool>,
    shutdown_flag: Arc<AtomicBool>,
) {
    let _ = std::thread::Builder::new()
        .name("freefall-colab-switch".into())
        .spawn(move || {
            let clear = |slot: &Arc<Mutex<Option<String>>>| {
                if let Ok(mut g) = slot.lock() {
                    *g = None;
                }
            };
            let set_err = |msg: String| {
                if let Ok(mut g) = err_slot.lock() {
                    *g = Some(msg);
                }
            };
            let Some(resp) = run_colab_ctl(&python, repo.as_deref(), &colab_url, &colab_token, &["switch", &target_model]) else {
                clear(&state_slot);
                set_err("Could not invoke Colab switch helper.".into());
                return;
            };
            if resp.get("ok").and_then(|v| v.as_bool()) != Some(true) {
                clear(&state_slot);
                let status = resp.get("status").and_then(|v| v.as_i64()).unwrap_or(0);
                let msg = if status == 404 {
                    "Colab gateway needs updated Cell 2 & Cell 3 from colab/freefall_colab_gpu.ipynb for 1-click model switching.".to_string()
                } else {
                    resp.get("error")
                        .and_then(|v| v.as_str())
                        .unwrap_or("Colab model switch failed.")
                        .to_string()
                };
                set_err(msg);
                return;
            }
            if resp.get("already_active").and_then(|v| v.as_bool()) == Some(true) {
                clear(&state_slot);
                restart_flag.store(true, Ordering::Release);
                return;
            }
            for _ in 0..100 {
                if shutdown_flag.load(Ordering::Relaxed) {
                    clear(&state_slot);
                    return;
                }
                std::thread::sleep(Duration::from_secs(3));
                let Some(st) = run_colab_ctl(&python, repo.as_deref(), &colab_url, &colab_token, &["status"]) else {
                    continue;
                };
                if st.get("ok").and_then(|v| v.as_bool()) != Some(true) {
                    clear(&state_slot);
                    set_err(
                        st.get("error")
                            .and_then(|v| v.as_str())
                            .unwrap_or("Lost contact with Colab during model switch.")
                            .to_string(),
                    );
                    return;
                }
                if st.get("switching").and_then(|v| v.as_bool()) == Some(false) {
                    clear(&state_slot);
                    if let Some(err) = st.get("error").and_then(|v| v.as_str()).filter(|e| !e.is_empty()) {
                        set_err(format!("Colab switch error: {err}"));
                    } else {
                        restart_flag.store(true, Ordering::Release);
                    }
                    return;
                }
            }
            clear(&state_slot);
            set_err("Colab model switch timed out after 5 minutes (cloud fallback stays active).".into());
        });
}
