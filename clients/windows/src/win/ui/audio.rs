//! Native 24 kHz mono PCM16 microphone capture via WinMM (`waveIn*`).
//! Streams 20 ms buffers plus normalized RMS amplitude for Push-to-Talk.

use std::ffi::c_void;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{Sender, channel};
use std::sync::Arc;
use std::time::Instant;

use windows::Win32::Media::Audio::{
    CALLBACK_FUNCTION, HWAVEIN, HWAVEOUT, WAVE_FORMAT_PCM, WAVE_MAPPER, WAVEFORMATEX, WAVEHDR, WHDR_DONE,
    waveInAddBuffer, waveInClose, waveInOpen, waveInPrepareHeader, waveInReset, waveInStart, waveInStop,
    waveInUnprepareHeader, waveOutClose, waveOutOpen, waveOutPrepareHeader, waveOutReset, waveOutUnprepareHeader,
    waveOutWrite,
};

pub const SAMPLE_RATE: u32 = 24_000;
const CHANNELS: u16 = 1;
const BITS_PER_SAMPLE: u16 = 16;
const CHUNK_SAMPLES: usize = 480; // 20 ms at 24 kHz
const BUFFER_COUNT: usize = 10; // 200 ms ring prevents drops under CPU spikes
const WIM_DATA: u32 = 0x03C0;

#[derive(Debug, Clone)]
pub struct AudioChunk {
    pub samples: Vec<i16>,
    pub rms_level: f64,
}

struct RecorderContext {
    tx: Sender<Vec<i16>>,
    active: AtomicBool,
}

unsafe extern "system" fn wave_in_proc(
    _hwi: HWAVEIN,
    umsg: u32,
    dw_instance: usize,
    dw_param1: usize,
    _dw_param2: usize,
) {
    if umsg != WIM_DATA || dw_instance == 0 || dw_param1 == 0 {
        return;
    }
    // SAFETY: `dw_instance` points to Arc<RecorderContext> kept alive until waveInClose finishes.
    let ctx = unsafe { &*(dw_instance as *const RecorderContext) };
    if !ctx.active.load(Ordering::Acquire) {
        return;
    }
    // SAFETY: `dw_param1` points to one of our boxed WAVEHDR buffers.
    let hdr = unsafe { &*(dw_param1 as *const WAVEHDR) };
    let recorded = (hdr.dwBytesRecorded as usize) / 2;
    if recorded > 0 && !hdr.lpData.0.is_null() {
        // SAFETY: `lpData` is a valid buffer of `CHUNK_SAMPLES` i16s (`recorded <= CHUNK_SAMPLES`).
        let bytes = unsafe { std::slice::from_raw_parts(hdr.lpData.0 as *const u8, recorded * 2) };
        let mut samples = Vec::with_capacity(recorded);
        for pair in bytes.chunks_exact(2) {
            samples.push(i16::from_le_bytes([pair[0], pair[1]]));
        }
        let _ = ctx.tx.send(samples);
    }
}

pub struct MicRecorder {
    tx_out: Sender<AudioChunk>,
    stop_flag: Arc<AtomicBool>,
    handle_thread: Option<std::thread::JoinHandle<()>>,
}

impl MicRecorder {
    pub fn start(tx_out: Sender<AudioChunk>) -> Result<Self, String> {
        let stop_flag = Arc::new(AtomicBool::new(false));
        let stop_worker = stop_flag.clone();
        let tx_chunks = tx_out.clone();
        let (ready_tx, ready_rx) = channel::<Result<(), String>>();

        let handle_thread = std::thread::Builder::new()
            .name("freefall-mic".into())
            .spawn(move || {
                run_capture_thread(tx_chunks, stop_worker, ready_tx);
            })
            .map_err(|e| format!("mic thread: {e}"))?;

        match ready_rx.recv() {
            Ok(Ok(())) => Ok(MicRecorder {
                tx_out,
                stop_flag,
                handle_thread: Some(handle_thread),
            }),
            Ok(Err(e)) => {
                let _ = handle_thread.join();
                Err(e)
            }
            Err(_) => {
                let _ = handle_thread.join();
                Err("mic failed to initialize".into())
            }
        }
    }

    pub fn stop(mut self) {
        self.shutdown();
    }

    fn shutdown(&mut self) {
        self.stop_flag.store(true, Ordering::Release);
        if let Some(h) = self.handle_thread.take() {
            let _ = h.join();
        }
        let _ = &self.tx_out;
    }
}

impl Drop for MicRecorder {
    fn drop(&mut self) {
        self.shutdown();
    }
}

fn run_capture_thread(
    tx_out: Sender<AudioChunk>,
    stop_flag: Arc<AtomicBool>,
    ready_tx: Sender<Result<(), String>>,
) {
    let (pcm_tx, pcm_rx) = channel::<Vec<i16>>();
    let ctx = Arc::new(RecorderContext {
        tx: pcm_tx,
        active: AtomicBool::new(true),
    });

    let fmt = WAVEFORMATEX {
        wFormatTag: WAVE_FORMAT_PCM as u16,
        nChannels: CHANNELS,
        nSamplesPerSec: SAMPLE_RATE,
        nAvgBytesPerSec: SAMPLE_RATE * u32::from(CHANNELS) * u32::from(BITS_PER_SAMPLE / 8),
        nBlockAlign: CHANNELS * (BITS_PER_SAMPLE / 8),
        wBitsPerSample: BITS_PER_SAMPLE,
        cbSize: 0,
    };

    let mut hwi = HWAVEIN::default();
    let ctx_ptr = Arc::as_ptr(&ctx) as usize;
    // SAFETY: `fmt` and callback function pointer remain valid until `waveInClose`.
    let rc = unsafe {
        waveInOpen(
            Some(&mut hwi),
            WAVE_MAPPER,
            &fmt,
            Some(wave_in_proc as *const c_void as usize),
            Some(ctx_ptr),
            CALLBACK_FUNCTION,
        )
    };
    if rc != 0 {
        let hint = match rc {
            2 => "No microphone device found on this PC.",
            4 => "Microphone is busy in another app.",
            32 => "Microphone format (24 kHz) not supported by driver.",
            _ => "Check Windows Settings -> Privacy & security -> Microphone -> allow desktop apps.",
        };
        let _ = ready_tx.send(Err(format!("Microphone unavailable (error {rc}): {hint}")));
        return;
    }

    struct RingBuf {
        _data: Box<[u8]>,
        hdr: Box<WAVEHDR>,
    }

    let buf_bytes = CHUNK_SAMPLES * 2;
    let mut ring = Vec::with_capacity(BUFFER_COUNT);
    for idx in 0..BUFFER_COUNT {
        let mut data = vec![0u8; buf_bytes].into_boxed_slice();
        let hdr = Box::new(WAVEHDR {
            lpData: windows::core::PSTR(data.as_mut_ptr()),
            dwBufferLength: buf_bytes as u32,
            dwBytesRecorded: 0,
            dwUser: idx,
            dwFlags: 0,
            dwLoops: 0,
            lpNext: std::ptr::null_mut(),
            reserved: 0,
        });
        ring.push(RingBuf { _data: data, hdr });
    }

    let hdr_size = size_of::<WAVEHDR>() as u32;
    for slot in &mut ring {
        // SAFETY: `hdr` and `_data` are heap-pinned for the life of this loop.
        unsafe {
            let p = &mut *slot.hdr as *mut WAVEHDR;
            let _ = waveInPrepareHeader(hwi, p, hdr_size);
            let _ = waveInAddBuffer(hwi, p, hdr_size);
        }
    }

    // SAFETY: all buffers are prepared and queued.
    let start_rc = unsafe { waveInStart(hwi) };
    if start_rc != 0 {
        ctx.active.store(false, Ordering::Release);
        unsafe {
            let _ = waveInReset(hwi);
            for slot in &mut ring {
                let _ = waveInUnprepareHeader(hwi, &mut *slot.hdr, hdr_size);
            }
            let _ = waveInClose(hwi);
        }
        let _ = ready_tx.send(Err(format!("microphone start failed (error {start_rc})")));
        return;
    }

    let _ = ready_tx.send(Ok(()));

    while !stop_flag.load(Ordering::Acquire) {
        while let Ok(samples) = pcm_rx.try_recv() {
            let rms_level = compute_rms_level(&samples);
            let _ = tx_out.send(AudioChunk { samples, rms_level });
        }
        // Re-queue completed buffers so capture stays continuous.
        for slot in &mut ring {
            if (slot.hdr.dwFlags & WHDR_DONE) != 0 {
                slot.hdr.dwBytesRecorded = 0;
                // SAFETY: slot header stays pinned and prepared until cleanup below.
                unsafe {
                    let _ = waveInAddBuffer(hwi, &mut *slot.hdr, hdr_size);
                }
            }
        }
        std::thread::sleep(std::time::Duration::from_millis(5));
    }

    ctx.active.store(false, Ordering::Release);
    // SAFETY: stop & reset before unpreparing headers and closing the device.
    unsafe {
        let _ = waveInStop(hwi);
        let _ = waveInReset(hwi);
        for slot in &mut ring {
            let _ = waveInUnprepareHeader(hwi, &mut *slot.hdr, hdr_size);
        }
        let _ = waveInClose(hwi);
    }
    while let Ok(samples) = pcm_rx.try_recv() {
        let rms_level = compute_rms_level(&samples);
        let _ = tx_out.send(AudioChunk { samples, rms_level });
    }
}

pub fn compute_rms_level(samples: &[i16]) -> f64 {
    if samples.is_empty() {
        return 0.0;
    }
    let sum_sq: f64 = samples.iter().map(|&s| f64::from(s) * f64::from(s)).sum();
    let rms = (sum_sq / samples.len() as f64).sqrt() / 32768.0;
    (rms * 5.5).clamp(0.0, 1.0)
}

/// Commands delivered to the dedicated WinMM `waveOut*` playback thread.
pub enum SpeakerCmd {
    Play(Vec<u8>),
    Clear,
    Shutdown,
}

const ECHO_TAIL_MS: u64 = 140;

/// Tracks active WinMM playback plus a fixed acoustic reverb tail so the mic
/// suppresses speaker self-echo without ever accumulating drift across chunks.
#[derive(Clone)]
pub struct EchoGuard {
    playing: Arc<AtomicBool>,
    play_end_ms: Arc<AtomicU64>,
    origin: Instant,
}

impl EchoGuard {
    fn new() -> Self {
        Self {
            playing: Arc::new(AtomicBool::new(false)),
            play_end_ms: Arc::new(AtomicU64::new(0)),
            origin: Instant::now(),
        }
    }

    fn now_ms(&self) -> u64 {
        self.origin.elapsed().as_millis() as u64
    }

    fn mark_played(&self, pcm_bytes: usize) {
        let chunk_ms = ((pcm_bytes / 2) as u64 * 1000) / u64::from(SAMPLE_RATE);
        let now = self.now_ms();
        self.playing.store(true, Ordering::Release);
        let mut cur = self.play_end_ms.load(Ordering::Acquire);
        loop {
            let next = cur.max(now).saturating_add(chunk_ms);
            match self.play_end_ms.compare_exchange_weak(
                cur,
                next,
                Ordering::AcqRel,
                Ordering::Acquire,
            ) {
                Ok(_) => break,
                Err(actual) => cur = actual,
            }
        }
    }

    fn mark_idle(&self) {
        if self.playing.swap(false, Ordering::AcqRel) {
            let now = self.now_ms();
            self.play_end_ms.store(now.max(1), Ordering::Release);
        }
    }

    pub fn is_active(&self) -> bool {
        if self.playing.load(Ordering::Acquire) {
            return true;
        }
        let end = self.play_end_ms.load(Ordering::Acquire);
        end != 0 && self.now_ms() < end.saturating_add(ECHO_TAIL_MS)
    }

    pub fn clear(&self) {
        self.playing.store(false, Ordering::Release);
        self.play_end_ms.store(0, Ordering::Release);
    }
}

/// Low-latency 24 kHz mono PCM16 speaker player with instant barge-in `clear()`.
pub struct SpeakerPlayer {
    tx: Sender<SpeakerCmd>,
    echo_guard: EchoGuard,
    handle: Option<std::thread::JoinHandle<()>>,
}

impl SpeakerPlayer {
    pub fn start() -> Result<Self, String> {
        let (tx, rx) = channel::<SpeakerCmd>();
        let (ready_tx, ready_rx) = channel::<Result<(), String>>();
        let echo_guard = EchoGuard::new();
        let worker_guard = echo_guard.clone();
        let handle = std::thread::Builder::new()
            .name("freefall-speaker".into())
            .spawn(move || run_playback_thread(rx, worker_guard, ready_tx))
            .map_err(|e| format!("speaker thread: {e}"))?;
        match ready_rx.recv() {
            Ok(Ok(())) => Ok(SpeakerPlayer {
                tx,
                echo_guard,
                handle: Some(handle),
            }),
            Ok(Err(e)) => {
                let _ = handle.join();
                Err(e)
            }
            Err(_) => {
                let _ = handle.join();
                Err("speaker failed to initialize".into())
            }
        }
    }

    pub fn sender(&self) -> Sender<SpeakerCmd> {
        self.tx.clone()
    }

    pub fn echo_guard(&self) -> EchoGuard {
        self.echo_guard.clone()
    }

    pub fn clear(&self) {
        self.echo_guard.clear();
        let _ = self.tx.send(SpeakerCmd::Clear);
    }
}

impl Drop for SpeakerPlayer {
    fn drop(&mut self) {
        self.echo_guard.clear();
        let _ = self.tx.send(SpeakerCmd::Shutdown);
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }
    }
}

fn run_playback_thread(
    rx: std::sync::mpsc::Receiver<SpeakerCmd>,
    echo_guard: EchoGuard,
    ready_tx: Sender<Result<(), String>>,
) {
    let fmt = WAVEFORMATEX {
        wFormatTag: WAVE_FORMAT_PCM as u16,
        nChannels: CHANNELS,
        nSamplesPerSec: SAMPLE_RATE,
        nAvgBytesPerSec: SAMPLE_RATE * u32::from(CHANNELS) * u32::from(BITS_PER_SAMPLE / 8),
        nBlockAlign: CHANNELS * (BITS_PER_SAMPLE / 8),
        wBitsPerSample: BITS_PER_SAMPLE,
        cbSize: 0,
    };
    let mut hwo = HWAVEOUT::default();
    // SAFETY: `fmt` lives on the stack for the waveOutOpen call.
    let rc = unsafe { waveOutOpen(Some(&mut hwo), WAVE_MAPPER, &fmt, None, None, windows::Win32::Media::Audio::CALLBACK_NULL) };
    if rc != 0 {
        let _ = ready_tx.send(Err(format!("speaker unavailable (waveOutOpen error {rc})")));
        return;
    }
    let _ = ready_tx.send(Ok(()));

    struct OutBuf {
        _data: Box<[u8]>,
        hdr: Box<WAVEHDR>,
    }
    let hdr_size = size_of::<WAVEHDR>() as u32;
    let mut in_flight: Vec<OutBuf> = Vec::new();

    let reap_done = |bufs: &mut Vec<OutBuf>| {
        if bufs.is_empty() {
            return;
        }
        let mut keep = Vec::with_capacity(bufs.len());
        for mut b in bufs.drain(..) {
            if (b.hdr.dwFlags & WHDR_DONE) != 0 {
                // SAFETY: header finished playing and is pinned inside `b.hdr`.
                unsafe {
                    let _ = waveOutUnprepareHeader(hwo, &mut *b.hdr, hdr_size);
                }
            } else {
                keep.push(b);
            }
        }
        *bufs = keep;
        if bufs.is_empty() {
            echo_guard.mark_idle();
        }
    };

    let flush_all = |bufs: &mut Vec<OutBuf>| {
        echo_guard.clear();
        // SAFETY: reset marks all queued headers WHDR_DONE so they can be unprepared safely.
        unsafe {
            let _ = waveOutReset(hwo);
            for mut b in bufs.drain(..) {
                let _ = waveOutUnprepareHeader(hwo, &mut *b.hdr, hdr_size);
            }
        }
    };

    let mut pending: Vec<u8> = Vec::with_capacity(8192);
    let mut pending_since: Option<Instant> = None;

    let write_pending = |bufs: &mut Vec<OutBuf>, pending_buf: &mut Vec<u8>, since: &mut Option<Instant>| {
        let aligned = pending_buf.len() & !1;
        if aligned < 2 {
            pending_buf.clear();
            *since = None;
            return;
        }
        let mut data = pending_buf.drain(..aligned).collect::<Vec<u8>>().into_boxed_slice();
        *since = if pending_buf.is_empty() { None } else { Some(Instant::now()) };
        let mut hdr = Box::new(WAVEHDR {
            lpData: windows::core::PSTR(data.as_mut_ptr()),
            dwBufferLength: aligned as u32,
            dwBytesRecorded: 0,
            dwUser: 0,
            dwFlags: 0,
            dwLoops: 0,
            lpNext: std::ptr::null_mut(),
            reserved: 0,
        });
        // SAFETY: `data` and `hdr` remain heap-pinned inside `in_flight` until unprepared.
        let ok = unsafe {
            waveOutPrepareHeader(hwo, &mut *hdr, hdr_size) == 0
                && waveOutWrite(hwo, &mut *hdr, hdr_size) == 0
        };
        if ok {
            echo_guard.mark_played(aligned);
            bufs.push(OutBuf { _data: data, hdr });
        }
        if bufs.len() > 64 {
            reap_done(bufs);
        }
    };

    loop {
        match rx.recv_timeout(std::time::Duration::from_millis(15)) {
            Ok(SpeakerCmd::Play(pcm)) => {
                reap_done(&mut in_flight);
                let aligned = pcm.len() & !1;
                if aligned < 2 {
                    continue;
                }
                if pending_since.is_none() {
                    pending_since = Some(Instant::now());
                }
                pending.extend_from_slice(&pcm[..aligned]);
                let target_bytes = if in_flight.is_empty() { 7680 } else { 3840 }; // 160ms start, 80ms steady (absorbs WS jitter cleanly)
                if pending.len() >= target_bytes {
                    write_pending(&mut in_flight, &mut pending, &mut pending_since);
                }
            }
            Ok(SpeakerCmd::Clear) => {
                pending.clear();
                pending_since = None;
                flush_all(&mut in_flight);
            }
            Ok(SpeakerCmd::Shutdown) | Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => break,
            Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {
                reap_done(&mut in_flight);
                if !pending.is_empty()
                    && pending_since.is_some_and(|t| t.elapsed() >= std::time::Duration::from_millis(65))
                {
                    write_pending(&mut in_flight, &mut pending, &mut pending_since);
                }
            }
        }
    }

    pending.clear();
    flush_all(&mut in_flight);
    // SAFETY: all headers are unprepared before closing the output device.
    unsafe {
        let _ = waveOutClose(hwo);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn echo_guard_does_not_accumulate_tail_across_chunks() {
        let g = EchoGuard::new();
        assert!(!g.is_active());
        // 50 chunks of 100ms PCM16 at 24 kHz (4800 bytes each) = 5000ms total.
        for _ in 0..50 {
            g.mark_played(4800);
        }
        let end = g.play_end_ms.load(Ordering::Acquire);
        assert!(end <= 5500, "play_end_ms drifted too high: {end}");
        assert!(g.is_active());

        // Hardware idle clamps end to ~now so active clears after ECHO_TAIL_MS (300ms).
        g.mark_idle();
        assert!(g.is_active());
        std::thread::sleep(std::time::Duration::from_millis(ECHO_TAIL_MS + 40));
        assert!(!g.is_active());
    }

    #[test]
    fn echo_guard_repeated_mark_idle_never_locks_mic() {
        let g = EchoGuard::new();
        assert!(!g.is_active());
        for _ in 0..5 {
            g.mark_idle();
            assert!(!g.is_active());
        }

        g.mark_played(4800);
        assert!(g.is_active());
        g.mark_idle();
        for _ in 0..10 {
            std::thread::sleep(std::time::Duration::from_millis(20));
            g.mark_idle();
        }
        std::thread::sleep(std::time::Duration::from_millis(ECHO_TAIL_MS.saturating_sub(200) + 60));
        assert!(!g.is_active(), "repeated mark_idle ticks must not extend echo tail");
    }
}
