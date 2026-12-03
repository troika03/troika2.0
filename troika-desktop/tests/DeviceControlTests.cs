using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Interop;
using System.Windows.Threading;

namespace Troika.Desktop {
    static class DeviceControlTests {
        const string SessionA = "0123456789abcdef0123456789abcdef", SessionB = "fedcba9876543210fedcba9876543210";
        static void Assert(bool value, string message) { if (!value) throw new Exception(message); }

        static void Gate() {
            var now = new DateTime(2026, 11, 14, 0, 0, 0, DateTimeKind.Utc);
            var gate = new DeviceControlGate(() => now);
            Assert(gate.Admit("short", 1000) == "action_failed" && gate.Admit(SessionA.ToUpperInvariant(), 1000) == "action_failed", "malformed session refused");
            Assert(gate.Admit(SessionA, 0) == "session_expired" && !gate.Active, "session without time refused");
            Assert(gate.Admit(SessionA, 5000) == null && gate.Active && gate.Allows(SessionA) && !gate.Allows(SessionB), "session admitted for its id only");
            now = now.AddSeconds(4);
            Assert(gate.Admit(SessionA, 600000) == null, "a later command cannot extend the first deadline");
            now = now.AddSeconds(2);
            Assert(!gate.Allows(SessionA) && gate.Admit(SessionA, 600000) == "session_expired", "deadline closes the session");

            Assert(gate.Admit(SessionB, 99999999) == null, "new session admitted");
            now = now.AddMilliseconds(DeviceControlGate.MaxSessionMs + 1);
            Assert(!gate.Allows(SessionB), "local cap bounds a long server lifetime");

            Assert(gate.Admit(SessionA.Replace('0', '1'), 60000) == null, "third session");
            string current = SessionA.Replace('0', '1');
            gate.Stop();
            Assert(!gate.Active && gate.Admit(current, 60000) == "stopped_by_user", "Stop is final for the session");
            Assert(gate.Admit(SessionB.Replace('f', 'e'), 60000) == null, "a newly approved session works after Stop");
            gate.End(SessionB.Replace('f', 'e'));
            Assert(!gate.Active, "the assistant can end its session");
        }

        static void RankAndPayload() {
            var found = new List<DeviceControlElement>();
            for (int index = 0; index < 100; index++) found.Add(new DeviceControlElement { Role = "text", Text = "t" + index, X = index, Y = 500 });
            for (int index = 0; index < 100; index++) found.Add(new DeviceControlElement { Role = "button", Text = "b" + index, Clickable = true, X = 200 - index, Y = 40 });
            bool truncated;
            var kept = DeviceControlScreen.Rank(found, DeviceControlScreen.MaxElements, out truncated);
            Assert(truncated && kept.Count == DeviceControlScreen.MaxElements, "limit applied");
            Assert(kept.Count(item => item.Clickable) == 100, "interactive elements survive the limit first");
            Assert(kept.Select(item => item.Id).SequenceEqual(Enumerable.Range(1, kept.Count)), "ids are dense");
            Assert(kept[0].Text == "b99" && kept[99].Text == "b0" && kept[100].Role == "text", "reading order: rows, then left to right");

            var secret = new DeviceControlElement { Id = 1, Role = "input", Text = "hunter2", Editable = true, Secure = true }.Payload();
            Assert(!secret.ContainsKey("text") && object.Equals(secret["secure"], true), "secure content never leaves");
            Assert(DeviceControlScreen.Clean("  a\r\n\tb\u0000 c  ") == "a b c", "control characters collapse");
            Assert(DeviceControlScreen.Clean(new string('я', 500)).Length == 160, "long text bounded");
        }

        static void LiveWindow() {
            DeviceControlScreen screen = null; Exception failure = null;
            var thread = new Thread(() => {
                var name = new TextBox { Text = "Привет", Width = 200 };
                System.Windows.Automation.AutomationProperties.SetName(name, "Имя");
                var password = new PasswordBox { Password = "hunter2", Width = 200 };
                var panel = new StackPanel();
                panel.Children.Add(new TextBlock { Text = "Заголовок формы" });
                panel.Children.Add(name); panel.Children.Add(password);
                panel.Children.Add(new CheckBox { Content = "Согласен", IsChecked = true });
                panel.Children.Add(new Button { Content = "Отправить", IsEnabled = false });
                var window = new Window { Title = "Troika control fixture", Width = 320, Height = 260, Content = panel, ShowActivated = false, Left = 40, Top = 40 };
                window.Loaded += delegate {
                    var handle = new WindowInteropHelper(window).Handle;
                    Task.Run(() => {
                        try { screen = DeviceControlScreen.Capture(handle); } catch (Exception error) { failure = error; }
                        window.Dispatcher.BeginInvoke(new Action(window.Close));
                    });
                };
                window.Closed += delegate { Dispatcher.CurrentDispatcher.BeginInvokeShutdown(DispatcherPriority.Background); };
                window.Show();
                Dispatcher.Run();
            });
            thread.SetApartmentState(ApartmentState.STA); thread.Start();
            Assert(thread.Join(30000), "fixture window did not finish");
            if (failure != null) throw failure;
            Assert(screen != null && screen.Title == "Troika control fixture", "window title read");
            var input = screen.Elements.Single(item => item.Role == "input" && !item.Secure);
            Assert(input.Editable && input.Text == "Имя: Привет", "field reports label and value");
            var secure = screen.Elements.Single(item => item.Secure);
            Assert(secure.Text == "" && secure.Editable, "password field is marked, content withheld");
            Assert(screen.Elements.Any(item => item.Role == "checkbox" && item.Checked && item.Text == "Согласен"), "checkbox state");
            Assert(screen.Elements.Any(item => item.Role == "button" && item.Disabled && item.Text == "Отправить"), "disabled button");
            Assert(screen.Elements.Any(item => item.Role == "text" && item.Text == "Заголовок формы"), "plain text kept");
            Assert(screen.Elements.Count(item => item.Text == "Согласен") == 1, "a label inside its control is not repeated");
            Assert(screen.Elements.All(item => item.X > 0 && item.Y > 0 && screen.Find(item.Id) == item), "points and ids resolve");
            string payload = Json.Encode(screen.Payload());
            Assert(!payload.Contains("hunter2"), "password absent from the report");
        }

        static void HostRefusals() {
            using (var api = new ApiClient()) {
                var host = new DeviceControlHost(api, null);
                Func<string, string, Dictionary<string, object>> send = (session, op) =>
                    host.Execute(new Dictionary<string, object> { { "session", session }, { "op", op }, { "remaining_ms", 60000 } });
                Assert(Json.Text(send("bad", "look"), "error") == "action_failed", "malformed session");
                Assert(Json.Text(send(SessionA, "format_disk"), "error") == "action_failed" && host.Controlling, "unknown operation does nothing");
                var missing = host.Execute(new Dictionary<string, object> { { "session", SessionA }, { "op", "tap" }, { "element", 7 }, { "remaining_ms", 60000 } });
                Assert(Json.Text(missing, "error") == "element_not_found", "an id without a look is refused");
                host.StopControl();
                Assert(!host.Controlling && Json.Text(send(SessionA, "look"), "error") == "stopped_by_user", "owner Stop refuses the session");
                Assert(Json.Flag(send(SessionB, "stop"), "ok") && !host.Controlling, "assistant stop");
            }
        }

        // Opt-in: moves the real mouse and types for a few seconds into the test's own window.
        static void RealInput() {
            // Without this the host would switch to the owner's real window behind the fixture.
            DeviceControlScreen.ActOnOwnWindowsForTests();
            string typed = null, afterStop = null; Dictionary<string, object> tap = null, type = null, refused = null, secure = null; Exception failure = null;
            var thread = new Thread(() => {
                var box = new TextBox { Width = 260, Height = 30, Margin = new Thickness(20) };
                var password = new PasswordBox { Width = 260, Height = 30, Margin = new Thickness(20) };
                var panel = new StackPanel(); panel.Children.Add(box); panel.Children.Add(password);
                var window = new Window { Title = "Troika input fixture", Width = 340, Height = 220, Content = panel, Left = 80, Top = 120, Topmost = true };
                window.Loaded += delegate {
                    window.Activate();
                    var boxPoint = box.PointToScreen(new Point(box.ActualWidth / 2, box.ActualHeight / 2));
                    var passwordPoint = password.PointToScreen(new Point(password.ActualWidth / 2, password.ActualHeight / 2));
                    var ui = window.Dispatcher;
                    Task.Run(() => {
                        try {
                            using (var api = new ApiClient()) using (var host = new DeviceControlHost(api, ui)) {
                                Func<string, Dictionary<string, object>, Dictionary<string, object>> send = (op, extra) => {
                                    var command = new Dictionary<string, object> { { "session", SessionA }, { "op", op }, { "remaining_ms", 60000 } };
                                    foreach (var item in extra) command[item.Key] = item.Value;
                                    return host.Execute(command);
                                };
                                var looked = send("look", new Dictionary<string, object>());
                                if (Json.Text(Json.Map(Json.Get(looked, "screen")), "title") != "Troika input fixture") throw new Exception("fixture is not the target; refusing to send input");
                                tap = send("tap", new Dictionary<string, object> { { "x", (int)boxPoint.X }, { "y", (int)boxPoint.Y } });
                                type = send("type", new Dictionary<string, object> { { "text", "Проверка 123 ✓" } });
                                typed = (string)ui.Invoke(new Func<string>(() => box.Text));
                                send("tap", new Dictionary<string, object> { { "x", (int)passwordPoint.X }, { "y", (int)passwordPoint.Y } });
                                secure = send("type", new Dictionary<string, object> { { "text", "secret" } });
                                host.StopControl();
                                refused = send("type", new Dictionary<string, object> { { "text", "после стоп" } });
                                afterStop = (string)ui.Invoke(new Func<string>(() => box.Text + "|" + password.Password));
                            }
                        } catch (Exception error) { failure = error; }
                        ui.BeginInvoke(new Action(window.Close));
                    });
                };
                window.Closed += delegate { Dispatcher.CurrentDispatcher.BeginInvokeShutdown(DispatcherPriority.Background); };
                window.Show();
                Dispatcher.Run();
            });
            thread.SetApartmentState(ApartmentState.STA); thread.Start();
            Assert(thread.Join(90000), "input fixture did not finish");
            if (failure != null) throw failure;
            Assert(Json.Flag(tap, "ok") && Json.Flag(type, "ok"), "click and typing reported: " + Json.Encode(tap) .Substring(0, 60) + " / " + Json.Text(type, "error"));
            Assert(typed == "Проверка 123 ✓", "typed text reached the clicked field: " + typed);
            Assert(Json.Text(secure, "error") == "secure_field", "typing into a focused password field refused");
            Assert(Json.Text(refused, "error") == "stopped_by_user" && afterStop == "Проверка 123 ✓|", "nothing is typed after Stop or into the password box: " + afterStop);
        }

        static int Main(string[] args) {
            try {
                if (args.Length == 1 && args[0] == "--input") { RealInput(); Console.WriteLine("Device control input passed."); return 0; }
                Gate(); RankAndPayload(); LiveWindow(); HostRefusals(); Console.WriteLine("Device control tests passed."); return 0; }
            catch (Exception error) { Console.Error.WriteLine(error); return 1; }
        }
    }
}
