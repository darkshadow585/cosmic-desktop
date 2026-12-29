//! Unified WASAPI `IAudioClient3` low-latency audio engine (Mic + Speaker) with
//! MMCSS `"Pro Audio"` scheduling, continuous anti-flicker playback ring buffer,
//! and automatic graceful fallback to legacy WinMM (`waveIn*` / `waveOut*`).
//!
//! Mic streams crisp 20 ms chunks (`480` samples at `24 kHz` mono PCM16) on the
//! exact same Windows 11 WASAPI engine clock as `aec::LoopbackCapture`.

use std::collections::VecDeque;
use std::ffi::c_void;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{Receiver, RecvTimeoutError, Sender, channel};
use std::sync::Arc;
use std::time::{Duration, Instant};

use windows::Win32::Foundation::{CloseHandle, HANDLE, WAIT_OBJECT_0};
use windows::Win32::Media::Audio::{
    AUDCLNT_BUFFERFLAGS_SILENT, AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_EVENTCALLBACK, CALLBACK_FUNCTION,
    CALLBACK_NULL, HWAVEIN, HWAVEOUT, IAudioCaptureClient, IAudioClient, IAudioClient3, IAudioRenderClient,
    IMMDeviceEnumerator, MMDeviceEnumerator, WAVE_FORMAT_PCM, WAVE_MAPPER, WAVEFORMATEX, WAVEFORMATEXTENSIBLE, WAVEHDR,
    WHDR_DONE, eCapture, eConsole, eRender, waveInAddBuffer, waveInClose, waveInOpen, waveInPrepareHeader, waveInReset,
    waveInStart, waveInStop, waveInUnprepareHeader, waveOutClose, waveOutOpen, waveOutPrepareHeader, waveOutReset,
    waveOutUnprepareHeader, waveOutWrite,
};
use windows::Win32::System::Com::{
    CLSCTX_ALL, COINIT_MULTITHREADED, CoCreateInstance, CoInitializeEx, CoTaskMemFree, CoUninitialize,
};
use windows::Win32::System::Threading::{CreateEventW, WaitForSingleObject};

pub const SAMPLE_RATE: u32 = 24_000;
const CHANNELS: u16 = 1;
const BITS_PER_SAMPLE: u16 = 16;
const CHUNK_SAMPLES: usize = 480; // 20 ms at 24 kHz
const BUFFER_COUNT: usize = 10; // WinMM fallback ring (200 ms)
const WIM_DATA: u32 = 0x03C0;
const WAVE_FORMAT_IEEE_FLOAT: u16 = 3;
const WAVE_FORMAT_EXTENSIBLE: u16 = 0xFFFE;
const KSDATAFORMAT_SUBTYPE_IEEE_FLOAT_DATA1: u32 = 0x0000_0003;

#[link(name = "avrt")]
unsafe extern "system" {
    fn AvSetMmThreadCharacteristicsW(task_name: *const u16, task_index: *mut u32) -> isize;
    fn AvRevertMmThreadCharacteristics(avrt_handle: isize) -> i32;
}

/// RAII Multimedia Class Scheduler Service (`"Pro Audio"`) priority elevation guard.
pub struct MmcssGuard(isize);

impl MmcssGuard {
    pub fn enter_pro_audio() -> Self {
        let task_utf16: Vec<u16> = "Pro Audio\0".encode_utf16().collect();
        let mut idx = 0u32;
        // SAFETY: Null-terminated UTF-16 task name and valid stack out-param.
        let handle = unsafe { AvSetMmThreadCharacteristicsW(task_utf16.as_ptr(), &mut idx) };
        Self(handle)
    }
}

impl Drop for MmcssGuard {
    fn drop(&mut self) {
        if self.0 != 0 {
            // SAFETY: Handle came from AvSetMmThreadCharacteristicsW on this thread.
            unsafe {
                let _ = AvRevertMmThreadCharacteristics(self.0);
            }
            self.0 = 0;
        }
    }
}

fn is_float_format(fmt: *const WAVEFORMATEX) -> bool {
    if fmt.is_null() {
        return false;
    }
    // SAFETY: Caller passes valid WAVEFORMATEX returned by GetMixFormat.
    let f = unsafe { &*fmt };
    if f.wFormatTag == WAVE_FORMAT_IEEE_FLOAT {
        return true;
    }
    if f.wFormatTag == WAVE_FORMAT_EXTENSIBLE && f.cbSize >= 22 {
        let ext = unsafe { &*(fmt as *const WAVEFORMATEXTENSIBLE) };
        return ext.SubFormat.data1 == KSDATAFORMAT_SUBTYPE_IEEE_FLOAT_DATA1;
    }
    false
}

struct WasapiInit {
    client: IAudioClient,
    event: HANDLE,
    sample_rate: u32,
    channels: usize,
    bits: u16,
    is_float: bool,
    block_align: usize,
    buffer_frames: u32,
    period_frames: u32,
    used_client3: bool,
}

impl Drop for WasapiInit {
    fn drop(&mut self) {
        if !self.event.is_invalid() {
            unsafe {
                let _ = CloseHandle(self.event);
            }
            self.event = HANDLE::default();
        }
    }
}

/// Initialize shared event-driven WASAPI via `IAudioClient3::InitializeSharedAudioStream`
/// at the hardware's minimum supported low-latency period, with automatic fallback to
/// standard `IAudioClient::Initialize`.
unsafe fn init_wasapi_shared(is_capture: bool) -> Result<WasapiInit, String> {
    let enumerator: IMMDeviceEnumerator =
        unsafe { CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL) }.map_err(|e| format!("enumerator: {e}"))?;
    let flow = if is_capture { eCapture } else { eRender };
    let device = unsafe { enumerator.GetDefaultAudioEndpoint(flow, eConsole) }
        .map_err(|e| format!("default endpoint: {e}"))?;

    // Try IAudioClient3 first for 2ms-10ms low-latency shared mode.
    if let Ok(c3) = unsafe { device.Activate::<IAudioClient3>(CLSCTX_ALL, None) } {
        if let Ok(fmt_ptr) = unsafe { c3.GetMixFormat() }
            && !fmt_ptr.is_null()
        {
            let fmt = unsafe { *fmt_ptr };
            let is_float = is_float_format(fmt_ptr);
            let mut def_p = 0u32;
            let mut fund_p = 0u32;
            let mut min_p = 0u32;
            let mut max_p = 0u32;
            let period_ok = unsafe {
                c3.GetSharedModeEnginePeriod(fmt_ptr, &mut def_p, &mut fund_p, &mut min_p, &mut max_p)
            };
            let mut chosen_period = if period_ok.is_ok() && min_p > 0 { min_p } else { def_p };
            let mut init_ok = chosen_period > 0
                && unsafe {
                    c3.InitializeSharedAudioStream(AUDCLNT_STREAMFLAGS_EVENTCALLBACK, chosen_period, fmt_ptr, None)
                }
                .is_ok();
            // If engine periodicity is locked by another app, adopt its active period.
            if !init_ok {
                let mut cur_fmt: *mut WAVEFORMATEX = std::ptr::null_mut();
                let mut cur_p = 0u32;
                if unsafe { c3.GetCurrentSharedModeEnginePeriod(&mut cur_fmt, &mut cur_p) }.is_ok() {
                    if !cur_fmt.is_null() {
                        unsafe { CoTaskMemFree(Some(cur_fmt.cast())) };
                    }
                    if cur_p > 0
                        && unsafe {
                            c3.InitializeSharedAudioStream(AUDCLNT_STREAMFLAGS_EVENTCALLBACK, cur_p, fmt_ptr, None)
                        }
                        .is_ok()
                    {
                        chosen_period = cur_p;
                        init_ok = true;
                    }
                }
            }
            unsafe { CoTaskMemFree(Some(fmt_ptr.cast())) };

            if init_ok {
                let event = unsafe { CreateEventW(None, false, false, None) }.map_err(|e| format!("event: {e}"))?;
                if let Err(e) = unsafe { c3.SetEventHandle(event) } {
                    unsafe {
                        let _ = CloseHandle(event);
                    }
                    return Err(format!("SetEventHandle: {e}"));
                }
                let buffer_frames = unsafe { c3.GetBufferSize() }.unwrap_or(chosen_period * 2);
                let client: IAudioClient = c3.into();
                return Ok(WasapiInit {
                    client,
                    event,
                    sample_rate: fmt.nSamplesPerSec,
                    channels: fmt.nChannels as usize,
                    bits: fmt.wBitsPerSample,
                    is_float,
                    block_align: fmt.nBlockAlign as usize,
                    buffer_frames,
                    period_frames: chosen_period,
                    used_client3: true,
                });
            }
        }
    }

    // Fallback: standard WASAPI IAudioClient shared event-driven (20 ms buffer).
    let client: IAudioClient =
        unsafe { device.Activate(CLSCTX_ALL, None) }.map_err(|e| format!("activate IAudioClient: {e}"))?;
    let fmt_ptr = unsafe { client.GetMixFormat() }.map_err(|e| format!("GetMixFormat: {e}"))?;
    if fmt_ptr.is_null() {
        return Err("null mix format".into());
    }
    let fmt = unsafe { *fmt_ptr };
    let is_float = is_float_format(fmt_ptr);
    let init_res = unsafe {
        client.Initialize(
            AUDCLNT_SHAREMODE_SHARED,
            AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
            200_000, // 20 ms
            0,
            fmt_ptr,
            None,
        )
    };
    unsafe { CoTaskMemFree(Some(fmt_ptr.cast())) };
    init_res.map_err(|e| format!("IAudioClient::Initialize: {e}"))?;

    let event = unsafe { CreateEventW(None, false, false, None) }.map_err(|e| format!("event: {e}"))?;
    if let Err(e) = unsafe { client.SetEventHandle(event) } {
        unsafe {
            let _ = CloseHandle(event);
        }
        return Err(format!("SetEventHandle: {e}"));
    }
    let buffer_frames = unsafe { client.GetBufferSize() }.unwrap_or(fmt.nSamplesPerSec / 50);
    Ok(WasapiInit {
        client,
        event,
        sample_rate: fmt.nSamplesPerSec,
        channels: fmt.nChannels as usize,
        bits: fmt.wBitsPerSample,
        is_float,
        block_align: fmt.nBlockAlign as usize,
        buffer_frames,
        period_frames: buffer_frames / 2,
        used_client3: false,
    })
}

/// Decode interleaved WASAPI capture buffer to mono f32 (`-1.0..=1.0`).
fn decode_mix_to_mono(bytes: &[u8], frames: usize, channels: usize, bits: u16, is_float: bool) -> Vec<f32> {
    if frames == 0 || channels == 0 {
        return Vec::new();
    }
    let mut mono = Vec::with_capacity(frames);
    if is_float && bits == 32 {
        let fb = channels * 4;
        for f in 0..frames {
            let off = f * fb;
            if off + fb > bytes.len() {
                break;
            }
            let mut sum = 0.0f32;
            for ch in 0..channels {
                let c = off + ch * 4;
                let s = f32::from_le_bytes([bytes[c], bytes[c + 1], bytes[c + 2], bytes[c + 3]]);
                sum += if s.is_finite() { s } else { 0.0 };
            }
            mono.push((sum / channels as f32).clamp(-1.0, 1.0));
        }
    } else if !is_float && bits == 16 {
        let fb = channels * 2;
        for f in 0..frames {
            let off = f * fb;
            if off + fb > bytes.len() {
                break;
            }
            let mut sum = 0.0f32;
            for ch in 0..channels {
                let c = off + ch * 2;
                sum += i16::from_le_bytes([bytes[c], bytes[c + 1]]) as f32 / 32768.0;
            }
            mono.push((sum / channels as f32).clamp(-1.0, 1.0));
        }
    }
    mono
}

/// Phase-continuous linear resampler (keeps chunk boundaries click-free across packets).
struct ContinuousResampler {
    src_rate: u32,
    dst_rate: u32,
    pos: f64,
    prev: f32,
    has_prev: bool,
}

impl ContinuousResampler {
    fn new(src_rate: u32, dst_rate: u32) -> Self {
        Self {
            src_rate: src_rate.max(1),
            dst_rate: dst_rate.max(1),
            pos: 0.0,
            prev: 0.0,
            has_prev: false,
        }
    }

    fn reset(&mut self) {
        self.pos = 0.0;
        self.prev = 0.0;
        self.has_prev = false;
    }

    fn process_into(&mut self, input: &[f32], out: &mut impl Extend<f32>) {
        if input.is_empty() {
            return;
        }
        if self.src_rate == self.dst_rate {
            self.prev = *input.last().unwrap_or(&0.0);
            self.has_prev = true;
            out.extend(input.iter().copied());
            return;
        }
        // Fast exact 2:1 anti-aliased downsample (48 kHz -> 24 kHz).
        if self.src_rate == self.dst_rate * 2 && self.pos == 0.0 {
            let mut i = 0;
            while i + 1 < input.len() {
                out.extend(std::iter::once(0.5 * (input[i] + input[i + 1])));
                i += 2;
            }
            if i < input.len() {
                out.extend(std::iter::once(input[i]));
            }
            self.prev = *input.last().unwrap_or(&0.0);
            self.has_prev = true;
            return;
        }
        let step = self.src_rate as f64 / self.dst_rate as f64;
        let len = input.len();
        let mut produced = Vec::with_capacity(((len as u64 * u64::from(self.dst_rate)) / u64::from(self.src_rate)) as usize + 2);
        while self.pos < len as f64 {
            let idx = self.pos.floor() as isize;
            let frac = (self.pos - idx as f64) as f32;
            let s0 = if idx < 0 {
                if self.has_prev { self.prev } else { input[0] }
            } else {
                input[(idx as usize).min(len - 1)]
            };
            let s1 = input[((idx + 1).max(0) as usize).min(len - 1)];
            produced.push(s0 + (s1 - s0) * frac);
            self.pos += step;
        }
        self.pos -= len as f64;
        self.prev = input[len - 1];
        self.has_prev = true;
        out.extend(produced);
    }
}

#[derive(Debug, Clone)]
pub struct AudioChunk {
    pub samples: Vec<i16>,
    pub rms_level: f64,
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
                run_mic_thread(tx_chunks, stop_worker, ready_tx);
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

fn run_mic_thread(
    tx_out: Sender<AudioChunk>,
    stop_flag: Arc<AtomicBool>,
    ready_tx: Sender<Result<(), String>>,
) {
    let _mmcss = MmcssGuard::enter_pro_audio();
    // Try unified WASAPI IAudioClient3 first; fall back to WinMM if unavailable.
    let com_ok = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) }.is_ok();
    let wasapi_init = unsafe { init_wasapi_shared(true) };
    match wasapi_init {
        Ok(ws) => {
            let period_ms = (ws.period_frames as f64 * 1000.0) / ws.sample_rate.max(1) as f64;
            eprintln!(
                "[cosmic-audio] WASAPI{} mic ready: {}Hz {}ch period={}f ({:.1}ms)",
                if ws.used_client3 { " IAudioClient3" } else { "" },
                ws.sample_rate,
                ws.channels,
                ws.period_frames,
                period_ms
            );
            let run_res = unsafe { run_wasapi_mic_loop(ws, &tx_out, &stop_flag, &ready_tx) };
            if com_ok {
                unsafe { CoUninitialize() };
            }
            if run_res.is_ok() {
                return;
            }
        }
        Err(e) => {
            eprintln!("[cosmic-audio] WASAPI mic fallback to WinMM: {e}");
            if com_ok {
                unsafe { CoUninitialize() };
            }
        }
    }
    run_winmm_capture_thread(tx_out, stop_flag, ready_tx);
}

unsafe fn run_wasapi_mic_loop(
    ws: WasapiInit,
    tx_out: &Sender<AudioChunk>,
    stop_flag: &AtomicBool,
    ready_tx: &Sender<Result<(), String>>,
) -> Result<(), String> {
    let cap: IAudioCaptureClient = unsafe { ws.client.GetService() }.map_err(|e| format!("capture service: {e}"))?;
    unsafe { ws.client.Start() }.map_err(|e| format!("capture start: {e}"))?;
    let _ = ready_tx.send(Ok(()));

    let mut resampler = ContinuousResampler::new(ws.sample_rate, SAMPLE_RATE);
    let mut f32_scratch: Vec<f32> = Vec::with_capacity(1024);
    let mut accum: Vec<i16> = Vec::with_capacity(CHUNK_SAMPLES * 2);

    while !stop_flag.load(Ordering::Acquire) {
        let wait = unsafe { WaitForSingleObject(ws.event, 40) };
        if wait != WAIT_OBJECT_0 {
            continue;
        }
        loop {
            let pkt = match unsafe { cap.GetNextPacketSize() } {
                Ok(n) if n > 0 => n,
                _ => break,
            };
            let _ = pkt;
            let mut data_ptr = std::ptr::null_mut();
            let mut num_frames = 0u32;
            let mut flags = 0u32;
            if unsafe { cap.GetBuffer(&mut data_ptr, &mut num_frames, &mut flags, None, None) }.is_err() {
                break;
            }
            if num_frames > 0 {
                let mono = if (flags & AUDCLNT_BUFFERFLAGS_SILENT.0 as u32) != 0 || data_ptr.is_null() {
                    vec![0.0f32; num_frames as usize]
                } else {
                    let byte_len = num_frames as usize * ws.block_align;
                    let slice = unsafe { std::slice::from_raw_parts(data_ptr, byte_len) };
                    decode_mix_to_mono(slice, num_frames as usize, ws.channels, ws.bits, ws.is_float)
                };
                f32_scratch.clear();
                resampler.process_into(&mono, &mut f32_scratch);
                for &s in &f32_scratch {
                    accum.push((s.clamp(-1.0, 1.0) * 32767.0).round() as i16);
                }
                while accum.len() >= CHUNK_SAMPLES {
                    let samples: Vec<i16> = accum.drain(..CHUNK_SAMPLES).collect();
                    let rms_level = compute_rms_level(&samples);
                    let _ = tx_out.send(AudioChunk { samples, rms_level });
                }
            }
            let _ = unsafe { cap.ReleaseBuffer(num_frames) };
        }
    }

    let _ = unsafe { ws.client.Stop() };
    Ok(())
}

// ---------------------------------------------------------------------------
// WinMM capture fallback (used only if WASAPI capture cannot initialize)
// ---------------------------------------------------------------------------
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
    let ctx = unsafe { &*(dw_instance as *const RecorderContext) };
    if !ctx.active.load(Ordering::Acquire) {
        return;
    }
    let hdr = unsafe { &*(dw_param1 as *const WAVEHDR) };
    let recorded = (hdr.dwBytesRecorded as usize) / 2;
    if recorded > 0 && !hdr.lpData.0.is_null() {
        let bytes = unsafe { std::slice::from_raw_parts(hdr.lpData.0 as *const u8, recorded * 2) };
        let mut samples = Vec::with_capacity(recorded);
        for pair in bytes.chunks_exact(2) {
            samples.push(i16::from_le_bytes([pair[0], pair[1]]));
        }
        let _ = ctx.tx.send(samples);
    }
}

fn run_winmm_capture_thread(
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
        unsafe {
            let p = &mut *slot.hdr as *mut WAVEHDR;
            let _ = waveInPrepareHeader(hwi, p, hdr_size);
            let _ = waveInAddBuffer(hwi, p, hdr_size);
        }
    }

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
        for slot in &mut ring {
            if (slot.hdr.dwFlags & WHDR_DONE) != 0 {
                slot.hdr.dwBytesRecorded = 0;
                unsafe {
                    let _ = waveInAddBuffer(hwi, &mut *slot.hdr, hdr_size);
                }
            }
        }
        std::thread::sleep(Duration::from_millis(5));
    }

    ctx.active.store(false, Ordering::Release);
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

/// Commands delivered to the dedicated playback thread.
pub enum SpeakerCmd {
    Play(Vec<u8>),
    Clear,
    Shutdown,
}

const ECHO_TAIL_MS: u64 = 140;

/// Tracks active speaker playback plus a fixed acoustic reverb tail so the mic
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
            match self
                .play_end_ms
                .compare_exchange_weak(cur, next, Ordering::AcqRel, Ordering::Acquire)
            {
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

/// Low-latency continuous-ring speaker player (WASAPI `IAudioClient3` + MMCSS `"Pro Audio"`).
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
            .spawn(move || run_speaker_thread(rx, worker_guard, ready_tx))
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

fn run_speaker_thread(
    rx: Receiver<SpeakerCmd>,
    echo_guard: EchoGuard,
    ready_tx: Sender<Result<(), String>>,
) {
    let _mmcss = MmcssGuard::enter_pro_audio();
    let com_ok = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) }.is_ok();
    match unsafe { init_wasapi_shared(false) } {
        Ok(ws) => {
            let period_ms = (ws.period_frames as f64 * 1000.0) / ws.sample_rate.max(1) as f64;
            eprintln!(
                "[cosmic-audio] WASAPI{} speaker ready: {}Hz {}ch period={}f ({:.1}ms)",
                if ws.used_client3 { " IAudioClient3" } else { "" },
                ws.sample_rate,
                ws.channels,
                ws.period_frames,
                period_ms
            );
            let res = unsafe { run_wasapi_render_loop(ws, &rx, &echo_guard, &ready_tx) };
            if com_ok {
                unsafe { CoUninitialize() };
            }
            if res.is_ok() {
                return;
            }
        }
        Err(e) => {
            eprintln!("[cosmic-audio] WASAPI speaker fallback to WinMM: {e}");
            if com_ok {
                unsafe { CoUninitialize() };
            }
        }
    }
    run_winmm_playback_thread(rx, echo_guard, ready_tx);
}

unsafe fn run_wasapi_render_loop(
    ws: WasapiInit,
    rx: &Receiver<SpeakerCmd>,
    echo_guard: &EchoGuard,
    ready_tx: &Sender<Result<(), String>>,
) -> Result<(), String> {
    let render: IAudioRenderClient = unsafe { ws.client.GetService() }.map_err(|e| format!("render service: {e}"))?;

    // Prime initial hardware buffer with clean silence before starting stream.
    if let Ok(ptr) = unsafe { render.GetBuffer(ws.buffer_frames) } {
        let bytes = ws.buffer_frames as usize * ws.block_align;
        unsafe {
            std::ptr::write_bytes(ptr, 0, bytes);
            let _ = render.ReleaseBuffer(ws.buffer_frames, 0);
        }
    }
    unsafe { ws.client.Start() }.map_err(|e| format!("render start: {e}"))?;
    let _ = ready_tx.send(Ok(()));

    let mix_rate = ws.sample_rate;
    let prefill_frames = ((mix_rate as usize) * 80) / 1000; // 80 ms smooth jitter prefill
    let fade_len = ((mix_rate as usize) * 3) / 1000; // 3 ms click-free crossfade
    let max_ring = (mix_rate as usize) * 8; // cap runaway queue at 8s

    let mut ring: VecDeque<f32> = VecDeque::with_capacity(prefill_frames * 4);
    let mut resampler = ContinuousResampler::new(SAMPLE_RATE, mix_rate);
    let mut in_f32: Vec<f32> = Vec::with_capacity(2048);

    let mut primed = false;
    let mut first_queued_at: Option<Instant> = None;
    let mut fade_in_pos = 0usize;
    let mut fade_out_rem = 0usize;
    let mut last_sample = 0.0f32;
    let mut was_playing = false;

    loop {
        let wait = unsafe { WaitForSingleObject(ws.event, 20) };

        // Drain all queued playback commands without blocking the audio clock.
        let mut shutdown = false;
        loop {
            match rx.try_recv() {
                Ok(SpeakerCmd::Play(pcm)) => {
                    let aligned = pcm.len() & !1;
                    if aligned < 2 {
                        continue;
                    }
                    in_f32.clear();
                    for pair in pcm[..aligned].chunks_exact(2) {
                        in_f32.push(i16::from_le_bytes([pair[0], pair[1]]) as f32 / 32768.0);
                    }
                    resampler.process_into(&in_f32, &mut ring);
                    while ring.len() > max_ring {
                        ring.pop_front();
                    }
                    if first_queued_at.is_none() {
                        first_queued_at = Some(Instant::now());
                    }
                    echo_guard.mark_played(aligned);
                }
                Ok(SpeakerCmd::Clear) => {
                    ring.clear();
                    resampler.reset();
                    primed = false;
                    first_queued_at = None;
                    if last_sample.abs() > 1e-4 {
                        fade_out_rem = fade_len.max(1);
                    }
                    echo_guard.clear();
                    was_playing = false;
                }
                Ok(SpeakerCmd::Shutdown) => {
                    shutdown = true;
                    break;
                }
                Err(std::sync::mpsc::TryRecvError::Empty) => break,
                Err(std::sync::mpsc::TryRecvError::Disconnected) => {
                    shutdown = true;
                    break;
                }
            }
        }
        if shutdown {
            break;
        }
        if wait != WAIT_OBJECT_0 {
            continue;
        }

        if !primed && !ring.is_empty() {
            let timed_flush = first_queued_at.is_some_and(|t| t.elapsed() >= Duration::from_millis(45));
            if ring.len() >= prefill_frames || timed_flush {
                primed = true;
                fade_in_pos = 0;
            }
        }

        let padding = unsafe { ws.client.GetCurrentPadding() }.unwrap_or(ws.buffer_frames);
        let avail = ws.buffer_frames.saturating_sub(padding) as usize;
        if avail == 0 {
            continue;
        }
        let Ok(ptr) = (unsafe { render.GetBuffer(avail as u32) }) else {
            continue;
        };
        let out_bytes = unsafe { std::slice::from_raw_parts_mut(ptr, avail * ws.block_align) };

        let mut wrote_audio = false;
        for f in 0..avail {
            let sample = if primed {
                if let Some(mut s) = ring.pop_front() {
                    if fade_in_pos < fade_len {
                        let g = fade_in_pos as f32 / fade_len.max(1) as f32;
                        s *= g;
                        fade_in_pos += 1;
                    }
                    last_sample = s;
                    wrote_audio = true;
                    s
                } else {
                    // Brief underrun or end of utterance: smooth 3 ms ramp to 0 (zero click/flicker).
                    primed = false;
                    first_queued_at = None;
                    if last_sample.abs() > 1e-4 {
                        fade_out_rem = fade_len.max(1);
                    }
                    0.0
                }
            } else if fade_out_rem > 0 {
                fade_out_rem -= 1;
                let g = fade_out_rem as f32 / fade_len.max(1) as f32;
                let s = last_sample * g;
                if fade_out_rem == 0 {
                    last_sample = 0.0;
                }
                s
            } else {
                0.0
            };

            let s = sample.clamp(-1.0, 1.0);
            let off = f * ws.block_align;
            if ws.is_float && ws.bits == 32 {
                let b = s.to_le_bytes();
                for ch in 0..ws.channels {
                    let c = off + ch * 4;
                    if c + 4 <= out_bytes.len() {
                        out_bytes[c..c + 4].copy_from_slice(&b);
                    }
                }
            } else if !ws.is_float && ws.bits == 16 {
                let b = ((s * 32767.0).round() as i16).to_le_bytes();
                for ch in 0..ws.channels {
                    let c = off + ch * 2;
                    if c + 2 <= out_bytes.len() {
                        out_bytes[c..c + 2].copy_from_slice(&b);
                    }
                }
            }
        }
        let _ = unsafe { render.ReleaseBuffer(avail as u32, 0) };

        if wrote_audio {
            was_playing = true;
        } else if was_playing && ring.is_empty() && fade_out_rem == 0 {
            was_playing = false;
            echo_guard.mark_idle();
        }
    }

    let _ = unsafe { ws.client.Stop() };
    Ok(())
}

// ---------------------------------------------------------------------------
// WinMM playback fallback (used only if WASAPI render cannot initialize)
// ---------------------------------------------------------------------------
fn run_winmm_playback_thread(
    rx: Receiver<SpeakerCmd>,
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
    let rc = unsafe { waveOutOpen(Some(&mut hwo), WAVE_MAPPER, &fmt, None, None, CALLBACK_NULL) };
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
        let ok = unsafe {
            waveOutPrepareHeader(hwo, &mut *hdr, hdr_size) == 0 && waveOutWrite(hwo, &mut *hdr, hdr_size) == 0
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
        match rx.recv_timeout(Duration::from_millis(15)) {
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
                let target_bytes = if in_flight.is_empty() { 7680 } else { 3840 };
                if pending.len() >= target_bytes {
                    write_pending(&mut in_flight, &mut pending, &mut pending_since);
                }
            }
            Ok(SpeakerCmd::Clear) => {
                pending.clear();
                pending_since = None;
                flush_all(&mut in_flight);
            }
            Ok(SpeakerCmd::Shutdown) | Err(RecvTimeoutError::Disconnected) => break,
            Err(RecvTimeoutError::Timeout) => {
                reap_done(&mut in_flight);
                if !pending.is_empty() && pending_since.is_some_and(|t| t.elapsed() >= Duration::from_millis(65)) {
                    write_pending(&mut in_flight, &mut pending, &mut pending_since);
                }
            }
        }
    }

    pending.clear();
    flush_all(&mut in_flight);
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
        for _ in 0..50 {
            g.mark_played(4800);
        }
        let end = g.play_end_ms.load(Ordering::Acquire);
        assert!(end <= 5500, "play_end_ms drifted too high: {end}");
        assert!(g.is_active());

        g.mark_idle();
        assert!(g.is_active());
        std::thread::sleep(Duration::from_millis(ECHO_TAIL_MS + 40));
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
            std::thread::sleep(Duration::from_millis(20));
            g.mark_idle();
        }
        std::thread::sleep(Duration::from_millis(ECHO_TAIL_MS.saturating_sub(200) + 60));
        assert!(!g.is_active(), "repeated mark_idle ticks must not extend echo tail");
    }

    #[test]
    fn wasapi_iaudioclient3_probes_live_hardware_periods() {
        let com_ok = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) }.is_ok();
        let cap = unsafe { init_wasapi_shared(true) };
        let ren = unsafe { init_wasapi_shared(false) };
        if let Ok(c) = &cap {
            let ms = (c.period_frames as f64 * 1000.0) / c.sample_rate.max(1) as f64;
            println!(
                "WASAPI_MIC_PROBE: client3={} rate={}Hz ch={} period={}f ({ms:.2}ms) buf={}f",
                c.used_client3, c.sample_rate, c.channels, c.period_frames, c.buffer_frames
            );
        }
        if let Ok(r) = &ren {
            let ms = (r.period_frames as f64 * 1000.0) / r.sample_rate.max(1) as f64;
            println!(
                "WASAPI_SPK_PROBE: client3={} rate={}Hz ch={} period={}f ({ms:.2}ms) buf={}f",
                r.used_client3, r.sample_rate, r.channels, r.period_frames, r.buffer_frames
            );
        }
        drop(cap);
        drop(ren);
        if com_ok {
            unsafe { CoUninitialize() };
        }
        // Verify resampler continuity across 24k -> 48k and 48k -> 24k
        let mut up = ContinuousResampler::new(24_000, 48_000);
        let mut up_out = Vec::new();
        up.process_into(&[0.0, 0.5, 1.0, 0.5], &mut up_out);
        assert_eq!(up_out.len(), 8);
        let mut dn = ContinuousResampler::new(48_000, 24_000);
        let mut dn_out = Vec::new();
        dn.process_into(&up_out, &mut dn_out);
        assert_eq!(dn_out.len(), 4);
    }
}
