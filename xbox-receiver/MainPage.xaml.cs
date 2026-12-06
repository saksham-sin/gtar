using System;
using System.Linq;
using Windows.Networking;
using Windows.Networking.Connectivity;
using Windows.UI;
using Windows.UI.Xaml;
using Windows.UI.Xaml.Controls;
using Windows.UI.Xaml.Media;

namespace XboxAutoRadio
{
    /// <summary>
    /// 10-foot status screen. It reads App.Audio/App.Receiver; it never owns them, so page
    /// lifecycle cannot interrupt the UDP receiver or the media player.
    /// </summary>
    public sealed partial class MainPage : Page
    {
        private static readonly Color OnlineColor = Color.FromArgb(255, 124, 231, 177);
        private static readonly Color OfflineColor = Color.FromArgb(255, 242, 124, 124);

        private readonly DispatcherTimer _refreshTimer;

        public MainPage()
        {
            InitializeComponent();

            _refreshTimer = new DispatcherTimer
            {
                Interval = TimeSpan.FromMilliseconds(250)
            };
            _refreshTimer.Tick += (_, __) => Refresh();

            Loaded += (_, __) =>
            {
                Refresh();
                _refreshTimer.Start();
            };
            Unloaded += (_, __) => _refreshTimer.Stop();
        }

        private void Refresh()
        {
            AudioEngine audio = App.Audio;
            LanAudioReceiver receiver = App.Receiver;
            if (audio == null || receiver == null)
            {
                return;
            }

            bool listening = receiver.IsListening;
            StatusText.Text = listening ? "LISTENING" : "OFFLINE";
            StatusDot.Fill = new SolidColorBrush(listening ? OnlineColor : OfflineColor);

            ConnectionText.Text = string.IsNullOrEmpty(receiver.LastSourceAddress)
                || receiver.LastSourceAddress == "—"
                ? "MacBook  — waiting for UDP audio"
                : $"MacBook  {receiver.LastSourceAddress}";

            LocalIpText.Text = $"this console  {GetLocalIpv4()}  ·  UDP 9876 / TCP 9877";

            int bufferedFrames = receiver.BufferedFrames;
            double bufferedMs = bufferedFrames * 10.0;
            BufferText.Text =
                $"Buffer  {bufferedMs:F0} ms  ·  {bufferedFrames}/{receiver.Buffer.Capacity} frames";
            // 160 ms is a healthy target; scale the bar to it.
            BufferBar.Value = Math.Min(100.0, (bufferedMs / 160.0) * 100.0);

            long frames = receiver.FramesReceived;
            StatsText.Text =
                $"{frames:N0} frames  ·  {receiver.BytesReceived / 1024.0 / 1024.0:F1} MB received";

            string packetAge = "no packets yet";
            if (receiver.LastPacketAt != default)
            {
                double age = (DateTimeOffset.Now - receiver.LastPacketAt).TotalSeconds;
                packetAge = $"last packet {age:F1}s ago";
            }

            LossText.Text =
                $"lost {receiver.BufferDrops}  ·  duplicates {receiver.Duplicates}"
                + $"  ·  underruns {audio.Underruns}  ·  {packetAge}";

            double volume = audio.AppliedVolume;
            VolumeText.Text = $"{volume * 100:F0}%";
            VolumeBar.Value = volume * 100.0;

            TrackText.Text = audio.IsPlaying
                ? "Background audio  ·  playing"
                : "Background audio  ·  paused";
            PlaybackStateText.Text =
                $"MediaPlayer {audio.PlaybackState}  ·  {audio.FramesServed:N0} frames served";

            string error = App.StartupError ?? audio.LastError ?? receiver.LastError;
            if (string.IsNullOrEmpty(error))
            {
                ErrorText.Text = string.Empty;
                ErrorText.Visibility = Visibility.Collapsed;
            }
            else
            {
                ErrorText.Text = error;
                ErrorText.Visibility = Visibility.Visible;
            }
        }

        private static string GetLocalIpv4()
        {
            try
            {
                HostName host = NetworkInformation.GetHostNames()
                    .FirstOrDefault(candidate =>
                        candidate.Type == HostNameType.Ipv4
                        && candidate.IPInformation != null
                        && !candidate.CanonicalName.StartsWith("127."));
                return host?.CanonicalName ?? "0.0.0.0";
            }
            catch (Exception)
            {
                return "0.0.0.0";
            }
        }
    }
}
