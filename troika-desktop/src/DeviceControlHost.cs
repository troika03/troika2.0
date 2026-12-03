using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Net.WebSockets;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Shapes;
using System.Windows.Threading;

namespace Troika.Desktop {
    // What the owner sees while Troika controls the PC: a banner with Stop and a pointer for every action.
    internal sealed class DeviceControlOverlay : IDisposable {
        private const int ExStyle = -20, Tip = 19;
        private const int ClickThrough = 0x080000A0, NoActivate = 0x08000080; // no activate + tool window (+ transparent input)
        private const uint MoveOnly = 0x0011;
        private readonly Window banner, pointer;
        private readonly TextBlock label, caption;
        private readonly Ellipse ring;
        private readonly Border badge;
        private IntPtr pointerHandle;
        private System.Drawing.Point last;
        private bool placed;

        internal DeviceControlOverlay(Action stop) {
            var ink = new SolidColorBrush(Color.FromRgb(25, 77, 56));
            caption = new TextBlock { Text = "Тройка управляет компьютером", Foreground = Brushes.White, FontFamily = BrandAssets.Font,
                FontSize = 14, FontWeight = FontWeights.SemiBold, VerticalAlignment = VerticalAlignment.Center, Margin = new Thickness(14, 0, 12, 0) };
            var button = new Button { Content = "Стоп", FontFamily = BrandAssets.Font, FontSize = 14, FontWeight = FontWeights.SemiBold,
                Padding = new Thickness(16, 5, 16, 6), Margin = new Thickness(0, 6, 6, 6), Focusable = false, Cursor = System.Windows.Input.Cursors.Hand,
                Background = Brushes.White, Foreground = ink, BorderThickness = new Thickness(0) };
            System.Windows.Automation.AutomationProperties.SetName(button, "Остановить управление");
            button.Click += delegate { stop(); };
            var row = new StackPanel { Orientation = Orientation.Horizontal };
            row.Children.Add(caption); row.Children.Add(button);
            banner = new Window { Title = "Тройка управляет компьютером", WindowStyle = WindowStyle.None, AllowsTransparency = true,
                Background = Brushes.Transparent, ShowInTaskbar = false, ShowActivated = false, Topmost = true, Focusable = false,
                ResizeMode = ResizeMode.NoResize, SizeToContent = SizeToContent.WidthAndHeight,
                Content = new Border { Background = ink, CornerRadius = new CornerRadius(10), Child = row } };
            banner.SourceInitialized += delegate { Style(new WindowInteropHelper(banner).Handle, NoActivate); };
            banner.Loaded += delegate { banner.Left = SystemParameters.WorkArea.Left + (SystemParameters.WorkArea.Width - banner.ActualWidth) / 2; banner.Top = SystemParameters.WorkArea.Top + 8; };

            var surface = new Canvas { IsHitTestVisible = false };
            ring = new Ellipse { Width = 29, Height = 29, Stroke = ink, StrokeThickness = 2, Fill = new SolidColorBrush(Color.FromArgb(67, 69, 218, 121)), Visibility = Visibility.Hidden };
            Canvas.SetLeft(ring, 5); Canvas.SetTop(ring, 5); surface.Children.Add(ring);
            var arrow = new Polygon { Fill = ink, Stroke = Brushes.White, StrokeThickness = 2, Points = new PointCollection { new Point(0, 0), new Point(24, 13),
                new Point(13, 15), new Point(18, 26), new Point(12, 29), new Point(7, 17), new Point(2, 24) } };
            Canvas.SetLeft(arrow, Tip); Canvas.SetTop(arrow, Tip); surface.Children.Add(arrow);
            label = new TextBlock { Foreground = Brushes.White, FontFamily = BrandAssets.Font, FontSize = 13, FontWeight = FontWeights.SemiBold };
            badge = new Border { Background = ink, CornerRadius = new CornerRadius(5), Padding = new Thickness(8, 3, 8, 4), Child = label, Visibility = Visibility.Hidden };
            Canvas.SetLeft(badge, 46); Canvas.SetTop(badge, 35); surface.Children.Add(badge);
            pointer = new Window { Title = "Указатель Тройки", WindowStyle = WindowStyle.None, AllowsTransparency = true, Background = Brushes.Transparent,
                ShowInTaskbar = false, ShowActivated = false, Topmost = true, Focusable = false, IsHitTestVisible = false,
                ResizeMode = ResizeMode.NoResize, Width = 190, Height = 69, Content = surface };
            pointer.SourceInitialized += delegate { pointerHandle = new WindowInteropHelper(pointer).Handle; Style(pointerHandle, ClickThrough); };
        }

        private static void Style(IntPtr handle, int flags) {
            int style = GetWindowLong(handle, ExStyle);
            if (SetWindowLong(handle, ExStyle, style | flags) == 0 && Marshal.GetLastWin32Error() != 0) throw new Win32Exception(Marshal.GetLastWin32Error());
        }

        internal void Show() { if (!banner.IsVisible) banner.Show(); }

        internal void Hide() { if (banner.IsVisible) banner.Hide(); if (pointer.IsVisible) pointer.Hide(); placed = false; }

        // One animation frame; progress 1 shows the ring and the action name.
        internal void Point(int x, int y, double progress, string action) {
            if (pointerHandle == IntPtr.Zero) new WindowInteropHelper(pointer).EnsureHandle();
            if (!placed) { last = new System.Drawing.Point(x + 90, y + 50); placed = true; }
            int px = (int)(last.X + (x - last.X) * progress), py = (int)(last.Y + (y - last.Y) * progress);
            var offset = HwndSource.FromHwnd(pointerHandle).CompositionTarget.TransformToDevice.Transform(new Point(Tip, Tip));
            SetWindowPos(pointerHandle, new IntPtr(-1), px - (int)offset.X, py - (int)offset.Y, 0, 0, MoveOnly);
            bool arrived = progress >= 1;
            label.Text = action;
            ring.Visibility = badge.Visibility = arrived ? Visibility.Visible : Visibility.Hidden;
            if (arrived) last = new System.Drawing.Point(x, y);
            if (!pointer.IsVisible) pointer.Show();
        }

        public void Dispose() { banner.Close(); pointer.Close(); }

        [DllImport("user32.dll", EntryPoint = "GetWindowLongW", SetLastError = true)] private static extern int GetWindowLong(IntPtr window, int index);
        [DllImport("user32.dll", EntryPoint = "SetWindowLongW", SetLastError = true)] private static extern int SetWindowLong(IntPtr window, int index, int style);
        [DllImport("user32.dll", SetLastError = true)] private static extern bool SetWindowPos(IntPtr window, IntPtr after, int x, int y, int width, int height, uint flags);
    }

    // Receives approved control commands for this PC over the account's device channel.
    public sealed class DeviceControlHost : IDisposable {
        private const int MaxMessageBytes = 256 * 1024, IdleSeconds = 90;
        private readonly ApiClient api;
        private readonly Dispatcher ui;
        private readonly DeviceControlGate gate = new DeviceControlGate();
        private readonly SemaphoreSlim turn = new SemaphoreSlim(1, 1);
        private CancellationTokenSource life;
        private DeviceControlOverlay overlay;
        private DeviceControlScreen screen;
        private DateTime lastCommand = DateTime.MinValue;
        public Action<bool> ActiveChanged;

        public DeviceControlHost(ApiClient api, Dispatcher ui) { this.api = api; this.ui = ui; }

        public bool Running { get { return life != null; } }
        public bool Controlling { get { return gate.Active; } }

        public void Start() {
            if (life != null) return;
            life = new CancellationTokenSource();
            var token = life.Token;
            Task.Run(() => Loop(token));
        }

        public void Stop() {
            var active = life; life = null;
            if (active != null) { active.Cancel(); active.Dispose(); }
            StopControl();
        }

        // The owner's Stop: final for the current session.
        public void StopControl() { gate.Stop(); HideOverlay(); }

        public void Dispose() { Stop(); if (overlay != null && ui != null) ui.Invoke(new Action(() => { overlay.Dispose(); overlay = null; })); }

        private async Task Loop(CancellationToken token) {
            int delay = 2000;
            while (!token.IsCancellationRequested) {
                // Signed out: stay quiet until the owner signs in again.
                if (!api.Account.SignedIn) { try { await Task.Delay(5000, token); } catch (OperationCanceledException) { break; } continue; }
                try {
                    using (var socket = await api.OpenDeviceChannel(token)) { delay = 2000; await Serve(socket, token); }
                } catch (OperationCanceledException) { if (token.IsCancellationRequested) break; }
                catch (Exception) { }
                HideOverlay();
                try { await Task.Delay(delay, token); } catch (OperationCanceledException) { break; }
                delay = Math.Min(delay * 2, 60000);
            }
        }

        private async Task Serve(ClientWebSocket socket, CancellationToken token) {
            string account = api.Account.Token;
            using (var link = CancellationTokenSource.CreateLinkedTokenSource(token)) {
                var watch = Watch(account, link);
                var sending = new SemaphoreSlim(1, 1);
                var buffer = new byte[16 * 1024];
                try {
                    while (socket.State == WebSocketState.Open) {
                        var message = new System.IO.MemoryStream();
                        WebSocketReceiveResult part;
                        do {
                            part = await socket.ReceiveAsync(new ArraySegment<byte>(buffer), link.Token);
                            if (part.MessageType == WebSocketMessageType.Close) return;
                            message.Write(buffer, 0, part.Count);
                            if (message.Length > MaxMessageBytes) return;
                        } while (!part.EndOfMessage);
                        if (part.MessageType != WebSocketMessageType.Text) continue;
                        Dictionary<string, object> command;
                        try { command = Json.Parse(Encoding.UTF8.GetString(message.ToArray())); } catch { continue; }
                        string id = Json.Text(command, "id");
                        if (id.Length == 0) continue;
                        var pending = Task.Run(async () => {
                            Dictionary<string, object> result;
                            if (Json.Text(command, "action") != "device_control") result = Fail("unknown_action");
                            else {
                                await turn.WaitAsync(link.Token);
                                try { result = Execute(Json.Map(Json.Get(command, "params"))); } finally { turn.Release(); }
                            }
                            var reply = Encoding.UTF8.GetBytes(Json.Encode(new Dictionary<string, object> { { "id", id }, { "result", result } }));
                            await sending.WaitAsync(link.Token);
                            try { await socket.SendAsync(new ArraySegment<byte>(reply), WebSocketMessageType.Text, true, link.Token); } finally { sending.Release(); }
                        });
                    }
                } finally { link.Cancel(); }
            }
        }

        // Reconnect with the new token after a refresh, sign-out or account switch; hide an idle banner.
        private async Task Watch(string account, CancellationTokenSource link) {
            try {
                while (!link.IsCancellationRequested) {
                    await Task.Delay(5000, link.Token);
                    if (api.Account.Token != account) { link.Cancel(); return; }
                    if (!gate.Active || (DateTime.UtcNow - lastCommand).TotalSeconds > IdleSeconds) HideOverlay();
                }
            } catch (OperationCanceledException) { }
        }

        private static Dictionary<string, object> Fail(string code) { return new Dictionary<string, object> { { "ok", false }, { "error", code } }; }

        private Dictionary<string, object> Done() {
            var result = new Dictionary<string, object> { { "ok", true } };
            if (screen != null) result["screen"] = screen.Payload();
            return result;
        }

        public Dictionary<string, object> Execute(Dictionary<string, object> command) {
            string session = Json.Text(command, "session"), op = Json.Text(command, "op");
            if (op == "stop") { gate.End(session); HideOverlay(); return new Dictionary<string, object> { { "ok", true } }; }
            string refusal = gate.Admit(session, Json.Number(command, "remaining_ms"));
            if (refusal != null) { if (!gate.Active) HideOverlay(); return Fail(refusal); }
            lastCommand = DateTime.UtcNow;
            ShowOverlay();
            try {
                switch (op) {
                    case "look": Look(IntPtr.Zero); return Done();
                    case "wait": Pause(session, (int)Math.Max(1, Math.Min(5, Json.Number(command, "seconds"))) * 1000); Look(IntPtr.Zero); return Done();
                    case "tap": return Tap(session, command);
                    case "type": return Type(session, command);
                    case "key":
                        Focus(session);
                        if (!DeviceControlNative.PressNamed(Json.Text(command, "key"))) return Fail("unsupported_key");
                        Pause(session, 500); Look(IntPtr.Zero); return Done();
                    case "scroll": return Scroll(session, command);
                    case "open_app": return OpenApp(session, Json.Text(command, "app"));
                }
                return Fail("action_failed");
            } catch (OperationCanceledException) { return Fail("stopped_by_user"); }
            catch (ElementNotAvailableException) { return Fail("stale_screen"); }
            catch (TimeoutException) { return Fail("screen_unavailable"); }
            catch (Exception) { return Fail("action_failed"); }
        }

        private void Guard(string session) { if (!gate.Allows(session)) throw new OperationCanceledException(); }

        private void Pause(string session, int milliseconds) {
            for (int waited = 0; waited < milliseconds; waited += 50) { Guard(session); Thread.Sleep(50); }
            Guard(session);
        }

        private void Look(IntPtr window) {
            screen = DeviceControlScreen.Capture(window != IntPtr.Zero ? window : DeviceControlNative.Target());
        }

        // Brings the window from the last look back to the front before input.
        private void Focus(string session) {
            Guard(session);
            if (screen != null && DeviceControlNative.Alive(screen.Window)) DeviceControlNative.Activate(screen.Window);
        }

        private bool Locate(Dictionary<string, object> command, out DeviceControlElement element, out int x, out int y) {
            element = null; x = y = 0;
            if (command.ContainsKey("element")) {
                element = screen == null ? null : screen.Find((int)Json.Number(command, "element"));
                if (element == null) return false;
                // The live rectangle: the element may have moved since the look.
                var bounds = element.Source.Current.BoundingRectangle;
                if (bounds.IsEmpty) return false;
                x = (int)(bounds.Left + bounds.Width / 2); y = (int)(bounds.Top + bounds.Height / 2);
                return true;
            }
            x = (int)Json.Number(command, "x"); y = (int)Json.Number(command, "y");
            return true;
        }

        private void Aim(string session, int x, int y, string action) {
            const int frames = 10;
            for (int frame = 1; frame <= frames; frame++) {
                Guard(session);
                double progress = frame / (double)frames;
                if (overlay != null) ui.Invoke(new Action(() => { if (overlay != null) overlay.Point(x, y, progress, action); }));
                Thread.Sleep(frame == frames ? 220 : 18);
            }
            Guard(session);
        }

        private Dictionary<string, object> Tap(string session, Dictionary<string, object> command) {
            DeviceControlElement element; int x, y;
            if (!Locate(command, out element, out x, out y)) return Fail("element_not_found");
            Focus(session);
            bool right = Json.Flag(command, "hold"), twice = Json.Flag(command, "double");
            Aim(session, x, y, right ? "Правый клик" : twice ? "Двойной клик" : "Клик");
            DeviceControlNative.Click(x, y, right, twice);
            Pause(session, 700); Look(IntPtr.Zero);
            return Done();
        }

        private Dictionary<string, object> Type(string session, Dictionary<string, object> command) {
            string text = Json.Text(command, "text");
            if (text.Length == 0 || text.Length > 2000) return Fail("action_failed");
            DeviceControlElement element; int x, y;
            if (!Locate(command, out element, out x, out y)) return Fail("element_not_found");
            if (element != null && (element.Secure || !element.Editable)) return Fail(element.Secure ? "secure_field" : "no_focused_input");
            Focus(session);
            if (element != null) {
                Aim(session, x, y, "Ввод");
                DeviceControlNative.Click(x, y, false, false);
                Pause(session, 250);
                DeviceControlNative.PressNamed("select_all");
                Pause(session, 80);
            }
            // Never type into a password field, whoever focused it.
            AutomationElement focused = null;
            try { focused = AutomationElement.FocusedElement; } catch { }
            if (focused != null) {
                bool secure = false;
                try { secure = focused.Current.IsPassword; } catch { }
                if (secure) return Fail("secure_field");
            }
            Guard(session);
            DeviceControlNative.TypeText(text, () => gate.Allows(session));
            if (Json.Flag(command, "submit")) { Pause(session, 120); DeviceControlNative.PressNamed("enter"); }
            Pause(session, 500); Look(IntPtr.Zero);
            return Done();
        }

        private Dictionary<string, object> Scroll(string session, Dictionary<string, object> command) {
            string direction = Json.Text(command, "direction");
            if (direction != "up" && direction != "down" && direction != "left" && direction != "right") return Fail("action_failed");
            DeviceControlElement element; int x, y;
            if (!Locate(command, out element, out x, out y)) return Fail("element_not_found");
            Focus(session);
            if (element == null) {
                var frame = screen != null && DeviceControlNative.Alive(screen.Window) ? DeviceControlNative.Bounds(screen.Window) : Rect.Empty;
                if (frame.IsEmpty) return Fail("screen_unavailable");
                x = (int)(frame.Left + frame.Width / 2); y = (int)(frame.Top + frame.Height / 2);
            }
            Aim(session, x, y, "Прокрутка");
            DeviceControlNative.Scroll(x, y, direction);
            Pause(session, 500); Look(IntPtr.Zero);
            return Done();
        }

        private Dictionary<string, object> OpenApp(string session, string app) {
            if (app.Trim().Length == 0 || app.Length > 80) return Fail("app_not_found");
            Guard(session);
            var open = DeviceControlNative.FindWindow(app);
            if (open != IntPtr.Zero) { DeviceControlNative.Activate(open); Pause(session, 300); Look(open); return Done(); }
            // Like a person: Start, the name, Enter.
            DeviceControlNative.PressNamed("win");
            Pause(session, 900);
            DeviceControlNative.TypeText(app.Trim(), () => gate.Allows(session));
            Pause(session, 1500);
            DeviceControlNative.PressNamed("enter");
            Pause(session, 2500); Look(IntPtr.Zero);
            return Done();
        }

        private void ShowOverlay() {
            if (ui == null) return;
            ui.Invoke(new Action(() => {
                if (overlay == null) overlay = new DeviceControlOverlay(StopControl);
                overlay.Show();
            }));
            if (ActiveChanged != null) ActiveChanged(true);
        }

        private void HideOverlay() {
            screen = null;
            if (ui == null || overlay == null) return;
            ui.BeginInvoke(new Action(() => { if (overlay != null) overlay.Hide(); }));
            if (ActiveChanged != null) ActiveChanged(false);
        }
    }

    public sealed partial class MainWindow {
        private DeviceControlHost deviceControl;

        // Keeps this PC reachable for approved control while the owner is signed in.
        private void SyncDeviceControl() {
            if (preview) return;
            if (closed) return;
            if (deviceControl == null) deviceControl = new DeviceControlHost(api, Dispatcher);
            deviceControl.Start();
        }

        private void DisposeDeviceControl() { if (deviceControl != null) { deviceControl.Dispose(); deviceControl = null; } }
    }
}
