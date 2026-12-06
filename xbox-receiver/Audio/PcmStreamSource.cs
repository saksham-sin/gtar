using System;
using System.Diagnostics;
using System.Runtime.InteropServices.WindowsRuntime;
using System.Threading;
using System.Threading.Tasks;
using Windows.Media.Core;
using Windows.Media.MediaProperties;
using Windows.Media.Playback;

namespace XboxAutoRadio
{
    /// <summary>
    /// Pulls PCM frames from the jitter buffer and hands them to the media pipeline as
    /// 10 ms <see cref="MediaStreamSample"/> objects. If the MacBook stalls, silence is
    /// served so the MediaPlayer clock keeps running instead of failing the stream.
    /// </summary>
    /// <remarks>
    /// <see cref="MediaStreamSource"/> is a sealed WinRT runtime class, so this type
    /// composes one instead of deriving from it.
    /// </remarks>
    public sealed class PcmStreamSource
    {
        public const int SampleRate = 48000;
        public const int Channels = 2;
        public const int BitsPerSample = 16;
        public const int FrameMilliseconds = 10;
        public const int PrebufferFrames = 5;

        private const int SilenceBytes = 480 * Channels * (BitsPerSample / 8);

        private readonly JitterRingBuffer _buffer;
        private readonly MediaStreamSource _source;
        private readonly byte[] _silence = new byte[SilenceBytes];
        private readonly TimeSpan _frameDuration = TimeSpan.FromMilliseconds(FrameMilliseconds);

        private long _frameIndex;
        private long _underruns;
        private long _framesServed;
        private bool _closed;

        public PcmStreamSource(JitterRingBuffer buffer)
        {
            _buffer = buffer ?? throw new ArgumentNullException(nameof(buffer));
            _source = new MediaStreamSource(new AudioStreamDescriptor(
                AudioEncodingProperties.CreatePcm(SampleRate, Channels, BitsPerSample)));
            _source.Starting += OnStarting;
            _source.SampleRequested += OnSampleRequested;
            _source.Closed += OnClosed;
        }

        public MediaStreamSource Source => _source;

        public long Underruns => Interlocked.Read(ref _underruns);

        public long FramesServed => Interlocked.Read(ref _framesServed);

        private async void OnStarting(
            MediaStreamSource sender,
            MediaStreamSourceStartingEventArgs args)
        {
            MediaStreamSourceStartingRequestDeferral deferral = args.Request.GetDeferral();
            try
            {
                // Give the UDP receiver a short pre-roll so playback starts with 50 ms in
                // hand. Never wait forever: if the Mac is offline, start with silence.
                DateTimeOffset deadline = DateTimeOffset.UtcNow.AddMilliseconds(500);
                while (!_closed
                    && _buffer.Count < PrebufferFrames
                    && DateTimeOffset.UtcNow < deadline)
                {
                    await Task.Delay(10);
                }

                _frameIndex = 0;
                args.Request.SetActualStartPosition(TimeSpan.Zero);
            }
            finally
            {
                deferral.Complete();
            }
        }

        private void OnSampleRequested(
            MediaStreamSource sender,
            MediaStreamSourceSampleRequestedEventArgs args)
        {
            if (_closed)
            {
                return;
            }

            AudioPacket packet;
            if (!_buffer.TryDequeue(out packet))
            {
                Interlocked.Increment(ref _underruns);
                packet = new AudioPacket(uint.MaxValue, _silence, DateTimeOffset.Now);
            }

            long index = _frameIndex;
            var sample = MediaStreamSample.CreateFromBuffer(
                packet.Payload.AsBuffer(),
                TimeSpan.FromMilliseconds(index * FrameMilliseconds));
            sample.Duration = _frameDuration;
            args.Request.Sample = sample;

            _frameIndex = index + 1;
            Interlocked.Increment(ref _framesServed);
        }

        private void OnClosed(
            MediaStreamSource sender,
            MediaStreamSourceClosedEventArgs args)
        {
            _closed = true;
        }
    }

    /// <summary>
    /// Owns the process-wide MediaPlayer. The app-level instance survives page navigation
    /// and background transitions, which is what keeps the Xbox mixer fed.
    /// </summary>
    public sealed class AudioEngine : IDisposable
    {
        public const double NormalVolume = 0.85;
        public const double DuckVolume = 0.15;
        private const double RampTauSeconds = 0.06;
        private const double TickSeconds = 0.01;

        private readonly object _stateLock = new object();
        private readonly JitterRingBuffer _buffer = new JitterRingBuffer(64);
        private readonly PcmStreamSource _source;
        private readonly MediaPlayer _player;
        private readonly Timer _rampTimer;

        private double _targetVolume = NormalVolume;
        private double _appliedVolume = NormalVolume;
        private bool _wantedPlaying;
        private bool _disposed;

        public AudioEngine()
        {
            _source = new PcmStreamSource(_buffer);
            _player = new MediaPlayer
            {
                Source = MediaSource.CreateFromMediaStreamSource(_source.Source),
                AudioCategory = MediaPlayerAudioCategory.Media,
                Volume = NormalVolume
            };
            _player.MediaFailed += (_, args) =>
            {
                LastError = args.ErrorMessage ?? "media pipeline failed";
            };

            try
            {
                // The console transport buttons should not steal our stream.
                _player.CommandManager.IsEnabled = false;
            }
            catch (Exception)
            {
                // Older Xbox OS builds may not expose the command manager.
            }

            // 10 ms tick: the first tick after a volume command is audible in <10 ms.
            _rampTimer = new Timer(_ => ApplyRamp(TickSeconds), null, 10, 10);
        }

        public JitterRingBuffer Buffer => _buffer;

        public string LastError { get; private set; }

        public double AppliedVolume
        {
            get
            {
                lock (_stateLock)
                {
                    return _appliedVolume;
                }
            }
        }

        public double TargetVolume
        {
            get
            {
                lock (_stateLock)
                {
                    return _targetVolume;
                }
            }
        }

        public bool IsPlaying
        {
            get
            {
                lock (_stateLock)
                {
                    return _wantedPlaying;
                }
            }
        }

        public long Underruns => _source.Underruns;

        public long FramesServed => _source.FramesServed;

        public string PlaybackState
        {
            get
            {
                try
                {
                    return _player.PlaybackSession.PlaybackState.ToString();
                }
                catch (Exception)
                {
                    return "Unknown";
                }
            }
        }

        public void Start()
        {
            _player.Volume = NormalVolume;
        }

        public void HandleControl(ControlCommand command)
        {
            if (command == null)
            {
                return;
            }

            switch (command.Command)
            {
                case "play":
                    Play();
                    break;
                case "pause":
                    Pause();
                    break;
                case "volume":
                    SetVolumeTarget(command.Value);
                    break;
            }
        }

        private void Play()
        {
            // Frames buffered while paused are stale; refill from the live stream.
            _buffer.Clear();
            lock (_stateLock)
            {
                _wantedPlaying = true;
            }

            try
            {
                _player.Play();
            }
            catch (Exception ex)
            {
                LastError = ex.Message;
            }
        }

        private void Pause()
        {
            lock (_stateLock)
            {
                _wantedPlaying = false;
            }

            try
            {
                _player.Pause();
            }
            catch (Exception ex)
            {
                LastError = ex.Message;
            }

            _buffer.Clear();
        }

        /// <summary>Apply the target immediately, then let the timer smooth the rest.</summary>
        private void SetVolumeTarget(double value)
        {
            value = Math.Max(0.0, Math.Min(1.0, value));
            lock (_stateLock)
            {
                _targetVolume = value;
            }

            ApplyRamp(TickSeconds);
        }

        private void ApplyRamp(double seconds)
        {
            if (_disposed)
            {
                return;
            }

            double next;
            lock (_stateLock)
            {
                if (_appliedVolume == _targetVolume)
                {
                    return;
                }

                double alpha = 1.0 - Math.Exp(-seconds / RampTauSeconds);
                next = _appliedVolume + ((_targetVolume - _appliedVolume) * alpha);
                if (Math.Abs(_targetVolume - next) < 0.0015)
                {
                    next = _targetVolume;
                }

                _appliedVolume = next;
            }

            try
            {
                _player.Volume = next;
            }
            catch (Exception ex)
            {
                LastError = ex.Message;
            }
        }

        public void Dispose()
        {
            _disposed = true;
            _rampTimer?.Dispose();
            try
            {
                _player?.Dispose();
            }
            catch (Exception)
            {
                // Best-effort teardown.
            }
        }
    }
}
