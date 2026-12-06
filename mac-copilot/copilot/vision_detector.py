# pyright: reportMissingImports=false
"""Vision detectors for the macOS co-pilot.

* :class:`VehicleHudDetector` watches the bottom-right speedometer cluster and debounces
  entry/exit from a vehicle.
* :class:`SubtitleDetector` watches the bottom-center subtitle band.
* :func:`synthetic_frame` renders deterministic test frames so the whole pipeline can be
  exercised without Remote Play / screen-recording permission.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum

import cv2
import numpy as np

log = logging.getLogger(__name__)


class VehicleState(StrEnum):
    ON_FOOT = "ON_FOOT"
    IN_VEHICLE = "IN_VEHICLE"


class VehicleTransition(StrEnum):
    ENTERED = "ENTERED"
    EXITED = "EXITED"


@dataclass(frozen=True)
class VehicleEvent:
    transition: VehicleTransition
    timestamp: float
    state: VehicleState
    frames: int


@dataclass(frozen=True)
class FrameScore:
    vehicle_score: float
    bright_ratio: float
    edge_ratio: float

    @property
    def vehicle_present(self) -> bool:
        return (
            self.vehicle_score >= VEHICLE_SCORE_THRESHOLD
            and self.bright_ratio >= 0.02
            and self.edge_ratio >= VEHICLE_EDGE_THRESHOLD
        )


VEHICLE_SCORE_THRESHOLD = 0.09
# A bright, smooth wall/road can satisfy the brightness score alone. Real HUD glyphs
# add horizontal contrast; require at least a little edge density.
VEHICLE_EDGE_THRESHOLD = 0.004

# ROI fractions (x0, y0, x1, y1).
VEHICLE_ROI = (0.70, 0.55, 1.0, 1.0)
SUBTITLE_ROI = (0.25, 0.75, 0.75, 0.97)
# GTA 6 has no speedometer; its contextual HUD lives in the top-left (health/focus).
GAMEPLAY_HUD_ROI = (0.0, 0.0, 0.28, 0.28)


def _clip_roi(frame: np.ndarray, roi: tuple[float, float, float, float]) -> np.ndarray:
    height, width = frame.shape[:2]
    x0, y0, x1, y1 = roi
    left = max(0, min(width - 1, int(width * x0)))
    top = max(0, min(height - 1, int(height * y0)))
    right = max(left + 1, min(width, int(width * x1)))
    bottom = max(top + 1, min(height, int(height * y1)))
    return frame[top:bottom, left:right]


def _grayscale(roi: np.ndarray) -> np.ndarray:
    if roi.ndim == 2:
        return roi.astype(np.float32, copy=False)
    # BGR weights (OpenCV order); works for RGB too within a few percent.
    return (
        roi[..., 0].astype(np.float32) * 0.114
        + roi[..., 1].astype(np.float32) * 0.587
        + roi[..., 2].astype(np.float32) * 0.299
    )


def score_vehicle_roi(roi: np.ndarray) -> FrameScore:
    """Brightness + edge heuristic for the speedometer/telemetry cluster."""
    gray = _grayscale(roi)
    if gray.size == 0:
        return FrameScore(0.0, 0.0, 0.0)
    bright_ratio = float(np.count_nonzero(gray >= 165.0)) / gray.size
    # Horizontal gradient catches the speedometer arc and segmented digits.
    edges = np.abs(np.diff(gray, axis=1)) >= 45.0
    edge_ratio = float(np.count_nonzero(edges)) / max(1, edges.size)
    score = bright_ratio * 2.2 + edge_ratio * 0.55
    return FrameScore(score, bright_ratio, edge_ratio)


def vehicle_present(frame: np.ndarray) -> bool:
    return score_vehicle_roi(_clip_roi(frame, VEHICLE_ROI)).vehicle_present


def gameplay_hud_present(frame: np.ndarray) -> bool:
    """Detect GTA 6's top-left health/focus/stamina bars.

    GTA 6 deliberately has no speedometer, so the original bottom-right telemetry
    assumption cannot trigger on real footage. The contextual HUD's saturated pink,
    purple, and teal bars are a useful in-game signal instead.
    """
    roi = _clip_roi(frame, GAMEPLAY_HUD_ROI)
    if roi.size == 0:
        return False
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    hue, saturation, value = cv2.split(hsv)
    usable = (saturation >= 80) & (value >= 130)
    total = float(roi.shape[0] * roi.shape[1])
    pink = float(np.count_nonzero(usable & (hue >= 150))) / total
    teal = float(np.count_nonzero(usable & (hue >= 70) & (hue <= 100))) / total
    purple = float(np.count_nonzero(usable & (hue >= 120) & (hue < 150))) / total
    return pink >= 0.0015 and (purple >= 0.0003 or teal >= 0.003)


class VehicleHudDetector:
    """Debounced ON_FOOT ⇄ IN_VEHICLE state machine.

    A transition requires ``debounce_frames`` consecutive frames of evidence, which at
    4 FPS equals ~1.0 s. Flicker resets the streak.
    """

    def __init__(self, debounce_frames: int = 4, label: str = "vehicle") -> None:
        if debounce_frames < 1:
            raise ValueError("debounce_frames must be >= 1")
        self.debounce_frames = debounce_frames
        self.label = label
        self._state = VehicleState.ON_FOOT
        self._candidate: bool | None = None
        self._streak = 0
        self._frame_index = 0
        self.last_score = FrameScore(0.0, 0.0, 0.0)

    @property
    def state(self) -> VehicleState:
        return self._state

    @property
    def frame_index(self) -> int:
        return self._frame_index

    @property
    def streak(self) -> int:
        return self._streak

    def update(self, present: bool, timestamp: float) -> list[VehicleEvent]:
        self._frame_index += 1
        events: list[VehicleEvent] = []
        if present == (self._state is VehicleState.IN_VEHICLE):
            # Matches the committed state: no pending transition.
            self._candidate = None
            self._streak = 0
            return events
        if self._candidate is not present:
            self._candidate = present
            self._streak = 1
        else:
            self._streak += 1
        if self._streak < self.debounce_frames:
            return events
        self._state = VehicleState.IN_VEHICLE if present else VehicleState.ON_FOOT
        transition = (
            VehicleTransition.ENTERED
            if self._state is VehicleState.IN_VEHICLE
            else VehicleTransition.EXITED
        )
        events.append(
            VehicleEvent(
                transition=transition,
                timestamp=timestamp,
                state=self._state,
                frames=self._streak,
            )
        )
        log.info(
            "%s %s after %d frames (t=%.2fs) bright=%.3f edge=%.4f score=%.3f",
            self.label,
            transition.value,
            self._streak,
            timestamp,
            self.last_score.bright_ratio,
            self.last_score.edge_ratio,
            self.last_score.vehicle_score,
        )
        self._candidate = None
        self._streak = 0
        return events

    def observe(self, frame: np.ndarray, timestamp: float) -> list[VehicleEvent]:
        self.last_score = score_vehicle_roi(_clip_roi(frame, VEHICLE_ROI))
        return self.update(self.last_score.vehicle_present, timestamp)

    def reset(self) -> None:
        self._state = VehicleState.ON_FOOT
        self._candidate = None
        self._streak = 0
        self._frame_index = 0
        self.last_score = FrameScore(0.0, 0.0, 0.0)


class GameplayHudDetector(VehicleHudDetector):
    """Debounced GTA 6 HUD-presence detector (music during gameplay, not cutscenes)."""

    def __init__(self, debounce_frames: int = 4) -> None:
        super().__init__(debounce_frames=debounce_frames, label="gameplay HUD")

    def observe(self, frame: np.ndarray, timestamp: float) -> list[VehicleEvent]:
        self.last_score = FrameScore(0.0, 0.0, 0.0)
        return self.update(gameplay_hud_present(frame), timestamp)


def subtitle_present(frame: np.ndarray) -> bool:
    """Detect bright subtitle glyphs in the bottom-center band."""
    roi = _clip_roi(frame, SUBTITLE_ROI)
    gray = _grayscale(roi)
    if gray.size == 0:
        return False
    bright = gray >= 175.0
    ratio = float(np.count_nonzero(bright)) / gray.size
    if ratio < 0.008:
        return False
    # Require glyph-like structure: at least a few rows with several bright pixels.
    rows = np.count_nonzero(bright, axis=1)
    active_rows = int(np.count_nonzero(rows >= 4))
    return ratio >= 0.012 and active_rows >= 3


class SubtitleDetector:
    """Small on/off debounce around :func:`subtitle_present` (fast on, slower off)."""

    def __init__(self, on_frames: int = 1, off_frames: int = 2) -> None:
        self.on_frames = max(1, on_frames)
        self.off_frames = max(1, off_frames)
        self._present = False
        self._streak = 0
        self._candidate = False
        self.last_ratio = 0.0

    @property
    def present(self) -> bool:
        return self._present

    def update(self, frame: np.ndarray, timestamp: float = 0.0) -> bool:
        # Compute the raw signal and reuse subtitle_present's threshold structure.
        roi = _clip_roi(frame, SUBTITLE_ROI)
        gray = _grayscale(roi)
        if gray.size:
            bright = gray >= 175.0
            self.last_ratio = float(np.count_nonzero(bright)) / gray.size
        raw = subtitle_present(frame)
        if raw == self._present:
            self._streak = 0
            self._candidate = raw
            return self._present
        if raw != self._candidate:
            self._candidate = raw
            self._streak = 1
        else:
            self._streak += 1
        needed = self.on_frames if raw else self.off_frames
        if self._streak >= needed:
            self._present = raw
            self._candidate = raw
            self._streak = 0
            log.debug("subtitles %s at t=%.2fs", "ON" if raw else "OFF", timestamp)
        return self._present


def _draw_rect(
    frame: np.ndarray, y0: int, y1: int, x0: int, x1: int, value: int = 255
) -> None:
    top = max(0, y0)
    left = max(0, x0)
    bottom = min(frame.shape[0], y1)
    right = min(frame.shape[1], x1)
    if bottom > top and right > left:
        frame[top:bottom, left:right] = value


def synthetic_frame(
    width: int = 1280,
    height: int = 720,
    *,
    vehicle: bool = False,
    subtitle: bool = False,
    seed: int | None = 7,
) -> np.ndarray:
    """Render a dark Remote-Play-like frame with optional HUD/subtitle overlays."""
    rng = np.random.default_rng(seed)
    frame = np.full((height, width, 3), 14, dtype=np.uint8)
    # Mild vertical gradient + sensor noise so thresholds are not trivially perfect.
    gradient = np.linspace(0, 32, height, dtype=np.uint8)[:, None]
    frame += gradient[..., None] // 2
    frame += rng.integers(0, 9, size=(height, width, 1), dtype=np.uint8)

    if vehicle:
        roi_x0 = int(width * VEHICLE_ROI[0])
        roi_y0 = int(height * VEHICLE_ROI[1])
        roi_w = width - roi_x0
        roi_h = height - roi_y0
        cx = roi_x0 + int(roi_w * 0.55)
        cy = roi_y0 + int(roi_h * 0.55)
        radius = int(min(roi_w, roi_h) * 0.30)
        # Bright speedometer ring: sample an annulus with numpy.
        ys, xs = np.ogrid[:height, :width]
        dist = np.sqrt((xs - cx) ** 2 + (ys - cy) ** 2)
        ring = (dist >= radius * 0.86) & (dist <= radius)
        frame[ring] = 235
        # Tick marks and needle.
        for angle in np.linspace(np.pi * 0.8, np.pi * 2.2, 9):
            tx = int(cx + np.cos(angle) * radius * 1.13)
            ty = int(cy + np.sin(angle) * radius * 1.13)
            _draw_rect(frame, ty - 3, ty + 3, tx - 3, tx + 3)
        _draw_rect(frame, cy - 2, cy + 2, cx - radius // 2, cx + radius // 2)
        # Segmented speed digits: "128" style blocks.
        digit_y = roi_y0 + int(roi_h * 0.18)
        digit_h = int(roi_h * 0.26)
        digit_w = int(roi_w * 0.10)
        for index in range(3):
            x = roi_x0 + int(roi_w * 0.12) + index * int(roi_w * 0.18)
            _draw_rect(frame, digit_y, digit_y + digit_h, x, x + digit_w)
            _draw_rect(
                frame,
                digit_y + digit_h // 2 - 5,
                digit_y + digit_h // 2 + 5,
                x,
                x + digit_w,
                20,
            )

    if subtitle:
        base_y = int(height * 0.86)
        bar_h = max(6, height // 90)
        for row, fraction in enumerate((0.38, 0.52, 0.31)):
            width_frac = fraction
            x0 = int(width * (0.5 - width_frac / 2))
            x1 = int(width * (0.5 + width_frac / 2))
            # Split into words with small gaps to look glyph-like.
            segments = 5 + row
            seg_w = max(6, (x1 - x0) // segments - 4)
            for seg in range(segments):
                sx = x0 + seg * (seg_w + 4)
                _draw_rect(
                    frame,
                    base_y + row * (bar_h + 4),
                    base_y + (row + 1) * (bar_h + 4),
                    sx,
                    sx + seg_w,
                )
    return frame


__all__ = [
    "SUBTITLE_ROI",
    "VEHICLE_ROI",
    "SubtitleDetector",
    "VehicleEvent",
    "VehicleHudDetector",
    "VehicleState",
    "VehicleTransition",
    "score_vehicle_roi",
    "subtitle_present",
    "synthetic_frame",
    "vehicle_present",
]
