//! Out-of-process Windows UI Automation helper supervised by a Win32 Job Object
//! (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) with a strict 1.5s snapshot timeout.
//!
//! Ported from BUADive's `buadive-uia/src/helper.rs` with zero new dependencies.
//! A hung third-party COM/UIA implementation can never freeze Cosmic's UI,
//! global hotkeys, or `Esc` kill-switch — and closing Cosmic guarantees zero
//! orphaned helper processes.

use std::io::{BufRead, BufReader, Write};
use std::path::Path;
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError};
use std::thread;
use std::time::Duration;

use freefall_client_core::privacy::{AxNode, TargetBinding};
use freefall_client_core::protocol::AxElement;
use serde::{Deserialize, Serialize};

pub const UIA_HELPER_FLAG: &str = "--uia-helper";
pub const UIA_HELPER_TIMEOUT: Duration = Duration::from_millis(1500);

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct HelperTarget {
    pub pid: u32,
    pub start_time: u64,
}

impl From<TargetBinding> for HelperTarget {
    fn from(t: TargetBinding) -> Self {
        Self {
            pid: t.pid,
            start_time: t.start_time,
        }
    }
}

impl From<HelperTarget> for TargetBinding {
    fn from(t: HelperTarget) -> Self {
        Self {
            pid: t.pid,
            start_time: t.start_time,
        }
    }
}

/// Serializable mirror of `AxNode` so `clients/core/src/privacy.rs` stays untouched.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct HelperNode {
    pub role: String,
    pub title: Option<String>,
    pub label: Option<String>,
    pub placeholder: Option<String>,
    pub id: Option<String>,
    pub value: Option<String>,
    pub enabled: bool,
    pub secure: bool,
    pub owner: Option<HelperTarget>,
    pub rect: [i64; 4],
    pub dialog: bool,
    pub children: Vec<HelperNode>,
}

impl From<&AxNode> for HelperNode {
    fn from(n: &AxNode) -> Self {
        Self {
            role: n.role.clone(),
            title: n.title.clone(),
            label: n.label.clone(),
            placeholder: n.placeholder.clone(),
            id: n.id.clone(),
            value: n.value.clone(),
            enabled: n.enabled,
            secure: n.secure,
            owner: n.owner.map(HelperTarget::from),
            rect: n.rect,
            dialog: n.dialog,
            children: n.children.iter().map(HelperNode::from).collect(),
        }
    }
}

impl From<HelperNode> for AxNode {
    fn from(n: HelperNode) -> Self {
        Self {
            role: n.role,
            title: n.title,
            label: n.label,
            placeholder: n.placeholder,
            id: n.id,
            value: n.value,
            enabled: n.enabled,
            secure: n.secure,
            owner: n.owner.map(TargetBinding::from),
            rect: n.rect,
            dialog: n.dialog,
            children: n.children.into_iter().map(AxNode::from).collect(),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
pub enum HelperRequest {
    Ping,
    SnapshotTarget {
        target: HelperTarget,
        region: [f64; 4],
        frame: [u32; 2],
    },
    SnapshotForeground {
        region: [f64; 4],
        frame: [u32; 2],
    },
    Shutdown,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub enum HelperResponse {
    Pong,
    Snapshot { nodes: Vec<HelperNode> },
    Elements { elements: Vec<AxElement>, truncated: bool },
    Error { message: String },
}

#[cfg(windows)]
#[repr(C)]
#[derive(Default)]
struct JobBasicLimitInfo {
    per_process_user_time_limit: i64,
    per_job_user_time_limit: i64,
    limit_flags: u32,
    _pad1: u32,
    minimum_working_set_size: usize,
    maximum_working_set_size: usize,
    active_process_limit: u32,
    _pad2: u32,
    affinity: usize,
    priority_class: u32,
    scheduling_class: u32,
}

#[cfg(windows)]
#[repr(C)]
#[derive(Default)]
struct JobExtendedLimitInfo {
    basic_limit_information: JobBasicLimitInfo,
    io_info: [u64; 6],
    process_memory_limit: usize,
    job_memory_limit: usize,
    peak_process_memory_used: usize,
    peak_job_memory_used: usize,
}

#[cfg(windows)]
#[link(name = "kernel32")]
unsafe extern "system" {
    fn CreateJobObjectW(attrs: *const std::ffi::c_void, name: *const u16) -> isize;
    fn SetInformationJobObject(job: isize, class: u32, info: *const std::ffi::c_void, len: u32) -> i32;
    fn AssignProcessToJobObject(job: isize, process: isize) -> i32;
    fn CloseHandle(handle: isize) -> i32;
}

/// RAII Win32 Job Object configured with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`.
#[cfg(windows)]
pub struct KillOnCloseJob(isize);

#[cfg(windows)]
unsafe impl Send for KillOnCloseJob {}
#[cfg(windows)]
unsafe impl Sync for KillOnCloseJob {}

#[cfg(windows)]
impl KillOnCloseJob {
    pub fn new() -> Result<Self, String> {
        const JOB_OBJECT_EXTENDED_LIMIT_INFORMATION: u32 = 9;
        const JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: u32 = 0x0000_2000;
        // SAFETY: JobExtendedLimitInfo matches Win32 x64 ABI (144 bytes).
        unsafe {
            let h = CreateJobObjectW(std::ptr::null(), std::ptr::null());
            if h == 0 {
                return Err("uia-helper: CreateJobObjectW failed".into());
            }
            let mut info = JobExtendedLimitInfo::default();
            info.basic_limit_information.limit_flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            let ok = SetInformationJobObject(
                h,
                JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                (&info as *const JobExtendedLimitInfo).cast(),
                std::mem::size_of::<JobExtendedLimitInfo>() as u32,
            );
            if ok == 0 {
                let _ = CloseHandle(h);
                return Err("uia-helper: SetInformationJobObject failed".into());
            }
            Ok(Self(h))
        }
    }

    pub fn assign(&self, child: &Child) -> Result<(), String> {
        use std::os::windows::io::AsRawHandle;
        // SAFETY: `self.0` is a live job handle and `child` owns a live process handle.
        let ok = unsafe { AssignProcessToJobObject(self.0, child.as_raw_handle() as isize) };
        if ok == 0 {
            return Err("uia-helper: AssignProcessToJobObject failed".into());
        }
        Ok(())
    }
}

#[cfg(windows)]
impl Drop for KillOnCloseJob {
    fn drop(&mut self) {
        if self.0 != 0 {
            unsafe {
                let _ = CloseHandle(self.0);
            }
            self.0 = 0;
        }
    }
}

/// Parent-side supervisor owning a single isolated `--uia-helper` child process.
pub struct SupervisedUiaHelper {
    #[cfg(windows)]
    _job: KillOnCloseJob,
    child: Child,
    stdin: ChildStdin,
    rx: Receiver<Result<String, String>>,
}

impl SupervisedUiaHelper {
    /// Spawn an arbitrary helper command under the Kill-on-Close Job Object supervisor.
    pub fn spawn_command(mut cmd: Command) -> Result<Self, String> {
        #[cfg(windows)]
        let job = KillOnCloseJob::new()?;
        cmd.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null());
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(CREATE_NO_WINDOW);
        }
        let mut child = cmd
            .spawn()
            .map_err(|e| format!("uia-helper: failed to spawn child: {e}"))?;
        #[cfg(windows)]
        let _ = job.assign(&child);

        let stdin = child.stdin.take().ok_or("uia-helper: missing child stdin")?;
        let stdout = child.stdout.take().ok_or("uia-helper: missing child stdout")?;
        let (tx, rx) = mpsc::channel();
        thread::spawn(move || {
            let mut reader = BufReader::new(stdout);
            let mut line = String::new();
            loop {
                line.clear();
                match reader.read_line(&mut line) {
                    Ok(0) => break,
                    Ok(_) => {
                        if tx.send(Ok(line.clone())).is_err() {
                            break;
                        }
                    }
                    Err(e) => {
                        let _ = tx.send(Err(format!("uia-helper: stdout read error: {e}")));
                        break;
                    }
                }
            }
        });

        Ok(Self {
            #[cfg(windows)]
            _job: job,
            child,
            stdin,
            rx,
        })
    }

    /// Spawn `exe --uia-helper`.
    pub fn spawn(exe: &Path) -> Result<Self, String> {
        let mut cmd = Command::new(exe);
        cmd.arg(UIA_HELPER_FLAG);
        Self::spawn_command(cmd)
    }

    /// Send one request and kill the child immediately if it hangs past `timeout`.
    pub fn request_timeout(&mut self, req: &HelperRequest, timeout: Duration) -> Result<HelperResponse, String> {
        let payload = serde_json::to_string(req).map_err(|e| format!("uia-helper: encode failed: {e}"))?;
        writeln!(self.stdin, "{payload}")
            .and_then(|_| self.stdin.flush())
            .map_err(|e| format!("uia-helper: write failed: {e}"))?;

        match self.rx.recv_timeout(timeout) {
            Ok(Ok(line)) => serde_json::from_str::<HelperResponse>(line.trim())
                .map_err(|e| format!("uia-helper: malformed JSON response: {e}")),
            Ok(Err(e)) => Err(e),
            Err(RecvTimeoutError::Timeout) => {
                let _ = self.child.kill();
                let _ = self.child.wait();
                Err(format!("uia-helper: timed out after {}ms", timeout.as_millis()))
            }
            Err(RecvTimeoutError::Disconnected) => Err("uia-helper: process exited unexpectedly".into()),
        }
    }

    /// Snapshot a target window out-of-process with hard timeout isolation.
    pub fn snapshot_target(
        &mut self,
        target: TargetBinding,
        region: [f64; 4],
        frame: [u32; 2],
        timeout: Duration,
    ) -> Result<Vec<AxNode>, String> {
        let req = HelperRequest::SnapshotTarget {
            target: target.into(),
            region,
            frame,
        };
        match self.request_timeout(&req, timeout)? {
            HelperResponse::Snapshot { nodes } => Ok(nodes.into_iter().map(AxNode::from).collect()),
            HelperResponse::Elements { .. } => Err("uia-helper: unexpected elements response".into()),
            HelperResponse::Error { message } => Err(message),
            HelperResponse::Pong => Err("uia-helper: unexpected pong response".into()),
        }
    }
}

impl Drop for SupervisedUiaHelper {
    fn drop(&mut self) {
        if let Ok(shutdown) = serde_json::to_string(&HelperRequest::Shutdown) {
            let _ = writeln!(self.stdin, "{shutdown}");
            let _ = self.stdin.flush();
        }
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// Entrypoint executed inside `freefall-windows.exe --uia-helper`.
#[cfg(windows)]
pub fn run_uia_helper_stdio() -> i32 {
    use freefall_client_core::backend::Accessibility;

    if let Err(e) = crate::win::init() {
        eprintln!("uia-helper init failed: {e}");
        return 1;
    }
    let mut ax = match crate::win::ax::WinAx::new(false) {
        Ok(ax) => ax,
        Err(e) => {
            eprintln!("uia-helper ax init failed: {e}");
            return 1;
        }
    };
    let stdin = std::io::stdin();
    let mut stdout = std::io::stdout();
    for line in stdin.lock().lines() {
        let Ok(line) = line else { break };
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let resp = match serde_json::from_str::<HelperRequest>(trimmed) {
            Ok(HelperRequest::Ping) => HelperResponse::Pong,
            Ok(HelperRequest::Shutdown) => break,
            Ok(HelperRequest::SnapshotTarget { target, region, frame }) => {
                match ax.tree(target.into(), region, frame) {
                    Ok(nodes) => HelperResponse::Snapshot {
                        nodes: nodes.iter().map(HelperNode::from).collect(),
                    },
                    Err(message) => HelperResponse::Error { message },
                }
            }
            Ok(HelperRequest::SnapshotForeground { region, frame }) => {
                if let Some(fg) = crate::win::probe::foreground_window() {
                    let (pid, _) = crate::win::probe::owner_of(fg);
                    if let Some(start_time) = crate::win::probe::start_time(pid) {
                        let target = TargetBinding { pid, start_time };
                        match ax.tree(target, region, frame) {
                            Ok(nodes) => {
                                let (elements, truncated) =
                                    freefall_client_core::privacy::element_table(&nodes, target, frame);
                                HelperResponse::Elements { elements, truncated }
                            }
                            Err(message) => HelperResponse::Error { message },
                        }
                    } else {
                        HelperResponse::Elements {
                            elements: Vec::new(),
                            truncated: false,
                        }
                    }
                } else {
                    HelperResponse::Elements {
                        elements: Vec::new(),
                        truncated: false,
                    }
                }
            }
            Err(e) => HelperResponse::Error {
                message: format!("invalid helper request: {e}"),
            },
        };
        if let Ok(out) = serde_json::to_string(&resp) {
            let _ = writeln!(stdout, "{out}");
            let _ = stdout.flush();
        }
    }
    0
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Instant;

    #[test]
    fn kill_on_close_job_abi_and_creation() {
        #[cfg(all(windows, target_pointer_width = "64"))]
        assert_eq!(std::mem::size_of::<JobExtendedLimitInfo>(), 144);
        #[cfg(windows)]
        {
            let job = KillOnCloseJob::new().expect("Win32 KillOnCloseJob should initialize");
            drop(job);
        }
    }

    #[test]
    fn helper_protocol_and_axnode_roundtrip() {
        let node = AxNode {
            role: "button".into(),
            title: Some("Save".into()),
            label: Some("Save File".into()),
            placeholder: None,
            id: Some("btn_save".into()),
            value: Some("ok".into()),
            enabled: true,
            secure: false,
            owner: Some(TargetBinding { pid: 42, start_time: 99 }),
            rect: [10, 20, 100, 32],
            dialog: true,
            children: vec![AxNode {
                role: "field".into(),
                title: Some("Secret".into()),
                secure: true,
                ..Default::default()
            }],
        };
        let req = HelperRequest::SnapshotTarget {
            target: TargetBinding { pid: 42, start_time: 99 }.into(),
            region: [0.0, 0.0, 1366.0, 768.0],
            frame: [1366, 768],
        };
        let req_raw = serde_json::to_string(&req).unwrap();
        assert_eq!(serde_json::from_str::<HelperRequest>(&req_raw).unwrap(), req);

        let resp = HelperResponse::Snapshot {
            nodes: vec![HelperNode::from(&node)],
        };
        let resp_raw = serde_json::to_string(&resp).unwrap();
        let HelperResponse::Snapshot { nodes } = serde_json::from_str::<HelperResponse>(&resp_raw).unwrap() else {
            panic!("expected snapshot");
        };
        assert_eq!(AxNode::from(nodes.into_iter().next().unwrap()), node);
    }

    #[cfg(windows)]
    #[test]
    fn supervised_helper_times_out_and_kills_hung_child() {
        let mut cmd = Command::new("cmd.exe");
        cmd.args(["/C", "ping -n 10 127.0.0.1 >nul"]);
        let mut helper = SupervisedUiaHelper::spawn_command(cmd).expect("spawn hanging cmd child");
        let t0 = Instant::now();
        let err = helper
            .request_timeout(&HelperRequest::Ping, Duration::from_millis(120))
            .expect_err("hung child must time out");
        let elapsed = t0.elapsed();
        assert!(err.contains("timed out"), "unexpected error: {err}");
        assert!(elapsed < Duration::from_millis(1500), "timeout did not kill promptly: {elapsed:?}");
        assert!(helper.child.try_wait().unwrap().is_some(), "child process must be terminated");
    }
}
