# pyright: reportMissingImports=false
"""Speech detection and smooth music ducking.

``webrtcvad`` is fed 10 ms mono frames that have been band-passed to 300–3400 Hz, the
telephone/speech band used by the spec. The ducker moves ``MediaPlayer.Volume`` between
0.85 and 0.15 with an exponential ramp and a 1.2 s release delay.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass

import numpy as np

from .protocol import (
    CHANNELS,
    DUCK_RELEASE_S,
    DUCK_VOLUME,
    FRAME_MS,
    NORMAL_VOLUME,
    SAMPLE_RATE,
    SAMPLES_PER_FRAME,
)

log = logging.getLogger(__name__)

SPEECH_LOW_HZ = 300.0
SPEECH_HIGH_HZ = 3400.0
DEFAULT_RAMP_TAU = 0.08
VAD_AGGRESSIVENESS = 2
VAD_FRAME_MS = 10


def _biquad_coefficients(
    kind: str, cutoff_hz: float, fs: float, q: float = 0.7071
) -> tuple[float, float, float, float, float]:
    """RBJ cookbook high/low-pass coefficients, normalised by a0."""
    w0 = 2.0 * math.pi * cutoff_hz / fs
    cos_w0 = math.cos(w0)
    sin_w0 = math.sin(w0)
    alpha = sin_w0 / (2.0 * q)
    if kind == "lowpass":
        b0 = (1.0 - cos_w0) / 2.0
        b1 = 1.0 - cos_w0
        b2 = b0
    elif kind == "highpass":
        b0 = (1.0 + cos_w0) / 2.0
        b1 = -(1.0 + cos_w0)
        b2 = b0
    else:  # pragma: no cover - internal misuse guard
        raise ValueError(kind)
    a0 = 1.0 + alpha
    a1 = -2.0 * cos_w0
    a2 = 1.0 - alpha
    return b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0


class _Biquad:
    """Direct-form-II-transposed biquad with persistent state."""

    __slots__ = ("a1", "a2", "b0", "b1", "b2", "z1", "z2")

    def __init__(
        self, kind: str, cutoff_hz: float, fs: float, q: float = 0.7071
    ) -> None:
        self.b0, self.b1, self.b2, self.a1, self.a2 = _biquad_coefficients(
            kind, cutoff_hz, fs, q
        )
        self.z1 = 0.0
        self.z2 = 0.0

    def process(self, samples: np.ndarray) -> np.ndarray:
        output = np.empty_like(samples, dtype=np.float64)
        z1, z2 = self.z1, self.z2
        b0, b1, b2, a1, a2 = self.b0, self.b1, self.b2, self.a1, self.a2
        # The recurrence is inherently sequential; 480 samples at 100 Hz is cheap.
        for index, sample in enumerate(samples):
            value = b0 * sample + z1
            z1 = b1 * sample - a1 * value + z2
            z2 = b2 * sample - a2 * value
            output[index] = value
        self.z1, self.z2 = z1, z2
        return output


class SpeechBandFilter:
    """300–3400 Hz band-pass over int16 stereo frames, output mono float."""

    def __init__(self, fs: int = SAMPLE_RATE) -> None:
        self._highpass = _Biquad("highpass", SPEECH_LOW_HZ, fs)
        self._lowpass = _Biquad("lowpass", SPEECH_HIGH_HZ, fs)

    def process(self, frame: bytes) -> np.ndarray:
        if len(frame) % (CHANNELS * 2):
            raise ValueError("frame must be interleaved 16-bit stereo")
        samples = np.frombuffer(frame, dtype=np.int16).astype(np.float64)
        if CHANNELS > 1:
            samples = samples.reshape(-1, CHANNELS).mean(axis=1)
        filtered = self._lowpass.process(self._highpass.process(samples))
        return filtered

    def reset(self) -> None:
        self._highpass = _Biquad("highpass", SPEECH_LOW_HZ, SAMPLE_RATE)
        self._lowpass = _Biquad("lowpass", SPEECH_HIGH_HZ, SAMPLE_RATE)


class SpeechDetector:
    """Band-passed webrtcvad with an energy fallback if the extension is missing."""

    def __init__(self, aggressiveness: int = VAD_AGGRESSIVENESS) -> None:
        self.filter = SpeechBandFilter()
        self.aggressiveness = aggressiveness
        self._vad = None
        try:
            import webrtcvad

            self._vad = webrtcvad.Vad(aggressiveness)
            self.backend = "webrtcvad"
        except (ImportError, OSError, RuntimeError) as exc:  # pragma: no cover
            log.warning("webrtcvad unavailable (%s); using energy VAD", exc)
            self.backend = "energy"

    def is_speech(self, frame: bytes) -> bool:
        filtered = self.filter.process(frame)
        if filtered.size == 0:
            return False
        if self._vad is not None:
            pcm = np.clip(filtered, -32768, 32767).astype(np.int16).tobytes()
            try:
                return bool(self._vad.is_speech(pcm, SAMPLE_RATE))
            except (ValueError, OSError):
                return False
        rms = float(np.sqrt(np.mean(np.square(filtered)))) / 32768.0
        return rms > 10 ** (-40 / 20)  # -40 dBFS


@dataclass(frozen=True)
class DuckEvent:
    timestamp: float
    activity: bool
    volume: float


class DialogueDucker:
    """Maps speech/subtitle activity to a smoothly ramped target volume."""

    def __init__(
        self,
        normal_volume: float = NORMAL_VOLUME,
        duck_volume: float = DUCK_VOLUME,
        release_delay: float = DUCK_RELEASE_S,
        ramp_tau: float = DEFAULT_RAMP_TAU,
        initial_volume: float | None = None,
    ) -> None:
        self.normal_volume = normal_volume
        self.duck_volume = duck_volume
        self.release_delay = release_delay
        self.ramp_tau = ramp_tau
        self.volume = normal_volume if initial_volume is None else initial_volume
        self.target = self.volume
        self.last_activity: float | None = None
        self._last_now: float | None = None
        self._active = False
        self.events: list[DuckEvent] = []

    @property
    def ducking(self) -> bool:
        return self.target <= (self.normal_volume + self.duck_volume) / 2.0

    def update(self, now: float, speech: bool = False, subtitle: bool = False) -> float:
        active = bool(speech or subtitle)
        if active:
            self.last_activity = now
            self.target = self.duck_volume
        elif (
            self.last_activity is None or now - self.last_activity >= self.release_delay
        ):
            self.target = self.normal_volume

        if active != self._active:
            self._active = active
            self.events.append(DuckEvent(now, active, self.target))
            log.info(
                "dialogue %s → target %.2f", "START" if active else "END", self.target
            )

        if self._last_now is None:
            self._last_now = now
        else:
            dt = max(0.0, min(now - self._last_now, 0.25))
            self._last_now = now
            if dt > 0.0 and self.volume != self.target:
                alpha = 1.0 - math.exp(-dt / max(1e-3, self.ramp_tau))
                self.volume += (self.target - self.volume) * alpha
                if abs(self.target - self.volume) < 0.002:
                    self.volume = self.target
        return self.volume

    def force(self, volume: float) -> float:
        self.volume = volume
        self.target = volume
        return self.volume

    def reset(self) -> None:
        self.volume = self.normal_volume
        self.target = self.normal_volume
        self.last_activity = None
        self._last_now = None
        self._active = False
        self.events.clear()


def synthetic_speech_frame(
    frame_index: int, amplitude: float = 0.55, seed: int = 11
) -> bytes:
    """Voice-like harmonic frame (used by tests and ``--simulate``)."""
    rng = np.random.default_rng(seed + frame_index)
    t = np.arange(SAMPLES_PER_FRAME, dtype=np.float64) / SAMPLE_RATE
    t = t + frame_index * (SAMPLES_PER_FRAME / SAMPLE_RATE)
    f0 = 125.0 + 9.0 * np.sin(2.0 * math.pi * 2.4 * t)
    signal = np.zeros_like(t)
    for harmonic in range(1, 26):
        signal += (1.0 / harmonic) * np.sin(
            2.0 * math.pi * harmonic * f0 * t + harmonic * 0.37
        )
    # Syllabic envelope keeps the VAD interested without flat-line tones.
    envelope = 0.35 + 0.65 * np.abs(np.sin(2.0 * math.pi * 3.2 * t))
    signal *= envelope
    signal += rng.normal(0.0, 0.01, signal.shape)
    signal /= max(1e-9, float(np.max(np.abs(signal))))
    mono = np.clip(signal * amplitude * 32767.0, -32768, 32767).astype(np.int16)
    stereo = np.repeat(mono[:, None], CHANNELS, axis=1).reshape(-1)
    return stereo.tobytes()


def synthetic_silence_frame(frame_index: int) -> bytes:
    """Digital silence; any dither would be amplified into VAD false positives."""
    return np.zeros(SAMPLES_PER_FRAME * CHANNELS, dtype=np.int16).tobytes()


class MicrophoneSpeechSource:
    """Capture 10 ms frames from an input device (BlackHole loopback by default)."""

    name = "microphone"

    def __init__(self, device: int | None = None) -> None:
        import sounddevice as sd

        from .audio_streamer import find_blackhole_device

        index = device if device is not None else find_blackhole_device(sd)
        if index is None:
            try:
                index = int(sd.default.device[0])
            except (TypeError, IndexError, ValueError) as exc:
                raise RuntimeError("no input device for speech detection") from exc
        self.device_index = index
        info = sd.query_devices(index)
        max_channels = int(info["max_input_channels"])
        self.channels = max(1, min(CHANNELS, max_channels))
        self._stream = sd.RawInputStream(
            samplerate=SAMPLE_RATE,
            blocksize=SAMPLES_PER_FRAME,
            device=index,
            channels=self.channels,
            dtype="int16",
        )
        self._stream.start()

    def frames(self) -> Iterator[bytes]:
        while True:
            data, _overflow = self._stream.read(SAMPLES_PER_FRAME)
            payload = bytes(data)
            if self.channels == CHANNELS:
                yield payload
                continue
            samples = np.frombuffer(payload, dtype=np.int16)
            if self.channels == 1:
                # The speech detector expects interleaved stereo frames.
                stereo = np.repeat(samples, CHANNELS)
            else:
                stereo = samples.reshape(-1, self.channels)[:, :CHANNELS]
            yield stereo.astype(np.int16, copy=False).tobytes()

    def close(self) -> None:
        try:
            self._stream.stop()
            self._stream.close()
        except Exception:  # pragma: no cover
            log.debug("error closing speech stream", exc_info=True)


class SimulatedSpeechSource:
    """Deterministic speech/silence frames on a wall-clock timeline."""

    name = "simulated-speech"

    def __init__(
        self, speech_start: float, speech_end: float, start_time: float
    ) -> None:
        self.speech_start = speech_start
        self.speech_end = speech_end
        self.start_time = start_time
        self._stop = threading.Event()

    def active_at(self, elapsed: float) -> bool:
        return self.speech_start <= elapsed <= self.speech_end

    def frames(self) -> Iterator[bytes]:
        index = 0
        while not self._stop.is_set():
            target = self.start_time + (index + 1) * FRAME_MS / 1000.0
            delay = target - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            elapsed = time.monotonic() - self.start_time
            yield (
                synthetic_speech_frame(index)
                if self.active_at(elapsed)
                else synthetic_silence_frame(index)
            )
            index += 1

    def close(self) -> None:
        self._stop.set()


class SpeechMonitor:
    """Runs a :class:`SpeechDetector` over a frame source in a background thread."""

    def __init__(
        self,
        source: object,
        detector: SpeechDetector | None = None,
        hold_frames: int = 3,
    ) -> None:
        self.source = source
        self.detector = detector or SpeechDetector()
        self.hold_frames = hold_frames
        self._speaking = False
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.raw_hits = 0
        self.frames = 0

    @property
    def speaking(self) -> bool:
        with self._lock:
            return self._speaking

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name="speech-monitor", daemon=True
        )
        self._thread.start()

    def _run(self) -> None:
        source = self.source
        try:
            for frame in source.frames():  # type: ignore[attr-defined]
                if self._stop.is_set():
                    break
                speech = self.detector.is_speech(frame)
                with self._lock:
                    self.frames += 1
                    if speech:
                        self.raw_hits += 1
                        self._speaking = True
                        self._hold = self.hold_frames
                    else:
                        self._hold = max(0, getattr(self, "_hold", 0) - 1)
                        if self._hold == 0:
                            self._speaking = False
        except Exception:  # pragma: no cover - device errors should not kill main
            log.exception("speech monitor stopped")

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        close = getattr(self.source, "close", None)
        if callable(close):
            close()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None


__all__ = [
    "DialogueDucker",
    "DuckEvent",
    "MicrophoneSpeechSource",
    "SimulatedSpeechSource",
    "SpeechBandFilter",
    "SpeechDetector",
    "SpeechMonitor",
    "synthetic_silence_frame",
    "synthetic_speech_frame",
]
