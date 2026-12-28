//! One client session with the brain: send frames and element tables, run the
//! brain's commands through the mode gate, answer confirmations and queries.
//!
//! Defaults are the safe ones: dry-run mode (plan, post nothing), full-screen
//! capture unless the user picks Private mode, confirmations denied by a
//! client without UI, Esc twice stops everything.

use std::collections::VecDeque;
use std::time::{Duration, Instant};

use serde::Serialize;
use serde_json::{Value, json};

use crate::backend::{AxAction, Backends};
use crate::lines::{self, Button, Line};
use crate::media::{self, MediaKind};
use crate::owner;
use crate::plan::{self, Mapping, PlannedEvent};
use crate::privacy::{self, CaptureScope, FrameGuard, TargetBinding};
use crate::protocol::*;
use crate::safety::{self, ConfirmPolicy, Decision, InputArbiter, UserEvent};
use crate::transport::{Incoming, Transport};

#[derive(Debug, Clone)]
pub struct ClientConfig {
    /// `client` in session.create, e.g. "freefall-windows/0.2".
    pub client_name: String,
    pub mode: Mode,
    pub scope: CaptureScope,
    pub drive_consent: bool,
    pub confirm: ConfirmPolicy,
    /// `platform` in session.create (macos, windows, linux): the brain plans
    /// ctrl shortcuts on Windows and Linux. From the client name by default.
    pub platform: Option<String>,
    /// The token the launcher started the brain with. Set: `start` sends
    /// the owner proof and fails unless the brain proves the same token, so
    /// nothing is captured for a program that only holds the port.
    pub owner_token: Option<String>,
    /// Extra protocol capabilities advertised in `session.create` (e.g. `draw`, `live`).
    pub extra_capabilities: Vec<String>,
    /// When true, `confirm.request` emits `UiEvent::ConfirmRequested` instead of
    /// auto-replying from `confirm`, waiting for `Client::reply_confirm`.
    pub interactive_confirm: bool,
    /// Optional override for `SessionCreate.confirmations` (owner app only).
    /// `None` preserves the brain's default (`true`).
    pub confirmations: Option<bool>,
    /// When true in FullScreen Drive mode, read and send foreground window UIA
    /// elements best-effort (`ax.elements`). Default `false` preserves fail-closed
    /// privacy ("no app is read without a target").
    pub foreground_ax: bool,
}

impl ClientConfig {
    pub fn new(client_name: &str) -> Self {
        ClientConfig {
            client_name: client_name.to_string(),
            mode: Mode::DryRun,
            scope: CaptureScope::FullScreen { display: 1 },
            drive_consent: false,
            confirm: ConfirmPolicy::Deny,
            platform: platform_of(client_name).map(str::to_string),
            owner_token: None,
            extra_capabilities: Vec::new(),
            interactive_confirm: false,
            confirmations: None,
            foreground_ax: false,
        }
    }
}

/// `start` with an owner token, when the brain did not prove it holds it.
pub const NOT_OURS: &str = "brain not verified: the program at the brain's address did not prove it is the brain \
     this launch started, so nothing was sent. Another program may hold the port; close Freefall and start it again";

/// The brain's close reason when it serves only the app that started it
/// (in the brain's server/__init__.py).
const OWNER_ONLY_REASON: &str = "serves only the app that started it";

/// Said instead of a bare close when another Freefall's brain holds the port.
pub const ANOTHER_FREEFALL: &str = "another Freefall is running, and its brain serves only the Freefall that started it, \
     so this run sent nothing. Close that Freefall first (on Windows, the \"Freefall brain\" window on the taskbar), \
     then start Freefall again";

fn closed(reason: Option<String>) -> String {
    match reason {
        Some(r) => format!("brain closed the session: {r}"),
        None => "brain closed the session".into(),
    }
}

/// A session refused because another Freefall started the brain gets the
/// plain words; any other error stays as it is.
fn another_freefall(error: String) -> String {
    if error.contains(OWNER_ONLY_REASON) {
        ANOTHER_FREEFALL.into()
    } else {
        error
    }
}

/// Drains the user's input since the last call (the OS monitor).
pub type UserMonitor = Box<dyn FnMut() -> Vec<UserEvent>>;

/// UI notifications produced by a [`Client`] session for native overlays.
#[derive(Debug, Clone)]
pub enum UiEvent {
    Connected(SessionCreated),
    Label {
        label: String,
        detail: Option<String>,
    },
    Say {
        text: String,
    },
    Task(TaskUpdated),
    Error(ErrorEvent),
    ConfirmRequested(ConfirmRequest),
    Safety(SafetyEvent),
    InkDraw(InkDraw),
    LiveState(LiveState),
    LiveTranscript(LiveTranscript),
    LiveActivity(LiveActivity),
    VoiceOut {
        pcm: Vec<u8>,
    },
    PointerHint {
        x: f64,
        y: f64,
        preview: bool,
        ripple: bool,
    },
    Draw {
        cmd_id: String,
        line: String,
        mapping: Option<Mapping>,
        element: Option<AxElement>,
    },
    CommandStarted {
        cmd_id: String,
        line: String,
    },
    CommandFinished(CommandResult),
    StoppedByUser,
}

/// Sink for [`UiEvent`] notifications; optional so headless clients stay zero-cost.
pub type UiSink = Box<dyn FnMut(UiEvent)>;

const KEEP_FRAMES: usize = 128;
const KEEP_TABLES: usize = 8;

const POINTER_REFUSAL_HINT: &str =
    "Background pointer input refused. Check that the requested point is inside the target window and unobstructed.";
const KEYBOARD_REFUSAL_HINT: &str = "Background keyboard/text input refused. Check that the target window is still open and the intended field is selected.";

struct InputRefusal {
    cmd_id: String,
    hint: &'static str,
}

/// Only attribute refusals when the plan identifies exactly one input family.
fn refusal_hint(events: &[plan::PlannedEvent]) -> Option<&'static str> {
    let (mut pointer, mut keys) = (false, false);
    for e in events {
        match e {
            plan::PlannedEvent::MouseMove { .. }
            | plan::PlannedEvent::MouseDown { .. }
            | plan::PlannedEvent::MouseUp { .. }
            | plan::PlannedEvent::Scroll { .. } => pointer = true,
            plan::PlannedEvent::KeyDown { .. }
            | plan::PlannedEvent::KeyUp { .. }
            | plan::PlannedEvent::Unicode { .. } => keys = true,
            plan::PlannedEvent::Sleep { .. } => {}
        }
    }
    match (pointer, keys) {
        (true, false) => Some(POINTER_REFUSAL_HINT),
        (false, true) => Some(KEYBOARD_REFUSAL_HINT),
        _ => None,
    }
}

pub struct Client<T: Transport> {
    pub cfg: ClientConfig,
    t: T,
    b: Backends,
    started: Instant,
    ids: u64,
    pub session: Option<String>,
    seq: u32,
    frames: VecDeque<(u32, Mapping)>,
    guard: FrameGuard,
    tables: VecDeque<(String, Vec<AxElement>)>,
    last_table: Option<(Vec<AxElement>, [u32; 2])>,
    table_serial: u32,
    arbiter: InputArbiter,
    /// Commands not finished yet, the running one first.
    queue: VecDeque<WireCommand>,
    /// When the `wait` at the front of the queue is over.
    wake: Option<Instant>,
    /// Deadline for a `wait_for` command at the front of the queue.
    wait_for_deadline: Option<Instant>,
    /// Results not sent yet.
    finished: Vec<CommandResult>,
    stopped: bool,
    /// The OS user-input monitor (low-level hooks on Windows), polled between
    /// brain messages and before every command, so takeover and Esc twice
    /// fire while a batch runs.
    monitor: Option<UserMonitor>,
    /// Local-only notes (never sent to the brain or a model).
    pub log: Vec<String>,
    pub said: Vec<String>,
    pub labels: Vec<String>,
    pub results: Vec<CommandResult>,
    /// Local Windows diagnostics, kept separate from the session log and wire results.
    refusals: Vec<InputRefusal>,
    ui: Option<UiSink>,
    audio_seq: u32,
    last_frontmost: Option<TargetBinding>,
}

impl<T: Transport> Client<T> {
    pub fn new(cfg: ClientConfig, t: T, b: Backends) -> Self {
        let guard = FrameGuard::new(&cfg.scope);
        Client {
            cfg,
            t,
            b,
            started: Instant::now(),
            ids: 0,
            session: None,
            seq: 0,
            frames: VecDeque::new(),
            guard,
            tables: VecDeque::new(),
            last_table: None,
            table_serial: 0,
            arbiter: InputArbiter::new(),
            queue: VecDeque::new(),
            wake: None,
            wait_for_deadline: None,
            finished: Vec::new(),
            stopped: false,
            monitor: None,
            log: Vec::new(),
            said: Vec::new(),
            labels: Vec::new(),
            results: Vec::new(),
            refusals: Vec::new(),
            ui: None,
            audio_seq: 0,
            last_frontmost: None,
        }
    }

    pub fn set_ui_sink(&mut self, sink: UiSink) {
        self.ui = Some(sink);
    }

    fn emit_ui(&mut self, event: UiEvent) {
        if let Some(sink) = self.ui.as_mut() {
            sink(event);
        }
    }

    pub fn latest_mapping(&self) -> Option<Mapping> {
        self.frames.back().map(|(_, m)| *m)
    }

    pub fn is_busy(&self) -> bool {
        !self.queue.is_empty() || !self.b.input.held().is_empty()
    }

    pub fn reset_stopped(&mut self) {
        self.stopped = false;
        self.arbiter.kill.reset();
    }

    /// Release OS capture streams when a UI session goes idle.
    pub fn release_capture(&mut self) {
        self.b.capture.close_streams();
    }

    pub fn now(&self) -> f64 {
        self.started.elapsed().as_secs_f64()
    }

    pub fn stopped(&self) -> bool {
        self.stopped
    }

    fn send(&mut self, kind: &str, data: &impl Serialize) -> Result<(), String> {
        self.ids += 1;
        let text = encode(kind, self.session.as_deref(), self.now(), self.ids, data);
        self.t.send_text(text)
    }

    fn binding(&self) -> Option<TargetBinding> {
        self.cfg.scope.binding()
    }

    fn ax_target(&self) -> Option<TargetBinding> {
        self.binding().or_else(|| {
            (self.cfg.foreground_ax && self.cfg.mode == Mode::Drive)
                .then_some(self.last_frontmost)
                .flatten()
        })
    }

    /// Send `session.create` and wait for `session.created`.
    pub fn start(&mut self, timeout: Duration) -> Result<SessionCreated, String> {
        let mut modes = vec![Mode::DryRun];
        if self.cfg.mode != Mode::DryRun {
            modes.push(self.cfg.mode);
        }
        let target_app = match &self.cfg.scope {
            CaptureScope::Private { name, .. } => Some(name.clone()),
            CaptureScope::FullScreen { .. } => None,
        };
        let mut capabilities = vec![CAPABILITIES[0].to_string()];
        if target_app.is_some() || (self.cfg.foreground_ax && self.cfg.mode == Mode::Drive) {
            capabilities.push(CAPABILITIES[1].to_string()); // element tables for bound target or foreground Drive UIA
        }
        for cap in &self.cfg.extra_capabilities {
            if !capabilities.contains(cap) {
                capabilities.push(cap.clone());
            }
        }
        // The brain uses the first display until the frame metadata arrives.
        let mut displays = self.b.capture.displays();
        if self.cfg.platform.as_deref() == Some("windows")
            && let CaptureScope::Private { display, .. } = self.cfg.scope
            && let Some(index) = displays.iter().position(|d| d.id == display)
        {
            displays[..=index].rotate_right(1);
        }
        let mut create = SessionCreate {
            client: self.cfg.client_name.clone(),
            displays,
            modes,
            mode: self.cfg.mode,
            input_backend: if self.cfg.mode.posts_nothing() {
                "dry-run".into()
            } else {
                self.b.input.name().into()
            },
            target_app,
            capabilities,
            drive_consent: (self.cfg.mode == Mode::Drive).then_some(self.cfg.drive_consent),
            confirmations: self.cfg.confirmations,
            platform: self.cfg.platform.clone(),
            owner_nonce: None,
            owner_proof: None,
        };
        let mut expected = None;
        if let Some(token) = &self.cfg.owner_token {
            let nonce = owner::random_hex()?;
            create.owner_proof = Some(owner::proof(token, owner::Role::App, &nonce));
            expected = Some(owner::proof(token, owner::Role::Brain, &nonce));
            create.owner_nonce = Some(nonce);
        }
        self.send(ev::SESSION_CREATE, &create)?;
        let deadline = Instant::now() + timeout;
        let Some(expected) = expected else {
            while Instant::now() < deadline {
                let event = self.pump(deadline - Instant::now()).map_err(another_freefall)?;
                if let Some(BrainEvent::SessionCreated(c)) = event {
                    return Ok(c);
                }
            }
            return Err("no session.created from the brain".into());
        };
        // Until the brain proves the token, nothing it sends is acted on:
        // only session.created is read and every other event is dropped (no
        // command runs, no element table or confirmation reply goes out), as
        // in the Mac app. A brain started with a token closes a session that
        // does not prove it; one that does not answer is no more ours.
        while Instant::now() < deadline {
            let text = match self.t.recv(deadline - Instant::now()) {
                Ok(None) | Ok(Some(Incoming::Binary(_))) => continue,
                Ok(Some(Incoming::Text(t))) => t,
                Ok(Some(Incoming::Closed)) => {
                    let why = closed(self.t.close_reason());
                    return Err(another_freefall(format!("{NOT_OURS} ({why})")));
                }
                Err(e) => return Err(format!("{NOT_OURS} ({e})")),
            };
            let Ok(BrainEvent::SessionCreated(c)) = BrainEvent::parse(&text) else {
                continue;
            };
            if !c.owner_proof.as_deref().is_some_and(|p| owner::matches(p, &expected)) {
                return Err(NOT_OURS.into());
            }
            self.handle(&BrainEvent::SessionCreated(c.clone()))?;
            return Ok(c);
        }
        Err(format!("{NOT_OURS} (no session.created from the brain)"))
    }

    pub fn send_text(&mut self, text: &str) -> Result<(), String> {
        self.send(ev::INPUT_TEXT_APPEND, &json!({ "text": text }))
    }

    pub fn send_text_opts(&mut self, text: &str, replay: bool, spoken: bool) -> Result<(), String> {
        let mut payload = serde_json::Map::new();
        payload.insert("text".into(), json!(text));
        if replay {
            payload.insert("replay".into(), json!(true));
        }
        if spoken {
            payload.insert("spoken".into(), json!(true));
        }
        self.send(ev::INPUT_TEXT_APPEND, &Value::Object(payload))
    }

    /// Encode and send 24 kHz mono PCM16 audio chunks as binary `AudioIn` frames.
    pub fn send_audio_pcm(&mut self, samples: &[i16]) -> Result<(), String> {
        for chunk in samples.chunks(4800) {
            self.audio_seq = self.audio_seq.wrapping_add(1);
            let mut bytes = Vec::with_capacity(chunk.len() * 2);
            for s in chunk {
                bytes.extend_from_slice(&s.to_le_bytes());
            }
            let frame = media::encode(MediaKind::AudioIn, self.now(), self.audio_seq, &bytes);
            self.t.send_binary(frame)?;
        }
        Ok(())
    }

    pub fn send_audio_end(&mut self) -> Result<(), String> {
        self.send(ev::INPUT_AUDIO_END, &json!({}))
    }

    pub fn reply_confirm(&mut self, confirm_id: &str, approved: bool) -> Result<(), String> {
        let decided = approved && !self.stopped;
        self.log.push(format!("confirm {decided:?}: {confirm_id}"));
        self.send(
            ev::CONFIRM_REPLY,
            &ConfirmReply {
                confirm_id: confirm_id.to_string(),
                approved: decided,
            },
        )
    }

    pub fn stop_by_user(&mut self) -> Result<(), String> {
        self.stopped = true;
        self.wake = None;
        self.wait_for_deadline = None;
        self.arbiter.kill.trigger("Stopped by user");
        let released = self.release_input();
        let cmd_ids: Vec<String> = self.queue.drain(..).map(|c| c.cmd_id).collect();
        let at = self.now();
        self.finished.extend(cmd_ids.iter().map(|id| CommandResult {
            cmd_id: id.clone(),
            ok: false,
            at,
            error: Some("bad_command: interrupted by the user".into()),
            observed: None,
        }));
        self.send(
            ev::INPUT_NACK,
            &InputNack {
                scope: NackScope::Escape,
                cmd_ids,
                released,
            },
        )?;
        self.send_results()?;
        self.emit_ui(UiEvent::StoppedByUser);
        Ok(())
    }

    pub fn send_draw_event(&mut self, kind: &str, ids: Option<Vec<String>>, by: &str) -> Result<(), String> {
        self.send(
            ev::DRAW_EVENT,
            &DrawEvent {
                kind: kind.to_string(),
                ids,
                by: Some(by.to_string()),
            },
        )
    }

    pub fn send_live_start(&mut self, provider: Option<&str>, speak: bool) -> Result<(), String> {
        let mut data = serde_json::Map::new();
        if let Some(p) = provider.filter(|p| !p.is_empty()) {
            data.insert("provider".into(), json!(p));
        }
        data.insert("speak".into(), json!(speak));
        self.send(ev::LIVE_START, &Value::Object(data))
    }

    pub fn send_live_stop(&mut self) -> Result<(), String> {
        self.send(ev::LIVE_STOP, &json!({}))
    }

    pub fn set_drive_consent(&mut self, consent: bool) {
        self.cfg.drive_consent = consent;
    }

    pub fn send_memory(&mut self, text: &str) -> Result<(), String> {
        self.send(ev::MEMORY_SET, &json!({ "text": text }))
    }

    /// Capture and send one frame if the scope allows it, then the target's
    /// element table (Private mode). Returns whether a frame was sent.
    pub fn capture_once(&mut self) -> Result<bool, String> {
        if self.stopped || self.guard.tripped().is_some() {
            return Ok(false);
        }
        // Live layout first (#748): bounds, windows and input must agree
        // with the OS right now, not with startup coordinates.
        self.b.capture.refresh();
        let display = self.cfg.scope.display();
        let bounds = self.b.capture.display_bounds(display).ok_or("unknown display")?;
        let windows = self.b.capture.windows();
        let plan = match privacy::plan_capture(&self.cfg.scope, bounds, &windows) {
            Ok(p) => p,
            Err(why) => {
                self.log.push(format!("no frame: {why:?}"));
                return Ok(false);
            }
        };
        // Commands run in this same loop, so every input acknowledged so far
        // was posted before this instant and none during the grab.
        let captured = self.now();
        let frame = self.b.capture.grab(display, &plan)?;
        if !self.guard.allow(frame.owner, self.b.probe.as_ref()) {
            self.log
                .push(format!("capture stopped: {}", self.guard.tripped().unwrap_or("guard")));
            return Ok(false);
        }
        self.seq += 1;
        let seq = self.seq;
        let size = [frame.width, frame.height];
        self.t
            .send_binary(media::encode(MediaKind::ScreenFrame, self.now(), seq, &frame.jpeg))?;
        let private = plan.keep.is_some();
        let meta = FrameMeta {
            seq,
            width: frame.width,
            height: frame.height,
            display,
            scale: frame.width as f64 / plan.region[2],
            changed_rect: self.b.capture.last_changed_rect(),
            region: private.then_some(plan.region),
            windows: plan.windows,
            captured: Some(captured),
        };
        self.send(ev::FRAME_META, &meta)?;
        self.frames.push_back((
            seq,
            Mapping {
                region: plan.region,
                frame: size,
            },
        ));
        while self.frames.len() > KEEP_FRAMES {
            self.frames.pop_front();
        }
        if let Some(target) = self.binding() {
            self.send_table(target, seq, plan.region, size)?;
        } else if let Some(target) = self.ax_target() {
            let _ = self.send_table(target, seq, plan.region, size);
        }
        Ok(true)
    }

    fn send_table(&mut self, target: TargetBinding, seq: u32, region: [f64; 4], size: [u32; 2]) -> Result<(), String> {
        let tree = self.b.ax.tree(target, region, size)?;
        let (elements, truncated) = privacy::element_table(&tree, target, size);
        if self.last_table.as_ref() == Some(&(elements.clone(), size))
            && let Some((table, _)) = self.tables.back()
        {
            let table = table.clone();
            return self.send(
                ev::AX_ELEMENTS,
                &AxElements {
                    table,
                    frame_seq: seq,
                    frame: size,
                    elements: None,
                    truncated: None,
                    unchanged: Some(true),
                },
            );
        }
        self.table_serial += 1;
        let table = format!("t{}", self.table_serial);
        self.tables.push_back((table.clone(), elements.clone()));
        while self.tables.len() > KEEP_TABLES {
            self.tables.pop_front();
        }
        self.last_table = Some((elements.clone(), size));
        self.send(
            ev::AX_ELEMENTS,
            &AxElements {
                table,
                frame_seq: seq,
                frame: size,
                elements: Some(elements),
                truncated: truncated.then_some(true),
                unchanged: None,
            },
        )
    }

    /// Receive and handle at most one text message (draining up to 64 consecutive
    /// binary `VoiceOut` frames without stalling audio), and carry on after a
    /// `wait` that is over. Returns early when a `wait` ends before `timeout`.
    pub fn pump(&mut self, timeout: Duration) -> Result<Option<BrainEvent>, String> {
        let left = |t: Instant| t.saturating_duration_since(Instant::now());
        let first_timeout = self.wake.map_or(timeout, |t| timeout.min(left(t)));
        let mut text = None;
        for idx in 0..64 {
            let wait = if idx == 0 { first_timeout } else { Duration::ZERO };
            match self.t.recv(wait)? {
                None => {
                    if idx == 0 {
                        return self.run_queue().map(|_| None);
                    }
                    return Ok(None);
                }
                Some(Incoming::Binary(bytes)) => {
                    if let Ok((MediaKind::VoiceOut, _ts, _seq, payload)) = media::decode(&bytes)
                        && !payload.is_empty()
                    {
                        self.emit_ui(UiEvent::VoiceOut { pcm: payload.to_vec() });
                    }
                }
                Some(Incoming::Closed) => return Err(closed(self.t.close_reason())),
                Some(Incoming::Text(t)) => {
                    text = Some(t);
                    break;
                }
            }
        }
        let Some(text) = text else {
            return Ok(None);
        };
        let event = BrainEvent::parse(&text)?;
        self.handle(&event)?;
        Ok(Some(event))
    }

    fn handle(&mut self, event: &BrainEvent) -> Result<(), String> {
        match event {
            BrainEvent::SessionCreated(c) => {
                self.session = Some(c.session.clone());
                self.emit_ui(UiEvent::Connected(c.clone()));
            }
            BrainEvent::Label(l) => {
                if matches!(l.label.as_str(), "Paused" | "Listening") {
                    // The task ended. As on macOS, what is left never runs and
                    // nothing stays held; the brain forgets its holds here too.
                    self.queue.clear();
                    self.wake = None;
                    self.wait_for_deadline = None;
                    self.release_input();
                }
                self.labels.push(l.label.clone());
                self.emit_ui(UiEvent::Label {
                    label: l.label.clone(),
                    detail: l.detail.clone(),
                });
            }
            BrainEvent::Say(s) => {
                self.said.push(s.text.clone());
                self.emit_ui(UiEvent::Say { text: s.text.clone() });
            }
            BrainEvent::Error(e) => {
                self.log.push(format!("brain error {}: {}", e.code, e.message));
                self.emit_ui(UiEvent::Error(e.clone()));
            }
            BrainEvent::Commands(c) => {
                self.queue.extend(c.cmds.iter().cloned());
                self.run_queue()?;
            }
            BrainEvent::SafetyStarted(s) => {
                if let Some(target) = s.target
                    && let Some(m) = s
                        .frame_seq
                        .and_then(|seq| self.frames.iter().find(|(id, _)| *id == seq).map(|(_, m)| *m))
                        .or_else(|| self.frames.back().map(|(_, m)| *m))
                    && let Ok((x, y)) = m.to_global(target.x.round() as i64, target.y.round() as i64)
                {
                    self.emit_ui(UiEvent::PointerHint {
                        x,
                        y,
                        preview: true,
                        ripple: false,
                    });
                }
                self.emit_ui(UiEvent::Safety(s.clone()));
            }
            BrainEvent::SafetyFinished(s) => {
                self.emit_ui(UiEvent::Safety(s.clone()));
            }
            BrainEvent::ConfirmRequest(r) => {
                if self.cfg.interactive_confirm && !self.stopped {
                    self.emit_ui(UiEvent::ConfirmRequested(r.clone()));
                } else {
                    let approved = self.cfg.confirm == ConfirmPolicy::Approve && !self.stopped;
                    self.log.push(format!("confirm {:?}: {}", approved, r.summary));
                    self.send(
                        ev::CONFIRM_REPLY,
                        &ConfirmReply {
                            confirm_id: r.confirm_id.clone(),
                            approved,
                        },
                    )?;
                }
            }
            BrainEvent::InkDraw(ink) => self.emit_ui(UiEvent::InkDraw(ink.clone())),
            BrainEvent::LiveState(ls) => self.emit_ui(UiEvent::LiveState(ls.clone())),
            BrainEvent::LiveTranscript(lt) => self.emit_ui(UiEvent::LiveTranscript(lt.clone())),
            BrainEvent::LiveActivity(la) => self.emit_ui(UiEvent::LiveActivity(la.clone())),
            BrainEvent::AxQuery(q) => {
                // Only the bound target's elements (or foreground window in Drive when foreground_ax is enabled).
                let (elements, frame) = match (self.ax_target(), self.frames.back().map(|(_, m)| *m)) {
                    (Some(target), Some(m)) => {
                        let tree = self.b.ax.tree(target, m.region, m.frame)?;
                        (privacy::element_table(&tree, target, m.frame).0, Some(m.frame))
                    }
                    _ => (Vec::new(), None),
                };
                let app = match &self.cfg.scope {
                    CaptureScope::Private { name, .. } => Some(name.clone()),
                    CaptureScope::FullScreen { .. } => None,
                };
                self.send(
                    ev::AX_RESULT,
                    &AxResult {
                        query_id: q.query_id.clone(),
                        app,
                        elements,
                        frame,
                    },
                )?;
            }
            BrainEvent::TaskUpdated(t) => self.emit_ui(UiEvent::Task(t.clone())),
            BrainEvent::Other(_) => {}
        }
        Ok(())
    }

    /// Run queued commands up to a `wait` that is not over, and send their
    /// results. It never sleeps: frames, queries and stop go on meanwhile.
    fn run_queue(&mut self) -> Result<(), String> {
        while let Some(c) = self.queue.front().cloned() {
            // The user moves first: a takeover or Esc twice since the last
            // command NACKs the rest, which then never run.
            if self.poll_user()? != Decision::Ignore {
                break;
            }
            if let Ok(Line::WaitFor { label, ms }) = lines::parse(&c.line)
                && !self.stopped
            {
                let now = Instant::now();
                let deadline = *self.wait_for_deadline.get_or_insert(now + Duration::from_millis(ms));
                let matched = self.live_elements().and_then(|els| find_element_by_label(&els, &label));
                if let Some(el) = matched {
                    self.wait_for_deadline = None;
                    self.wake = None;
                    let at = self.now();
                    let res = CommandResult {
                        cmd_id: c.cmd_id.clone(),
                        ok: true,
                        at,
                        error: None,
                        observed: Some(json!({
                            "via": "wait_for",
                            "matched": {
                                "role": el.role,
                                "title": el.title,
                                "label": el.label,
                                "rect": [el.x, el.y, el.w, el.h],
                            }
                        })),
                    };
                    self.emit_ui(UiEvent::CommandStarted {
                        cmd_id: c.cmd_id.clone(),
                        line: c.line.clone(),
                    });
                    self.emit_ui(UiEvent::CommandFinished(res.clone()));
                    self.finished.push(res);
                    self.queue.pop_front();
                    continue;
                }
                if now < deadline {
                    self.wake = Some((now + Duration::from_millis(150)).min(deadline));
                    break;
                }
                self.wait_for_deadline = None;
                self.wake = None;
                let at = self.now();
                let res = CommandResult {
                    cmd_id: c.cmd_id.clone(),
                    ok: false,
                    at,
                    error: Some(format!("stale_target: wait_for {label:?} timed out")),
                    observed: None,
                };
                self.emit_ui(UiEvent::CommandStarted {
                    cmd_id: c.cmd_id.clone(),
                    line: c.line.clone(),
                });
                self.emit_ui(UiEvent::CommandFinished(res.clone()));
                self.finished.push(res);
                self.queue.pop_front();
                while let Some(rest) = self.queue.pop_front() {
                    let skipped = CommandResult {
                        cmd_id: rest.cmd_id,
                        ok: false,
                        at,
                        error: Some("bad_command: skipped after wait_for timeout".into()),
                        observed: None,
                    };
                    self.emit_ui(UiEvent::CommandFinished(skipped.clone()));
                    self.finished.push(skipped);
                }
                break;
            }
            if let Ok(Line::Wait { ms }) = lines::parse(&c.line)
                && !self.stopped
            {
                let now = Instant::now();
                if now < *self.wake.get_or_insert(now + Duration::from_millis(ms)) {
                    break;
                }
                self.wake = None;
            }
            let result = self.execute(&c);
            self.finished.push(result);
            self.queue.pop_front();
        }
        self.send_results()
    }

    fn send_results(&mut self) -> Result<(), String> {
        if self.finished.is_empty() {
            return Ok(());
        }
        let results = std::mem::take(&mut self.finished);
        self.results.extend(results.iter().cloned());
        self.send(ev::COMMAND_RESULTS, &CommandResults { results })
    }

    fn execute(&mut self, c: &WireCommand) -> CommandResult {
        self.emit_ui(UiEvent::CommandStarted {
            cmd_id: c.cmd_id.clone(),
            line: c.line.clone(),
        });
        let outcome = self.run(c);
        let at = self.now();
        let res = match outcome {
            Ok(observed) => CommandResult {
                cmd_id: c.cmd_id.clone(),
                ok: true,
                at,
                error: None,
                observed: Some(observed),
            },
            Err(error) => CommandResult {
                cmd_id: c.cmd_id.clone(),
                ok: false,
                at,
                error: Some(error),
                observed: None,
            },
        };
        self.emit_ui(UiEvent::CommandFinished(res.clone()));
        res
    }

    fn frame_mapping_for(&self, c: &WireCommand) -> Option<Mapping> {
        c.frame_seq
            .or(c.seq)
            .and_then(|seq| self.frames.iter().find(|(s, _)| *s == seq).map(|(_, m)| *m))
            .or_else(|| self.frames.back().map(|(_, m)| *m))
    }

    fn run(&mut self, c: &WireCommand) -> Result<Value, String> {
        if self.stopped {
            return Err("bad_command: stopped by the user".into());
        }
        let line = lines::parse(&c.line).map_err(|e| format!("bad_command: {e}"))?;
        if let Line::Draw { .. } = &line {
            let mapping = self.frame_mapping_for(c);
            let element = c
                .element
                .as_ref()
                .and_then(|r| {
                    self.tables
                        .iter()
                        .find(|(t, _)| *t == r.table)
                        .and_then(|(_, tbl)| tbl.iter().find(|e| e.n == Some(r.n)).cloned())
                });
            if element.as_ref().is_some_and(|e| e.role == "password") {
                return Err("draw_secure_field".into());
            }
            self.emit_ui(UiEvent::Draw {
                cmd_id: c.cmd_id.clone(),
                line: c.line.clone(),
                mapping,
                element,
            });
            return Ok(json!({ "via": "overlay" }));
        }
        if !line.posts_input() {
            if matches!(&line, Line::NoInput { verb } if verb == "point") {
                let mapping = self.frame_mapping_for(c);
                self.emit_ui(UiEvent::Draw {
                    cmd_id: c.cmd_id.clone(),
                    line: c.line.clone(),
                    mapping,
                    element: None,
                });
            }
            return Ok(json!({ "via": "noop" }));
        }
        let target = self.binding();
        safety::check_mode(self.cfg.mode, c.mode, self.cfg.drive_consent, target.is_some())?;
        if line.is_element() {
            return self.run_element(c, &line);
        }
        if let Line::ClickText { label } = &line {
            return self.run_click_text(label);
        }
        if matches!(&line, Line::Release { key } if key == "all") {
            if self.cfg.mode == Mode::DryRun {
                return Ok(json!({ "via": "dry-run", "planned": ["release all"] }));
            }
            // The brain's own `release all` ends a drag where the pointer is.
            let released = self.release(false);
            return Ok(json!({ "via": "hid-events", "released": released }));
        }
        if let Line::Open { target } = &line {
            return self.open(target);
        }
        let seq = c.frame_seq.or(c.seq).ok_or("no_frame_mapping")?;
        let mapping = self
            .frames
            .iter()
            .find(|(s, _)| *s == seq)
            .map(|(_, m)| *m)
            .ok_or("no_frame_mapping")?;
        if let Some((px, py)) = line.point()
            && let Ok((gx, gy)) = mapping.to_global(px, py)
        {
            self.emit_ui(UiEvent::PointerHint {
                x: gx,
                y: gy,
                preview: false,
                ripple: matches!(line, Line::Click { .. } | Line::Double { .. }),
            });
        }
        let events = plan::plan(&line, &mapping)?;
        if self.cfg.mode == Mode::DryRun {
            let planned: Vec<String> = events.iter().map(ToString::to_string).collect();
            return Ok(json!({ "via": "dry-run", "planned": planned }));
        }
        match self.b.input.post(&events, self.cfg.mode, target) {
            Ok(via) => Ok(json!({ "via": via })),
            Err(e) => {
                // Part of the events may have gone out: let go of anything
                // the agent still holds before reporting the failure.
                let released = self.release_input();
                if !released.is_empty() {
                    self.log.push(format!("released after a failed post: {released:?}"));
                }
                if self.cfg.platform.as_deref() == Some("windows")
                    && self.cfg.mode == Mode::Background
                    && e == "off_target_window"
                    && let Some(hint) = refusal_hint(&events)
                {
                    self.refusals.push(InputRefusal {
                        cmd_id: c.cmd_id.clone(),
                        hint,
                    });
                }
                Err(e)
            }
        }
    }

    /// Let go of every key and button the agent holds (drive mode), as a stop
    /// does: a held mouse button goes back to where it went down first.
    /// Returns the names released; a failure is logged, never fatal.
    pub fn release_input(&mut self) -> Vec<String> {
        self.release(true)
    }

    fn release(&mut self, back: bool) -> Vec<String> {
        if self.cfg.mode.posts_nothing() {
            return Vec::new();
        }
        let res = if back {
            self.b.input.let_go()
        } else {
            self.b.input.release_all()
        };
        match res {
            Ok(names) => names,
            Err(e) => {
                self.log.push(format!("release failed: {e}"));
                Vec::new()
            }
        }
    }

    /// The OS user-input monitor, polled between brain messages and before
    /// every command.
    pub fn set_user_monitor(&mut self, monitor: UserMonitor) {
        self.monitor = Some(monitor);
    }

    /// Feed everything the user did since the last poll to the session.
    /// Returns the strongest decision (KillAll over Interrupt over Ignore).
    pub fn poll_user(&mut self) -> Result<Decision, String> {
        let events = match self.monitor.as_mut() {
            Some(m) => m(),
            None => return Ok(Decision::Ignore),
        };
        let mut strongest = Decision::Ignore;
        for e in events {
            match self.on_user_event(e)? {
                Decision::KillAll => {
                    self.stopped = true;
                    strongest = Decision::KillAll;
                }
                Decision::Interrupt if strongest == Decision::Ignore => strongest = Decision::Interrupt,
                _ => {}
            }
        }
        Ok(strongest)
    }

    /// `open "name"`: no input events. A session with a target app opens only
    /// that app (`Notepad` is `notepad.exe`). Dry-run plans it; acting modes
    /// delegate to [`Input::open`].
    fn open(&mut self, name: &str) -> Result<Value, String> {
        let app = |s: &str| s.trim().to_lowercase().trim_end_matches(".exe").to_string();
        if let CaptureScope::Private { name: target, .. } = &self.cfg.scope
            && app(name) != app(target)
        {
            return Err("off_target_app".into());
        }
        if self.cfg.mode == Mode::DryRun {
            return Ok(json!({ "via": "dry-run", "planned": ["open"] }));
        }
        let target = self.binding();
        self.b.input.open(name, self.cfg.mode, target).map(|via| json!({ "via": via }))
    }

    fn live_elements(&mut self) -> Option<Vec<AxElement>> {
        let target = self.ax_target()?;
        let m = self.frames.back().map(|(_, m)| *m)?;
        let tree = self.b.ax.tree(target, m.region, m.frame).ok()?;
        Some(privacy::element_table(&tree, target, m.frame).0)
    }

    fn run_click_text(&mut self, label: &str) -> Result<Value, String> {
        let target = self.ax_target().ok_or("no_target_app")?;
        let m = self.frames.back().map(|(_, m)| *m).ok_or("no_frame_mapping")?;
        let tree = self.b.ax.tree(target, m.region, m.frame)?;
        let (now, _) = privacy::element_table(&tree, target, m.frame);
        let current = find_element_by_label(&now, label)
            .ok_or_else(|| format!("stale_target: no element matching {label:?}"))?;
        let gx = m.region[0]
            + (current.x as f64 + current.w as f64 * 0.5 + 0.5) * (m.region[2] / m.frame[0] as f64);
        let gy = m.region[1]
            + (current.y as f64 + current.h as f64 * 0.5 + 0.5) * (m.region[3] / m.frame[1] as f64);
        self.emit_ui(UiEvent::PointerHint {
            x: gx,
            y: gy,
            preview: false,
            ripple: true,
        });
        let read_back = json!({ "role": current.role, "title": current.title, "label": current.label });
        if self.cfg.mode == Mode::DryRun {
            return Ok(json!({
                "via": "dry-run",
                "planned": [format!("click_text {label:?}")],
                "element": read_back,
            }));
        }
        if current.role != "ocr" {
            match self.b.ax.act(target, &current, &AxAction::Press) {
                Ok(via) => return Ok(json!({ "via": via, "element": read_back })),
                Err(e) if self.cfg.mode != Mode::Drive => return Err(e),
                Err(_) => {}
            }
        }
        if self.cfg.mode != Mode::Drive {
            return Err("background_focus: ocr target requires Drive mode".into());
        }
        let events = [
            PlannedEvent::MouseMove { x: gx, y: gy },
            PlannedEvent::MouseDown { button: Button::Left },
            PlannedEvent::MouseUp { button: Button::Left },
        ];
        let via = self.b.input.post(&events, self.cfg.mode, self.binding())?;
        Ok(json!({ "via": via, "element": read_back }))
    }

    fn run_element(&mut self, c: &WireCommand, line: &Line) -> Result<Value, String> {
        let target = self.ax_target().ok_or("no_target_app")?;
        let r = c.element.as_ref().ok_or("bad_command: element line without a table")?;
        let n = match line {
            Line::PressElement { n } | Line::TypeElement { n, .. } | Line::FocusElement { n } => *n,
            _ => unreachable!(),
        };
        if n != r.n {
            return Err("bad_command: element id differs from the table reference".into());
        }
        let (_, table) = self.tables.iter().find(|(t, _)| *t == r.table).ok_or("stale_target")?;
        let el = table.iter().find(|e| e.n == Some(n)).cloned().ok_or("stale_target")?;
        // Re-read: the element must still be there with the same role, name and frame.
        let m = self.frames.back().map(|(_, m)| *m).ok_or("no_frame_mapping")?;
        let tree = self.b.ax.tree(target, m.region, m.frame)?;
        let (now, _) = privacy::element_table(&tree, target, m.frame);
        let same = |e: &AxElement| {
            e.role == el.role
                && (
                    e.title.as_ref(),
                    e.label.as_ref(),
                    e.placeholder.as_ref(),
                    e.id.as_ref(),
                ) == (
                    el.title.as_ref(),
                    el.label.as_ref(),
                    el.placeholder.as_ref(),
                    el.id.as_ref(),
                )
                && (e.x - el.x).abs() <= 1
                && (e.y - el.y).abs() <= 1
                && (e.w - el.w).abs() <= 1
                && (e.h - el.h).abs() <= 1
        };
        let current = now.into_iter().find(same).ok_or("stale_target")?;
        let gx = m.region[0]
            + (current.x as f64 + current.w as f64 * 0.5 + 0.5) * (m.region[2] / m.frame[0] as f64);
        let gy = m.region[1]
            + (current.y as f64 + current.h as f64 * 0.5 + 0.5) * (m.region[3] / m.frame[1] as f64);
        self.emit_ui(UiEvent::PointerHint {
            x: gx,
            y: gy,
            preview: false,
            ripple: matches!(line, Line::PressElement { .. }),
        });
        let action = match line {
            Line::PressElement { .. } => AxAction::Press,
            Line::FocusElement { .. } => AxAction::Focus,
            Line::TypeElement { text, .. } => AxAction::Insert(text.clone()),
            _ => unreachable!(),
        };
        if current.enabled == Some(false) && action != AxAction::Focus {
            return Err("element_disabled".into());
        }
        // Background mode must not steal foreground focus (#747): a Focus
        // action (or Press on a text field, which focuses) is refused
        // recoverably so the planner can use coordinates or ask for Drive.
        // Dry-run above already planned it without posting anything.
        if self.cfg.mode == Mode::Background
            && (matches!(action, AxAction::Focus)
                || (matches!(action, AxAction::Press)
                    && matches!(current.role.as_str(), "field" | "combobox" | "document")))
        {
            return Err(
                "background_focus: focusing would steal the foreground in Background mode; use coordinates or Drive mode"
                    .into(),
            );
        }
        let read_back = json!({ "role": current.role, "title": current.title, "label": current.label });
        if self.cfg.mode == Mode::DryRun {
            let verb = match action {
                AxAction::Press => "press",
                AxAction::Focus => "focus",
                AxAction::Insert(_) => "insert",
            };
            return Ok(json!({ "via": "dry-run", "planned": [format!("ax {verb} #{n}")], "element": read_back }));
        }
        if current.role == "ocr"
            && self.cfg.mode == Mode::Drive
            && matches!(action, AxAction::Press | AxAction::Focus)
        {
            let events = [
                PlannedEvent::MouseMove { x: gx, y: gy },
                PlannedEvent::MouseDown { button: Button::Left },
                PlannedEvent::MouseUp { button: Button::Left },
            ];
            let via = self.b.input.post(&events, self.cfg.mode, self.binding())?;
            return Ok(json!({ "via": via, "element": read_back }));
        }
        let via = self.b.ax.act(target, &current, &action)?;
        Ok(json!({ "via": via, "element": read_back }))
    }

    /// Feed one user input event from the OS monitor. Esc twice stops the
    /// session for good; other user input NACKs what is in flight.
    ///
    /// Takeover follows the macOS client: it applies while commands are in
    /// flight or the agent holds a key or button, and not in background or
    /// guide mode (the user keeps working elsewhere there). Esc twice applies
    /// in every mode. Both let go of whatever the agent holds.
    pub fn on_user_event(&mut self, e: UserEvent) -> Result<Decision, String> {
        let interrupts = !matches!(self.cfg.mode, Mode::Background | Mode::Guide);
        let busy = interrupts && (!self.queue.is_empty() || !self.b.input.held().is_empty());
        let d = self.arbiter.observe(e, busy);
        let scope = match d {
            Decision::Ignore => return Ok(d),
            Decision::Interrupt => NackScope::UserInput,
            Decision::KillAll => {
                self.stopped = true;
                self.emit_ui(UiEvent::StoppedByUser);
                NackScope::Escape
            }
        };
        let released = self.release_input();
        self.wake = None;
        self.wait_for_deadline = None;
        let cmd_ids: Vec<String> = self.queue.drain(..).map(|c| c.cmd_id).collect();
        let at = self.now();
        self.finished.extend(cmd_ids.iter().map(|id| CommandResult {
            cmd_id: id.clone(),
            ok: false,
            at,
            error: Some("bad_command: interrupted by the user".into()),
            observed: None,
        }));
        let nack = InputNack {
            scope,
            cmd_ids,
            released,
        };
        self.send(ev::INPUT_NACK, &nack)?;
        self.send_results()?;
        Ok(d)
    }

    /// `client.state` with the pointer and held keys. `frontmost` is the
    /// frontmost app instance; only the target's name is ever sent.
    pub fn send_state(
        &mut self,
        held: Vec<String>,
        pointer: Point,
        frontmost: Option<TargetBinding>,
    ) -> Result<(), String> {
        self.last_frontmost = frontmost;
        let state = ClientState {
            held,
            frontmost_app: privacy::frontmost_for_wire(frontmost, &self.cfg.scope),
            pointer,
            drive_consent: (self.cfg.mode == Mode::Drive).then_some(self.cfg.drive_consent),
        };
        self.send(ev::CLIENT_STATE, &state)
    }

    /// The CLI prints these once at exit, after releasing input.
    pub fn refusal_hints(&self) -> impl Iterator<Item = String> + '_ {
        self.refusals.iter().map(|r| format!("{}: {}", r.cmd_id, r.hint))
    }
}

/// Exit, an error or a panic: never leave a key or button down.
impl<T: Transport> Drop for Client<T> {
    fn drop(&mut self) {
        let _ = self.release_input();
    }
}

/// Find the best enabled, non-password element matching `query`
/// (case-insensitive over title, label, placeholder; exact > prefix > substring;
/// preferring native UIA roles over `"ocr"` on ties).
pub fn find_element_by_label(elements: &[AxElement], query: &str) -> Option<AxElement> {
    let q = query.trim().to_lowercase();
    if q.is_empty() {
        return None;
    }
    let mut best: Option<(u8, u8, &AxElement)> = None;
    for el in elements {
        if el.enabled == Some(false) || el.role == "password" || el.w <= 0 || el.h <= 0 {
            continue;
        }
        let mut rank: Option<u8> = None;
        for cand in [el.title.as_deref(), el.label.as_deref(), el.placeholder.as_deref()] {
            let Some(c) = cand.map(str::trim).filter(|s| !s.is_empty()) else {
                continue;
            };
            let cl = c.to_lowercase();
            let r = if cl == q {
                0
            } else if cl.starts_with(&q) {
                1
            } else if cl.contains(&q) {
                2
            } else {
                continue;
            };
            rank = Some(rank.map_or(r, |prev| prev.min(r)));
        }
        if let Some(r) = rank {
            let ocr_penalty = u8::from(el.role == "ocr");
            let key = (r, ocr_penalty);
            if best.is_none_or(|(br, bp, _)| key < (br, bp)) {
                best = Some((r, ocr_penalty, el));
            }
        }
    }
    best.map(|(_, _, el)| el.clone())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_refusal_hint_needs_one_unambiguous_input_family() {
        use crate::lines::parse;
        use crate::plan::plan;
        let m = Mapping {
            region: [0.0, 0.0, 10.0, 10.0],
            frame: [10, 10],
        };
        let planned = |l: &str| plan(&parse(l).unwrap(), &m).unwrap();
        assert_eq!(refusal_hint(&planned("click 1 1")), Some(POINTER_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned(r#"type "x""#)), Some(KEYBOARD_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned("press a")), Some(KEYBOARD_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned("wait 10")), None, "sleeps only");
        assert_eq!(refusal_hint(&[]), None, "nothing to post");
        let mixed = [planned("click 1 1"), planned("press a")].concat();
        assert_eq!(refusal_hint(&mixed), None, "both families: no guess");
    }

    #[test]
    fn voice_out_binary_frame_emits_ui_event_and_live_start_includes_speak() {
        use std::sync::{Arc, Mutex};
        use crate::fakes::{FakeAccessibility, FakeCapture, FakeInput};
        use crate::transport::Incoming;

        #[derive(Default)]
        struct MockTransport {
            sent: Vec<String>,
            incoming: VecDeque<Incoming>,
        }
        impl Transport for MockTransport {
            fn send_text(&mut self, text: String) -> Result<(), String> {
                self.sent.push(text);
                Ok(())
            }
            fn send_binary(&mut self, _bytes: Vec<u8>) -> Result<(), String> {
                Ok(())
            }
            fn recv(&mut self, _timeout: Duration) -> Result<Option<Incoming>, String> {
                Ok(self.incoming.pop_front())
            }
        }

        let mut transport = MockTransport::default();
        let pcm = vec![1u8, 2, 3, 4];
        transport
            .incoming
            .push_back(Incoming::Binary(media::encode(MediaKind::VoiceOut, 1.0, 7, &pcm)));
        let cfg = ClientConfig::new("freefall-windows/0.2");
        let backends = Backends {
            capture: Box::new(FakeCapture::new()),
            ax: Box::new(FakeAccessibility::default()),
            input: Box::new(FakeInput::default()),
            probe: Box::new(crate::fakes::FakeProbe::default()),
        };
        let mut client = Client::new(cfg, transport, backends);
        let seen = Arc::new(Mutex::new(Vec::<Vec<u8>>::new()));
        let seen_sink = seen.clone();
        client.set_ui_sink(Box::new(move |ev| {
            if let UiEvent::VoiceOut { pcm } = ev {
                seen_sink.lock().unwrap().push(pcm);
            }
        }));
        assert!(client.pump(Duration::from_millis(10)).unwrap().is_none());
        assert_eq!(*seen.lock().unwrap(), vec![pcm]);

        client.send_live_start(None, true).unwrap();
        let msg: Value = serde_json::from_str(&client.t.sent[0]).unwrap();
        assert_eq!(msg["type"], ev::LIVE_START);
        assert_eq!(msg["data"]["speak"], true);
        assert!(msg["data"].get("provider").is_none());
    }

    #[test]
    fn pump_drains_burst_of_voice_out_frames_before_text_event() {
        use std::sync::{Arc, Mutex};
        use crate::fakes::{FakeAccessibility, FakeCapture, FakeInput, FakeProbe};
        use crate::transport::Incoming;

        #[derive(Default)]
        struct BurstTransport {
            incoming: VecDeque<Incoming>,
        }
        impl Transport for BurstTransport {
            fn send_text(&mut self, _text: String) -> Result<(), String> {
                Ok(())
            }
            fn send_binary(&mut self, _bytes: Vec<u8>) -> Result<(), String> {
                Ok(())
            }
            fn recv(&mut self, _timeout: Duration) -> Result<Option<Incoming>, String> {
                Ok(self.incoming.pop_front())
            }
        }

        let mut transport = BurstTransport::default();
        for i in 0..10u32 {
            transport.incoming.push_back(Incoming::Binary(media::encode(
                MediaKind::VoiceOut,
                1.0,
                i,
                &[i as u8; 4],
            )));
        }
        let say_json = encode("say", Some("s1"), 1.0, 99, &json!({ "text": "hi" }));
        transport.incoming.push_back(Incoming::Text(say_json));

        let cfg = ClientConfig::new("freefall-windows/0.2");
        let backends = Backends {
            capture: Box::new(FakeCapture::new()),
            ax: Box::new(FakeAccessibility::default()),
            input: Box::new(FakeInput::default()),
            probe: Box::new(FakeProbe::default()),
        };
        let mut client = Client::new(cfg, transport, backends);
        let chunks = Arc::new(Mutex::new(0usize));
        let chunks_sink = chunks.clone();
        client.set_ui_sink(Box::new(move |ev| {
            if matches!(ev, UiEvent::VoiceOut { .. }) {
                *chunks_sink.lock().unwrap() += 1;
            }
        }));

        let ev = client.pump(Duration::from_millis(10)).unwrap();
        assert_eq!(*chunks.lock().unwrap(), 10);
        assert!(matches!(ev, Some(BrainEvent::Say(ref s)) if s.text == "hi"));
    }
}
