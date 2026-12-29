"""Optional local semantic end-of-turn detector using Pipecat Smart Turn v3.2 INT8.

Evaluates the last <= 8 seconds of 16 kHz mono PCM16 audio on CPU via ONNX Runtime
(~45 ms on Intel i5, zero GPU) to distinguish finished thoughts from mid-sentence
pauses across 23 languages including Hindi and English.

Model (BSD-2-Clause, ~8.7 MB):
  %LOCALAPPDATA%\\Freefall\\models\\smart-turn\\smart-turn-v3.2-cpu.onnx
"""

from __future__ import annotations

import math
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

RATE = 16_000
WINDOW_S = 8
WINDOW_SAMPLES = RATE * WINDOW_S
N_FFT = 400
HOP = 160
N_MELS = 80
N_FRAMES = 800  # 8s at 10ms hop


def default_model_path() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "Freefall" / "models" / "smart-turn" / "smart-turn-v3.2-cpu.onnx"
    return Path.home() / ".local" / "share" / "freefall" / "models" / "smart-turn" / "smart-turn-v3.2-cpu.onnx"


@dataclass(frozen=True)
class TurnPrediction:
    probability: float
    complete: bool
    latency_ms: float


def _hz_to_mel(hz: float) -> float:
    return 2595.0 * math.log10(1.0 + hz / 700.0)


def _mel_to_hz(mel: float) -> float:
    return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)


def _build_mel_filterbank(np: Any) -> Any:
    """Whisper-compatible 80-bin mel filterbank over 201 rFFT bins (0..8 kHz)."""
    n_freqs = N_FFT // 2 + 1
    m_min = _hz_to_mel(0.0)
    m_max = _hz_to_mel(RATE / 2.0)
    mels = np.linspace(m_min, m_max, N_MELS + 2, dtype=np.float32)
    hz = np.array([_mel_to_hz(float(m)) for m in mels], dtype=np.float32)
    freqs = np.linspace(0.0, RATE / 2.0, n_freqs, dtype=np.float32)
    fb = np.zeros((N_MELS, n_freqs), dtype=np.float32)
    for m in range(N_MELS):
        left, center, right = hz[m], hz[m + 1], hz[m + 2]
        up = (freqs - left) / max(1e-6, center - left)
        down = (right - freqs) / max(1e-6, right - center)
        tri = np.maximum(0.0, np.minimum(up, down))
        # Slaney-style area normalization matching WhisperFeatureExtractor.
        enorm = 2.0 / max(1e-6, right - left)
        fb[m] = tri * enorm
    return fb


class SmartTurnDetector:
    """CPU-only ONNX wrapper for `smart-turn-v3.2-cpu.onnx` (~8.7 MB)."""

    def __init__(self, model_path: Path | str | None = None, *, threshold: float = 0.5, threads: int = 2) -> None:
        self.model_path = Path(model_path) if model_path is not None else default_model_path()
        self.threshold = float(threshold)
        self._threads = max(1, int(threads))
        self._sess: Any = None
        self._input_name: str = "input_features"
        self._np: Any = None
        self._window: Any = None
        self._mel_fb: Any = None
        self._load_attempted = False

    @property
    def available(self) -> bool:
        return self.model_path.exists() and self.model_path.stat().st_size > 1_000_000

    def _ensure_loaded(self) -> bool:
        if self._sess is not None:
            return True
        if self._load_attempted or not self.available:
            return False
        self._load_attempted = True
        try:
            import numpy as np
            import onnxruntime as ort

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = self._threads
            opts.inter_op_num_threads = 1
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            sess = ort.InferenceSession(str(self.model_path), sess_options=opts, providers=["CPUExecutionProvider"])
            self._sess = sess
            self._input_name = sess.get_inputs()[0].name
            self._np = np
            self._window = np.hanning(N_FFT).astype(np.float32)
            self._mel_fb = _build_mel_filterbank(np)
            return True
        except Exception:
            return False

    def _extract_features(self, pcm16: bytes) -> Any:
        """Convert mono 16 kHz PCM16LE bytes to Whisper (1, 80, 800) float32 log-mel tensor."""
        np = self._np
        raw = np.frombuffer(pcm16[: len(pcm16) // 2 * 2], dtype=np.int16).astype(np.float32) / 32768.0
        if raw.size >= WINDOW_SAMPLES:
            wav = raw[-WINDOW_SAMPLES:]
        else:
            # Pad leading silence (matching Smart Turn training convention: speech at tail).
            wav = np.zeros(WINDOW_SAMPLES, dtype=np.float32)
            if raw.size > 0:
                wav[-raw.size :] = raw
        # Centered reflect/zero pad for N_FRAMES STFT frames.
        padded = np.pad(wav, (N_FFT // 2, N_FFT // 2), mode="constant")
        strides = (padded.strides[0] * HOP, padded.strides[0])
        frames = np.lib.stride_tricks.as_strided(padded, shape=(N_FRAMES, N_FFT), strides=strides)
        spec = np.fft.rfft(frames * self._window, n=N_FFT, axis=1)
        mag2 = (spec.real * spec.real + spec.imag * spec.imag).astype(np.float32)
        mel = self._mel_fb @ mag2.T  # (80, 800)
        log_mel = np.log10(np.maximum(mel, 1e-10))
        log_mel = np.maximum(log_mel, log_mel.max() - 8.0)
        log_mel = (log_mel + 4.0) / 4.0
        return log_mel[np.newaxis, :, :].astype(np.float32)

    def predict(self, pcm16: bytes) -> TurnPrediction | None:
        """Return end-of-turn prediction or None if optional model/runtime is absent."""
        if not self._ensure_loaded():
            return None
        t0 = time.perf_counter()
        feats = self._extract_features(pcm16)
        logits = self._sess.run(None, {self._input_name: feats})[0]
        raw = float(logits.flatten()[0])
        # Handle either probability output [0, 1] or raw logit.
        prob = raw if 0.0 <= raw <= 1.0 else (1.0 / (1.0 + math.exp(-max(-20.0, min(20.0, raw)))))
        ms = (time.perf_counter() - t0) * 1000.0
        return TurnPrediction(probability=prob, complete=(prob >= self.threshold), latency_ms=ms)
