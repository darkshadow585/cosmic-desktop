//! Pure-Rust WASAPI Loopback reference capture + NLMS Acoustic Echo Canceller (AEC).
//!
//! Captures Windows system render audio (YouTube, music, TTS, notifications) via
//! event-driven `AUDCLNT_STREAMFLAGS_LOOPBACK`, resamples to 24 kHz mono f32,
//! tracks speaker-to-mic delay via coarse cross-correlation, and runs a double-talk
//! safe NLMS adaptive filter to strip speaker echo from every 20 ms mic chunk
//! before it reaches `LiveAudioGate` or Gemini Live.
//!
//! Zero external C++ / WebRTC libraries required — uses `windows` crate APIs only.

use std::collections::VecDeque;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;

use windows::Win32::Foundation::{CloseHandle, WAIT_OBJECT_0};
use windows::Win32::Media::Audio::{
    AUDCLNT_BUFFERFLAGS_SILENT, AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
    AUDCLNT_STREAMFLAGS_LOOPBACK, IAudioCaptureClient, IAudioClient, IMMDeviceEnumerator,
    MMDeviceEnumerator, WAVEFORMATEX, WAVEFORMATEXTENSIBLE, eConsole, eRender,
};
use windows::Win32::System::Com::{CLSCTX_ALL, COINIT_MULTITHREADED, CoCreateInstance, CoInitializeEx, CoUninitialize};
use windows::Win32::System::Threading::{CreateEventW, WaitForSingleObject};

use super::audio::{MmcssGuard, SAMPLE_RATE};

/// Ring capacity (~300 ms at 24 kHz) so speaker->room->mic delay is always covered.
const REF_RING_CAP: usize = (SAMPLE_RATE as usize) * 3 / 10;
/// Adaptive filter length (768 taps at 24 kHz = 32 ms room reverberation tail).
const FILTER_TAPS: usize = 768;
/// Maximum speaker-to-mic delay search window (~60 ms at 24 kHz).
const MAX_DELAY_SAMPLES: usize = 1440;
/// History stored inside `NlmsAec` (delay window + filter tail + safety margin).
const AEC_HIST_LEN: usize = MAX_DELAY_SAMPLES + FILTER_TAPS + 512;
const WAVE_FORMAT_IEEE_FLOAT: u16 = 3;
const WAVE_FORMAT_EXTENSIBLE: u16 = 0xFFFE;
/// IEEE float subtype GUID (`00000003-0000-0010-8000-00aa00389b71`).
const KSDATAFORMAT_SUBTYPE_IEEE_FLOAT_DATA1: u32 = 0x0000_0003;

/// Thread-safe bounded ring holding recent mono 24 kHz render reference samples (`-1.0..=1.0`).
#[derive(Clone)]
pub struct LoopbackRef {
    buf: Arc<Mutex<VecDeque<f32>>>,
    active: Arc<AtomicBool>,
}

impl Default for LoopbackRef {
    fn default() -> Self {
        Self::new()
    }
}

impl LoopbackRef {
    pub fn new() -> Self {
        Self {
            buf: Arc::new(Mutex::new(VecDeque::with_capacity(REF_RING_CAP))),
            active: Arc::new(AtomicBool::new(false)),
        }
    }

    pub fn is_active(&self) -> bool {
        self.active.load(Ordering::Acquire)
    }

    pub fn push(&self, samples: &[f32]) {
        if samples.is_empty() {
            return;
        }
        if let Ok(mut q) = self.buf.lock() {
            for &s in samples {
                if q.len() >= REF_RING_CAP {
                    q.pop_front();
                }
                q.push_back(s);
            }
        }
    }

    /// Pop up to `count` aligned reference samples (zero-padded at head if underrun).
    pub fn drain_aligned(&self, count: usize) -> Vec<f32> {
        let mut out = vec![0.0f32; count];
        if let Ok(mut q) = self.buf.lock() {
            // If loopback fell slightly behind (burst), keep only the freshest tail.
            if q.len() > count * 4 {
                let drop_n = q.len() - count * 2;
                q.drain(..drop_n);
            }
            let avail = q.len().min(count);
            let start = count - avail;
            for i in 0..avail {
                if let Some(v) = q.pop_front() {
                    out[start + i] = v;
                }
            }
        }
        out
    }

    /// Peak-normalized RMS of the latest reference slice (quick check if audio is playing).
    pub fn latest_rms(&self, window: usize) -> f32 {
        if let Ok(q) = self.buf.lock() {
            let n = q.len().min(window);
            if n == 0 {
                return 0.0;
            }
            let start = q.len() - n;
            let mut sum = 0.0f32;
            for i in start..q.len() {
                let v = q[i];
                sum += v * v;
            }
            (sum / n as f32).sqrt()
        } else {
            0.0
        }
    }
}

/// Manages the background WASAPI loopback capture thread (best-effort, never panics).
pub struct LoopbackCapture {
    reference: LoopbackRef,
    stop_flag: Arc<AtomicBool>,
    handle: Option<JoinHandle<()>>,
}

impl LoopbackCapture {
    pub fn start() -> Result<Self, String> {
        let reference = LoopbackRef::new();
        let ref_worker = reference.clone();
        let stop_flag = Arc::new(AtomicBool::new(false));
        let stop_worker = stop_flag.clone();
        let handle = std::thread::Builder::new()
            .name("cosmic-wasapi-loopback".into())
            .spawn(move || run_loopback_thread(ref_worker, stop_worker))
            .map_err(|e| format!("loopback thread: {e}"))?;
        Ok(Self {
            reference,
            stop_flag,
            handle: Some(handle),
        })
    }

    pub fn reference(&self) -> LoopbackRef {
        self.reference.clone()
    }
}

impl Drop for LoopbackCapture {
    fn drop(&mut self) {
        self.stop_flag.store(true, Ordering::Release);
        if let Some(h) = self.handle.take() {
            let _ = h.join();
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

/// Convert interleaved PCM bytes (float32 or pcm16) to mono f32 resampled to `SAMPLE_RATE`.
fn decode_to_mono_24k(bytes: &[u8], frames: usize, channels: usize, bits: u16, is_float: bool, src_rate: u32) -> Vec<f32> {
    if frames == 0 || channels == 0 || src_rate == 0 {
        return Vec::new();
    }
    let mut mono = Vec::with_capacity(frames);
    if is_float && bits == 32 {
        let frame_bytes = channels * 4;
        for f in 0..frames {
            let off = f * frame_bytes;
            if off + frame_bytes > bytes.len() {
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
        let frame_bytes = channels * 2;
        for f in 0..frames {
            let off = f * frame_bytes;
            if off + frame_bytes > bytes.len() {
                break;
            }
            let mut sum = 0.0f32;
            for ch in 0..channels {
                let c = off + ch * 2;
                let s = i16::from_le_bytes([bytes[c], bytes[c + 1]]) as f32 / 32768.0;
                sum += s;
            }
            mono.push((sum / channels as f32).clamp(-1.0, 1.0));
        }
    } else {
        return Vec::new();
    }
    if src_rate == SAMPLE_RATE || mono.is_empty() {
        return mono;
    }
    let dst_len = ((mono.len() as u64 * u64::from(SAMPLE_RATE)) / u64::from(src_rate)).max(1) as usize;
    let ratio = src_rate as f64 / SAMPLE_RATE as f64;
    let mut out = Vec::with_capacity(dst_len);
    for i in 0..dst_len {
        let x = i as f64 * ratio;
        let j = x as usize;
        let frac = (x - j as f64) as f32;
        let s0 = mono[j.min(mono.len() - 1)];
        let s1 = mono[(j + 1).min(mono.len() - 1)];
        out.push(s0 + (s1 - s0) * frac);
    }
    out
}

fn run_loopback_thread(reference: LoopbackRef, stop_flag: Arc<AtomicBool>) {
    let _mmcss = MmcssGuard::enter_pro_audio();
    // SAFETY: Balanced COM init/uninit inside dedicated worker thread.
    unsafe {
        let com_hr = CoInitializeEx(None, COINIT_MULTITHREADED);
        let need_uninit = com_hr.is_ok();
        let res = run_loopback_inner(&reference, &stop_flag);
        reference.active.store(false, Ordering::Release);
        if let Err(e) = res {
            eprintln!("[cosmic-aec] WASAPI loopback inactive: {e}");
        }
        if need_uninit {
            CoUninitialize();
        }
    }
}

unsafe fn run_loopback_inner(reference: &LoopbackRef, stop_flag: &AtomicBool) -> Result<(), String> {
    let enumerator: IMMDeviceEnumerator =
        unsafe { CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL) }.map_err(|e| format!("enumerator: {e}"))?;
    let device = unsafe { enumerator.GetDefaultAudioEndpoint(eRender, eConsole) }
        .map_err(|e| format!("default render endpoint: {e}"))?;
    let client: IAudioClient =
        unsafe { device.Activate(CLSCTX_ALL, None) }.map_err(|e| format!("activate IAudioClient: {e}"))?;
    let fmt_ptr = unsafe { client.GetMixFormat() }.map_err(|e| format!("GetMixFormat: {e}"))?;
    if fmt_ptr.is_null() {
        return Err("null mix format".into());
    }
    let fmt = unsafe { *fmt_ptr };
    let is_float = is_float_format(fmt_ptr);
    let src_rate = fmt.nSamplesPerSec;
    let channels = fmt.nChannels as usize;
    let bits = fmt.wBitsPerSample;

    // 40 ms shared loopback buffer (100-ns units).
    let buf_duration_hns: i64 = 400_000;
    let init_res = unsafe {
        client.Initialize(
            AUDCLNT_SHAREMODE_SHARED,
            AUDCLNT_STREAMFLAGS_LOOPBACK | AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
            buf_duration_hns,
            0,
            fmt_ptr,
            None,
        )
    };
    if let Err(e) = init_res {
        unsafe { windows::Win32::System::Com::CoTaskMemFree(Some(fmt_ptr.cast())) };
        return Err(format!("Initialize loopback: {e}"));
    }
    let event = unsafe { CreateEventW(None, false, false, None) }.map_err(|e| format!("CreateEventW: {e}"))?;
    if let Err(e) = unsafe { client.SetEventHandle(event) } {
        unsafe {
            let _ = CloseHandle(event);
            windows::Win32::System::Com::CoTaskMemFree(Some(fmt_ptr.cast()));
        }
        return Err(format!("SetEventHandle: {e}"));
    }
    let cap: IAudioCaptureClient = match unsafe { client.GetService() } {
        Ok(c) => c,
        Err(e) => {
            unsafe {
                let _ = CloseHandle(event);
                windows::Win32::System::Com::CoTaskMemFree(Some(fmt_ptr.cast()));
            }
            return Err(format!("GetService capture: {e}"));
        }
    };
    if let Err(e) = unsafe { client.Start() } {
        unsafe {
            let _ = CloseHandle(event);
            windows::Win32::System::Com::CoTaskMemFree(Some(fmt_ptr.cast()));
        }
        return Err(format!("Start loopback: {e}"));
    }

    reference.active.store(true, Ordering::Release);
    let block_align = fmt.nBlockAlign as usize;

    while !stop_flag.load(Ordering::Acquire) {
        let wait = unsafe { WaitForSingleObject(event, 40) };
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
                if (flags & AUDCLNT_BUFFERFLAGS_SILENT.0 as u32) != 0 || data_ptr.is_null() {
                    let silent_n = ((num_frames as u64 * u64::from(SAMPLE_RATE)) / u64::from(src_rate.max(1))) as usize;
                    reference.push(&vec![0.0f32; silent_n.min(2400)]);
                } else {
                    let byte_len = num_frames as usize * block_align;
                    let slice = unsafe { std::slice::from_raw_parts(data_ptr, byte_len) };
                    let mono24 = decode_to_mono_24k(slice, num_frames as usize, channels, bits, is_float, src_rate);
                    reference.push(&mono24);
                }
            }
            let _ = unsafe { cap.ReleaseBuffer(num_frames) };
        }
    }

    unsafe {
        let _ = client.Stop();
        let _ = CloseHandle(event);
        windows::Win32::System::Com::CoTaskMemFree(Some(fmt_ptr.cast()));
    }
    Ok(())
}

/// Pure-Rust double-talk-safe NLMS adaptive echo canceller with hysteresis delay tracking
/// and smooth residual suppression envelope (zero pumping/flicker).
pub struct NlmsAec {
    weights: Vec<f32>,
    ref_hist: Vec<f32>,
    mic_hist: Vec<f32>,
    delay: usize,
    pending_delay: usize,
    pending_votes: u8,
    res_gain: f32,
    chunk_counter: u64,
    mu: f32,
    eps: f32,
}

impl Default for NlmsAec {
    fn default() -> Self {
        Self::new()
    }
}

impl NlmsAec {
    pub fn new() -> Self {
        Self {
            weights: vec![0.0f32; FILTER_TAPS],
            ref_hist: vec![0.0f32; AEC_HIST_LEN],
            mic_hist: vec![0.0f32; AEC_HIST_LEN],
            delay: 0,
            pending_delay: 0,
            pending_votes: 0,
            res_gain: 1.0,
            chunk_counter: 0,
            mu: 0.25,
            eps: 1e-3,
        }
    }

    pub fn estimated_delay(&self) -> usize {
        self.delay
    }

    /// Update coarse delay estimate via downsampled cross-correlation over `0..MAX_DELAY_SAMPLES`.
    /// Uses 3-vote hysteresis (after initial lock) so random noise never resets weights or flickers.
    fn update_delay(&mut self) {
        let len = self.ref_hist.len();
        let corr_win = 960.min(len - MAX_DELAY_SAMPLES);
        let mic_start = len - corr_win;
        let mut best_lag = self.delay;
        let mut best_score = 0.0f32;
        for lag in (0..=MAX_DELAY_SAMPLES).step_by(8) {
            let ref_start = mic_start - lag;
            let mut dot = 0.0f32;
            for i in (0..corr_win).step_by(4) {
                dot += self.mic_hist[mic_start + i] * self.ref_hist[ref_start + i];
            }
            let score = dot.abs();
            if score > best_score {
                best_score = score;
                best_lag = lag;
            }
        }
        if best_score <= 0.025 {
            self.pending_votes = 0;
            return;
        }
        if best_lag.abs_diff(self.delay) < 24 {
            self.pending_votes = 0;
            return;
        }
        // First lock adapts immediately; subsequent shifts need 3 consistent votes (~480 ms).
        if self.delay == 0 {
            self.delay = best_lag;
            self.weights.fill(0.0);
            self.pending_votes = 0;
            return;
        }
        if best_lag.abs_diff(self.pending_delay) <= 16 {
            self.pending_votes = self.pending_votes.saturating_add(1);
            if self.pending_votes >= 3 {
                self.delay = best_lag;
                self.weights.fill(0.0);
                self.pending_votes = 0;
            }
        } else {
            self.pending_delay = best_lag;
            self.pending_votes = 1;
        }
    }
}

/// Detailed AEC output so `LiveAudioGate` can distinguish external system media
/// playback (e.g. YouTube songs out of laptop speakers) from actual near-end user speech.
#[derive(Debug, Clone, Copy)]
pub struct AecOutput {
    pub rms_level: f64,
    pub speaker_active: bool,
    pub near_end_speech: bool,
    pub speaker_rms: f32,
}

/// Process one mic PCM16 chunk in-place against aligned render reference samples (`-1..=1`).
/// Returns updated normalized RMS (same scale as `audio::compute_rms_level`).
impl NlmsAec {
    pub fn process(&mut self, mic_i16: &mut [i16], ref_f32: &[f32]) -> f64 {
        self.process_detailed(mic_i16, ref_f32).rms_level
    }

    pub fn process_detailed(&mut self, mic_i16: &mut [i16], ref_f32: &[f32]) -> AecOutput {
        let n = mic_i16.len();
        if n == 0 || ref_f32.is_empty() {
            return AecOutput {
                rms_level: super::audio::compute_rms_level(mic_i16),
                speaker_active: false,
                near_end_speech: true,
                speaker_rms: 0.0,
            };
        }
        let m = ref_f32.len().min(n);

        // Append chunk into rolling histories (shift left efficiently with copy_within).
        let rlen = self.ref_hist.len();
        let keep = rlen - m;
        self.ref_hist.copy_within(m..rlen, 0);
        self.mic_hist.copy_within(m..rlen, 0);
        for i in 0..m {
            self.ref_hist[keep + i] = ref_f32[i].clamp(-1.0, 1.0);
            self.mic_hist[keep + i] = mic_i16[i] as f32 / 32768.0;
        }

        // Compute chunk energies for double-talk detection & silence skip.
        let mut ref_sq = 0.0f32;
        let mut mic_sq = 0.0f32;
        for i in 0..m {
            let r = self.ref_hist[keep + i];
            let x = self.mic_hist[keep + i];
            ref_sq += r * r;
            mic_sq += x * x;
        }
        let ref_rms = (ref_sq / m as f32).sqrt();
        let mic_rms = (mic_sq / m as f32).sqrt();

        // Also check recent 80 ms speaker history so room-reverb tails stay guarded.
        let tail_win = (m * 4).min(rlen);
        let tail_start = rlen - tail_win;
        let mut tail_sq = 0.0f32;
        for &r in &self.ref_hist[tail_start..] {
            tail_sq += r * r;
        }
        let tail_rms = (tail_sq / tail_win as f32).sqrt();
        let eff_ref_rms = ref_rms.max(tail_rms);

        // Fast bypass when speaker is silent (saves 100% DSP CPU during normal quiet chat!).
        if eff_ref_rms < 0.002 {
            // Smoothly restore residual gain back to 1.0 when speaker is quiet.
            if (self.res_gain - 1.0).abs() > 0.002 {
                self.res_gain = (self.res_gain + 0.15).min(1.0);
            }
            return AecOutput {
                rms_level: super::audio::compute_rms_level(mic_i16),
                speaker_active: false,
                near_end_speech: true,
                speaker_rms: eff_ref_rms,
            };
        }

        self.chunk_counter += 1;
        if self.chunk_counter % 8 == 1 {
            self.update_delay();
        }

        // Double-talk guard: freeze adaptation if mic is much louder than speaker reference.
        let double_talk = mic_rms > (eff_ref_rms * 2.2 + 0.04);
        let mu = if double_talk { 0.0 } else { self.mu };

        let mut err_sq = 0.0f32;
        for i in 0..m {
            let ref_end = keep + i + 1;
            let delayed_end = ref_end.saturating_sub(self.delay);
            if delayed_end < FILTER_TAPS {
                continue;
            }
            let x_slice = &self.ref_hist[delayed_end - FILTER_TAPS..delayed_end];
            // Predict echo y_hat = w^T x and compute input power x^T x.
            let mut y_hat = 0.0f32;
            let mut norm = self.eps;
            for k in 0..FILTER_TAPS {
                let xk = x_slice[FILTER_TAPS - 1 - k];
                y_hat += self.weights[k] * xk;
                norm += xk * xk;
            }
            let d = mic_i16[i] as f32 / 32768.0;
            let err = d - y_hat;
            err_sq += err * err;

            if mu > 0.0 {
                let step = (mu * err) / norm;
                for k in 0..FILTER_TAPS {
                    self.weights[k] += step * x_slice[FILTER_TAPS - 1 - k];
                }
            }

            let out = err.clamp(-1.0, 1.0);
            mic_i16[i] = (out * 32767.0).round() as i16;
        }

        let err_rms = (err_sq / m as f32).sqrt();
        let speaker_active = eff_ref_rms > 0.012;
        // Near-end human speech clearly rises above residual speaker reverb/nonlinear bleed.
        let near_end_speech = !speaker_active
            || double_talk
            || err_rms > (eff_ref_rms * 0.85 + 0.048);

        // Smooth residual echo suppressor envelope (avoids audible step-gain flickering/pumping
        // AND suppresses loud YouTube/music bleed so lyrics never trigger ghost commands).
        let target_gain = if speaker_active && !near_end_speech {
            if err_rms < mic_rms * 0.65 && err_rms < 0.035 {
                0.08f32
            } else {
                0.14f32
            }
        } else {
            1.0f32
        };
        if (self.res_gain - 1.0).abs() > 0.002 || (target_gain - 1.0).abs() > 0.002 {
            let alpha = if target_gain < self.res_gain { 0.018f32 } else { 0.045f32 };
            for s in mic_i16.iter_mut().take(m) {
                self.res_gain += (target_gain - self.res_gain) * alpha;
                *s = (*s as f32 * self.res_gain).round() as i16;
            }
        }

        AecOutput {
            rms_level: super::audio::compute_rms_level(mic_i16),
            speaker_active,
            near_end_speech,
            speaker_rms: eff_ref_rms,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Instant;

    #[test]
    fn nlms_aec_achieves_strong_erle_on_delayed_speaker_echo() {
        let mut aec = NlmsAec::new();
        let delay = 600usize; // 25 ms acoustic delay at 24 kHz
        let total = 24_000 * 3; // 3 seconds of simulated YouTube music
        let mut speaker = vec![0.0f32; total];
        let mut state: u32 = 0x1234_5678;
        for (i, s) in speaker.iter_mut().enumerate() {
            // Mix pseudo-noise + harmonic tones resembling music/speech bandwidth.
            state = state.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
            let noise = ((state >> 9) as f32 / (1u32 << 22) as f32) - 1.0;
            let tone = (i as f32 * 0.07).sin() * 0.25 + (i as f32 * 0.13).cos() * 0.15;
            *s = (noise * 0.35 + tone).clamp(-0.9, 0.9);
        }

        // Simulated room impulse response (delayed direct path + 2 weak reflections).
        let mut mic_raw = vec![0i16; total];
        for i in 0..total {
            let e0 = if i >= delay { 0.45 * speaker[i - delay] } else { 0.0 };
            let e1 = if i >= delay + 32 { 0.18 * speaker[i - delay - 32] } else { 0.0 };
            let e2 = if i >= delay + 96 { -0.09 * speaker[i - delay - 96] } else { 0.0 };
            mic_raw[i] = ((e0 + e1 + e2).clamp(-1.0, 1.0) * 32767.0) as i16;
        }

        let chunk = 480usize; // 20 ms
        let mut in_pow = 0.0f64;
        let mut out_pow = 0.0f64;
        let mut cpu_ms_samples = Vec::new();
        for (idx, pos) in (0..total).step_by(chunk).enumerate() {
            let end = (pos + chunk).min(total);
            let mut buf = mic_raw[pos..end].to_vec();
            let before: f64 = buf.iter().map(|&s| (s as f64 / 32768.0).powi(2)).sum();
            let t0 = Instant::now();
            let _ = aec.process(&mut buf, &speaker[pos..end]);
            let elapsed = t0.elapsed().as_secs_f64() * 1000.0;
            if idx >= 100 {
                // Measure steady-state ERLE after initial convergence (~2s).
                let after: f64 = buf.iter().map(|&s| (s as f64 / 32768.0).powi(2)).sum();
                in_pow += before;
                out_pow += after;
                cpu_ms_samples.push(elapsed);
            }
        }
        let erle_db = 10.0 * (in_pow / out_pow.max(1e-12)).log10();
        let avg_cpu = cpu_ms_samples.iter().sum::<f64>() / cpu_ms_samples.len().max(1) as f64;
        println!(
            "NLMS_AEC_BENCH: ERLE={erle_db:.1} dB | avg_cpu={avg_cpu:.2} ms/20ms_chunk | delay_est={}",
            aec.estimated_delay()
        );
        assert!(erle_db >= 12.0, "expected >=12 dB ERLE on delayed echo, got {erle_db:.1} dB");
    }

    #[test]
    fn nlms_aec_preserves_near_end_speech_during_double_talk() {
        let mut aec = NlmsAec::new();
        let total = 24_000 * 2;
        let mut speaker = vec![0.0f32; total];
        for (i, s) in speaker.iter_mut().enumerate() {
            *s = (i as f32 * 0.05).sin() * 0.2;
        }
        let chunk = 480usize;
        let mut speech_in_pow = 0.0f64;
        let mut speech_out_pow = 0.0f64;
        for pos in (0..total).step_by(chunk) {
            let end = (pos + chunk).min(total);
            let mut buf = vec![0i16; end - pos];
            for i in pos..end {
                let echo = 0.3 * speaker[i];
                let user = if i >= 24_000 { (i as f32 * 0.19).sin() * 0.65 } else { 0.0 };
                if i >= 24_000 {
                    speech_in_pow += (user as f64).powi(2);
                }
                buf[i - pos] = ((echo + user).clamp(-1.0, 1.0) * 32767.0) as i16;
            }
            let _ = aec.process(&mut buf, &speaker[pos..end]);
            if pos >= 24_000 {
                speech_out_pow += buf.iter().map(|&s| (s as f64 / 32768.0).powi(2)).sum::<f64>();
            }
        }
        let ratio = speech_out_pow / speech_in_pow.max(1e-12);
        println!("NLMS_AEC_DOUBLE_TALK: speech_energy_ratio={ratio:.2}");
        assert!(ratio >= 0.45, "near-end speech was over-suppressed: ratio={ratio:.2}");
    }

    #[test]
    fn nlms_aec_flags_external_media_bleed_as_non_speech_and_allows_near_end_voice() {
        let mut aec = NlmsAec::new();
        let delay = 480usize;
        let total = 24_000 * 2;
        let mut speaker = vec![0.0f32; total];
        for (i, s) in speaker.iter_mut().enumerate() {
            *s = ((i as f32 * 0.05).sin() * 0.35 + (i as f32 * 0.19).cos() * 0.25).clamp(-0.85, 0.85);
        }
        // Simulate YouTube music leaking into laptop mic with nonlinear reverb (NO human speaking).
        let mut bleed_flagged = 0usize;
        let mut chunks_after_converge = 0usize;
        for start in (0..total).step_by(480) {
            let end = (start + 480).min(total);
            let mut mic = vec![0i16; end - start];
            for i in start..end {
                let echo = if i >= delay {
                    let s1 = speaker[i - delay] * 0.45;
                    let s2 = if i >= delay + 140 { speaker[i - delay - 140] * 0.15 } else { 0.0 };
                    (s1 + s2).clamp(-0.95, 0.95)
                } else {
                    0.0
                };
                mic[i - start] = (echo * 32767.0).round() as i16;
            }
            let out = aec.process_detailed(&mut mic, &speaker[start..end]);
            if start >= 24_000 {
                chunks_after_converge += 1;
                if out.speaker_active && !out.near_end_speech {
                    bleed_flagged += 1;
                }
            }
        }
        assert!(
            bleed_flagged * 100 / chunks_after_converge.max(1) >= 85,
            "expected YouTube speaker bleed to be flagged as media-only ({bleed_flagged}/{chunks_after_converge})"
        );
    }
}
