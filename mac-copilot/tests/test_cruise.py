"""Cruise-control state machine: double-tap engage, single-tap / brake release."""

from __future__ import annotations

import pytest

from copilot.cruise_control import (
    CRUISE_THROTTLE,
    CruiseController,
    CruiseState,
    LoggingGamepadSink,
)


def make_controller() -> tuple[CruiseController, LoggingGamepadSink]:
    sink = LoggingGamepadSink()
    return CruiseController(sink), sink


def test_double_tap_engages_sixty_five_percent() -> None:
    controller, sink = make_controller()
    controller.on_rt_tap(0.0)
    assert controller.state is CruiseState.ARMED
    assert controller.throttle_output == 0.0
    controller.on_rt_tap(0.2)
    assert controller.state is CruiseState.ENGAGED
    assert controller.throttle_output == pytest.approx(CRUISE_THROTTLE)
    assert sink.last_value == pytest.approx(0.65)
    assert controller.events[-1].reason == "RT double-tap"


def test_slow_second_tap_does_not_engage() -> None:
    controller, _ = make_controller()
    controller.on_rt_tap(0.0)
    controller.on_rt_tap(0.5)  # > 350 ms window
    assert controller.state is CruiseState.ARMED
    controller.on_rt_tap(0.7)
    assert controller.state is CruiseState.ENGAGED


def test_single_rt_tap_releases() -> None:
    controller, sink = make_controller()
    controller.on_rt_tap(0.0)
    controller.on_rt_tap(0.1)
    assert controller.engaged
    controller.on_rt_tap(1.0)
    assert controller.state is CruiseState.DISENGAGED
    assert controller.throttle_output == 0.0
    assert sink.last_value == 0.0


def test_brake_override_is_immediate_and_blocks_reengagement() -> None:
    controller, sink = make_controller()
    controller.on_rt_tap(0.0)
    controller.on_rt_tap(0.1)
    assert controller.engaged
    controller.on_lt(0.9, 0.5)
    assert controller.state is CruiseState.DISENGAGED
    assert controller.throttle_output == 0.0
    assert sink.last_value == 0.0
    assert "LT brake" in controller.events[-1].reason

    # Double tap while the brake is still held must not engage.
    controller.on_rt_tap(0.6)
    controller.on_rt_tap(0.7)
    assert controller.state is CruiseState.DISENGAGED
    assert controller.throttle_output == 0.0
    controller.on_lt(0.0, 0.9)
    # A fresh double tap after release works again.
    controller.on_rt_tap(1.0)
    controller.on_rt_tap(1.1)
    assert controller.engaged


def test_holding_rt_longer_than_a_tap_does_not_arm() -> None:
    controller, _ = make_controller()
    controller.on_rt_press(0.0)
    controller.on_rt_release(0.5)
    assert controller.state is CruiseState.DISENGAGED
    assert controller.events == []


def test_short_press_release_counts_as_tap() -> None:
    controller, _ = make_controller()
    controller.on_rt_press(10.0)
    controller.on_rt_release(10.1)
    controller.on_rt_press(10.2)
    controller.on_rt_release(10.25)
    assert controller.engaged


def test_hotkey_toggles() -> None:
    controller, sink = make_controller()
    controller.toggle(0.0)
    assert controller.engaged
    assert controller.throttle_output == pytest.approx(0.65)
    controller.toggle(1.0)
    assert controller.state is CruiseState.DISENGAGED
    assert sink.last_value == 0.0


def test_brake_held_pins_throttle_to_zero() -> None:
    controller, sink = make_controller()
    controller.on_rt_tap(0.0)
    controller.on_rt_tap(0.1)
    controller.on_lt(0.5, 0.2)
    controller.on_lt(0.8, 0.3)  # still braking
    assert controller.throttle_output == 0.0
    assert sink.last_value == 0.0
    assert controller.state is CruiseState.DISENGAGED


def test_reset_releases_sink() -> None:
    controller, sink = make_controller()
    controller.toggle(0.0)
    controller.reset()
    assert controller.state is CruiseState.DISENGAGED
    assert sink.last_value == 0.0
    assert controller.events == []
