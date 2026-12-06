# pyright: reportMissingImports=false
"""Audio capture and UDP streaming for the GTA Auto Radio link.

Captures 48 kHz / 16-bit / stereo PCM from macOS (BlackHole 2ch by default and falls
back to a generated test tone), and streams GTAR frames to the Xbox receiver.
"""

from __future__ import annotations

import logging
import math
import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Protocol

import numpy as np

from .protocol import (
    AUDIO_PORT,
    CHANNELS,
    FRAME_MS,
    PAYLOAD_BYTES,
    SAMPLE_RATE,
    SAMPLES_PER_FRAME,
    SequenceTracker,
    pack_audio_frame,
)

log = logging.getLogger(__name__)

BLACKHOLE_HINTS = ("blackhole 2ch", "blackhole 16ch", "blackhole")
DEFAULT_TONE_HZ = 440.0


class AudioSourceError(RuntimeError):
    """Raised when no usable capture device is available."""


class AudioSource(Protocol):
    """A source of fixed-size interleaved int16 PCM frames."""

    name: str

    def read_frame(self) -> bytes:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


def find_blackhole_device(sd_module: object | None = None) -> int | None:
    """Return the sounddevice index of a BlackHole loopback device, if present."""
    if sd_module is None:
        try:
            import sounddevice as sd_module  # type: ignore[no-redef]
        except (ImportError, OSError):
            return None
    try:
        devices = sd_module.query_devices()  # type: ignore[attr-defined]
    except (OSError, RuntimeError):
        return None
    for hint in BLACKHOLE_HINTS:
        for index, device in enumerate(devices):
            if (
                hint in str(device["name"]).lower()
                and int(device["max_input_channels"]) > 0
            ):
                return index
    return None


class BlackHoleSource:
    """Blocking reader for a loopback (or any Core Audio input) device."""

    def __init__(self, device: int | None = None) -> None:
        import sounddevice as sd

        index = device if device is not None else find_blackhole_device(sd)
        if index is None:
            raise AudioSourceError("BlackHole 2ch not found")
        self.device_index = int(index)
        self.name = f"BlackHole[{self.device_index}]"
        try:
            self._stream = sd.RawInputStream(
                samplerate=SAMPLE_RATE,
                blocksize=SAMPLES_PER_FRAME,
                device=self.device_index,
                channels=CHANNELS,
                dtype="int16",
            )
            self._stream.start()
        except Exception as exc:  # sounddevice raises PortAudioError
            raise AudioSourceError(f"cannot open input device {index}: {exc}") from exc
        self._sd = sd

    def read_frame(self) -> bytes:
        data, overflowed = self._stream.read(SAMPLES_PER_FRAME)
        if overflowed:
            log.debug("capture overflow on %s", self.name)
        return bytes(data)

    def close(self) -> None:
        try:
            self._stream.stop()
            self._stream.close()
        except Exception:  # pragma: no cover - device teardown is best effort
            log.debug("error closing capture stream", exc_info=True)


class TestToneSource:
    """Deterministic 440 Hz stereo tone, paced in real time.

    Used when BlackHole is unavailable, for CI, and by ``--simulate``.
    """

    name = "test-tone"

    def __init__(
        self, frequency: float = DEFAULT_TONE_HZ, amplitude: float = 0.25
    ) -> None:
        self.frequency = frequency
        self.amplitude = amplitude
        self._phase = 0.0
        self._start = time.monotonic()
        self._frames_read = 0

    def read_frame(self) -> bytes:
        # Pace the source at exactly 100 frames/second without accumulating drift.
        target = self._start + (self._frames_read + 1) * FRAME_MS / 1000.0
        delay = target - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        t = np.arange(SAMPLES_PER_FRAME, dtype=np.float64) / SAMPLE_RATE
        phase = 2.0 * math.pi * self.frequency
        left = self.amplitude * np.sin(phase * t + self._phase)
        right = self.amplitude * np.sin(phase * t + self._phase + 0.12)
        self._phase = (self._phase + phase * (SAMPLES_PER_FRAME / SAMPLE_RATE)) % (
            2.0 * math.pi
        )
        interleaved = np.empty(SAMPLES_PER_FRAME * CHANNELS, dtype=np.int16)
        interleaved[0::2] = np.clip(left * 32767.0, -32768, 32767).astype(np.int16)
        interleaved[1::2] = np.clip(right * 32767.0, -32768, 32767).astype(np.int16)
        self._frames_read += 1
        return interleaved.tobytes()

    def close(self) -> None:
        return None


@dataclass
class StreamStats:
    frames_sent: int = 0
    bytes_sent: int = 0
    socket_errors: int = 0
    started_at: float = field(default_factory=time.monotonic)

    @property
    def duration(self) -> float:
        return max(0.0, time.monotonic() - self.started_at)

    @property
    def fps(self) -> float:
        return self.frames_sent / self.duration if self.duration > 0 else 0.0


class AudioStreamer:
    """Reads frames from an :class:`AudioSource` and sends GTAR UDP datagrams."""

    def __init__(
        self,
        target_ip: str,
        target_port: int = AUDIO_PORT,
        source: AudioSource | None = None,
        *,
        sock: socket.socket | None = None,
    ) -> None:
        self.target = (target_ip, target_port)
        self.source = source or TestToneSource()
        self._sock = sock or socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
        self._seq = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.stats = StreamStats()

    def pack_next_frame(self) -> tuple[int, bytes]:
        """Read one frame from the source and return ``(sequence, datagram)``."""
        payload = self.source.read_frame()
        if len(payload) != PAYLOAD_BYTES:
            raise AudioSourceError(
                f"source {self.source.name!r} returned {len(payload)} bytes, "
                f"expected {PAYLOAD_BYTES}"
            )
        datagram = pack_audio_frame(self._seq, payload)
        seq = self._seq
        self._seq = (self._seq + 1) & 0xFFFFFFFF
        return seq, datagram

    def send_one(self) -> int:
        """Send a single frame; returns the sequence number."""
        seq, datagram = self.pack_next_frame()
        self._sock.sendto(datagram, self.target)
        self.stats.frames_sent += 1
        self.stats.bytes_sent += len(datagram)
        return seq

    def run(self) -> None:
        self.stats.started_at = time.monotonic()
        log.info("streaming %s → %s:%s", self.source.name, *self.target)
        while not self._stop.is_set():
            try:
                self.send_one()
            except OSError as exc:
                self.stats.socket_errors += 1
                log.warning("UDP send failed: %s", exc)
                time.sleep(FRAME_MS / 1000.0)
            except AudioSourceError:
                log.exception("audio source failed; stopping streamer")
                break
        log.info(
            "stream stopped: %d frames, %.1f kB",
            self.stats.frames_sent,
            self.stats.bytes_sent / 1024,
        )

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self.run, name="audio-streamer", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None
        self.source.close()
        self._sock.close()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()


def open_default_source(prefer: str = "auto") -> AudioSource:
    """Open BlackHole when available, otherwise fall back to a test tone."""
    if prefer in ("auto", "blackhole"):
        try:
            return BlackHoleSource()
        except AudioSourceError as exc:
            if prefer == "blackhole":
                raise
            log.warning("%s — falling back to generated test tone", exc)
    return TestToneSource()


def iter_synthetic_frames(
    total_frames: int, amplitude: float = 0.25
) -> Iterator[bytes]:
    """Yield test-tone frames without sleeping (used by tests)."""
    phase = 0.0
    for _ in range(total_frames):
        t = np.arange(SAMPLES_PER_FRAME, dtype=np.float64) / SAMPLE_RATE
        left = amplitude * np.sin(2.0 * math.pi * 440.0 * t + phase)
        right = amplitude * np.sin(2.0 * math.pi * 440.0 * t + phase + 0.12)
        phase = (phase + 2.0 * math.pi * 440.0 * (SAMPLES_PER_FRAME / SAMPLE_RATE)) % (
            2.0 * math.pi
        )
        interleaved = np.empty(SAMPLES_PER_FRAME * CHANNELS, dtype=np.int16)
        interleaved[0::2] = np.clip(left * 32767.0, -32768, 32767).astype(np.int16)
        interleaved[1::2] = np.clip(right * 32767.0, -32768, 32767).astype(np.int16)
        yield interleaved.tobytes()


__all__ = [
    "AudioSource",
    "AudioSourceError",
    "AudioStreamer",
    "BlackHoleSource",
    "SequenceTracker",
    "StreamStats",
    "TestToneSource",
    "find_blackhole_device",
    "iter_synthetic_frames",
    "open_default_source",
]
