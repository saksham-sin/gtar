# GTA 6 Auto-Radio & Highway Cruise Co-Pilot

Zero-cost local companion for **Xbox Series S + GTA 6**. The MacBook streams any music app
(YouTube Music, Apple Music, Spotify) into an Xbox UWP companion app that declares
`backgroundMediaPlayback`, so the console's **Background Audio Mixer** keeps the music
blended with in-game car SFX. Vision + VAD automatically duck the music for dialogue, and a
cruise-control state machine provides a 65 % RT highway lock.

```text
MacBook (mac-copilot)                              Xbox Series S (xbox-receiver)
BlackHole 2ch ── PCM 48k/16/st ── UDP :9876 ─────▶ DatagramSocket → 64-frame jitter buffer
Remote Play ── 4 FPS vision ──┐                    PcmStreamSource → MediaPlayer
webrtcvad ── 300–3400 Hz ─────┴─ JSON ─ TCP :9877 ▶ StreamSocketListener → volume/play/pause
```

The wire contract is documented once in [`.ai-context.md`](.ai-context.md):
`[4-byte 'GTAR'][4-byte seq BE][2-byte payload_len BE][PCM]` over UDP `9876`, and
newline-delimited JSON control (`play`, `pause`, `volume 0..1`) over TCP `9877`.

## Quick start

```bash
# 1. MacBook controller
cd mac-copilot
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q                 # 32 passed locally (macOS 26, Python 3.15)

# 2. End-to-end on the Mac, no Xbox required
.venv/bin/python tests/mock_xbox_receiver.py --log /tmp/mock.jsonl      # terminal 1
.venv/bin/python -m copilot.main --xbox-ip 127.0.0.1 --simulate        # terminal 2

# 3. Real console
.venv/bin/python -m copilot.main --xbox-ip <xbox-lan-ip>
```

Build the UWP receiver on Windows (see [`xbox-receiver/BUILD.md`](xbox-receiver/BUILD.md)),
or with no Windows machine via the GitHub Actions workflow in
[`xbox-receiver/DEPLOY-NO-WINDOWS.md`](xbox-receiver/DEPLOY-NO-WINDOWS.md):

```powershell
msbuild .\XboxAutoRadio.csproj /restore /p:Configuration=Release /p:Platform=x64 `
  /p:TargetPlatformVersion=10.0.19041.0 /p:UapAppxPackageBuildMode=StoreUpload `
  /p:AppxBundle=Never /p:AppxPackageDir="$PWD\AppPackages\" `
  /p:AppxPackageSigningEnabled=true `
  /p:PackageCertificateKeyFile="XboxAutoRadio_TemporaryKey.pfx" `
  /p:PackageCertificatePassword="gta-auto-radio"
```

Output: `xbox-receiver\AppPackages\XboxAutoRadio_1.0.0.0_x64_StoreUpload\*.msixupload`
for Partner Center.

> **Verification note:** the Python half is fully exercised on macOS (unit + real UDP/TCP
> integration). The UWP half cannot be compiled on macOS; use the GitHub Actions
> `windows-2022` workflow to compile it and install via Xbox Device Portal from the Mac.

## What is implemented

- **UWP receiver** — background-media capability manifest, app-level `MediaPlayer` that
  survives page/lifecycle changes, UDP jitter buffer with sequence/dedup handling, TCP JSON
  control server with ack replies, 10-foot status UI, silent underrun handling, 5-frame
  pre-roll, exponential volume ramp.
- **Mac daemon** — BlackHole/test-tone capture, 10 ms pacing with drift correction,
  vehicle HUD 4-frame debounce (`ON_FOOT ⇄ IN_VEHICLE`), subtitle pixel detection,
  band-passed webrtcvad ducking with 1.2 s release, cruise double-tap/brake state machine,
  dry-run/simulate modes, JSONL telemetry.
- **Tests** — framing/sequence integrity, debounce transitions, 0.85→0.15→0.85 ramp,
  double-tap engage + brake override, and a real localhost UDP/TCP integration run.

See [mac-copilot/README.md](mac-copilot/README.md) for capture/permission setup, CLI flags,
and the simulation timeline; [xbox-receiver/README.md](xbox-receiver/README.md) for runtime
behaviour and packaging.
