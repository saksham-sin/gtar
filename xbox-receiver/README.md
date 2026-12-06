# Xbox Auto Radio — Xbox Series S receiver

UWP companion app that receives 48 kHz/16-bit stereo PCM over the LAN and plays it through
`Windows.Media.Playback.MediaPlayer` while declaring the
`backgroundMediaPlayback` capability, so the Xbox Background Audio Mixer keeps the music
alive under GTA 6.

## Layout

| File | Responsibility |
|------|----------------|
| `Package.appxmanifest` | `internetClient`, `privateNetworkClientServer`, `uap3:backgroundMediaPlayback` |
| `App.xaml.cs` | owns `AudioEngine` + `LanAudioReceiver`; handles Entered/LeavingBackground and extended execution |
| `MainPage.xaml(.cs)` | 10-foot dark TV status screen: connection, MacBook IP, buffer health, volume, errors |
| `Audio/LanAudioReceiver.cs` | `DatagramSocket` UDP :9876 receiver, GTAR validation, 64-frame jitter buffer, `StreamSocketListener` TCP :9877 JSON control server |
| `Audio/PcmStreamSource.cs` | `MediaStreamSource` → 10 ms `MediaStreamSample`s, silence on underrun, 5-frame pre-roll, `MediaPlayer` + exponential volume ramp |
| `Assets/*.png` | generated placeholder visual assets |
| `tools/generate_assets.py` | regenerate the placeholder assets (stdlib only) |

## Runtime behaviour

- Binds **UDP 9876** on all interfaces for audio and **TCP 9877** for newline-delimited JSON.
- Validates magic `GTAR`, big-endian sequence, big-endian payload length, and 16-bit stereo
  alignment. Late/duplicate frames are discarded; buffer overflow drops the oldest frame.
- Starts the media pipeline with a 5-frame pre-roll (50 ms). If the Mac goes silent, the
  source serves silence rather than failing the stream.
- `play` / `pause` clear stale buffered audio. `volume` moves the target and applies the
  first exponential step immediately; the 10 ms timer continues the ramp.
- A UI timer (250 ms) refreshes status. The receiver/player are app-level singletons, so
  navigating or backgrounding the page never tears them down.
- Displays the most recent sender as `MacBook IP:port`, the console's own IPv4 address, and
  buffer/underrun counters.

## Protocol

See [`../.ai-context.md`](../.ai-context.md) for the authoritative wire format.

```text
UDP 9876: [4-byte 'GTAR'][4-byte seq BE][2-byte payload_len BE][PCM int16 LE stereo]
TCP 9877: {"cmd":"play"}\n  {"cmd":"pause"}\n  {"cmd":"volume","value":0.85}\n
```

Replies: `{"ok":true,"cmd":"volume","playing":true,"volume":0.15}`.

## Build

See [`BUILD.md`](BUILD.md). Requires Windows + Visual Studio 2022 + Windows 10 SDK 19041;
UWP packaging cannot be produced on macOS.
