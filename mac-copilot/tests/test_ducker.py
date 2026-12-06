"""Speech VAD and exponential volume-ramp tests."""

from __future__ import annotations

import warnings

import pytest

from copilot.dialogue_ducker import (
    DialogueDucker,
    SpeechDetector,
    synthetic_silence_frame,
    synthetic_speech_frame,
)
from copilot.protocol import DUCK_RELEASE_S, DUCK_VOLUME, NORMAL_VOLUME

warnings.filterwarnings("ignore", message="pkg_resources is deprecated.*")

STEP = 0.01


def test_speech_detector_accepts_synthetic_voice_and_rejects_silence() -> None:
    detector = SpeechDetector()
    assert detector.backend in {"webrtcvad", "energy"}
    # Fresh detector on digital silence must never fire.
    silence = [
        detector.is_speech(synthetic_silence_frame(index)) for index in range(20)
    ]
    assert not any(silence)
    speech = SpeechDetector()
    hits = sum(speech.is_speech(synthetic_speech_frame(index)) for index in range(20))
    assert hits >= 16


def test_duck_ramp_normal_to_duck_and_back() -> None:
    ducker = DialogueDucker()
    now = 0.0
    assert ducker.update(now) == pytest.approx(NORMAL_VOLUME)
    volumes: list[float] = []
    for _ in range(60):  # 0.6 s of dialogue
        now += STEP
        volumes.append(ducker.update(now, speech=True))
    assert min(volumes) == pytest.approx(DUCK_VOLUME, abs=0.01)
    assert volumes[-1] < 0.2
    assert ducker.ducking
    assert ducker.events  # activity transition recorded

    # Speech stops; the release delay holds the duck level before restoring.
    volume = volumes[-1]
    for _ in range(100):  # 1.0 s < 1.2 s release
        now += STEP
        volume = ducker.update(now, speech=False)
    assert volume == pytest.approx(DUCK_VOLUME, abs=0.01)
    assert ducker.target == pytest.approx(DUCK_VOLUME)

    for _ in range(100):  # cross the 1.2 s release and ramp up
        now += STEP
        volume = ducker.update(now, speech=False)
    assert ducker.target == pytest.approx(NORMAL_VOLUME)
    assert volume > 0.8
    assert not ducker.ducking


def test_release_delay_is_exactly_one_point_two_seconds() -> None:
    ducker = DialogueDucker()
    ducker.update(0.0, speech=True)
    ducker.update(0.5, speech=True)
    ducker.update(0.51, speech=False)
    assert ducker.update(0.5 + DUCK_RELEASE_S - 0.01, speech=False) == pytest.approx(
        DUCK_VOLUME, abs=0.01
    )
    assert ducker.target == pytest.approx(DUCK_VOLUME)
    ducker.update(0.5 + DUCK_RELEASE_S, speech=False)
    assert ducker.target == pytest.approx(NORMAL_VOLUME)


def test_subtitles_alone_trigger_ducking() -> None:
    ducker = DialogueDucker()
    now = 0.0
    volume = ducker.volume
    for _ in range(40):
        now += STEP
        volume = ducker.update(now, speech=False, subtitle=True)
    assert volume == pytest.approx(DUCK_VOLUME, abs=0.01)
    assert ducker.ducking


def test_reset_and_force() -> None:
    ducker = DialogueDucker()
    ducker.force(0.42)
    assert ducker.update(0.0) == pytest.approx(0.42)
    ducker.reset()
    assert ducker.volume == pytest.approx(NORMAL_VOLUME)
    assert ducker.target == pytest.approx(NORMAL_VOLUME)
    assert ducker.events == []
