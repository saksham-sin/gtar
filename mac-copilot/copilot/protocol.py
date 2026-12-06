"""Wire protocol for the GTA Auto Radio link (see ../.ai-context.md).

UDP :9876 carries raw PCM frames::

    [4-byte magic 'GTAR'][4-byte seq_num BE][2-byte payload_len BE][PCM bytes]

TCP :9877 carries newline-delimited JSON control commands.
"""

from __future__ import annotations

import contextlib
import json
import math
import socket
import struct
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Self

MAGIC = b"GTAR"
HEADER = struct.Struct(">4sIH")
HEADER_SIZE = HEADER.size
MAX_PAYLOAD = 0xFFFF

AUDIO_PORT = 9876
CONTROL_PORT = 9877

SAMPLE_RATE = 48_000
CHANNELS = 2
SAMPLE_WIDTH = 2  # int16
FRAME_MS = 10
SAMPLES_PER_FRAME = SAMPLE_RATE * FRAME_MS // 1000  # 480
PAYLOAD_BYTES = SAMPLES_PER_FRAME * CHANNELS * SAMPLE_WIDTH  # 1920

NORMAL_VOLUME = 0.85
DUCK_VOLUME = 0.15
DUCK_RELEASE_S = 1.2

VALID_COMMANDS = frozenset({"play", "pause", "volume"})


class ProtocolError(ValueError):
    """Raised when a datagram or control line violates the wire contract."""


@dataclass(frozen=True)
class AudioFrame:
    """A validated PCM frame received from the wire."""

    sequence: int
    payload: bytes

    @property
    def payload_len(self) -> int:
        return len(self.payload)

    @property
    def sample_count(self) -> int:
        """Number of stereo sample pairs in this frame."""
        return len(self.payload) // (CHANNELS * SAMPLE_WIDTH)


def pack_audio_frame(sequence: int, payload: bytes) -> bytes:
    """Pack one PCM payload into a GTAR datagram."""
    if not 0 <= sequence <= 0xFFFFFFFF:
        raise ProtocolError(f"sequence out of range: {sequence!r}")
    if not payload:
        raise ProtocolError("payload must not be empty")
    if len(payload) > MAX_PAYLOAD:
        raise ProtocolError(f"payload too large: {len(payload)} > {MAX_PAYLOAD}")
    if len(payload) % (CHANNELS * SAMPLE_WIDTH):
        raise ProtocolError(
            "payload length must be a whole number of 16-bit stereo frames"
        )
    return HEADER.pack(MAGIC, sequence, len(payload)) + payload


def unpack_audio_frame(datagram: bytes) -> AudioFrame:
    """Validate and unpack a GTAR datagram."""
    if len(datagram) < HEADER_SIZE:
        raise ProtocolError(f"datagram shorter than header ({len(datagram)} bytes)")
    magic, sequence, payload_len = HEADER.unpack_from(datagram, 0)
    if magic != MAGIC:
        raise ProtocolError(f"bad magic: {magic!r}")
    if payload_len == 0:
        raise ProtocolError("empty payload")
    expected = HEADER_SIZE + payload_len
    if len(datagram) != expected:
        raise ProtocolError(
            f"payload_len {payload_len} disagrees with datagram size "
            f"{len(datagram)} (expected {expected})"
        )
    if payload_len % (CHANNELS * SAMPLE_WIDTH):
        raise ProtocolError("payload length is not 16-bit stereo aligned")
    return AudioFrame(sequence=sequence, payload=datagram[HEADER_SIZE:])


class SequenceTracker:
    """Tracks sequence continuity, duplicates, reordering, and wrap-around."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last: int | None = None
        self.received = 0
        self.lost = 0
        self.duplicates = 0
        self.reordered = 0

    @staticmethod
    def _forward_distance(newer: int, older: int) -> int:
        """Distance from ``older`` to ``newer`` in the wrapping uint32 space."""
        return (newer - older) & 0xFFFFFFFF

    def observe(self, sequence: int) -> str:
        """Record a sequence number and return one of ok/lost/duplicate/reordered."""
        if not 0 <= sequence <= 0xFFFFFFFF:
            raise ProtocolError(f"sequence out of range: {sequence!r}")
        with self._lock:
            if self._last is None:
                self._last = sequence
                self.received = 1
                return "ok"
            if sequence == self._last:
                self.duplicates += 1
                return "duplicate"
            forward = self._forward_distance(sequence, self._last)
            if forward < 0x80000000:
                # Newer. A gap of >1 means lost datagrams. A big forward jump after
                # a long silence is still reported as loss; the caller may reset.
                if forward > 1:
                    self.lost += forward - 1
                    outcome = "lost"
                else:
                    outcome = "ok"
                self._last = sequence
                self.received += 1
                return outcome
            # Older than the last accepted sequence: duplicate or out-of-order.
            if self._forward_distance(self._last, sequence) < 0x80000000:
                self.reordered += 1
                return "reordered"
            self.duplicates += 1
            return "duplicate"

    @property
    def expected_next(self) -> int | None:
        with self._lock:
            return None if self._last is None else (self._last + 1) & 0xFFFFFFFF

    def reset(self) -> None:
        with self._lock:
            self._last = None
            self.received = 0
            self.lost = 0
            self.duplicates = 0
            self.reordered = 0


def encode_control(cmd: str, value: float | None = None) -> bytes:
    """Encode one control command as a newline-terminated JSON line."""
    if cmd not in VALID_COMMANDS:
        raise ProtocolError(f"unknown command: {cmd!r}")
    message: dict[str, Any] = {"cmd": cmd}
    if cmd == "volume":
        if value is None or not math.isfinite(value):
            raise ProtocolError("volume command requires a finite value")
        if not 0.0 <= value <= 1.0:
            raise ProtocolError(f"volume out of range: {value!r}")
        message["value"] = float(value)
    elif value is not None:
        raise ProtocolError(f"command {cmd!r} does not take a value")
    return (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")


def decode_control(line: bytes | str) -> dict[str, Any]:
    """Decode and validate one control line; returns a normalised command dict."""
    if isinstance(line, bytes):
        try:
            text = line.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtocolError(f"control line is not UTF-8: {exc}") from exc
    else:
        text = line
    text = text.strip()
    if not text:
        raise ProtocolError("empty control line")
    try:
        message = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"invalid JSON: {exc.msg}") from exc
    if not isinstance(message, dict):
        raise ProtocolError("control message must be a JSON object")
    cmd = message.get("cmd")
    if cmd not in VALID_COMMANDS:
        raise ProtocolError(f"unknown command: {cmd!r}")
    if cmd == "volume":
        value = message.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ProtocolError("volume command requires a numeric value")
        value = float(value)
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            raise ProtocolError(f"volume out of range: {value!r}")
        return {"cmd": "volume", "value": value}
    return {"cmd": cmd}


def iter_control_lines(chunks: Iterable[bytes]) -> Iterable[dict[str, Any]]:
    """Yield commands from arbitrary TCP byte chunks (newline framing)."""
    pending = b""
    for chunk in chunks:
        pending += chunk
        while b"\n" in pending:
            line, pending = pending.split(b"\n", 1)
            if line.strip():
                yield decode_control(line)
    if pending.strip():
        yield decode_control(pending)


class ControlError(RuntimeError):
    """Raised when a control command could not be delivered."""


class ControlClient:
    """Persistent newline-JSON control client with reconnect-on-error."""

    def __init__(
        self,
        host: str,
        port: int = CONTROL_PORT,
        timeout: float = 0.5,
        dry_run: bool = False,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.dry_run = dry_run
        self._socket: socket.socket | None = None
        self._reader: Any = None
        self.commands_sent = 0
        self.errors = 0

    def connect(self) -> None:
        if self.dry_run or self._socket is not None:
            return
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.settimeout(self.timeout)
        self._socket = sock
        self._reader = sock.makefile("rb")

    def _close(self) -> None:
        for closable in (self._reader, self._socket):
            if closable is not None:
                with contextlib.suppress(OSError):
                    closable.close()
        self._socket = None
        self._reader = None

    def send(self, cmd: str, value: float | None = None) -> dict[str, Any] | None:
        """Send one command. Returns the server ack when available."""
        line = encode_control(cmd, value)
        if self.dry_run:
            self.commands_sent += 1
            return {"ok": True, "dry_run": True, "cmd": cmd, "value": value}
        for attempt in (1, 2):
            try:
                self.connect()
                assert self._socket is not None and self._reader is not None
                self._socket.sendall(line)
                self.commands_sent += 1
                reply = self._reader.readline()
                if not reply:
                    # Server closed; force a reconnect on the next command.
                    self._close()
                    return None
                try:
                    ack = json.loads(reply.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return None
                return ack if isinstance(ack, dict) else None
            except OSError as exc:
                self._close()
                if attempt == 1:
                    time.sleep(0.05)
                    continue
                self.errors += 1
                raise ControlError(f"control send failed: {exc}") from exc
        return None

    def set_volume(self, value: float) -> dict[str, Any] | None:
        return self.send("volume", value)

    def play(self) -> dict[str, Any] | None:
        return self.send("play")

    def pause(self) -> dict[str, Any] | None:
        return self.send("pause")

    def close(self) -> None:
        self._close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
