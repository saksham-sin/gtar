# mac-copilot — MacBook audio, vision & cruise telemetry

Python daemon that captures macOS system audio, streams it to the Xbox receiver, watches
the Remote Play window for vehicle HUD / subtitles, and ducks music during dialogue. It
also carries the highway cruise-control state machine.

## Features

| Module | Behaviour |
|--------|-----------|
| `copilot/protocol.py` | GTAR UDP packer/unpacker, sequence tracker, reconnect-on-failure TCP JSON client |
| `copilot/audio_streamer.py` | BlackHole 2ch capture at 48 kHz/16-bit/stereo → 10 ms UDP frames; deterministic test-tone fallback |
| `copilot/vision_detector.py` | bottom-right telemetry score (legacy) or GTA 6 top-left HUD bars + 4-frame (**≈1.0 s**) debounce; bottom-center subtitle pixel detector; synthetic frames |
| `copilot/dialogue_ducker.py` | 300–3400 Hz band-pass + `webrtcvad`, 3-frame hold, 0.85 → 0.15 exponential duck, 1.2 s release, restore to 0.85 |
| `copilot/cruise_control.py` | double-tap RT → 65 % throttle lock, single tap / LT brake / hotkey release, brake interlock |
| `copilot/main.py` | CLI orchestration: play/pause on vehicle events, volume commands, telemetry JSONL |
| `tests/mock_xbox_receiver.py` | local UDP :9876 + TCP :9877 receiver that plays/ducks on Mac speakers and logs transitions |

## 1. Install BlackHole 2ch (system audio loopback)

```bash
brew install blackhole-2ch
```

Open **Audio MIDI Setup → + → Create Multi-Output Device**, tick **MacBook Speakers** and
**BlackHole 2ch**, then select that Multi-Output Device as the macOS output. Music from
YouTube Music / Apple Music / Spotify now reaches both your speakers and the Xbox.

No BlackHole? The daemon logs a warning and streams a 440 Hz test tone, which is enough for
end-to-end validation. Because the mock plays that tone through the same Mac's speakers,
run such local checks with `--no-speech`; subtitle-based ducking remains active.

## 2. Set up the virtualenv

```bash
cd mac-copilot
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

`webrtcvad` compiles a small C extension (Xcode command-line tools required) and still
imports `pkg_resources`, hence the `setuptools<81` pin. If it cannot build, the detec­tor
falls back to a band-passed energy VAD automatically.

## 3. Run the tests

```bash
.venv/bin/python -m pytest -q                    # units + localhost end-to-end
.venv/bin/python -m pytest -q -m integration     # just the socket integration test
```

The integration test launches `tests/mock_xbox_receiver.py` and
`copilot.main --simulate` against `127.0.0.1:9876/9877`, then asserts real UDP frames,
clean sequence numbers, `play`/`volume 0.15`/`volume 0.85`/`pause` control traffic, and
cruise engage/brake transitions.

## 4. Try it locally before touching the Xbox

Terminal 1 — mock Xbox (plays audio on the Mac's speakers):

```bash
.venv/bin/python tests/mock_xbox_receiver.py --log /tmp/mock.jsonl
```

Terminal 2 — controller:

```bash
# synthetic vision + speech + tone; useful for a demo without Remote Play
.venv/bin/python -m copilot.main --xbox-ip 127.0.0.1 --simulate --duration 12

# real capture/vision against the mock receiver
.venv/bin/python -m copilot.main --xbox-ip 127.0.0.1 --source blackhole

# GTA 6 has no speedometer; trigger on its contextual top-left HUD instead
.venv/bin/python -m copilot.main --xbox-ip 127.0.0.1 --trigger gameplay-hud
```

Inspect `/tmp/mock.jsonl` for `music_state`, `volume_command`, and `summary` transitions.

## 5. Run against the Xbox

1. Deploy and launch `xbox-receiver` (see `../xbox-receiver/BUILD.md`).
2. Note the console's IP from its TV screen.
3. Make the Remote Play window full-screen on the main display; grant macOS Screen
   Recording permission to the terminal/Python app.
4. Start the daemon:

```bash
.venv/bin/python -m copilot.main --xbox-ip 192.168.1.50
```

| Flag | Default | Meaning |
|------|---------|---------|
| `--xbox-ip` | required (127.0.0.1 in simulate/dry-run) | console LAN IP |
| `--audio-port` / `--control-port` | 9876 / 9877 | receiver ports |
| `--simulate` | off | synthetic vision + speech + tone, bounded by `--duration` |
| `--dry-run` | off | no sockets; logs intended control/audio traffic |
| `--duration` | 10 with `--simulate`, else forever | run time |
| `--fps` | 4 | vision sampling rate |
| `--source` | auto | `auto` / `blackhole` / `tone` |
| `--no-audio` / `--no-vision` | off | disable one half for debugging |
| `--no-speech` | off | disable microphone VAD; subtitles still duck (recommended with the test-tone fallback) |
| `--trigger` | `vehicle` | `vehicle` = bottom-right telemetry; `gameplay-hud` = GTA 6 contextual top-left HUD (no speedometer exists) |
| `--monitor` | 1 | `mss` monitor index |
| `--interactive` | off | stdin commands: `cruise`, `play`, `pause`, `quit` |
| `--log` | none | JSONL telemetry path |

## Simulation timeline

`--simulate` drives a deterministic 10 s script so the whole path is testable with no
Remote Play window and no BlackHole:

| Time | Event |
|------|-------|
| 0.75–5.25 s | vehicle HUD present → ENTERED after 4 frames (~1.5 s) |
| 1.00 / 1.15 s | RT double tap → cruise ENGAGED at 65 % |
| 2.50–4.50 s | synthetic voiced speech → duck to 0.15 |
| 3.10–4.10 s | synthetic subtitles also active |
| 4.00 s | LT brake 0.80 → cruise DISENGAGED |
| ~5.7 s | 1.2 s after dialogue → restore to 0.85 |
| ~6.0 s | HUD lost → EXITED → pause |

## Cruise control hook

`CruiseController` is transport-agnostic and exposes a `GamepadSink`:

```python
from copilot.cruise_control import CruiseController

controller = CruiseController(sink=my_bridge)  # set_throttle(0..1) / release()
controller.on_rt_press(now); controller.on_rt_release(now)  # tap detection
controller.on_lt(value, now)                               # brake interlock
controller.toggle(now)                                     # hotkey
```

The repo intentionally does **not** ship an HID injector: macOS cannot directly drive the
Xbox-paired controller, and adding a kernel driver would violate the $0/no-extra-software
constraint. The state machine is verified by unit tests and `--simulate`; wire `GamepadSink`
to the bridge you prefer (e.g. a small Xbox-side ViGEm/controller service) when available.

## Limitations

- `mss` captures pixels, not the game's internal HUD; keep Remote Play full-screen and do
  not move the window. Tune `VEHICLE_ROI` / `SUBTITLE_ROI` in `vision_detector.py` if your
  capture layout differs.
- webrtcvad is telephony-band; continuous engine/music noise can occasionally false-positive.
  The subtitle signal is OR-ed in and the 1.2 s release avoids rapid pumping.
- macOS may prompt for microphone/screen-recording permissions on first run.
