using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using Windows.Data.Json;
using Windows.Networking.Sockets;
using Windows.Storage.Streams;

namespace XboxAutoRadio
{
    /// <summary>One validated GTAR UDP datagram.</summary>
    public sealed class AudioPacket
    {
        public AudioPacket(uint sequence, byte[] payload, DateTimeOffset receivedAt)
        {
            Sequence = sequence;
            Payload = payload;
            ReceivedAt = receivedAt;
        }

        public uint Sequence { get; }

        public byte[] Payload { get; }

        public DateTimeOffset ReceivedAt { get; }
    }

    /// <summary>
    /// Bounded FIFO jitter buffer. Newest frames win when the buffer is full so latency
    /// stays bounded on a congested Wi-Fi link; late/duplicate sequence numbers are
    /// rejected rather than reordered.
    /// </summary>
    public sealed class JitterRingBuffer
    {
        private readonly object _lock = new object();
        private readonly Queue<AudioPacket> _frames;
        private readonly int _capacity;
        private uint? _lastSequence;

        public JitterRingBuffer(int capacity = 64)
        {
            if (capacity < 1)
            {
                throw new ArgumentOutOfRangeException(nameof(capacity));
            }

            _capacity = capacity;
            _frames = new Queue<AudioPacket>(capacity);
        }

        public int Capacity => _capacity;

        public int Count
        {
            get
            {
                lock (_lock)
                {
                    return _frames.Count;
                }
            }
        }

        public int BufferedMilliseconds => Count * 10;

        public long Dropped { get; private set; }

        public long Duplicates { get; private set; }

        public uint? LastSequence
        {
            get
            {
                lock (_lock)
                {
                    return _lastSequence;
                }
            }
        }

        public bool TryEnqueue(AudioPacket frame)
        {
            lock (_lock)
            {
                if (_lastSequence.HasValue)
                {
                    int delta = unchecked((int)(frame.Sequence - _lastSequence.Value));
                    if (delta <= 0)
                    {
                        Duplicates++;
                        return false;
                    }
                }

                _lastSequence = frame.Sequence;
                if (_frames.Count >= _capacity)
                {
                    _frames.Dequeue();
                    Dropped++;
                }

                _frames.Enqueue(frame);
                return true;
            }
        }

        public bool TryDequeue(out AudioPacket frame)
        {
            lock (_lock)
            {
                if (_frames.Count == 0)
                {
                    frame = null;
                    return false;
                }

                frame = _frames.Dequeue();
                return true;
            }
        }

        /// <summary>
        /// Drop stale audio and forget sequence tracking. A restarted Mac sender begins
        /// again at sequence 0, so retaining the old high-water mark would reject every
        /// new frame until the 32-bit counter wrapped.
        /// </summary>
        public void Clear()
        {
            lock (_lock)
            {
                _frames.Clear();
                _lastSequence = null;
            }
        }
    }

    /// <summary>Parsed JSON control command: play, pause, or volume.</summary>
    public sealed class ControlCommand
    {
        private ControlCommand(string command, double value)
        {
            Command = command;
            Value = value;
        }

        public string Command { get; }

        public double Value { get; }

        public static bool TryParse(string line, out ControlCommand command, out string error)
        {
            command = null;
            error = null;
            if (string.IsNullOrWhiteSpace(line))
            {
                error = "empty control line";
                return false;
            }

            JsonObject message;
            try
            {
                message = JsonObject.Parse(line);
            }
            catch (Exception)
            {
                error = "invalid JSON";
                return false;
            }

            string verb;
            try
            {
                verb = message.GetNamedString("cmd");
            }
            catch (Exception)
            {
                error = "missing cmd";
                return false;
            }

            switch (verb)
            {
                case "play":
                case "pause":
                    command = new ControlCommand(verb, 0.0);
                    return true;
                case "volume":
                    double value;
                    try
                    {
                        value = message.GetNamedNumber("value");
                    }
                    catch (Exception)
                    {
                        error = "volume requires numeric value";
                        return false;
                    }

                    if (double.IsNaN(value) || double.IsInfinity(value) || value < 0.0 || value > 1.0)
                    {
                        error = "volume out of range";
                        return false;
                    }

                    command = new ControlCommand(verb, value);
                    return true;
                default:
                    error = "unknown cmd";
                    return false;
            }
        }
    }

    /// <summary>
    /// UDP :9876 audio receiver + TCP :9877 newline-JSON control server. The socket event
    /// handlers only validate and enqueue: they never block the network thread.
    /// </summary>
    public sealed class LanAudioReceiver : IDisposable
    {
        public const int AudioPort = 9876;
        public const int ControlPort = 9877;
        public const int HeaderSize = 10;
        public const int PayloadBytes = 480 * 2 * 2;

        private static readonly byte[] Magic = { (byte)'G', (byte)'T', (byte)'A', (byte)'R' };

        private readonly object _statsLock = new object();
        private DatagramSocket _udp;
        private StreamSocketListener _tcp;
        private bool _disposed;

        private long _framesReceived;
        private long _bytesReceived;
        private string _lastSource = "—";
        private DateTimeOffset _lastPacketAt;
        private bool _playing;
        private double _volume = 0.85;

        public LanAudioReceiver(JitterRingBuffer buffer)
        {
            Buffer = buffer ?? throw new ArgumentNullException(nameof(buffer));
        }

        public event EventHandler<ControlCommand> ControlReceived;

        public JitterRingBuffer Buffer { get; }

        public bool IsListening { get; private set; }

        public string LastError { get; private set; }

        public long FramesReceived
        {
            get
            {
                lock (_statsLock)
                {
                    return _framesReceived;
                }
            }
        }

        public long BytesReceived
        {
            get
            {
                lock (_statsLock)
                {
                    return _bytesReceived;
                }
            }
        }

        public string LastSourceAddress
        {
            get
            {
                lock (_statsLock)
                {
                    return _lastSource;
                }
            }
        }

        public DateTimeOffset LastPacketAt
        {
            get
            {
                lock (_statsLock)
                {
                    return _lastPacketAt;
                }
            }
        }

        public int BufferedFrames => Buffer.Count;

        public long BufferDrops => Buffer.Dropped;

        public long Duplicates => Buffer.Duplicates;

        public async Task StartAsync()
        {
            try
            {
                _udp = new DatagramSocket();
                _udp.MessageReceived += OnUdpMessage;
                await _udp.BindServiceNameAsync(AudioPort.ToString());

                _tcp = new StreamSocketListener();
                _tcp.ConnectionReceived += OnTcpConnection;
                await _tcp.BindServiceNameAsync(ControlPort.ToString());

                IsListening = true;
                Debug.WriteLine($"Listening on UDP {AudioPort} / TCP {ControlPort}");
            }
            catch (Exception ex)
            {
                LastError = ex.Message;
                IsListening = false;
                throw;
            }
        }

        private async void OnUdpMessage(
            DatagramSocket sender,
            DatagramSocketMessageReceivedEventArgs args)
        {
            try
            {
                DataReader reader = args.GetDataReader();
                uint length = reader.UnconsumedBufferLength;
                if (length < HeaderSize || length > HeaderSize + ushort.MaxValue)
                {
                    return;
                }

                var bytes = new byte[length];
                reader.ReadBytes(bytes);

                AudioPacket packet = ParseDatagram(bytes);
                if (packet == null)
                {
                    return;
                }

                string source = args.RemoteAddress?.CanonicalName ?? "unknown";
                string port = args.RemotePort ?? "0";
                DateTimeOffset now = DateTimeOffset.Now;
                lock (_statsLock)
                {
                    _framesReceived++;
                    _bytesReceived += length;
                    _lastSource = $"{source}:{port}";
                    _lastPacketAt = now;
                }

                Buffer.TryEnqueue(packet);
            }
            catch (Exception ex)
            {
                // Never let one malformed datagram kill the receiver loop.
                Debug.WriteLine($"UDP receive failed: {ex.Message}");
            }
        }

        /// <summary>Validate the GTAR header and copy the PCM payload.</summary>
        public static AudioPacket ParseDatagram(byte[] bytes)
        {
            if (bytes == null || bytes.Length < HeaderSize)
            {
                return null;
            }

            if (bytes[0] != Magic[0] || bytes[1] != Magic[1]
                || bytes[2] != Magic[2] || bytes[3] != Magic[3])
            {
                return null;
            }

            uint sequence = ((uint)bytes[4] << 24)
                | ((uint)bytes[5] << 16)
                | ((uint)bytes[6] << 8)
                | bytes[7];
            int payloadLength = ((int)bytes[8] << 8) | bytes[9];

            if (payloadLength == 0
                || payloadLength % 4 != 0
                || payloadLength != bytes.Length - HeaderSize)
            {
                return null;
            }

            var payload = new byte[payloadLength];
            System.Buffer.BlockCopy(bytes, HeaderSize, payload, 0, payloadLength);
            return new AudioPacket(sequence, payload, DateTimeOffset.Now);
        }

        private async void OnTcpConnection(
            StreamSocketListener sender,
            StreamSocketListenerConnectionReceivedEventArgs args)
        {
            StreamSocket socket = args.Socket;
            try
            {
                using (socket)
                using (Stream input = socket.InputStream.AsStreamForRead())
                using (Stream output = socket.OutputStream.AsStreamForWrite())
                using (var reader = new StreamReader(input, Encoding.UTF8))
                using (var writer = new StreamWriter(output, new UTF8Encoding(false)))
                {
                    writer.AutoFlush = true;
                    while (!_disposed)
                    {
                        string line = await reader.ReadLineAsync();
                        if (line == null)
                        {
                            break;
                        }

                        if (line.Length == 0)
                        {
                            continue;
                        }

                        string reply = ProcessControlLine(line);
                        await writer.WriteLineAsync(reply);
                        await writer.FlushAsync();
                    }
                }
            }
            catch (Exception ex)
            {
                Debug.WriteLine($"Control connection closed: {ex.Message}");
            }
        }

        private string ProcessControlLine(string line)
        {
            if (!ControlCommand.TryParse(line, out ControlCommand command, out string error))
            {
                var failure = new JsonObject
                {
                    ["ok"] = JsonValue.CreateBooleanValue(false),
                    ["error"] = JsonValue.CreateStringValue(error ?? "bad command")
                };
                return failure.Stringify();
            }

            lock (_statsLock)
            {
                if (command.Command == "play")
                {
                    _playing = true;
                }
                else if (command.Command == "pause")
                {
                    _playing = false;
                }
                else if (command.Command == "volume")
                {
                    _volume = command.Value;
                }
            }

            try
            {
                ControlReceived?.Invoke(this, command);
            }
            catch (Exception ex)
            {
                Debug.WriteLine($"Control handler failed: {ex}");
            }

            bool playing;
            double volume;
            lock (_statsLock)
            {
                playing = _playing;
                volume = _volume;
            }

            var ack = new JsonObject
            {
                ["ok"] = JsonValue.CreateBooleanValue(true),
                ["cmd"] = JsonValue.CreateStringValue(command.Command),
                ["playing"] = JsonValue.CreateBooleanValue(playing),
                ["volume"] = JsonValue.CreateNumberValue(volume)
            };
            return ack.Stringify();
        }

        public void Dispose()
        {
            _disposed = true;
            IsListening = false;
            try
            {
                _udp?.Dispose();
            }
            catch (Exception)
            {
                // Best-effort teardown.
            }

            try
            {
                _tcp?.Dispose();
            }
            catch (Exception)
            {
                // Best-effort teardown.
            }
        }
    }
}
