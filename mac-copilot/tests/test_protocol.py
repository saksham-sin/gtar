"""Wire-format tests: framing, sequence integrity, and JSON control encoding."""

from __future__ import annotations

import math
import socket
import struct
import threading

import pytest

from copilot.protocol import (
    HEADER,
    HEADER_SIZE,
    MAGIC,
    PAYLOAD_BYTES,
    ControlClient,
    ProtocolError,
    SequenceTracker,
    decode_control,
    encode_control,
    iter_control_lines,
    pack_audio_frame,
    unpack_audio_frame,
)

PAYLOAD = b"\x01\x02\x03\x04" * 4  # 8 stereo samples, 16 bytes


def test_header_layout_and_magic() -> None:
    datagram = pack_audio_frame(0x01020304, PAYLOAD)
    assert datagram[:4] == MAGIC
    assert datagram[4:8] == b"\x01\x02\x03\x04"  # big-endian seq
    assert datagram[8:10] == struct.pack(">H", len(PAYLOAD))
    assert len(datagram) == HEADER_SIZE + len(PAYLOAD)
    assert HEADER.size == 10


def test_roundtrip_preserves_sequence_and_payload() -> None:
    for sequence in (0, 1, 999, 0xFFFFFFFF):
        frame = unpack_audio_frame(pack_audio_frame(sequence, PAYLOAD))
        assert frame.sequence == sequence
        assert frame.payload == PAYLOAD
        assert frame.payload_len == len(PAYLOAD)


def test_invalid_datagrams_are_rejected() -> None:
    valid = pack_audio_frame(1, PAYLOAD)
    with pytest.raises(ProtocolError):
        unpack_audio_frame(valid[:9])
    with pytest.raises(ProtocolError):
        unpack_audio_frame(b"XXXX" + valid[4:])
    with pytest.raises(ProtocolError):
        unpack_audio_frame(valid[:-1])
    with pytest.raises(ProtocolError):
        unpack_audio_frame(valid + b"\x00")
    with pytest.raises(ProtocolError):
        unpack_audio_frame(HEADER.pack(MAGIC, 1, 3) + b"abc")
    with pytest.raises(ProtocolError):
        unpack_audio_frame(HEADER.pack(MAGIC, 1, 0))


def test_pack_rejects_bad_input() -> None:
    with pytest.raises(ProtocolError):
        pack_audio_frame(-1, PAYLOAD)
    with pytest.raises(ProtocolError):
        pack_audio_frame(0, b"")
    with pytest.raises(ProtocolError):
        pack_audio_frame(0, b"\x00\x00\x00")  # not stereo aligned
    with pytest.raises(ProtocolError):
        pack_audio_frame(0, b"\x00" * 65536)


def test_sequence_tracker_loss_duplicates_and_wrap() -> None:
    tracker = SequenceTracker()
    assert tracker.observe(0xFFFFFFFE) == "ok"
    assert tracker.observe(0xFFFFFFFF) == "ok"
    assert tracker.observe(0) == "ok"  # wrap
    assert tracker.observe(0) == "duplicate"
    assert tracker.observe(5) == "lost"
    assert tracker.lost == 4
    assert tracker.observe(4) == "reordered"
    assert tracker.observe(5) == "duplicate"
    assert tracker.received == 4
    assert tracker.expected_next == 6


def test_sequence_tracker_reports_clean_stream() -> None:
    tracker = SequenceTracker()
    for sequence in range(100):
        assert tracker.observe(sequence) == "ok"
    assert tracker.lost == 0
    assert tracker.duplicates == 0
    assert tracker.reordered == 0


def test_control_encoding_is_newline_json() -> None:
    assert encode_control("play") == b'{"cmd":"play"}\n'
    assert encode_control("volume", 0.15) == b'{"cmd":"volume","value":0.15}\n'
    assert decode_control(encode_control("volume", 0.85)) == {
        "cmd": "volume",
        "value": 0.85,
    }
    with pytest.raises(ProtocolError):
        encode_control("volume", None)
    with pytest.raises(ProtocolError):
        encode_control("volume", float("nan"))
    with pytest.raises(ProtocolError):
        encode_control("volume", 1.5)
    with pytest.raises(ProtocolError):
        encode_control("seek", 10)


def test_control_decoding_rejects_bad_payloads() -> None:
    for line in (
        b"not json\n",
        b"[]\n",
        b'{"cmd":"seek"}\n',
        b'{"cmd":"volume"}\n',
        b'{"cmd":"volume","value":true}\n',
        b'{"cmd":"volume","value":"0.5"}\n',
        b'{"cmd":"volume","value":-0.1}\n',
        b'{"cmd":"volume","value":1.1}\n',
        b"\xff\n",
    ):
        with pytest.raises(ProtocolError):
            decode_control(line)


def test_control_stream_reassembles_split_lines() -> None:
    chunks = [b'{"cmd":"play"}\n{"cmd":"vol', b'ume","value":0.15}\n']
    assert list(iter_control_lines(chunks)) == [
        {"cmd": "play"},
        {"cmd": "volume", "value": 0.15},
    ]


def test_control_client_round_trip() -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    received: list[bytes] = []

    def serve() -> None:
        conn, _ = server.accept()
        with conn, conn.makefile("rb") as reader:
            line = reader.readline()
            received.append(line)
            conn.sendall(b'{"ok":true,"cmd":"volume","volume":0.15}\n')

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    with ControlClient("127.0.0.1", port, timeout=1.0) as client:
        ack = client.set_volume(0.15)
    thread.join(2.0)
    server.close()
    assert received == [b'{"cmd":"volume","value":0.15}\n']
    assert ack is not None and ack["ok"] is True


def test_payload_constants_match_contract() -> None:
    assert PAYLOAD_BYTES == 480 * 2 * 2
    assert not math.isnan(PAYLOAD_BYTES)
