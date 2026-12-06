#!/usr/bin/env python3
# pyright: reportMissingImports=false
"""Local macOS stand-in for the Xbox receiver.

Listens on UDP 127.0.0.1:9876 for real GTAR PCM frames and on TCP 127.0.0.1:9877 for
JSON control commands, plays/ducks the audio on the Mac's speakers, and writes every
state transition to a JSONL log so the end-to-end path can be verified before deploying
the UWP app to the console.

    python tests/mock_xbox_receiver.py --no-audio --log /tmp/mock.jsonl
"""

from __future__ import annotations

# Stdlib imports stay together; the sys.path bootstrap below is intentional.
# ruff: noqa
import argparse
import contextlib
import json
import logging
import math
import queue
import signal
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

from copilot.protocol import (
    AUDIO_PORT,
    CHANNELS,
    CONTROL_PORT,
    SAMPLE_RATE,
    SAMPLES_PER_FRAME,
    ProtocolError,
    SequenceTracker,
    decode_control,
    unpack_audio_frame,
)

log = logging.getLogger("mock-xbox")


class EventLog:
    def __init__(self, path: str | None) -> None:
        self.start = time.monotonic()
        self.path = Path(path) if path else None
        self._handle = (
            self.path.open("w", encoding="utf-8") if self.path is not None else None
        )
        self._lock = threading.Lock()

    def emit(self, event: str, **fields: Any) -> None:
        if self._handle is None:
            log.info("%s %s", event, fields)
            return
        record = {
            "t": round(time.monotonic() - self.start, 3),
            "event": event,
            **fields,
        }
        with self._lock:
            self._handle.write(json.dumps(record, separators=(",", ":")) + "\n")
            self._handle.flush()

    def close(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None


class MockXboxReceiver:
    def __init__(
        self,
        audio_port: int = AUDIO_PORT,
        control_port: int = CONTROL_PORT,
        host: str = "127.0.0.1",
        play_audio: bool = True,
        event_log: EventLog | None = None,
    ) -> None:
        self.host = host
        self.audio_port = audio_port
        self.control_port = control_port
        self.play_audio = play_audio
        self.log = event_log or EventLog(None)
        self.stop_event = threading.Event()
        self.seq = SequenceTracker()
        self.frames_received = 0
        self.bytes_received = 0
        self.frames_played = 0
        self.audio_dropped = 0
        self.control_commands = 0
        self.playing = False
        self.volume = 0.85
        self.play_transitions: list[dict[str, Any]] = []
        self.volume_transitions: list[dict[str, Any]] = []
        self._audio: queue.Queue[bytes] = queue.Queue(maxsize=24)
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._output = None
        self._output_error: str | None = None
        self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        self._udp.bind((host, audio_port))
        self._udp.settimeout(0.2)
        self._tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._tcp.bind((host, control_port))
        self._tcp.listen(8)
        self._tcp.settimeout(0.2)
        self._tcp_clients: list[socket.socket] = []

    # ------------------------------------------------------------------ audio
    def _open_output(self) -> None:
        if not self.play_audio:
            self._output_error = "disabled"
            return
        try:
            import sounddevice as sd

            self._output = sd.RawOutputStream(
                samplerate=SAMPLE_RATE,
                blocksize=SAMPLES_PER_FRAME,
                channels=CHANNELS,
                dtype="int16",
            )
            self._output.start()
        except Exception as exc:  # noqa: BLE001 - PortAudio errors are platform-specific
            self._output = None
            self._output_error = str(exc)
            log.warning("local audio playback disabled: %s", exc)

    def _playback_loop(self) -> None:
        current_volume = self.volume
        while not self.stop_event.is_set():
            try:
                payload = self._audio.get(timeout=0.08)
            except queue.Empty:
                continue
            if not self.playing:
                continue
            target = self.volume
            alpha = 1.0 - math.exp(-0.010 / 0.08)
            current_volume += (target - current_volume) * alpha
            if self._output is not None:
                samples = np.frombuffer(payload, dtype=np.int16).astype(np.float32)
                samples *= current_volume
                pcm = np.clip(samples, -32768, 32767).astype(np.int16)
                try:
                    self._output.write(pcm.tobytes())
                except Exception as exc:  # noqa: BLE001
                    self._output_error = str(exc)
                    self._output = None
                    log.warning("local audio output stopped: %s", exc)
            self.frames_played += 1
        if self._output is not None:
            with contextlib.suppress(Exception):
                self._output.stop()
                self._output.close()

    # -------------------------------------------------------------------- udp
    def _udp_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                datagram, _addr = self._udp.recvfrom(65535)
            except TimeoutError:
                continue
            except OSError:
                break
            try:
                frame = unpack_audio_frame(datagram)
            except ProtocolError as exc:
                self.log.emit("bad_packet", error=str(exc), size=len(datagram))
                continue
            outcome = self.seq.observe(frame.sequence)
            self.frames_received += 1
            self.bytes_received += len(datagram)
            if self.frames_received == 1:
                self.log.emit(
                    "audio_first",
                    seq=frame.sequence,
                    payload_len=frame.payload_len,
                    magic="GTAR",
                )
            if outcome == "lost":
                self.log.emit(
                    "seq_gap",
                    seq=frame.sequence,
                    expected=self.seq.expected_next,
                    lost_total=self.seq.lost,
                )
            try:
                self._audio.put_nowait(frame.payload)
            except queue.Full:
                with contextlib.suppress(queue.Empty):
                    self._audio.get_nowait()
                self._audio.put_nowait(frame.payload)
                self.audio_dropped += 1
            if self.frames_received % 100 == 0:
                self.log.emit(
                    "audio_stats",
                    frames=self.frames_received,
                    played=self.frames_played,
                    lost=self.seq.lost,
                    duplicates=self.seq.duplicates,
                    dropped=self.audio_dropped,
                )

    # -------------------------------------------------------------------- tcp
    def _apply_control(self, command: dict[str, Any]) -> dict[str, Any]:
        cmd = command["cmd"]
        if cmd == "play":
            if not self.playing:
                self.playing = True
                self.play_transitions.append(
                    {"t": round(time.monotonic() - self.log.start, 3), "playing": True}
                )
                self.log.emit("music_state", playing=True)
            with contextlib.suppress(queue.Empty):
                while True:
                    self._audio.get_nowait()
        elif cmd == "pause":
            if self.playing:
                self.playing = False
                self.play_transitions.append(
                    {"t": round(time.monotonic() - self.log.start, 3), "playing": False}
                )
                self.log.emit("music_state", playing=False)
            with contextlib.suppress(queue.Empty):
                while True:
                    self._audio.get_nowait()
        elif cmd == "volume":
            self.volume = float(command["value"])
            self.volume_transitions.append(
                {"t": round(time.monotonic() - self.log.start, 3), "value": self.volume}
            )
            self.log.emit("volume_command", value=self.volume)
        self.control_commands += 1
        return {"ok": True, "cmd": cmd, "playing": self.playing, "volume": self.volume}

    def _client_loop(self, conn: socket.socket) -> None:
        with conn:
            reader = conn.makefile("rb")
            try:
                for raw in reader:
                    if self.stop_event.is_set():
                        break
                    try:
                        command = decode_control(raw)
                    except ProtocolError as exc:
                        reply = {"ok": False, "error": str(exc)}
                    else:
                        reply = self._apply_control(command)
                    conn.sendall(
                        (json.dumps(reply, separators=(",", ":")) + "\n").encode()
                    )
            except OSError:
                pass
            finally:
                with contextlib.suppress(OSError):
                    reader.close()

    def _tcp_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                conn, _addr = self._tcp.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            self._tcp_clients.append(conn)
            thread = threading.Thread(
                target=self._client_loop, args=(conn,), daemon=True
            )
            thread.start()
            self._threads.append(thread)

    # ---------------------------------------------------------------- control
    def start(self) -> None:
        self._open_output()
        self.log.emit(
            "listening",
            host=self.host,
            audio_port=self.audio_port,
            control_port=self.control_port,
            audio_output=bool(self._output),
            audio_output_error=self._output_error,
        )
        for target, name in (
            (self._udp_loop, "udp"),
            (self._playback_loop, "playback"),
            (self._tcp_loop, "tcp"),
        ):
            thread = threading.Thread(target=target, name=f"mock-{name}", daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self) -> None:
        self.stop_event.set()
        for thread in self._threads:
            thread.join(timeout=2.0)
        with contextlib.suppress(OSError):
            self._udp.close()
        with contextlib.suppress(OSError):
            self._tcp.close()
        for conn in self._tcp_clients:
            with contextlib.suppress(OSError):
                conn.close()

    def summary(self) -> dict[str, Any]:
        return {
            "frames_received": self.frames_received,
            "bytes_received": self.bytes_received,
            "frames_played": self.frames_played,
            "packets_lost": self.seq.lost,
            "duplicates": self.seq.duplicates,
            "reordered": self.seq.reordered,
            "audio_dropped": self.audio_dropped,
            "control_commands": self.control_commands,
            "play_transitions": self.play_transitions,
            "volume_transitions": self.volume_transitions,
            "audio_output": self._output_error is None,
            "audio_output_error": self._output_error,
            "volume_min": min(
                (v["value"] for v in self.volume_transitions), default=None
            ),
            "volume_max": max(
                (v["value"] for v in self.volume_transitions), default=None
            ),
            "final_playing": self.playing,
            "final_volume": self.volume,
        }

    def run(self, duration: float | None = None) -> dict[str, Any]:
        self.start()
        started = time.monotonic()
        try:
            while not self.stop_event.wait(0.2):
                if duration and time.monotonic() - started >= duration:
                    break
        finally:
            self.stop()
            summary = self.summary()
            self.log.emit("summary", **summary)
            self.log.close()
        return summary


def _install_signal_handlers(receiver: MockXboxReceiver) -> None:
    def _handler(signum: int, _frame: object) -> None:
        log.info("signal %s; stopping", signum)
        receiver.stop_event.set()

    signal.signal(signal.SIGINT, _handler)
    signal.signal(signal.SIGTERM, _handler)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Local mock Xbox receiver")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--audio-port", type=int, default=AUDIO_PORT)
    parser.add_argument("--control-port", type=int, default=CONTROL_PORT)
    parser.add_argument(
        "--no-audio", action="store_true", help="do not play on Mac speakers"
    )
    parser.add_argument("--log", help="JSONL transition log path")
    parser.add_argument("--duration", type=float, default=None)
    parser.add_argument("--verbose", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    receiver = MockXboxReceiver(
        audio_port=args.audio_port,
        control_port=args.control_port,
        host=args.host,
        play_audio=not args.no_audio,
        event_log=EventLog(args.log),
    )
    _install_signal_handlers(receiver)
    try:
        summary = receiver.run(args.duration)
    except OSError as exc:
        log.error("mock receiver failed to bind: %s", exc)
        return 1
    print("SUMMARY_JSON: " + json.dumps(summary, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
