# pyright: reportMissingImports=false
"""CLI entry point for the GTA 6 auto-radio co-pilot.

Usage::

    python -m copilot.main --xbox-ip 192.168.1.50
    python -m copilot.main --xbox-ip 127.0.0.1 --simulate
    python -m copilot.main --simulate --dry-run
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

if __package__ in (None, ""):  # allow `python copilot/main.py`
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from copilot.audio_streamer import (
    AudioStreamer,
    TestToneSource,
    open_default_source,
)
from copilot.cruise_control import (
    CruiseController,
    LoggingGamepadSink,
)
from copilot.dialogue_ducker import (
    DialogueDucker,
    MicrophoneSpeechSource,
    SimulatedSpeechSource,
    SpeechDetector,
    SpeechMonitor,
)
from copilot.protocol import (
    AUDIO_PORT,
    CONTROL_PORT,
    DUCK_RELEASE_S,
    DUCK_VOLUME,
    NORMAL_VOLUME,
    ControlClient,
    ControlError,
)
from copilot.vision_detector import (
    GameplayHudDetector,
    SubtitleDetector,
    VehicleHudDetector,
    VehicleTransition,
    synthetic_frame,
)

log = logging.getLogger("copilot")


# --------------------------------------------------------------------------- simulation


@dataclass(frozen=True)
class SimulationTimeline:
    """Wall-clock script for the local end-to-end simulation."""

    vehicle_start: float = 0.75
    vehicle_end: float = 5.25
    speech_start: float = 2.5
    speech_end: float = 4.5
    subtitle_start: float = 3.1
    subtitle_end: float = 4.1
    cruise_taps: tuple[float, ...] = (1.0, 1.15)
    brake_at: float = 4.0

    def vehicle_active(self, elapsed: float) -> bool:
        return self.vehicle_start <= elapsed <= self.vehicle_end

    def speech_active(self, elapsed: float) -> bool:
        return self.speech_start <= elapsed <= self.speech_end

    def subtitle_active(self, elapsed: float) -> bool:
        return self.subtitle_start <= elapsed <= self.subtitle_end


# --------------------------------------------------------------------------- logging


class JsonlEventLog:
    """Append-only JSONL telemetry log shared with the mock receiver."""

    def __init__(self, path: str | Path | None, start_time: float) -> None:
        self.path = Path(path) if path else None
        self.start_time = start_time
        self._lock = threading.Lock()
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = self.path.open("w", encoding="utf-8")
        else:
            self._handle = None

    def emit(self, event: str, **fields: object) -> None:
        if self._handle is None:
            return
        record = {
            "t": round(time.monotonic() - self.start_time, 3),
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


# --------------------------------------------------------------------------- capture


class ScreenCapture:
    """Grab the selected display with mss (Remote Play window should be full-screen)."""

    def __init__(self, monitor_index: int = 1) -> None:
        import mss

        self._sct = mss.mss()
        monitors = self._sct.monitors
        index = monitor_index if monitor_index < len(monitors) else 0
        self.monitor = monitors[index]

    def grab(self) -> np.ndarray:
        shot = self._sct.grab(self.monitor)
        frame = np.asarray(shot, dtype=np.uint8)
        return frame[:, :, :3]  # BGRA → BGR

    def close(self) -> None:
        self._sct.close()


# --------------------------------------------------------------------------- runtime


@dataclass
class RuntimeStats:
    vision_frames: int = 0
    vehicle_transitions: list[dict[str, object]] = field(default_factory=list)
    volume_history: list[float] = field(default_factory=list)
    control_errors: int = 0
    commands: int = 0


def _send(
    client: ControlClient, stats: RuntimeStats, cmd: str, value: float | None = None
) -> bool:
    try:
        client.send(cmd, value)
        stats.commands += 1
        return True
    except ControlError as exc:
        stats.control_errors += 1
        log.warning("control %s failed: %s", cmd, exc)
        return False


def _interactive_loop(
    controller: CruiseController,
    stop: threading.Event,
    manual_play: list[bool | None],
) -> None:
    print("controls: cruise | play | pause | quit", file=sys.stderr)
    for line in sys.stdin:
        command = line.strip().lower()
        if command in ("quit", "q", "exit"):
            stop.set()
            return
        if command == "cruise":
            controller.toggle()
        elif command == "play":
            manual_play[0] = True
        elif command == "pause":
            manual_play[0] = False
        elif command:
            print(f"unknown command: {command}", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="copilot",
        description="GTA 6 auto-radio: stream Mac audio and auto-duck while driving.",
    )
    parser.add_argument("--xbox-ip", help="Xbox LAN IP (default 127.0.0.1 in simulate)")
    parser.add_argument("--audio-port", type=int, default=AUDIO_PORT)
    parser.add_argument("--control-port", type=int, default=CONTROL_PORT)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="do not open any sockets; log intended audio/control traffic",
    )
    parser.add_argument(
        "--simulate",
        action="store_true",
        help="synthetic vision + speech + audio, bounded by --duration",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=None,
        help="run time in seconds (default 10 with --simulate, otherwise forever)",
    )
    parser.add_argument("--fps", type=float, default=4.0, help="vision sampling rate")
    parser.add_argument(
        "--source",
        choices=("auto", "blackhole", "tone"),
        default="auto",
        help="audio capture source (auto falls back to a test tone)",
    )
    parser.add_argument("--no-audio", action="store_true", help="disable PCM streaming")
    parser.add_argument(
        "--no-vision", action="store_true", help="disable HUD detection"
    )
    parser.add_argument(
        "--no-speech",
        action="store_true",
        help="disable microphone VAD (subtitle detection still ducks music)",
    )
    parser.add_argument(
        "--trigger",
        choices=("vehicle", "gameplay-hud"),
        default="vehicle",
        help=(
            "music trigger: bottom-right vehicle telemetry, or GTA 6's top-left "
            "contextual HUD (no speedometer exists in GTA 6)"
        ),
    )
    parser.add_argument(
        "--monitor",
        type=int,
        default=1,
        help="mss monitor index (1 = main display)",
    )
    parser.add_argument("--interactive", action="store_true", help="stdin hotkeys")
    parser.add_argument("--log", help="write JSONL telemetry to this path")
    parser.add_argument("--verbose", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    if not args.xbox_ip:
        if args.simulate or args.dry_run:
            args.xbox_ip = "127.0.0.1"
        else:
            parser.error("--xbox-ip is required unless --simulate/--dry-run is used")
    if args.duration is None:
        args.duration = 10.0 if args.simulate else 0.0
    if args.fps <= 0:
        parser.error("--fps must be > 0")

    start_time = time.monotonic()
    deadline = start_time + args.duration if args.duration > 0 else None
    events = JsonlEventLog(args.log, start_time)
    stats = RuntimeStats()
    timeline = SimulationTimeline()
    stop = threading.Event()
    manual_play: list[bool | None] = [None]

    log.info(
        "starting co-pilot: target=%s audio=%d control=%d mode=%s",
        args.xbox_ip,
        args.audio_port,
        args.control_port,
        "simulate" if args.simulate else "live",
    )
    events.emit(
        "start",
        target=args.xbox_ip,
        simulate=args.simulate,
        dry_run=args.dry_run,
        duration=args.duration,
        audio_port=args.audio_port,
        control_port=args.control_port,
    )

    # --- control channel -----------------------------------------------------
    client = ControlClient(
        args.xbox_ip,
        args.control_port,
        dry_run=args.dry_run,
    )
    # Assume the Xbox starts paused while on foot.
    _send(client, stats, "pause")

    # --- audio capture / UDP streamer ---------------------------------------
    streamer: AudioStreamer | None = None
    if args.no_audio or args.dry_run:
        log.info(
            "audio streaming disabled (%s)", "dry-run" if args.dry_run else "--no-audio"
        )
    else:
        if args.simulate or args.source == "tone":
            source = TestToneSource()
        else:
            source = open_default_source(args.source)
        new_streamer = AudioStreamer(args.xbox_ip, args.audio_port, source)
        new_streamer.start()
        streamer = new_streamer

    # --- speech monitor -------------------------------------------------------
    speech_monitor: SpeechMonitor | None = None
    speech_backend = "disabled"
    if args.no_speech:
        log.info("microphone speech detection disabled; using subtitles only")
    else:
        try:
            detector = SpeechDetector()
            speech_backend = detector.backend
            if args.simulate:
                speech_source = SimulatedSpeechSource(
                    timeline.speech_start, timeline.speech_end, start_time
                )
            else:
                speech_source = MicrophoneSpeechSource()
            new_monitor = SpeechMonitor(speech_source, detector)
            new_monitor.start()
            speech_monitor = new_monitor
        except Exception as exc:  # noqa: BLE001 - device/permission errors vary by OS
            log.warning("speech detection unavailable: %s", exc)
            speech_backend = "unavailable"

    # --- vision ---------------------------------------------------------------
    if args.trigger == "gameplay-hud":
        vehicle_detector = GameplayHudDetector(debounce_frames=4)
    else:
        vehicle_detector = VehicleHudDetector(debounce_frames=4)
    subtitle_detector = SubtitleDetector(on_frames=1, off_frames=2)
    capture: ScreenCapture | None = None
    if not args.no_vision and not args.simulate:
        try:
            capture = ScreenCapture(args.monitor)
        except Exception as exc:  # noqa: BLE001 - mss raises platform-specific errors
            log.error("screen capture unavailable: %s", exc)
            return 2

    # --- ducker / cruise ------------------------------------------------------
    ducker = DialogueDucker()
    cruise_sink = LoggingGamepadSink()
    cruise = CruiseController(cruise_sink)
    log.info(
        "speech=%s vision=%s trigger=%s cruise=state-machine (throttle %.2f)",
        speech_backend,
        "synthetic" if args.simulate else ("off" if args.no_vision else "mss"),
        args.trigger,
        cruise.throttle,
    )
    if args.interactive:
        threading.Thread(
            target=_interactive_loop,
            args=(cruise, stop, manual_play),
            name="stdin-controls",
            daemon=True,
        ).start()

    playing = False
    last_volume_sent: float | None = None
    next_vision = start_time
    vision_period = 1.0 / args.fps
    cruise_taps_done = 0
    brake_done = False
    exit_code = 0

    try:
        while not stop.is_set():
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                break
            elapsed = now - start_time

            # ----- vision at fixed FPS
            if now >= next_vision:
                if args.simulate:
                    frame = synthetic_frame(
                        vehicle=timeline.vehicle_active(elapsed),
                        subtitle=timeline.subtitle_active(elapsed),
                    )
                elif capture is not None:
                    try:
                        frame = capture.grab()
                    except Exception:
                        log.exception("screen capture failed")
                        frame = None
                else:
                    frame = None
                if frame is not None:
                    stats.vision_frames += 1
                    subtitle_detector.update(frame, elapsed)
                    for event in vehicle_detector.observe(frame, elapsed):
                        stats.vehicle_transitions.append(
                            {
                                "t": round(elapsed, 3),
                                "transition": event.transition.value,
                                "frames": event.frames,
                            }
                        )
                        events.emit(
                            "vehicle",
                            transition=event.transition.value,
                            frames=event.frames,
                        )
                        if event.transition is VehicleTransition.ENTERED and _send(
                            client, stats, "play"
                        ):
                            playing = True
                            last_volume_sent = None
                            events.emit("music", action="play")
                        elif event.transition is VehicleTransition.EXITED and _send(
                            client, stats, "pause"
                        ):
                            playing = False
                            events.emit("music", action="pause")
                next_vision += vision_period
                if next_vision < now:  # do not burst-catch-up after a stall
                    next_vision = now + vision_period

            # ----- simulated gamepad script
            if args.simulate:
                while (
                    cruise_taps_done < len(timeline.cruise_taps)
                    and elapsed >= timeline.cruise_taps[cruise_taps_done]
                ):
                    cruise.on_rt_tap(now)
                    events.emit("cruise", state=cruise.state.value, reason="sim RT tap")
                    cruise_taps_done += 1
                if not brake_done and elapsed >= timeline.brake_at:
                    cruise.on_lt(0.8, now)
                    events.emit(
                        "cruise", state=cruise.state.value, reason="sim LT brake"
                    )
                    brake_done = True

            # ----- volume / ducking (only while music is playing)
            speech = speech_monitor.speaking if speech_monitor is not None else False
            subtitle = subtitle_detector.present
            volume = ducker.update(now, speech=speech, subtitle=subtitle)
            volume_changed = (
                last_volume_sent is None
                or abs(volume - last_volume_sent) >= 0.01
                # Always deliver the snapped endpoint: a final delta below 0.01 would
                # otherwise leave the receiver stuck at e.g. 0.154.
                or (abs(volume - ducker.target) < 1e-6 and volume != last_volume_sent)
            )
            if (
                playing
                and volume_changed
                and _send(client, stats, "volume", round(volume, 3))
            ):
                last_volume_sent = volume
                stats.volume_history.append(round(volume, 3))
                events.emit(
                    "volume",
                    value=round(volume, 3),
                    target=round(ducker.target, 3),
                    speech=speech,
                    subtitle=subtitle,
                )

            if manual_play[0] is not None:
                desired = manual_play[0]
                manual_play[0] = None
                if desired != playing and _send(
                    client, stats, "play" if desired else "pause"
                ):
                    playing = desired
                    if playing:
                        last_volume_sent = None
                    events.emit(
                        "music",
                        action="play" if playing else "pause",
                        manual=True,
                    )

            time.sleep(0.01)
    except KeyboardInterrupt:
        log.info("interrupted; shutting down")
    finally:
        streamer_stats = streamer.stats if streamer is not None else None
        if playing:
            _send(client, stats, "pause")
            events.emit("music", action="pause", reason="shutdown")
        if streamer is not None:
            streamer.stop()
        if speech_monitor is not None:
            speech_monitor.stop()
        if capture is not None:
            capture.close()
        client.close()

        summary = {
            "mode": "simulate" if args.simulate else "live",
            "dry_run": args.dry_run,
            "target": args.xbox_ip,
            "duration_s": round(time.monotonic() - start_time, 3),
            "audio_frames_sent": streamer_stats.frames_sent if streamer_stats else 0,
            "audio_bytes_sent": streamer_stats.bytes_sent if streamer_stats else 0,
            "audio_errors": streamer_stats.socket_errors if streamer_stats else 0,
            "vision_frames": stats.vision_frames,
            "vehicle_transitions": stats.vehicle_transitions,
            "speech_backend": speech_backend,
            "control_commands": stats.commands,
            "control_errors": stats.control_errors,
            "volume_commands": len(stats.volume_history),
            "volume_min": min(stats.volume_history) if stats.volume_history else None,
            "volume_max": max(stats.volume_history) if stats.volume_history else None,
            "duck_events": len(ducker.events),
            "duck_release_s": DUCK_RELEASE_S,
            "duck_volume": DUCK_VOLUME,
            "normal_volume": NORMAL_VOLUME,
            "cruise_events": [
                {
                    "t": round(e.timestamp - start_time, 3),
                    "state": e.state.value,
                    "reason": e.reason,
                }
                for e in cruise.events
            ],
            "cruise_throttle_history": cruise_sink.values,
            "sim_timeline": timeline.__dict__ if args.simulate else None,
        }
        events.emit("summary", **summary)
        events.close()
        print("SUMMARY_JSON: " + json.dumps(summary, separators=(",", ":")))
        log.info(
            "done: %d audio frames, %d control cmds, %d volume updates",
            summary["audio_frames_sent"],
            summary["control_commands"],
            summary["volume_commands"],
        )
        exit_code = 0 if stats.control_errors == 0 or args.dry_run else 1

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
