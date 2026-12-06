# pyright: reportMissingImports=false
"""Highway cruise control: 65 % RT throttle lock with double-tap engage.

The state machine is deliberately independent of HID injection so it can be unit tested
and driven in ``--dry-run``. A real deployment plugs a virtual gamepad sink (ViGEm on
Windows, or an Xbox-side bridge) into :class:`CruiseController`; the sink only ever sees
``throttle`` values in ``0.0 … 1.0``.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

log = logging.getLogger(__name__)

CRUISE_THROTTLE = 0.65
DOUBLE_TAP_WINDOW_S = 0.35
TAP_MAX_HOLD_S = 0.25
BRAKE_THRESHOLD = 0.15


class CruiseState(StrEnum):
    DISENGAGED = "DISENGAGED"
    ARMED = "ARMED"
    ENGAGED = "ENGAGED"


@dataclass(frozen=True)
class CruiseEvent:
    timestamp: float
    state: CruiseState
    throttle: float
    reason: str


class GamepadSink(Protocol):
    """Minimal output surface for the throttle lock."""

    def set_throttle(self, value: float) -> None:
        raise NotImplementedError

    def release(self) -> None:
        raise NotImplementedError


class LoggingGamepadSink:
    """Dry-run sink: records intended throttle values instead of injecting input."""

    def __init__(self) -> None:
        self.values: list[float] = []
        self.last_value: float = 0.0

    def set_throttle(self, value: float) -> None:
        self.last_value = value
        self.values.append(value)

    def release(self) -> None:
        self.set_throttle(0.0)


class CruiseController:
    """Double-tap RT to lock 65 % throttle; LT brake or single RT tap releases."""

    def __init__(
        self,
        sink: GamepadSink | None = None,
        throttle: float = CRUISE_THROTTLE,
        double_tap_window: float = DOUBLE_TAP_WINDOW_S,
        brake_threshold: float = BRAKE_THRESHOLD,
    ) -> None:
        self.sink: GamepadSink = sink or LoggingGamepadSink()
        self.throttle = throttle
        self.double_tap_window = double_tap_window
        self.brake_threshold = brake_threshold
        self.state = CruiseState.DISENGAGED
        self._rt_down_at: float | None = None
        self._last_tap_at: float | None = None
        self._brake_held = False
        self._throttle = 0.0
        self.events: list[CruiseEvent] = []

    @property
    def engaged(self) -> bool:
        return self.state is CruiseState.ENGAGED

    @property
    def throttle_output(self) -> float:
        return self._throttle

    def _emit(
        self, now: float, reason: str, *, new_state: CruiseState | None = None
    ) -> None:
        if new_state is not None:
            self.state = new_state
        if self.state is CruiseState.ENGAGED and not self._brake_held:
            self._throttle = self.throttle
        else:
            self._throttle = 0.0
        self.sink.set_throttle(self._throttle)
        event = CruiseEvent(now, self.state, self._throttle, reason)
        self.events.append(event)
        log.info(
            "cruise %s throttle=%.2f (%s)",
            self.state.value,
            self._throttle,
            reason,
        )

    # --- RT input -------------------------------------------------------------
    def on_rt_press(self, now: float | None = None) -> None:
        self._rt_down_at = time.monotonic() if now is None else now

    def on_rt_release(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        if self._rt_down_at is None:
            return
        held = now - self._rt_down_at
        self._rt_down_at = None
        if held <= TAP_MAX_HOLD_S:
            self.on_rt_tap(now)

    def on_rt_tap(self, now: float | None = None) -> None:
        """A completed short RT tap (press+release)."""
        now = time.monotonic() if now is None else now
        if self.state is CruiseState.ENGAGED:
            self._last_tap_at = now
            self._emit(now, "RT tap", new_state=CruiseState.DISENGAGED)
            return
        if self._brake_held:
            # Never (re)engage while the brake is held.
            self._last_tap_at = None
            return
        if (
            self._last_tap_at is not None
            and now - self._last_tap_at <= self.double_tap_window
        ):
            self._last_tap_at = None
            self._emit(now, "RT double-tap", new_state=CruiseState.ENGAGED)
        else:
            self._last_tap_at = now
            self._emit(now, "RT tap (armed)", new_state=CruiseState.ARMED)

    # --- LT input -------------------------------------------------------------
    def on_lt(self, value: float, now: float | None = None) -> None:
        """Left trigger value 0..1; any real braking immediately releases the lock."""
        now = time.monotonic() if now is None else now
        value = max(0.0, min(1.0, float(value)))
        braking = value > self.brake_threshold
        if braking and not self._brake_held:
            self._brake_held = True
            self._last_tap_at = None
            self._emit(now, f"LT brake {value:.2f}", new_state=CruiseState.DISENGAGED)
        elif not braking and self._brake_held:
            self._brake_held = False
            self._emit(now, "LT released", new_state=CruiseState.DISENGAGED)
        elif self._brake_held:
            # Keep throttle pinned at zero while the brake is held.
            self._throttle = 0.0
            self.sink.set_throttle(0.0)

    def toggle(self, now: float | None = None) -> None:
        """Hotkey: engage at 65 % or release."""
        now = time.monotonic() if now is None else now
        if self.state is CruiseState.ENGAGED:
            self._emit(now, "hotkey", new_state=CruiseState.DISENGAGED)
        elif not self._brake_held:
            self._emit(now, "hotkey", new_state=CruiseState.ENGAGED)

    def emergency_release(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self._last_tap_at = None
        self._emit(now, "emergency release", new_state=CruiseState.DISENGAGED)

    def reset(self) -> None:
        self.state = CruiseState.DISENGAGED
        self._rt_down_at = None
        self._last_tap_at = None
        self._brake_held = False
        self._throttle = 0.0
        self.sink.release()
        self.events.clear()


__all__ = [
    "BRAKE_THRESHOLD",
    "CRUISE_THROTTLE",
    "CruiseController",
    "CruiseEvent",
    "CruiseState",
    "GamepadSink",
    "LoggingGamepadSink",
]
