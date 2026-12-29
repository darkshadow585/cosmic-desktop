//! The bundled brain (public #1213).
//!
//! The MSI puts the client in `bin\` (on PATH) and the brain's Python one
//! folder up, in `brain\python\`. A client started by hand connected to a
//! brain nobody had started and stopped at "connection refused". Now, when
//! nothing listens at `--brain` and the bundled brain is there, the client
//! starts it, waits until it listens, and stops it when the run ends, as the
//! Linux AppImage's AppRun does. If the brain exits first, or never listens,
//! the error carries the brain's own output.
//!
//! OS-neutral: the tests stand a shell script in for the brain's Python.

use std::io::{BufRead, BufReader, Read};
use std::net::{SocketAddr, TcpStream};
#[cfg(windows)]
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

use freefall_client_core::owner::{self, Place};

/// How long a brain may take to listen. Its first start can be slow while
/// Windows scans the files; the Start menu entry waits as long.
pub const START_WAIT: Duration = Duration::from_secs(60);
/// The most brain output lines kept for an error (the last ones).
const KEEP_LINES: usize = 200;

/// The bundled brain's Python for the client at `exe`:
/// `<install>\bin\freefall-windows.exe` -> `<install>\brain\python\python.exe`.
/// None outside an install (a cargo build, a copied binary).
pub fn bundled_python(exe: &Path) -> Option<PathBuf> {
    let python = exe.parent()?.parent()?.join("brain").join("python").join("python.exe");
    python.is_file().then_some(python)
}

/// Resolve a Python interpreter able to run `freefall.cli` from an installed
/// layout or development checkout (searching ancestors of cwd and `exe` for `.venv`).
pub fn resolve_python_and_repo(exe: &Path) -> Option<(PathBuf, Option<PathBuf>)> {
    if let Some(bundled) = bundled_python(exe) {
        return Some((bundled, None));
    }
    let mut bases: Vec<PathBuf> = Vec::new();
    if let Some(dir) = exe.parent() {
        let brain_src = dir.join("brain_src");
        let has_src = brain_src.join("src").join("freefall").is_dir();
        let venv_py = dir.join("brain").join("venv").join("Scripts").join("python.exe");
        if venv_py.is_file() {
            return Some((venv_py, has_src.then_some(brain_src)));
        }
        let embed_py = dir.join("brain").join("python").join("python.exe");
        if embed_py.is_file() {
            return Some((embed_py, has_src.then_some(brain_src)));
        }
        let locator = dir.join("workspace_root.txt");
        if let Ok(raw) = std::fs::read_to_string(&locator) {
            let trimmed = raw.trim().trim_start_matches('\u{feff}');
            if !trimmed.is_empty() {
                let p = PathBuf::from(trimmed);
                if p.is_dir() {
                    bases.push(p);
                }
            }
        }
    }
    if let Ok(cwd) = std::env::current_dir() {
        bases.push(cwd);
    }
    if let Some(dir) = exe.parent() {
        bases.push(dir.to_path_buf());
    }
    if let Some(repo) = std::env::var_os("FREEFALL_REPO").filter(|v| !v.is_empty()) {
        bases.push(PathBuf::from(repo));
    }
    if let Some(manifest) = option_env!("CARGO_MANIFEST_DIR") {
        bases.push(PathBuf::from(manifest));
    }
    for base in bases {
        for anc in base.ancestors() {
            let py = anc.join(".venv").join("Scripts").join("python.exe");
            let pkg = anc.join("src").join("freefall");
            if py.is_file() && pkg.is_dir() {
                return Some((py, Some(anc.to_path_buf())));
            }
        }
    }
    None
}

/// Read `.env` variables from `%LOCALAPPDATA%\Freefall\.env`, `repo`, or current
/// directory if present without overriding already-set process variables.
pub fn dotenv_env(repo: Option<&Path>) -> Vec<(String, String)> {
    let mut candidates = Vec::new();
    if let Some(local_app) = std::env::var_os("LOCALAPPDATA").filter(|v| !v.is_empty()) {
        candidates.push(PathBuf::from(local_app).join("Freefall").join(".env"));
    }
    if let Some(r) = repo {
        candidates.push(r.join(".env"));
    }
    if let Ok(cwd) = std::env::current_dir() {
        candidates.push(cwd.join(".env"));
    }
    let mut out = Vec::new();
    let mut seen = std::collections::BTreeSet::new();
    for path in candidates {
        if let Ok(raw) = std::fs::read_to_string(&path) {
            for (k, v) in crate::ui_state::parse_dotenv(&raw) {
                if !v.is_empty() && std::env::var_os(&k).is_none() && seen.insert(k.clone()) {
                    out.push((k, v));
                }
            }
        }
    }
    out
}

/// Directory for UI brain session logs (`%LOCALAPPDATA%\Freefall\runs`).
pub fn ui_runs_dir() -> Option<PathBuf> {
    std::env::var_os("LOCALAPPDATA")
        .filter(|v| !v.is_empty())
        .map(|root| PathBuf::from(root).join("Freefall").join("runs"))
}

/// Build a hardened `freefall serve` command for the interactive native UI.
#[allow(clippy::too_many_arguments)]
pub fn ui_serve_command(
    python: &Path,
    repo: Option<&Path>,
    addr: SocketAddr,
    token: &str,
    provider: &str,
    decider: &str,
    stt: &str,
    language: &str,
    thinking_mode: &str,
    wake_word: &str,
    token_saver: bool,
    local_only: bool,
    colab_url: &str,
    colab_token: &str,
    colab_grounder: &str,
    fallback_provider: &str,
    fallback_grounder: &str,
    colab_live_provider: &str,
    fallback_live_provider: &str,
) -> Command {
    let mut cmd = command(python, addr, token);
    cmd.args(["--provider", provider, "--decider", decider, "--stt", stt]);
    if matches!(thinking_mode, "fast" | "balanced" | "ultra") {
        cmd.args(["--thinking", thinking_mode]);
    }
    if !wake_word.trim().is_empty() {
        cmd.args(["--wake-word", wake_word.trim()]);
    }
    if token_saver {
        cmd.arg("--token-saver");
    }
    cmd.args(["--vision-last", "--skill-cache", "--cdp-bridge", "--prewarm", "--live-silence-ms", "280"]);
    if let Some(runs_dir) = ui_runs_dir() {
        let _ = std::fs::create_dir_all(&runs_dir);
        cmd.arg("--runs-dir").arg(runs_dir);
    }
    if !language.is_empty() && language != "auto" {
        cmd.args(["--stt-language", language]);
    }
    if local_only {
        cmd.arg("--local-only");
        cmd.env("FREEFALL_LOCAL_ONLY", "1");
    }
    if !colab_url.is_empty() {
        cmd.env("FREEFALL_OPENAI_COMPATIBLE_BASE_URL", colab_url);
    }
    if !colab_token.is_empty() {
        cmd.env("OPENAI_COMPATIBLE_API_KEY", colab_token);
    }
    if !colab_grounder.is_empty() {
        cmd.env("FREEFALL_GROUNDER", colab_grounder);
    }
    if !fallback_provider.is_empty() {
        cmd.env("FREEFALL_FALLBACK_PROVIDER", fallback_provider);
    }
    if !fallback_grounder.is_empty() {
        cmd.env("FREEFALL_FALLBACK_GROUNDER", fallback_grounder);
    }
    if !colab_live_provider.is_empty() {
        cmd.env("FREEFALL_LIVE_PROVIDER", colab_live_provider);
    }
    if !fallback_live_provider.is_empty() {
        cmd.env("FREEFALL_FALLBACK_LIVE_PROVIDER", fallback_live_provider);
    }
    if let Some(r) = repo {
        cmd.current_dir(r);
    }
    for (k, v) in dotenv_env(repo) {
        cmd.env(k, v);
    }
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);
    cmd
}

/// Attach the owner-authenticated loopback WebRTC signaling/events bridge env vars to a brain command.
pub fn attach_webrtc_bridge(cmd: &mut Command, port: u16, token: &str) {
    cmd.env("COSMIC_WEBRTC_PORT", port.to_string())
        .env("COSMIC_WEBRTC_TOKEN", token);
}

/// Pick any free loopback port for UI-owned brain processes.
pub fn free_loopback_port() -> Result<SocketAddr, String> {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").map_err(|e| format!("bind loopback: {e}"))?;
    listener.local_addr().map_err(|e| format!("local addr: {e}"))
}

/// The brain command `freefall-brain.cmd` runs, on `addr`.
/// `token`: the owner token the brain proves to this client.
pub fn command(python: &Path, addr: SocketAddr, token: &str) -> Command {
    let mut cmd = Command::new(python);
    // -I: isolated, so user site-packages, PYTHONPATH and PYTHONUSERBASE
    // cannot load code into the brain (as freefall-brain.cmd).
    cmd.args(["-I", "-B", "-m", "freefall.cli", "serve", "--host"])
        .arg(addr.ip().to_string())
        .arg("--port")
        .arg(addr.port().to_string())
        // The brain keeps the shell's keys (the planner's key lives there),
        // but uses a hosted safety checker or speech-to-text only when the
        // user named one (config file, FREEFALL_DECIDER / _STT): a key
        // in the environment alone never sends anything to its company.
        .arg("--only-named-hosted")
        // The brain exits when its stdin closes: when this client exits,
        // even if it crashes, so no brain outlives the run.
        .env("FREEFALL_EXIT_WITH_APP", "1")
        // A brain given an owner token serves only the app holding it.
        // The brain reads it once and removes it from its environment.
        .env(owner::TOKEN_ENV, token);
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);
    cmd
}

/// Whether something accepts connections at `addr`.
pub fn listening(addr: SocketAddr) -> bool {
    TcpStream::connect_timeout(&addr, Duration::from_millis(300)).is_ok()
}

/// A brain this client started. Dropping it stops the brain.
pub struct StartedBrain {
    child: Child,
    output: Arc<Mutex<Vec<String>>>,
    readers: Vec<JoinHandle<()>>,
    #[cfg(windows)]
    job: Option<JobObject>,
}

#[cfg(windows)]
struct JobObject(isize);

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

#[cfg(windows)]
impl JobObject {
    fn kill_on_close() -> Option<Self> {
        const JOB_OBJECT_EXTENDED_LIMIT_INFORMATION: u32 = 9;
        const JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: u32 = 0x0000_2000;
        // SAFETY: valid JobExtendedLimitInfo layout matching Win32 x64 ABI (144 bytes).
        unsafe {
            let h = CreateJobObjectW(std::ptr::null(), std::ptr::null());
            if h == 0 {
                return None;
            }
            let mut info = JobExtendedLimitInfo::default();
            info.basic_limit_information.limit_flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            let ok = SetInformationJobObject(
                h,
                JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                (&info as *const JobExtendedLimitInfo).cast(),
                size_of::<JobExtendedLimitInfo>() as u32,
            );
            if ok == 0 {
                let _ = CloseHandle(h);
                return None;
            }
            Some(Self(h))
        }
    }

    fn assign(&self, child: &Child) {
        use std::os::windows::io::AsRawHandle;
        unsafe {
            let _ = AssignProcessToJobObject(self.0, child.as_raw_handle() as isize);
        }
    }
}

#[cfg(windows)]
impl Drop for JobObject {
    fn drop(&mut self) {
        if self.0 != 0 {
            unsafe {
                let _ = CloseHandle(self.0);
            }
            self.0 = 0;
        }
    }
}

impl StartedBrain {
    /// Start `cmd` and wait up to `wait` for it to listen at `addr`. The
    /// error says why it did not, with what the brain printed.
    pub fn start(cmd: Command, addr: SocketAddr, wait: Duration) -> Result<Self, String> {
        let never = AtomicBool::new(false);
        Self::start_cancellable(cmd, addr, wait, &never)
    }

    /// Like [`StartedBrain::start`], returning early if `stop_flag` turns true.
    pub fn start_cancellable(
        mut cmd: Command,
        addr: SocketAddr,
        wait: Duration,
        stop_flag: &AtomicBool,
    ) -> Result<Self, String> {
        let mut child = cmd
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .map_err(|e| {
                format!(
                    "cannot start the bundled brain ({}): {e}",
                    cmd.get_program().to_string_lossy()
                )
            })?;
        #[cfg(windows)]
        let job = JobObject::kill_on_close().inspect(|j| j.assign(&child));
        let output = Arc::new(Mutex::new(Vec::new()));
        let mut readers = Vec::new();
        if let Some(out) = child.stdout.take() {
            readers.push(read_lines(out, output.clone()));
        }
        if let Some(err) = child.stderr.take() {
            readers.push(read_lines(err, output.clone()));
        }
        let mut brain = StartedBrain {
            child,
            output,
            readers,
            #[cfg(windows)]
            job,
        };
        let start = Instant::now();
        loop {
            if stop_flag.load(Ordering::Relaxed) {
                brain.stop();
                return Err("cancelled during startup".into());
            }
            if let Ok(Some(status)) = brain.child.try_wait() {
                brain.stop();
                return Err(format!(
                    "the brain exited ({}) before it listened on {addr}.{}",
                    describe(status),
                    brain.printed()
                ));
            }
            if listening(addr) {
                return Ok(brain);
            }
            if start.elapsed() >= wait {
                brain.stop();
                return Err(format!(
                    "the brain did not listen on {addr} within {} s, so it was stopped.{}",
                    wait.as_secs(),
                    brain.printed()
                ));
            }
            std::thread::sleep(Duration::from_millis(120));
        }
    }

    /// The brain's notes so far (missing keys, the checker it fell back to).
    pub fn notes(&self) -> Vec<String> {
        let lines = self.output.lock().unwrap_or_else(|e| e.into_inner());
        lines.iter().filter(|l| l.starts_with("note:")).cloned().collect()
    }

    /// When the brain has exited during the run: why, with its output.
    pub fn exited(&mut self) -> Option<String> {
        let status = self.child.try_wait().ok().flatten()?;
        self.stop();
        Some(format!(
            "the brain exited ({}) during the run.{}",
            describe(status),
            self.printed()
        ))
    }

    /// Stop the brain and release its Job Object without blocking on inherited pipes.
    fn stop(&mut self) {
        drop(self.child.stdin.take());
        let _ = self.child.kill();
        let _ = self.child.wait();
        #[cfg(windows)]
        drop(self.job.take());
        self.readers.clear();
    }

    /// What the brain printed, one `brain:` line each, for an error.
    fn printed(&self) -> String {
        let lines = self.output.lock().unwrap_or_else(|e| e.into_inner());
        if lines.is_empty() {
            return " It printed nothing.".into();
        }
        let mut text = String::from(" Its output:");
        for line in lines.iter() {
            text.push_str("\nbrain: ");
            text.push_str(line);
        }
        text
    }
}

impl Drop for StartedBrain {
    fn drop(&mut self) {
        self.stop();
    }
}

fn read_lines(stream: impl Read + Send + 'static, output: Arc<Mutex<Vec<String>>>) -> JoinHandle<()> {
    std::thread::spawn(move || {
        let mut reader = BufReader::new(stream);
        let mut buf = Vec::new();
        while matches!(reader.read_until(b'\n', &mut buf), Ok(n) if n > 0) {
            let line = String::from_utf8_lossy(&buf).trim_end().to_string();
            buf.clear();
            let mut lines = output.lock().unwrap_or_else(|e| e.into_inner());
            lines.push(line);
            if lines.len() > KEEP_LINES {
                lines.remove(0);
            }
        }
    })
}

fn describe(status: ExitStatus) -> String {
    match status.code() {
        Some(code) => format!("exit code {code}"),
        None => "stopped by a signal".into(),
    }
}

/// The brain a real run talks to.
pub struct Ensured {
    /// The brain this run started; dropping it stops the brain.
    pub started: Option<StartedBrain>,
    /// Where to connect: the asked URL, or the next free port when another
    /// program holds the asked one.
    pub url: String,
    /// The token the brain must prove (None: a brain this run did not start).
    pub owner_token: Option<String>,
}

/// How long one probe of the brain port may take.
const PROBE_WAIT: Duration = Duration::from_secs(1);

/// Before a run. A launcher (the Start menu entry) that started a brain for
/// `url` gave its token in the environment: while something listens there,
/// that brain must prove it. Otherwise,
/// in an install, start the bundled brain with a fresh owner token when
/// nothing listens at `url`, or on the next free port when another program
/// (not a Freefall brain) holds it. A Freefall brain someone else runs is
/// used as it is, unverified. Outside an install nothing is started.
pub fn ensure(url: &str, exe: &Path, wait: Duration) -> Result<Ensured, String> {
    ensure_with(url, exe, wait, owner::from_env(url))
}

/// [`ensure`] with the launcher's token for `url` (None: no launcher).
pub fn ensure_with(url: &str, exe: &Path, wait: Duration, launcher: Option<String>) -> Result<Ensured, String> {
    let unverified = || Ensured {
        started: None,
        url: url.to_string(),
        owner_token: None,
    };
    let addr = freefall_client_core::transport::loopback_addr(url)?;
    // The launcher's brain, while it still listens. If it has gone (its
    // window was closed), start our own below with a fresh token, as when no
    // launcher was involved.
    if let Some(token) = launcher
        && listening(addr)
    {
        return Ok(Ensured {
            owner_token: Some(token),
            ..unverified()
        });
    }
    let Some(python) = bundled_python(exe) else {
        return Ok(unverified());
    };
    match owner::place(addr, &|a| owner::listener(a, PROBE_WAIT))? {
        Place::Use(_) => Ok(unverified()),
        Place::Start { addr, moved } => {
            if let Some(note) = moved {
                eprintln!("{note}");
            }
            eprintln!("Starting the bundled brain on {addr}. It stops when this run ends.");
            let token = owner::random_hex()?;
            let started = StartedBrain::start(command(&python, addr, &token), addr, wait)?;
            Ok(Ensured {
                started: Some(started),
                url: owner::url(addr),
                owner_token: Some(token),
            })
        }
    }
}

/// The hint added to "cannot reach the brain" when this client did not
/// start one (no bundled brain next to it, or a brain that stopped).
pub const START_HINT: &str = "Start the brain first: run freefall-brain.cmd in another terminal and leave it open, \
     or start Freefall from the Start menu. If you pass --brain with another port, give the brain the same port \
     (freefall-brain.cmd --port N).";

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;

    fn free_addr() -> SocketAddr {
        TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap()
    }

    #[test]
    fn the_bundled_python_is_one_folder_above_bin() {
        let root = std::env::temp_dir().join(format!("freefall-brain-layout-{}", std::process::id()));
        let python = root.join("brain").join("python");
        std::fs::create_dir_all(&python).unwrap();
        std::fs::create_dir_all(root.join("bin")).unwrap();
        let exe = root.join("bin").join("freefall-windows.exe");
        assert_eq!(bundled_python(&exe), None, "no python.exe yet");
        std::fs::write(python.join("python.exe"), b"").unwrap();
        assert_eq!(bundled_python(&exe), Some(python.join("python.exe")));
        assert_eq!(bundled_python(Path::new("freefall-windows.exe")), None);
        std::fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    fn the_command_is_freefall_brain_cmd_on_the_clients_port() {
        let addr: SocketAddr = "127.0.0.1:8799".parse().unwrap();
        let cmd = command(Path::new("python.exe"), addr, &"a".repeat(64));
        let args: Vec<_> = cmd.get_args().map(|a| a.to_string_lossy().into_owned()).collect();
        assert_eq!(
            args,
            [
                "-I",
                "-B",
                "-m",
                "freefall.cli",
                "serve",
                "--host",
                "127.0.0.1",
                "--port",
                "8799",
                "--only-named-hosted"
            ]
        );
        let envs: Vec<_> = cmd.get_envs().collect();
        assert!(envs.contains(&("FREEFALL_EXIT_WITH_APP".as_ref(), Some("1".as_ref()))));
        let token = "a".repeat(64);
        assert!(envs.contains(&("FREEFALL_OWNER_TOKEN".as_ref(), Some(token.as_ref()))));
    }

    #[test]
    fn nothing_starts_outside_an_install_or_when_a_brain_listens() {
        let exe = Path::new("freefall-windows.exe");
        let addr = free_addr();
        assert!(
            ensure(&format!("ws://{addr}/v1/session"), exe, START_WAIT)
                .unwrap()
                .started
                .is_none()
        );
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("ws://{}/v1/session", listener.local_addr().unwrap());
        let ensured = ensure(&url, exe, START_WAIT).unwrap();
        assert!(ensured.started.is_none() && ensured.owner_token.is_none());
        assert_eq!(ensured.url, url);
        assert!(ensure("ws://example.com:8765/v1/session", exe, START_WAIT).is_err());
    }

    #[test]
    fn a_launcher_token_is_used_only_while_its_brain_listens() {
        let exe = Path::new("freefall-windows.exe");
        let token = Some("a".repeat(64));
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("ws://{}/v1/session", listener.local_addr().unwrap());
        let ensured = ensure_with(&url, exe, START_WAIT, token.clone()).unwrap();
        assert_eq!(ensured.owner_token, token, "the launcher's brain proves its token");
        // The launcher's brain has gone: the token is not offered to whatever
        // comes next; the run goes on as if no launcher were involved (here
        // outside an install, so nothing starts and nothing is verified).
        // (Port 1: nothing listens there, and no other test can take it.)
        let gone = "ws://127.0.0.1:1/v1/session";
        let ensured = ensure_with(gone, exe, START_WAIT, token).unwrap();
        assert!(ensured.started.is_none() && ensured.owner_token.is_none());
    }

    #[test]
    fn a_missing_brain_program_says_so() {
        let err = StartedBrain::start(Command::new("freefall-no-such-python"), free_addr(), START_WAIT)
            .err()
            .unwrap();
        assert!(
            err.starts_with("cannot start the bundled brain (freefall-no-such-python):"),
            "{err}"
        );
    }

    #[cfg(unix)]
    fn sh(script: &str) -> Command {
        let mut cmd = Command::new("sh");
        cmd.args(["-c", script]);
        cmd
    }

    #[cfg(unix)]
    #[test]
    fn a_brain_that_exits_at_once_reports_its_own_output() {
        let cmd = sh("echo 'brain python: test'; echo 'ModuleNotFoundError: No module named freefall' >&2; exit 3");
        let addr = free_addr();
        let err = StartedBrain::start(cmd, addr, START_WAIT).err().unwrap();
        assert!(
            err.starts_with(&format!("the brain exited (exit code 3) before it listened on {addr}.")),
            "{err}"
        );
        assert!(
            err.contains("\nbrain: ModuleNotFoundError: No module named freefall"),
            "{err}"
        );
        assert!(err.contains("\nbrain: brain python: test"), "{err}");
    }

    #[cfg(unix)]
    #[test]
    fn a_silent_brain_that_never_listens_is_stopped() {
        let start = Instant::now();
        let err = StartedBrain::start(sh("exec sleep 30"), free_addr(), Duration::from_millis(500))
            .err()
            .unwrap();
        assert!(err.contains("did not listen"), "{err}");
        assert!(err.ends_with("It printed nothing."), "{err}");
        assert!(start.elapsed() < Duration::from_secs(10), "stopped, not waited out");
    }

    #[cfg(unix)]
    #[test]
    fn a_listening_brain_is_used_and_stopped_on_drop() {
        // A stand-in brain that prints a note and then listens until killed.
        let addr = free_addr();
        let script = format!(
            "echo 'note: model x needs KEY, which is not set'; \
             exec python3 -c 'import socket, time; s = socket.socket(); \
             s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind((\"127.0.0.1\", {})); s.listen(); time.sleep(60)'",
            addr.port()
        );
        let mut brain = StartedBrain::start(sh(&script), addr, Duration::from_secs(20)).unwrap();
        assert_eq!(brain.notes(), ["note: model x needs KEY, which is not set"]);
        assert!(brain.exited().is_none(), "still running");
        drop(brain);
        assert!(!listening(addr), "the brain stopped with the run");
    }

    #[cfg(unix)]
    #[test]
    fn a_brain_that_dies_during_the_run_says_why() {
        let addr = free_addr();
        let script = format!(
            "exec python3 -c 'import socket, sys, time; s = socket.socket(); \
             s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind((\"127.0.0.1\", {})); s.listen(); \
             time.sleep(1); print(\"error: boom\", file=sys.stderr); sys.exit(4)'",
            addr.port()
        );
        let mut brain = StartedBrain::start(sh(&script), addr, Duration::from_secs(20)).unwrap();
        let deadline = Instant::now() + Duration::from_secs(20);
        let why = loop {
            if let Some(why) = brain.exited() {
                break why;
            }
            assert!(Instant::now() < deadline, "the stand-in brain should exit");
            std::thread::sleep(Duration::from_millis(100));
        };
        assert_eq!(
            why,
            "the brain exited (exit code 4) during the run. Its output:\nbrain: error: boom"
        );
    }

    #[cfg(windows)]
    #[test]
    fn job_object_kill_on_close_matches_win64_abi() {
        assert_eq!(size_of::<JobExtendedLimitInfo>(), 144);
        assert!(JobObject::kill_on_close().is_some());
    }

    #[test]
    fn resolve_python_and_repo_discovers_standalone_brain_venv_and_src() {
        let root = std::env::temp_dir().join(format!(
            "freefall_standalone_probe_{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let exe = root.join("FreefallDesktop.exe");
        let py = root.join("brain").join("venv").join("Scripts").join("python.exe");
        let pkg = root.join("brain_src").join("src").join("freefall");
        std::fs::create_dir_all(py.parent().unwrap()).unwrap();
        std::fs::create_dir_all(&pkg).unwrap();
        std::fs::write(&py, b"").unwrap();
        std::fs::write(&exe, b"").unwrap();
        let got = resolve_python_and_repo(&exe);
        assert_eq!(got, Some((py, Some(root.join("brain_src")))));
        let _ = std::fs::remove_dir_all(&root);
    }
}
