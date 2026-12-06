using System;
using System.Diagnostics;
using Windows.ApplicationModel;
using Windows.ApplicationModel.Activation;
using Windows.ApplicationModel.ExtendedExecution;
using Windows.UI.Xaml;
using Windows.UI.Xaml.Controls;

namespace XboxAutoRadio
{
    /// <summary>
    /// Application host. The audio engine and LAN receiver deliberately live here, not on
    /// MainPage, so navigating away from the page or entering the background cannot tear
    /// down the MediaPlayer. The <c>backgroundMediaPlayback</c> capability keeps audio
    /// alive while GTA 6 is in the foreground.
    /// </summary>
    public sealed partial class App : Application
    {
        private ExtendedExecutionSession _backgroundSession;

        public static AudioEngine Audio { get; private set; }

        public static LanAudioReceiver Receiver { get; private set; }

        public static string StartupError { get; private set; }

        public App()
        {
            InitializeComponent();
            Suspending += OnSuspending;
            EnteredBackground += OnEnteredBackground;
            LeavingBackground += OnLeavingBackground;
        }

        protected override async void OnLaunched(LaunchActivatedEventArgs e)
        {
            Audio = new AudioEngine();
            Audio.Start();

            Receiver = new LanAudioReceiver(Audio.Buffer);
            Receiver.ControlReceived += (_, command) => Audio.HandleControl(command);

            try
            {
                await Receiver.StartAsync();
            }
            catch (Exception ex)
            {
                // Show the failure on the TV instead of crashing at launch.
                StartupError = ex.Message;
                Debug.WriteLine($"LAN receiver failed to start: {ex}");
            }

            Frame rootFrame = Window.Current.Content as Frame;
            if (rootFrame == null)
            {
                rootFrame = new Frame();
                Window.Current.Content = rootFrame;
            }

            if (rootFrame.Content == null)
            {
                rootFrame.Navigate(typeof(MainPage), e.Arguments);
            }

            Window.Current.Activate();
        }

        private async void OnEnteredBackground(object sender, EnteredBackgroundEventArgs e)
        {
            var deferral = e.GetDeferral();
            try
            {
                // Xbox can still throttle/suspend background UI work. This session covers
                // the sockets and ramp timer; the media capability covers playback.
                if (_backgroundSession == null)
                {
                    var session = new ExtendedExecutionSession
                    {
                        Reason = ExtendedExecutionReason.Unspecified,
                        Description = "Keep the LAN audio bridge alive for the Xbox mixer"
                    };
                    session.Revoked += (_, args) =>
                    {
                        Debug.WriteLine($"Background execution revoked: {args.Reason}");
                        _backgroundSession = null;
                    };

                    ExtendedExecutionResult result = await session.RequestExtensionAsync();
                    if (result == ExtendedExecutionResult.Allowed)
                    {
                        _backgroundSession = session;
                    }
                    else
                    {
                        session.Dispose();
                    }
                }
            }
            catch (Exception ex)
            {
                Debug.WriteLine($"Background execution request failed: {ex}");
            }
            finally
            {
                deferral.Complete();
            }
        }

        private void OnLeavingBackground(object sender, LeavingBackgroundEventArgs e)
        {
            Debug.WriteLine("Returned to foreground; LAN receiver is still listening.");
        }

        private void OnSuspending(object sender, SuspendingEventArgs e)
        {
            var deferral = e.SuspendingOperation.GetDeferral();
            // Intentionally do not dispose Audio/Receiver: backgroundMediaPlayback keeps
            // the MediaPlayer and its stream source alive while the console runs GTA 6.
            deferral.Complete();
        }
    }
}
