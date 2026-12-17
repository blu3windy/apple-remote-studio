using System;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;

class Program
{
    [DllImport("shell32.dll", SetLastError = true)]
    static extern void SetCurrentProcessExplicitAppUserModelID([MarshalAs(UnmanagedType.LPWStr)] string AppID);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern IntPtr FindWindow(string lpClassName, string lpWindowName);

    [DllImport("user32.dll")]
    static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

    [DllImport("user32.dll")]
    static extern bool SetForegroundWindow(IntPtr hWnd);

    [STAThread]
    static void Main(string[] args)
    {
        try { SetCurrentProcessExplicitAppUserModelID("HVStudio.AppleRemote.Unified"); } catch { }

        // If unified Apple Remote window is already open, focus it instead of opening a duplicate.
        foreach (string title in new[] { "Apple Remote · Bridge", "Apple Remote · Use", "Apple Remote" })
        {
            IntPtr existing = FindWindow(null, title);
            if (existing != IntPtr.Zero)
            {
                ShowWindow(existing, 9); // SW_RESTORE
                SetForegroundWindow(existing);
                return;
            }
        }

        string dir = AppDomain.CurrentDomain.BaseDirectory;
        string appDir = Path.Combine(dir, "app");
        string script = Path.Combine(appDir, "main.py");
        string venvPyw = Path.Combine(dir, @"IceScreenTouch\poc\poc2-ble-hid\.venv\Scripts\pythonw.exe");
        string pythonw = File.Exists(venvPyw)
            ? venvPyw
            : @"C:\Users\PC\AppData\Local\Programs\Python\Python312\pythonw.exe";
        if (!File.Exists(pythonw)) pythonw = "pythonw.exe";

        string extraArgs = args.Length > 0 ? " " + string.Join(" ", args) : "";
        var psi = new ProcessStartInfo
        {
            FileName = pythonw,
            Arguments = "-X utf8 \"" + script + "\"" + extraArgs,
            WorkingDirectory = appDir,
            UseShellExecute = false,
            CreateNoWindow = true
        };
        Process.Start(psi);
    }
}
