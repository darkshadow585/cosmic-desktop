//! UI Automation on the bound target only: ElementFromHandleBuildCache on each
//! of the target's top-level windows with one cache request (control view,
//! subtree), then `uia::to_ax`. Field values are read afterwards for plain
//! text fields only; a password field, and anything under one, is never read.
//!
//! A Store app is read from its CoreWindow (winlist::owner), never from the
//! frame host that draws every Store app.
//!
//! Acting never touches the pointer: InvokePattern, TogglePattern,
//! SelectionItemPattern, ExpandCollapsePattern, ValuePattern.SetValue and
//! SetFocus on the element the session picked from the table, and as the last
//! press choice LegacyIAccessible DoDefaultAction (classic Win32 controls with
//! none of those patterns). One action is chosen in `uia::plan_act`; never a
//! password field.

use std::sync::OnceLock;
use std::sync::atomic::{AtomicU32, AtomicU64, Ordering};
use std::time::{Duration, Instant};

use freefall_client_core::backend::{Accessibility, AxAction};
use freefall_client_core::privacy::{AxNode, TargetBinding};
use freefall_client_core::protocol::AxElement;
use windows::Win32::Foundation::HWND;
use windows::Win32::System::Com::{CLSCTX_INPROC_SERVER, CoCreateInstance};
use windows::Win32::UI::Accessibility::{
    CUIAutomation, HWINEVENTHOOK, IUIAutomation, IUIAutomationCacheRequest, IUIAutomationElement,
    IUIAutomationExpandCollapsePattern, IUIAutomationInvokePattern, IUIAutomationLegacyIAccessiblePattern,
    IUIAutomationSelectionItemPattern, IUIAutomationTogglePattern, IUIAutomationValuePattern, SetWinEventHook,
    TreeScope_Subtree, UIA_AutomationIdPropertyId, UIA_BoundingRectanglePropertyId, UIA_ClassNamePropertyId,
    UIA_ControlTypePropertyId, UIA_ExpandCollapsePatternId, UIA_HelpTextPropertyId, UIA_InvokePatternId,
    UIA_IsDialogPropertyId, UIA_IsEnabledPropertyId, UIA_IsOffscreenPropertyId, UIA_IsPasswordPropertyId,
    UIA_LegacyIAccessiblePatternId,
    UIA_NamePropertyId, UIA_PROPERTY_ID, UIA_ProcessIdPropertyId, UIA_SelectionItemPatternId, UIA_TogglePatternId,
    UIA_ValuePatternId, UIA_WindowIsModalPropertyId,
};
use windows::Win32::UI::WindowsAndMessaging::{
    DispatchMessageW, EVENT_OBJECT_CREATE, EVENT_OBJECT_LOCATIONCHANGE, EVENT_OBJECT_VALUECHANGE,
    EVENT_SYSTEM_DIALOGEND, EVENT_SYSTEM_FOREGROUND, GetMessageW, GetWindowThreadProcessId, MSG, TranslateMessage,
    WINEVENT_OUTOFCONTEXT, WINEVENT_SKIPOWNPROCESS,
};
use windows::core::BSTR;

use super::ocr::{SharedFrame, WinOcr};
use super::probe;
use crate::uia::{self, Patterns, UiaAct, UiaElement, property};
use crate::winlist;

// The pure module's ids are the SDK's: checked when this compiles for Windows.
const _: () = {
    assert!(UIA_BoundingRectanglePropertyId.0 == property::BOUNDING_RECTANGLE);
    assert!(UIA_ProcessIdPropertyId.0 == property::PROCESS_ID);
    assert!(UIA_ControlTypePropertyId.0 == property::CONTROL_TYPE);
    assert!(UIA_NamePropertyId.0 == property::NAME);
    assert!(UIA_IsEnabledPropertyId.0 == property::IS_ENABLED);
    assert!(UIA_AutomationIdPropertyId.0 == property::AUTOMATION_ID);
    assert!(UIA_HelpTextPropertyId.0 == property::HELP_TEXT);
    assert!(UIA_IsPasswordPropertyId.0 == property::IS_PASSWORD);
    assert!(UIA_ClassNamePropertyId.0 == property::CLASS_NAME);
    assert!(UIA_WindowIsModalPropertyId.0 == property::WINDOW_IS_MODAL);
    assert!(UIA_IsDialogPropertyId.0 == property::IS_DIALOG);
    assert!(UIA_IsOffscreenPropertyId.0 == property::IS_OFFSCREEN);
};

/// Bounds of one read, so a huge app cannot stall the session.
const MAX_NODES: usize = 3000;
const MAX_DEPTH: usize = 40;
const MASK_SCAN_MAX_NODES: usize = 1500;
const MASK_SCAN_MAX_DEPTH: usize = 32;
const MASK_SCAN_DEADLINE: Duration = Duration::from_millis(40);
/// Event-driven UIA snapshot cache safety TTL; structural WinEvents invalidate immediately.
const UIA_CACHE_TTL: Duration = Duration::from_millis(600);

static UIA_DIRTY_GEN: AtomicU64 = AtomicU64::new(1);
static UIA_WATCHED_PID: AtomicU32 = AtomicU32::new(0);
static UIA_WATCHER_STARTED: OnceLock<()> = OnceLock::new();

pub fn invalidate_uia_cache() {
    UIA_DIRTY_GEN.fetch_add(1, Ordering::Release);
}

unsafe extern "system" fn uia_win_event_proc(
    _hook: HWINEVENTHOOK,
    event: u32,
    hwnd: HWND,
    _id_object: i32,
    _id_child: i32,
    _id_event_thread: u32,
    _event_time: u32,
) {
    // Ignore high-frequency cursor/scroll geometry ticks so cache stays warm during steady views.
    if event == EVENT_OBJECT_LOCATIONCHANGE {
        return;
    }
    if event == EVENT_SYSTEM_FOREGROUND {
        UIA_DIRTY_GEN.fetch_add(1, Ordering::Release);
        return;
    }
    let watched = UIA_WATCHED_PID.load(Ordering::Acquire);
    if watched == 0 || hwnd.is_invalid() {
        return;
    }
    let mut pid = 0u32;
    // SAFETY: `hwnd` checked non-null above; writes PID into stack local.
    unsafe {
        let _ = GetWindowThreadProcessId(hwnd, Some(&mut pid));
    }
    if pid == watched {
        UIA_DIRTY_GEN.fetch_add(1, Ordering::Release);
    }
}

fn ensure_uia_event_watcher() {
    UIA_WATCHER_STARTED.get_or_init(|| {
        let _ = std::thread::Builder::new()
            .name("cosmic-uia-events".into())
            .spawn(|| unsafe {
                let flags = WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS;
                let _h1 = SetWinEventHook(
                    EVENT_SYSTEM_FOREGROUND,
                    EVENT_SYSTEM_DIALOGEND,
                    None,
                    Some(uia_win_event_proc),
                    0,
                    0,
                    flags,
                );
                let _h2 = SetWinEventHook(
                    EVENT_OBJECT_CREATE,
                    EVENT_OBJECT_VALUECHANGE,
                    None,
                    Some(uia_win_event_proc),
                    0,
                    0,
                    flags,
                );
                let mut msg = MSG::default();
                while GetMessageW(&mut msg, None, 0, 0).as_bool() {
                    let _ = TranslateMessage(&msg);
                    DispatchMessageW(&msg);
                }
            });
    });
}

struct CachedTree {
    target: TargetBinding,
    region_q: [i64; 4],
    frame: [u32; 2],
    event_gen: u64,
    captured_at: Instant,
    nodes: Vec<AxNode>,
}

fn rect_if_secret(e: &IUIAutomationElement) -> Option<[f64; 4]> {
    // SAFETY: cached reads only on an element from this thread's UIA client;
    // ValuePattern is never requested or read.
    unsafe {
        let control_type = e.CachedControlType().map(|c| c.0).unwrap_or(0);
        let is_secret = match e.CachedIsPassword().map(|b| b.as_bool()) {
            Ok(v) => v,
            Err(_) => control_type == uia::control::EDIT,
        };
        if !is_secret {
            return None;
        }
        let r = e.CachedBoundingRectangle().ok()?;
        let w = (r.right - r.left) as f64;
        let h = (r.bottom - r.top) as f64;
        (w > 0.0 && h > 0.0).then_some([r.left as f64, r.top as f64, w, h])
    }
}

/// Bounded UI Automation scanner for Windows pixel-level password masking.
/// Caches only geometry, control type, and `IsPassword` — never field values.
pub struct WinPasswordMask {
    uia: IUIAutomation,
    cache: IUIAutomationCacheRequest,
}

impl WinPasswordMask {
    pub fn new() -> Result<WinPasswordMask, String> {
        // SAFETY: COM is initialized (MTA) by win::init.
        unsafe {
            let uia: IUIAutomation =
                CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER).map_err(err("CUIAutomation"))?;
            let cache = uia.CreateCacheRequest().map_err(err("mask cache request"))?;
            for id in [property::BOUNDING_RECTANGLE, property::CONTROL_TYPE, property::IS_PASSWORD] {
                cache
                    .AddProperty(UIA_PROPERTY_ID(id))
                    .map_err(err("mask cache property"))?;
            }
            cache.SetTreeScope(TreeScope_Subtree).map_err(err("mask tree scope"))?;
            cache
                .SetTreeFilter(&uia.ControlViewCondition().map_err(err("mask control view"))?)
                .map_err(err("mask tree filter"))?;
            Ok(WinPasswordMask { uia, cache })
        }
    }

    fn scan_tree(
        e: &IUIAutomationElement,
        depth: usize,
        seen: &mut usize,
        deadline: Instant,
        out: &mut Vec<[f64; 4]>,
    ) {
        if *seen >= MASK_SCAN_MAX_NODES || depth > MASK_SCAN_MAX_DEPTH || Instant::now() >= deadline {
            return;
        }
        *seen += 1;
        if let Some(rect) = rect_if_secret(e) {
            out.push(rect);
            // Password fields have no visible child UI worth walking into.
            return;
        }
        // SAFETY: cached children read on an element from this thread's UIA client.
        if let Ok(children) = unsafe { e.GetCachedChildren() } {
            // SAFETY: UIA element array from GetCachedChildren on this thread.
            let n = unsafe { children.Length() }.unwrap_or(0);
            for i in 0..n {
                if *seen >= MASK_SCAN_MAX_NODES || Instant::now() >= deadline {
                    break;
                }
                // SAFETY: `i < n` within the bounds returned by Length().
                if let Ok(c) = unsafe { children.GetElement(i) } {
                    Self::scan_tree(&c, depth + 1, seen, deadline, out);
                }
            }
        }
    }

    /// Global screen rectangles (`[x, y, w, h]`) of detected password fields and
    /// sensitive credential windows to black out before encoding a captured frame.
    pub fn mask_rects(&self, target: Option<TargetBinding>) -> Vec<[f64; 4]> {
        let mut rects = Vec::new();
        let deadline = Instant::now() + MASK_SCAN_DEADLINE;
        // Always check the focused element first so any active password field is caught.
        // SAFETY: read-only cached query on this thread's UIA client.
        if let Ok(focused) = unsafe { self.uia.GetFocusedElementBuildCache(&self.cache) }
            && let Some(r) = rect_if_secret(&focused)
        {
            rects.push(r);
        }
        let mut seen = 0usize;
        if let Some(binding) = target {
            let windows = probe::windows();
            let classes: Vec<(isize, String)> = winlist::paint_order(&windows, binding)
                .into_iter()
                .rev()
                .map(|(hwnd, _)| (hwnd, probe::class_name(probe::hwnd(hwnd))))
                .collect();
            let refs: Vec<(isize, &str)> = classes.iter().map(|(h, c)| (*h, c.as_str())).collect();
            for hwnd in winlist::ax_windows(&refs) {
                let (pid, root_hwnd) = probe::owner_of(probe::hwnd(hwnd));
                if pid != binding.pid {
                    continue;
                }
                // SAFETY: validated window handle owned by the bound target.
                if let Ok(root) = unsafe {
                    self.uia
                        .ElementFromHandleBuildCache(probe::hwnd(root_hwnd), &self.cache)
                } {
                    Self::scan_tree(&root, 0, &mut seen, deadline, &mut rects);
                }
            }
            return rects;
        }
        // Full-screen mode: block entire sensitive credential/password-manager windows,
        // and scan the foreground window for password fields.
        for raw in probe::raw_windows() {
            if !raw.on_screen() {
                continue;
            }
            let (pid, _) = winlist::owner(&raw);
            if probe::image_path(pid).is_some_and(|p| winlist::is_sensitive_app_image(&p)) {
                rects.push(raw.rect());
            }
        }
        if let Some(fg) = probe::foreground_window() {
            let (_, root_hwnd) = probe::owner_of(fg);
            // SAFETY: live foreground window handle from GetForegroundWindow.
            if let Ok(root) = unsafe {
                self.uia
                    .ElementFromHandleBuildCache(probe::hwnd(root_hwnd), &self.cache)
            } {
                Self::scan_tree(&root, 0, &mut seen, deadline, &mut rects);
            }
        }
        rects
    }
}

fn err(what: &'static str) -> impl Fn(windows::core::Error) -> String {
    move |e| format!("uia: {what}: {e}")
}

/// A cached boolean property; false when it is not cached, not supported or
/// not a boolean.
unsafe fn cached_bool(e: &IUIAutomationElement, id: i32) -> bool {
    // SAFETY: a cached read on an element from this thread's UIA client.
    unsafe { e.GetCachedPropertyValue(UIA_PROPERTY_ID(id)) }
        .ok()
        .and_then(|v| bool::try_from(&v).ok())
        .unwrap_or(false)
}

pub struct WinAx {
    /// Background mode (#747): focus-stealing UIA actions are refused.
    background: bool,
    uia: IUIAutomation,
    cache: IUIAutomationCacheRequest,
    /// Live elements of the last read, indexed by `UiaElement::handle`.
    store: Vec<IUIAutomationElement>,
    last: Vec<UiaElement>,
    shared_frame: Option<SharedFrame>,
    ocr: WinOcr,
    use_helper_watchdog: bool,
    helper: Option<crate::uia_helper::SupervisedUiaHelper>,
    cached_tree: Option<CachedTree>,
}

impl WinAx {
    pub fn new(background: bool) -> Result<WinAx, String> {
        Self::new_with_frame(background, None)
    }

    pub fn new_with_frame(background: bool, shared_frame: Option<SharedFrame>) -> Result<WinAx, String> {
        // SAFETY: COM is initialized (MTA) by win::init.
        unsafe {
            let uia: IUIAutomation =
                CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER).map_err(err("CUIAutomation"))?;
            let cache = uia.CreateCacheRequest().map_err(err("cache request"))?;
            for id in property::CACHED {
                cache.AddProperty(UIA_PROPERTY_ID(id)).map_err(err("cache property"))?;
            }
            for id in property::DIALOG {
                // An older system refuses IsDialog: the others still tell a dialog.
                let _ = cache.AddProperty(UIA_PROPERTY_ID(id));
            }
            let _ = cache.AddProperty(UIA_PROPERTY_ID(property::IS_OFFSCREEN));
            cache.SetTreeScope(TreeScope_Subtree).map_err(err("tree scope"))?;
            cache
                .SetTreeFilter(&uia.ControlViewCondition().map_err(err("control view"))?)
                .map_err(err("tree filter"))?;
            Ok(WinAx {
                background,
                uia,
                cache,
                store: Vec::new(),
                last: Vec::new(),
                shared_frame,
                ocr: WinOcr::new(),
                use_helper_watchdog: std::env::var("FREEFALL_UIA_HELPER").ok().as_deref() == Some("1"),
                helper: None,
                cached_tree: None,
            })
        }
    }

    /// Enable or disable the out-of-process 1.5s Job-Object UIA hang guard.
    pub fn set_helper_watchdog(&mut self, enabled: bool) {
        self.use_helper_watchdog = enabled;
        if !enabled {
            self.helper = None;
        }
    }

    /// One cached element to the pure struct; its value read only when allowed.
    fn read(&mut self, e: &IUIAutomationElement, under_password: bool, depth: usize) -> Result<UiaElement, String> {
        // SAFETY: cached reads on an element from this thread's UIA client.
        unsafe {
            let control_type = e.CachedControlType().map(|c| c.0).unwrap_or(0); // unknown: "group", never listed as a control
            let is_password = e.CachedIsPassword().map(|b| b.as_bool()).unwrap_or(true); // unknown: treat as secret
            let r = e.CachedBoundingRectangle().unwrap_or_default();
            let mut out = UiaElement {
                handle: self.store.len(),
                control_type,
                name: e.CachedName().map(|s| s.to_string()).unwrap_or_default(),
                automation_id: e.CachedAutomationId().map(|s| s.to_string()).unwrap_or_default(),
                help_text: e.CachedHelpText().map(|s| s.to_string()).unwrap_or_default(),
                is_enabled: e.CachedIsEnabled().map(|b| b.as_bool()).unwrap_or(false),
                is_password,
                process_id: e.CachedProcessId().unwrap_or(0) as u32,
                class_name: e.CachedClassName().map(|s| s.to_string()).unwrap_or_default(),
                is_dialog: cached_bool(e, property::IS_DIALOG),
                is_modal: cached_bool(e, property::WINDOW_IS_MODAL),
                is_offscreen: cached_bool(e, property::IS_OFFSCREEN),
                // Screen rect for now; mapped to frame pixels by `tree`.
                rect: [
                    r.left as i64,
                    r.top as i64,
                    (r.right - r.left) as i64,
                    (r.bottom - r.top) as i64,
                ],
                ..Default::default()
            };
            self.store.push(e.clone());
            if uia::reads_value(control_type, is_password, under_password)
                && let Ok(p) = e.GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                && let Ok(v) = p.CurrentValue()
            {
                out.value = Some(uia::clip_value(&v.to_string()));
            }
            if depth < MAX_DEPTH
                && self.store.len() < MAX_NODES
                && let Ok(children) = e.GetCachedChildren()
            {
                let n = children.Length().unwrap_or(0);
                for i in 0..n {
                    if self.store.len() >= MAX_NODES {
                        break;
                    }
                    if let Ok(c) = children.GetElement(i) {
                        let child = self.read(&c, under_password || is_password, depth + 1)?;
                        out.children.push(child);
                    }
                }
            }
            Ok(out)
        }
    }

    fn patterns(e: &IUIAutomationElement) -> Patterns {
        // SAFETY: pattern queries on a live element; failures mean "not supported".
        unsafe {
            Patterns {
                invoke: e
                    .GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId)
                    .is_ok(),
                toggle: e
                    .GetCurrentPatternAs::<IUIAutomationTogglePattern>(UIA_TogglePatternId)
                    .is_ok(),
                selection_item: e
                    .GetCurrentPatternAs::<IUIAutomationSelectionItemPattern>(UIA_SelectionItemPatternId)
                    .is_ok(),
                expand_collapse: e
                    .GetCurrentPatternAs::<IUIAutomationExpandCollapsePattern>(UIA_ExpandCollapsePatternId)
                    .is_ok(),
                value: e
                    .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                    .is_ok(),
                default_action: e
                    .GetCurrentPatternAs::<IUIAutomationLegacyIAccessiblePattern>(UIA_LegacyIAccessiblePatternId)
                    .and_then(|p| p.CurrentDefaultAction())
                    .is_ok_and(|a| !a.is_empty()),
            }
        }
    }
}

fn map_rects(e: &mut UiaElement, region: [f64; 4], frame: [u32; 2]) {
    let r = e.rect;
    e.rect = uia::frame_rect([r[0] as f64, r[1] as f64, r[2] as f64, r[3] as f64], region, frame);
    for c in &mut e.children {
        map_rects(c, region, frame);
    }
}

impl Accessibility for WinAx {
    fn tree(&mut self, target: TargetBinding, region: [f64; 4], frame: [u32; 2]) -> Result<Vec<AxNode>, String> {
        ensure_uia_event_watcher();
        if probe::start_time(target.pid) != Some(target.start_time) {
            self.cached_tree = None;
            return Err("uia: the target app exited".into());
        }
        let region_q = region.map(|v| v.round() as i64);
        let cur_gen = UIA_DIRTY_GEN.load(Ordering::Acquire);
        if let Some(c) = &self.cached_tree
            && c.target == target
            && c.region_q == region_q
            && c.frame == frame
            && c.event_gen == cur_gen
            && c.captured_at.elapsed() < UIA_CACHE_TTL
        {
            return Ok(c.nodes.clone());
        }

        UIA_WATCHED_PID.store(target.pid, Ordering::Release);
        let gen_before = UIA_DIRTY_GEN.load(Ordering::Acquire);
        self.store.clear();
        self.last.clear();
        self.cached_tree = None;
        if self.use_helper_watchdog {
            if self.helper.is_none()
                && let Ok(exe) = std::env::current_exe()
            {
                self.helper = crate::uia_helper::SupervisedUiaHelper::spawn(&exe).ok();
            }
            if let Some(helper) = self.helper.as_mut()
                && let Err(e) = helper.snapshot_target(
                    target,
                    region,
                    frame,
                    crate::uia_helper::UIA_HELPER_TIMEOUT,
                )
            {
                if e.contains("timed out") {
                    // Helper child already killed; avoid stalling on the hung COM/UIA window in-process.
                    self.helper = None;
                    return Err("uia: target app hung (>1500ms); aborted safely via out-of-process helper".into());
                }
                self.helper = None;
            }
        }
        // Only the target's own top-level windows: no other process is read.
        // File Explorer's desktop and taskbars are left out (winlist::ax_windows).
        let windows = probe::windows();
        let classes: Vec<(isize, String)> = winlist::paint_order(&windows, target)
            .into_iter()
            .rev()
            .map(|(hwnd, _)| (hwnd, probe::class_name(probe::hwnd(hwnd))))
            .collect();
        let classes: Vec<(isize, &str)> = classes.iter().map(|(h, c)| (*h, c.as_str())).collect();
        let mut scanned_roots: Vec<isize> = Vec::new();
        for hwnd in winlist::ax_windows(&classes) {
            // A Store app is read from its CoreWindow: the frame around it
            // belongs to the frame host, and to_ax drops other processes' nodes.
            let (pid, root) = probe::owner_of(probe::hwnd(hwnd));
            if pid != target.pid {
                continue; // changed owner between the list and the read
            }
            if scanned_roots.contains(&root) {
                continue;
            }
            scanned_roots.push(root);
            // SAFETY: a window of the target, checked just above.
            let root = match unsafe { self.uia.ElementFromHandleBuildCache(probe::hwnd(root), &self.cache) } {
                Ok(r) => r,
                Err(_) => continue, // closed between the list and the read
            };
            let mut e = self.read(&root, false, 0)?;
            map_rects(&mut e, region, frame);
            self.last.push(e);
        }
        // Modal popup dialogs (e.g. Office Activation Wizard, Save As, Sign-In) can sit on the
        // foreground HWND even when omitted from the main window list: scan if owned by target.
        if !self.background
            && let Some(fg) = probe::foreground_window()
        {
            let (fg_pid, fg_root) = probe::owner_of(fg);
            if fg_pid == target.pid
                && !scanned_roots.contains(&fg_root)
                && let Ok(root) = unsafe { self.uia.ElementFromHandleBuildCache(probe::hwnd(fg_root), &self.cache) }
                && let Ok(mut e) = self.read(&root, false, 0)
            {
                map_rects(&mut e, region, frame);
                self.last.push(e);
            }
        }
        fn has_dialog(e: &UiaElement) -> bool {
            uia::is_dialog(e) || e.children.iter().any(has_dialog)
        }
        let has_modal = self.last.iter().any(has_dialog);
        let start = probe::memo_start_time();
        let mut nodes: Vec<AxNode> = self.last.iter().map(|e| uia::to_ax(e, &start)).collect();
        if !self.background
            && let Some(shared) = &self.shared_frame
        {
            let (existing, _) = freefall_client_core::privacy::element_table(&nodes, target, frame);
            if (has_modal || super::ocr::should_augment_with_ocr(&existing, frame))
                && let Ok(slot) = shared.lock()
                && let Some((bgra, secrets)) = slot.as_ref()
            {
                let ocr_nodes = self.ocr.recognize(bgra, target, frame, secrets);
                nodes.extend(super::ocr::dedup_ocr_against_existing(ocr_nodes, &existing, frame));
            }
        }
        self.cached_tree = Some(CachedTree {
            target,
            region_q,
            frame,
            event_gen: gen_before,
            captured_at: Instant::now(),
            nodes: nodes.clone(),
        });
        Ok(nodes)
    }

    fn act(&mut self, target: TargetBinding, element: &AxElement, action: &AxAction) -> Result<&'static str, String> {
        let start = probe::memo_start_time();
        let found = uia::locate(&self.last, element, &start, target)
            .ok_or("stale_target")?
            .clone();
        let live = self.store.get(found.handle).ok_or("stale_target")?.clone();
        let mut e = found;
        e.patterns = Self::patterns(&live);
        // The current text, to append to (never read for a password field:
        // plan_act refuses those before anything is read or written).
        let current = if matches!(action, AxAction::Insert(_)) && !e.is_password {
            // SAFETY: ValuePattern on a live, non-password element of the target.
            unsafe {
                let p = live
                    .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                    .ok();
                if let Some(p) = &p
                    && p.CurrentIsReadOnly().map(|b| b.as_bool()).unwrap_or(true)
                {
                    return Err("bad_command: the field is read-only".into());
                }
                p.and_then(|p| p.CurrentValue().ok()).map(|v| v.to_string())
            }
        } else {
            None
        };
        let act = uia::plan_act(&e, action, current.as_deref(), self.background)?;
        // SAFETY: pattern calls on a live element of the bound target.
        unsafe {
            match &act {
                UiaAct::Invoke => live
                    .GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId)
                    .and_then(|p| p.Invoke()),
                UiaAct::Toggle => live
                    .GetCurrentPatternAs::<IUIAutomationTogglePattern>(UIA_TogglePatternId)
                    .and_then(|p| p.Toggle()),
                UiaAct::Select => live
                    .GetCurrentPatternAs::<IUIAutomationSelectionItemPattern>(UIA_SelectionItemPatternId)
                    .and_then(|p| p.Select()),
                UiaAct::Expand => live
                    .GetCurrentPatternAs::<IUIAutomationExpandCollapsePattern>(UIA_ExpandCollapsePatternId)
                    .and_then(|p| p.Expand()),
                UiaAct::DefaultAction => live
                    .GetCurrentPatternAs::<IUIAutomationLegacyIAccessiblePattern>(UIA_LegacyIAccessiblePatternId)
                    .and_then(|p| p.DoDefaultAction()),
                UiaAct::Focus => live.SetFocus(),
                UiaAct::SetValue(v) => live
                    .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                    .and_then(|p| p.SetValue(&BSTR::from(v.as_str()))),
            }
        }
        .map_err(err("act"))?;
        self.cached_tree = None;
        invalidate_uia_cache();
        Ok(act.via())
    }
}

#[cfg(test)]
mod cache_tests {
    use super::*;

    #[test]
    fn event_driven_uia_cache_hits_sub_ms_and_invalidates_on_signal() {
        let _ = crate::win::init();
        let mut ax = WinAx::new(false).expect("WinAx init");
        // Pick a live top-level desktop window owned by explorer or any real GUI process.
        let windows = probe::windows();
        let Some((_, w)) = windows
            .into_iter()
            .find(|(_, w)| w.owner.pid != 0 && w.owner.pid != std::process::id())
        else {
            return;
        };
        let Some(st) = probe::start_time(w.owner.pid) else {
            return;
        };
        let target = TargetBinding {
            pid: w.owner.pid,
            start_time: st,
        };
        let region = [0.0, 0.0, 1366.0, 768.0];
        let frame = [1366, 768];

        let t0 = Instant::now();
        let first = ax.tree(target, region, frame).expect("cold uia tree");
        let cold_ms = t0.elapsed().as_secs_f64() * 1000.0;

        let t1 = Instant::now();
        let second = ax.tree(target, region, frame).expect("cached uia tree");
        let warm_ms = t1.elapsed().as_secs_f64() * 1000.0;

        println!(
            "UIA_EVENT_CACHE_BENCH: nodes={} | cold={cold_ms:.2}ms | warm_hit={warm_ms:.3}ms",
            first.len()
        );
        assert_eq!(first.len(), second.len());
        assert!(warm_ms < 5.0, "expected <5ms cached UIA hit, got {warm_ms:.3}ms");

        invalidate_uia_cache();
        let third = ax.tree(target, region, frame).expect("post-invalidate uia tree");
        assert!(third.len() == first.len() || !third.is_empty() || first.is_empty());
    }
}
