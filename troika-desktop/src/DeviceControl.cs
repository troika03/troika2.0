using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Automation;

namespace Troika.Desktop {
    // Local half of an approved control session. The server opens a session after the owner's
    // approval; Stop on this PC is final for that session id.
    public sealed class DeviceControlGate {
        public const double MaxSessionMs = 600000;
        private readonly object sync = new object();
        private readonly Func<DateTime> clock;
        private readonly HashSet<string> stopped = new HashSet<string>();
        private string current = "";
        private DateTime deadline;

        public DeviceControlGate(Func<DateTime> clock = null) { this.clock = clock ?? (() => DateTime.UtcNow); }

        public bool Active { get { lock (sync) return current.Length > 0 && clock() < deadline; } }

        // Null when the command may run; otherwise the error code for the server.
        public string Admit(string session, double remainingMs) {
            lock (sync) {
                if (!ValidSession(session)) return "action_failed";
                if (stopped.Contains(session)) return "stopped_by_user";
                if (session != current) {
                    if (!(remainingMs >= 1)) return "session_expired";
                    current = session;
                    deadline = clock().AddMilliseconds(Math.Min(remainingMs, MaxSessionMs));
                }
                if (clock() >= deadline) { current = ""; return "session_expired"; }
                return null;
            }
        }

        public bool Allows(string session) { lock (sync) return session.Length > 0 && session == current && clock() < deadline; }

        // The owner pressed Stop.
        public void Stop() {
            lock (sync) {
                if (current.Length == 0) return;
                if (stopped.Count >= 64) stopped.Clear();
                stopped.Add(current);
                current = "";
            }
        }

        // The assistant finished.
        public void End(string session) { lock (sync) if (session == current) current = ""; }

        private static bool ValidSession(string session) {
            if (session == null || session.Length != 32) return false;
            foreach (char c in session) if (!(c >= '0' && c <= '9' || c >= 'a' && c <= 'f')) return false;
            return true;
        }
    }

    public sealed class DeviceControlElement {
        public int Id, X, Y;
        public string Role = "other", Text = "";
        public bool Clickable, Editable, Checked, Focused, Secure, Disabled;
        internal AutomationElement Source;
        internal Rect Bounds;

        public bool Interactive { get { return Clickable || Editable; } }

        public Dictionary<string, object> Payload() {
            var item = new Dictionary<string, object> { { "id", Id }, { "role", Role }, { "x", X }, { "y", Y } };
            // A secure field never reports its content.
            if (!Secure && Text.Length > 0) item["text"] = Text;
            if (Clickable) item["clickable"] = true;
            if (Editable) item["editable"] = true;
            if (Checked) item["checked"] = true;
            if (Focused) item["focused"] = true;
            if (Secure) item["secure"] = true;
            if (Disabled) item["disabled"] = true;
            return item;
        }
    }

    public sealed class DeviceControlScreen {
        public const int MaxElements = 120;
        // Test hook: lets a test drive its own fixture window instead of the owner's apps.
        public static void ActOnOwnWindowsForTests() { DeviceControlNative.SkipOwnWindows = false; }
        private const int MaxCandidates = 1500, MaxText = 160;
        public string App = "", Title = "";
        public int Width, Height;
        public bool Truncated;
        public readonly List<DeviceControlElement> Elements = new List<DeviceControlElement>();
        public readonly List<string> Windows = new List<string>();
        internal IntPtr Window;

        public DeviceControlElement Find(int id) {
            foreach (var item in Elements) if (item.Id == id) return item;
            return null;
        }

        public Dictionary<string, object> Payload() {
            var items = new List<object>();
            foreach (var item in Elements) items.Add(item.Payload());
            var screen = new Dictionary<string, object> { { "app", App }, { "title", Title }, { "width", Width }, { "height", Height },
                { "elements", items }, { "windows", Windows.ToArray() } };
            if (Truncated) screen["truncated"] = true;
            return screen;
        }

        // Keeps what a person would act on first, then readable text, in reading order.
        public static List<DeviceControlElement> Rank(IEnumerable<DeviceControlElement> found, int limit, out bool truncated) {
            var interactive = new List<DeviceControlElement>(); var passive = new List<DeviceControlElement>();
            foreach (var item in found) (item.Interactive ? interactive : passive).Add(item);
            var kept = new List<DeviceControlElement>();
            foreach (var item in interactive) if (kept.Count < limit) kept.Add(item);
            foreach (var item in passive) if (kept.Count < limit) kept.Add(item);
            truncated = interactive.Count + passive.Count > kept.Count;
            kept.Sort((a, b) => { int rowA = a.Y / 12, rowB = b.Y / 12; return rowA != rowB ? rowA.CompareTo(rowB) : a.X.CompareTo(b.X); });
            for (int index = 0; index < kept.Count; index++) kept[index].Id = index + 1;
            return kept;
        }

        public static string Clean(string value) {
            if (string.IsNullOrEmpty(value)) return "";
            var text = new StringBuilder(Math.Min(value.Length, MaxText + 1)); bool space = false;
            foreach (char c in value) {
                if (char.IsControl(c) || char.IsWhiteSpace(c)) { space = text.Length > 0; continue; }
                if (space) { text.Append(' '); space = false; }
                text.Append(c);
                if (text.Length > MaxText) break;
            }
            return text.Length > MaxText ? text.ToString(0, MaxText - 1).TrimEnd() + "…" : text.ToString();
        }

        // Reads one top-level window through UI Automation. No pixels are captured.
        public static DeviceControlScreen Capture(IntPtr window, int timeoutMs = 7000) {
            var screen = new DeviceControlScreen { Window = window, Width = (int)SystemParameters.VirtualScreenWidth, Height = (int)SystemParameters.VirtualScreenHeight };
            DeviceControlNative.ScreenPixels(out screen.Width, out screen.Height);
            foreach (var title in DeviceControlNative.WindowTitles(8)) screen.Windows.Add(Clean(title));
            if (window == IntPtr.Zero) { screen.App = "desktop"; return screen; }
            screen.Title = Clean(DeviceControlNative.Title(window));
            screen.App = Clean(DeviceControlNative.ProcessName(window));
            var work = Task.Run(() => Read(window));
            if (!work.Wait(timeoutMs)) throw new TimeoutException();
            bool truncated;
            screen.Elements.AddRange(Rank(work.Result, MaxElements, out truncated));
            screen.Truncated = truncated;
            return screen;
        }

        private static List<DeviceControlElement> Read(IntPtr window) {
            var root = AutomationElement.FromHandle(window);
            var request = new CacheRequest { TreeScope = TreeScope.Element, AutomationElementMode = AutomationElementMode.Full };
            foreach (var property in new[] { AutomationElement.NameProperty, AutomationElement.ControlTypeProperty, AutomationElement.BoundingRectangleProperty,
                    AutomationElement.IsEnabledProperty, AutomationElement.IsPasswordProperty, AutomationElement.HasKeyboardFocusProperty,
                    AutomationElement.IsKeyboardFocusableProperty, ValuePattern.ValueProperty, ValuePattern.IsReadOnlyProperty, TogglePattern.ToggleStateProperty })
                request.Add(property);
            AutomationElementCollection found;
            using (request.Activate())
                found = root.FindAll(TreeScope.Descendants, new AndCondition(
                    new PropertyCondition(AutomationElement.IsOffscreenProperty, false),
                    new PropertyCondition(AutomationElement.IsControlElementProperty, true)));
            Rect frame = DeviceControlNative.Bounds(window);
            var result = new List<DeviceControlElement>();
            int seen = 0;
            foreach (AutomationElement element in found) {
                if (++seen > MaxCandidates) break;
                var item = Describe(element, frame);
                if (item == null) continue;
                if (!item.Interactive && Covered(result, item)) continue;
                result.Add(item);
            }
            return result;
        }

        private static bool Covered(List<DeviceControlElement> items, DeviceControlElement label) {
            foreach (var item in items)
                if (item.Interactive && item.Text == label.Text && item.Bounds.Contains(new Point(label.X, label.Y))) return true;
            return false;
        }

        private static object Cached(AutomationElement element, AutomationProperty property) {
            // Providers may refuse a property outright: a password box throws for its value.
            try {
                var value = element.GetCachedPropertyValue(property, true);
                return value == AutomationElement.NotSupported ? null : value;
            } catch (InvalidOperationException) { return null; }
            catch (COMException) { return null; }
        }

        internal static DeviceControlElement Describe(AutomationElement element, Rect frame) {
            var bounds = Cached(element, AutomationElement.BoundingRectangleProperty) as Rect? ?? Rect.Empty;
            if (bounds.IsEmpty || bounds.Width < 2 || bounds.Height < 2) return null;
            var visible = Rect.Intersect(bounds, frame);
            if (!frame.IsEmpty && (visible.IsEmpty || visible.Width < 2 || visible.Height < 2)) return null;
            if (!frame.IsEmpty) bounds = visible;
            var type = Cached(element, AutomationElement.ControlTypeProperty) as ControlType;
            if (type == null) return null;
            bool secure = object.Equals(Cached(element, AutomationElement.IsPasswordProperty), true);
            object value = Cached(element, ValuePattern.ValueProperty);
            bool writable = value != null && object.Equals(Cached(element, ValuePattern.IsReadOnlyProperty), false);
            bool focusable = object.Equals(Cached(element, AutomationElement.IsKeyboardFocusableProperty), true);
            bool editable = type == ControlType.Edit || secure || writable && focusable && (type == ControlType.Document || type == ControlType.ComboBox || type == ControlType.Custom);
            string role = Role(type, editable);
            if (role == null) return null;
            string name = Clean(Cached(element, AutomationElement.NameProperty) as string);
            string text = name;
            if (editable && !secure && value is string) {
                string content = Clean((string)value);
                text = name.Length == 0 ? content : content.Length == 0 ? name : Clean(name + ": " + content);
            }
            bool clickable = role == "button" || role == "link" || role == "checkbox" || role == "tab" || role == "menu" || role == "item";
            if (!clickable && !editable && text.Length == 0) return null;
            var toggle = Cached(element, TogglePattern.ToggleStateProperty);
            return new DeviceControlElement {
                Role = role, Text = secure ? "" : text, Clickable = clickable, Editable = editable, Secure = secure,
                Checked = toggle is ToggleState && (ToggleState)toggle == ToggleState.On,
                Focused = object.Equals(Cached(element, AutomationElement.HasKeyboardFocusProperty), true),
                Disabled = object.Equals(Cached(element, AutomationElement.IsEnabledProperty), false),
                X = (int)(bounds.Left + bounds.Width / 2), Y = (int)(bounds.Top + bounds.Height / 2), Source = element, Bounds = bounds,
            };
        }

        private static string Role(ControlType type, bool editable) {
            if (editable) return "input";
            if (type == ControlType.Button || type == ControlType.SplitButton) return "button";
            if (type == ControlType.Hyperlink) return "link";
            if (type == ControlType.CheckBox || type == ControlType.RadioButton) return "checkbox";
            if (type == ControlType.TabItem) return "tab";
            if (type == ControlType.MenuItem || type == ControlType.ComboBox) return "menu";
            if (type == ControlType.ListItem || type == ControlType.TreeItem || type == ControlType.DataItem) return "item";
            if (type == ControlType.Text || type == ControlType.Document || type == ControlType.Edit) return "text";
            if (type == ControlType.Image) return "image";
            return null;
        }
    }

    // Win32 input and window helpers. Coordinates are physical screen pixels.
    internal static class DeviceControlNative {
        private const uint Mouse = 0, Keyboard = 1;
        private const uint LeftDown = 0x0002, LeftUp = 0x0004, RightDown = 0x0008, RightUp = 0x0010, Wheel = 0x0800, HorizontalWheel = 0x1000;
        private const uint KeyUp = 0x0002, Unicode = 0x0004, Extended = 0x0001;

        [StructLayout(LayoutKind.Sequential)] private struct MouseInput { public int X, Y; public uint Data, Flags, Time; public IntPtr Extra; }
        [StructLayout(LayoutKind.Sequential)] private struct KeyInput { public ushort Key, Scan; public uint Flags, Time; public IntPtr Extra; }
        [StructLayout(LayoutKind.Explicit)] private struct InputUnion { [FieldOffset(0)] public MouseInput Mouse; [FieldOffset(0)] public KeyInput Key; }
        [StructLayout(LayoutKind.Sequential)] private struct Input { public uint Type; public InputUnion Data; }
        [StructLayout(LayoutKind.Sequential)] private struct NativeRect { public int Left, Top, Right, Bottom; }
        private delegate bool WindowCallback(IntPtr window, IntPtr state);

        [DllImport("user32.dll")] private static extern uint SendInput(uint count, Input[] inputs, int size);
        [DllImport("user32.dll")] private static extern bool SetCursorPos(int x, int y);
        [DllImport("user32.dll")] internal static extern bool GetCursorPos(out System.Drawing.Point point);
        [DllImport("user32.dll")] internal static extern IntPtr GetForegroundWindow();
        [DllImport("user32.dll")] private static extern bool SetForegroundWindow(IntPtr window);
        [DllImport("user32.dll")] private static extern bool IsIconic(IntPtr window);
        [DllImport("user32.dll")] private static extern bool ShowWindow(IntPtr window, int command);
        [DllImport("user32.dll")] private static extern bool IsWindowVisible(IntPtr window);
        [DllImport("user32.dll")] private static extern bool IsWindow(IntPtr window);
        [DllImport("user32.dll")] private static extern bool EnumWindows(WindowCallback callback, IntPtr state);
        [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern int GetWindowText(IntPtr window, StringBuilder text, int count);
        [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern int GetClassName(IntPtr window, StringBuilder text, int count);
        [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr window, out uint process);
        [DllImport("user32.dll")] private static extern bool GetWindowRect(IntPtr window, out NativeRect rect);
        [DllImport("user32.dll")] private static extern bool AttachThreadInput(uint from, uint to, bool attach);
        [DllImport("user32.dll")] private static extern int GetSystemMetrics(int index);
        [DllImport("kernel32.dll")] private static extern uint GetCurrentThreadId();
        [DllImport("dwmapi.dll")] private static extern int DwmGetWindowAttribute(IntPtr window, int attribute, out int value, int size);

        private static void Send(params Input[] inputs) {
            if (SendInput((uint)inputs.Length, inputs, Marshal.SizeOf(typeof(Input))) != inputs.Length) throw new InvalidOperationException("input blocked");
        }
        private static Input MouseEvent(uint flags, int data = 0) { return new Input { Type = Mouse, Data = new InputUnion { Mouse = new MouseInput { Flags = flags, Data = unchecked((uint)data) } } }; }
        private static Input KeyEvent(ushort key, bool up, bool extended = false) {
            return new Input { Type = Keyboard, Data = new InputUnion { Key = new KeyInput { Key = key, Flags = (up ? KeyUp : 0) | (extended ? Extended : 0) } } };
        }

        internal static void ScreenPixels(out int width, out int height) { width = GetSystemMetrics(0); height = GetSystemMetrics(1); }
        internal static void MoveCursor(int x, int y) { SetCursorPos(x, y); }

        internal static void Click(int x, int y, bool right, bool twice) {
            SetCursorPos(x, y);
            bool swapped = GetSystemMetrics(23) != 0;
            bool secondary = right != swapped;
            uint down = secondary ? RightDown : LeftDown, up = secondary ? RightUp : LeftUp;
            Send(MouseEvent(down), MouseEvent(up));
            if (twice) { Thread.Sleep(60); Send(MouseEvent(down), MouseEvent(up)); }
        }

        internal static void Scroll(int x, int y, string direction) {
            SetCursorPos(x, y);
            // "down" reveals content below, like turning the wheel towards yourself.
            for (int step = 0; step < 5; step++) {
                if (direction == "down" || direction == "up") Send(MouseEvent(Wheel, direction == "down" ? -120 : 120));
                else Send(MouseEvent(HorizontalWheel, direction == "right" ? 120 : -120));
                Thread.Sleep(25);
            }
        }

        internal static void TypeText(string text, Func<bool> allowed) {
            int sent = 0;
            foreach (char c in text) {
                if (sent++ % 16 == 0) { if (!allowed()) throw new OperationCanceledException(); if (sent > 1) Thread.Sleep(12); }
                if (c == '\r') continue;
                if (c == '\n') { Press(0x0D); continue; }
                if (c == '\t') { Press(0x09); continue; }
                Send(new Input { Type = Keyboard, Data = new InputUnion { Key = new KeyInput { Scan = c, Flags = Unicode } } },
                     new Input { Type = Keyboard, Data = new InputUnion { Key = new KeyInput { Scan = c, Flags = Unicode | KeyUp } } });
            }
        }

        internal static void Press(ushort key, params ushort[] modifiers) {
            bool extended = key >= 0x21 && key <= 0x2E || key == 0x5B;
            var inputs = new List<Input>();
            foreach (var modifier in modifiers) inputs.Add(KeyEvent(modifier, false, modifier == 0x5B));
            inputs.Add(KeyEvent(key, false, extended)); inputs.Add(KeyEvent(key, true, extended));
            for (int index = modifiers.Length - 1; index >= 0; index--) inputs.Add(KeyEvent(modifiers[index], true, modifiers[index] == 0x5B));
            Send(inputs.ToArray());
        }

        // False when this PC has no such key.
        internal static bool PressNamed(string key) {
            const ushort Ctrl = 0x11, Alt = 0x12, Win = 0x5B;
            switch (key) {
                case "enter": Press(0x0D); return true;
                case "tab": Press(0x09); return true;
                case "escape": Press(0x1B); return true;
                case "delete": Press(0x08); return true;
                case "up": Press(0x26); return true;
                case "down": Press(0x28); return true;
                case "left": Press(0x25); return true;
                case "right": Press(0x27); return true;
                case "win": Press(Win); return true;
                case "back": Press(0x25, Alt); return true;
                case "home": Press(0x44, Win); return true;
                case "recents": Press(0x09, Win); return true;
                case "notifications": Press(0x41, Win); return true;
                case "copy": Press(0x43, Ctrl); return true;
                case "paste": Press(0x56, Ctrl); return true;
                case "select_all": Press(0x41, Ctrl); return true;
            }
            return false;
        }

        internal static string Title(IntPtr window) { var text = new StringBuilder(256); GetWindowText(window, text, text.Capacity); return text.ToString(); }
        private static string ClassName(IntPtr window) { var text = new StringBuilder(128); GetClassName(window, text, text.Capacity); return text.ToString(); }
        internal static string ProcessName(IntPtr window) {
            uint process; GetWindowThreadProcessId(window, out process);
            try { using (var owner = Process.GetProcessById((int)process)) return owner.ProcessName; } catch { return ""; }
        }
        internal static Rect Bounds(IntPtr window) {
            NativeRect rect;
            if (!GetWindowRect(window, out rect) || rect.Right <= rect.Left || rect.Bottom <= rect.Top) return Rect.Empty;
            return new Rect(rect.Left, rect.Top, rect.Right - rect.Left, rect.Bottom - rect.Top);
        }
        // Troika never operates its own windows. Tests switch this off to act on their fixture.
        internal static bool SkipOwnWindows = true;
        private static bool Own(IntPtr window) { uint process; GetWindowThreadProcessId(window, out process); return SkipOwnWindows && process == (uint)Process.GetCurrentProcess().Id; }

        // Top-level application windows, front to back, without Troika's own.
        internal static List<IntPtr> AppWindows() {
            var windows = new List<IntPtr>();
            EnumWindows((window, state) => {
                int cloaked;
                if (!IsWindowVisible(window) || Own(window) || Title(window).Length == 0) return true;
                if (DwmGetWindowAttribute(window, 14, out cloaked, sizeof(int)) == 0 && cloaked != 0) return true;
                string name = ClassName(window);
                if (name == "Progman" || name == "WorkerW" || name == "Shell_TrayWnd") return true;
                if (Bounds(window).IsEmpty && !IsIconic(window)) return true;
                windows.Add(window);
                return true;
            }, IntPtr.Zero);
            return windows;
        }

        internal static List<string> WindowTitles(int limit) {
            var titles = new List<string>();
            foreach (var window in AppWindows()) { if (titles.Count >= limit) break; titles.Add(Title(window)); }
            return titles;
        }

        // The window the owner works in: the foreground one, or the next behind Troika.
        internal static IntPtr Target() {
            var foreground = GetForegroundWindow();
            if (foreground != IntPtr.Zero && IsWindowVisible(foreground) && !Own(foreground)) {
                string name = ClassName(foreground);
                if (name != "Progman" && name != "WorkerW") return foreground;
            }
            foreach (var window in AppWindows()) if (!IsIconic(window)) return window;
            return IntPtr.Zero;
        }

        internal static IntPtr FindWindow(string query) {
            string wanted = query.Trim().ToLowerInvariant();
            if (wanted.Length == 0) return IntPtr.Zero;
            foreach (var window in AppWindows())
                if (Title(window).ToLowerInvariant().Contains(wanted) || ProcessName(window).ToLowerInvariant().Contains(wanted)) return window;
            return IntPtr.Zero;
        }

        internal static bool Alive(IntPtr window) { return window != IntPtr.Zero && IsWindow(window); }

        internal static void Activate(IntPtr window) {
            if (!Alive(window)) return;
            if (IsIconic(window)) ShowWindow(window, 9);
            if (GetForegroundWindow() == window) return;
            // Windows lets only the foreground input queue hand over the foreground.
            uint ignored, foreground = GetWindowThreadProcessId(GetForegroundWindow(), out ignored), self = GetCurrentThreadId();
            bool attached = foreground != 0 && foreground != self && AttachThreadInput(self, foreground, true);
            try { SetForegroundWindow(window); } finally { if (attached) AttachThreadInput(self, foreground, false); }
            Thread.Sleep(200);
        }
    }
}
