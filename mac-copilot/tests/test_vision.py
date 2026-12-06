"""Vision state-machine tests using deterministic synthetic frames."""

from __future__ import annotations

import cv2
import numpy as np
import pytest

from copilot.vision_detector import (
    SubtitleDetector,
    VehicleHudDetector,
    VehicleState,
    VehicleTransition,
    gameplay_hud_present,
    score_vehicle_roi,
    subtitle_present,
    synthetic_frame,
    vehicle_present,
)


def test_synthetic_frame_separates_vehicle_and_no_vehicle() -> None:
    on_foot = synthetic_frame(vehicle=False, subtitle=False)
    in_car = synthetic_frame(vehicle=True, subtitle=False)
    assert not vehicle_present(on_foot)
    assert vehicle_present(in_car)
    assert (
        score_vehicle_roi(in_car).vehicle_score
        > score_vehicle_roi(on_foot).vehicle_score
    )


def test_gameplay_hud_detects_top_left_status_bars() -> None:
    frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    for hue, y0, y1 in ((170, 40, 60), (85, 70, 90), (135, 100, 120)):
        bgr = cv2.cvtColor(
            np.array([[[hue, 220, 230]]], dtype=np.uint8), cv2.COLOR_HSV2BGR
        )[0, 0]
        frame[y0:y1, 40:280] = bgr
    assert gameplay_hud_present(frame)
    assert not gameplay_hud_present(np.zeros_like(frame))


def test_smooth_bright_wall_is_not_a_vehicle_hud() -> None:
    # Uniform brightness has no edge density; a wall/sky must not trigger the HUD gate.
    wall = np.full((720, 1280, 3), 220, dtype=np.uint8)
    assert not vehicle_present(wall)


def test_debounce_requires_four_consecutive_frames() -> None:
    detector = VehicleHudDetector(debounce_frames=4)
    for index in range(3):
        assert detector.update(True, index * 0.25) == []
        assert detector.state is VehicleState.ON_FOOT
    events = detector.update(True, 1.0)
    assert [event.transition for event in events] == [VehicleTransition.ENTERED]
    assert detector.state is VehicleState.IN_VEHICLE
    assert events[0].frames == 4


def test_flicker_resets_the_streak() -> None:
    detector = VehicleHudDetector(debounce_frames=4)
    for index in range(3):
        detector.update(True, index * 0.25)
    assert detector.update(False, 0.75) == []  # one missing frame cancels the streak
    assert detector.update(True, 1.0) == []
    for index in range(2):
        assert detector.update(True, 1.25 + index * 0.25) == []
    events = detector.observe(synthetic_frame(vehicle=True), 1.75)
    assert [event.transition for event in events] == [VehicleTransition.ENTERED]


def test_full_on_foot_vehicle_on_foot_cycle() -> None:
    detector = VehicleHudDetector(debounce_frames=4)
    transitions: list[VehicleTransition] = []
    for index in range(16):
        present = 4 <= index < 10
        events = detector.observe(
            synthetic_frame(vehicle=present), timestamp=index * 0.25
        )
        transitions.extend(event.transition for event in events)
    assert transitions == [
        VehicleTransition.ENTERED,
        VehicleTransition.EXITED,
    ]
    assert detector.state is VehicleState.ON_FOOT


def test_subtitle_detector_on_still_and_off_debounce() -> None:
    detector = SubtitleDetector(on_frames=1, off_frames=2)
    with_subs = synthetic_frame(subtitle=True)
    without_subs = synthetic_frame(subtitle=False)
    assert subtitle_present(with_subs)
    assert not subtitle_present(without_subs)
    assert detector.update(with_subs, 0.0) is True
    assert detector.update(without_subs, 0.25) is True  # one-frame hold
    assert detector.update(without_subs, 0.5) is False


def test_grayscale_and_empty_roi_are_safe() -> None:
    small = np.zeros((8, 8, 3), dtype=np.uint8)
    detector = VehicleHudDetector()
    assert detector.observe(small, 0.0) == []
    empty = np.zeros((0, 0, 3), dtype=np.uint8)
    assert score_vehicle_roi(empty).vehicle_score == pytest.approx(0.0)
    assert not vehicle_present(empty)
