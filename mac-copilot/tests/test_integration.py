"""End-to-end localhost test: mock Xbox receiver + `copilot.main --simulate`.

This exercises the real UDP PCM stream, real TCP JSON control, the vision debounce state
machine, webrtcvad speech detection, and the exponential duck/restore ramp.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from copilot.protocol import AUDIO_PORT, CONTROL_PORT

ROOT = Path(__file__).resolve().parent.parent
MOCK = ROOT / "tests" / "mock_xbox_receiver.py"
MAIN = ROOT / "copilot" / "main.py"


def port_in_use(port: int, kind: str) -> bool:
    sock = socket.socket(
        socket.AF_INET, socket.SOCK_STREAM if kind == "tcp" else socket.SOCK_DGRAM
    )
    try:
        if kind == "tcp":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            return sock.connect_ex(("127.0.0.1", port)) == 0
        sock.bind(("127.0.0.1", port))
        return False
    except OSError:
        return True
    finally:
        sock.close()


def wait_for_control_port(timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.25)
            if sock.connect_ex(("127.0.0.1", CONTROL_PORT)) == 0:
                return
        time.sleep(0.05)
    raise RuntimeError("mock receiver did not open the control port")


def parse_summary(stdout: str) -> dict:
    lines = [line for line in stdout.splitlines() if line.startswith("SUMMARY_JSON: ")]
    if not lines:
        raise AssertionError(f"no SUMMARY_JSON in output:\n{stdout}")
    return json.loads(lines[-1].split(": ", 1)[1])


@pytest.mark.integration
def test_live_pcm_and_ducking_over_localhost(tmp_path: Path) -> None:
    if port_in_use(AUDIO_PORT, "udp") or port_in_use(CONTROL_PORT, "tcp"):
        pytest.skip(f"ports {AUDIO_PORT}/{CONTROL_PORT} are already in use")

    mock_log = tmp_path / "mock.jsonl"
    copilot_log = tmp_path / "copilot.jsonl"
    mock = subprocess.Popen(
        [
            sys.executable,
            str(MOCK),
            "--no-audio",
            "--log",
            str(mock_log),
            "--duration",
            "20",
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )
    try:
        wait_for_control_port()
        main = subprocess.Popen(
            [
                sys.executable,
                str(MAIN),
                "--xbox-ip",
                "127.0.0.1",
                "--simulate",
                "--duration",
                "10",
                "--log",
                str(copilot_log),
            ],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )
        try:
            out, err = main.communicate(timeout=25)
        finally:
            if main.poll() is None:
                main.kill()
                main.communicate(timeout=5)
        assert main.returncode == 0, (
            f"copilot exited {main.returncode}\nstderr:\n{err}\nstdout:\n{out}"
        )
        summary = parse_summary(out)

        assert summary["audio_frames_sent"] > 800
        assert summary["audio_errors"] == 0
        assert summary["control_errors"] == 0
        assert summary["vision_frames"] >= 30
        transitions = [item["transition"] for item in summary["vehicle_transitions"]]
        assert transitions == ["ENTERED", "EXITED"]
        assert summary["volume_min"] <= 0.2
        assert summary["volume_max"] >= 0.8
        assert summary["duck_events"] >= 1
        cruise_states = [event["state"] for event in summary["cruise_events"]]
        assert "ENGAGED" in cruise_states
        assert cruise_states[-1] == "DISENGAGED"
    finally:
        if mock.poll() is None:
            mock.send_signal(signal.SIGINT)
        try:
            mock_out, mock_err = mock.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            mock.kill()
            mock_out, mock_err = mock.communicate(timeout=5)
        assert mock.returncode in (0, -signal.SIGINT), (
            f"mock receiver exited {mock.returncode}\nstderr:\n{mock_err}\nstdout:\n{mock_out}"
        )

    receiver = parse_summary(mock_out)
    assert receiver["frames_received"] > 800
    assert receiver["packets_lost"] <= 10
    assert receiver["duplicates"] == 0
    assert receiver["reordered"] == 0
    assert receiver["volume_min"] <= 0.2
    assert receiver["volume_max"] >= 0.8
    playing_states = [item["playing"] for item in receiver["play_transitions"]]
    assert playing_states == [True, False]  # started on entry, paused on exit
    assert receiver["final_playing"] is False

    events = [
        json.loads(line) for line in mock_log.read_text(encoding="utf-8").splitlines()
    ]
    first_audio = next(event for event in events if event["event"] == "audio_first")
    assert first_audio["magic"] == "GTAR"
    assert first_audio["payload_len"] == 1920
    assert any(event["event"] == "volume_command" for event in events)
