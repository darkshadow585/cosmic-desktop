using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.IO;
using System.IO.Compression;
using System.Net;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

namespace FreefallSetup
{
    static class Theme
    {
        public static readonly Color Bg = Color.FromArgb(7, 12, 26);
        public static readonly Color BgDeep = Color.FromArgb(5, 9, 20);
        public static readonly Color RailBg = Color.FromArgb(10, 17, 34);
        public static readonly Color Surface = Color.FromArgb(15, 25, 47);
        public static readonly Color Border = Color.FromArgb(38, 56, 88);
        public static readonly Color BorderGlow = Color.FromArgb(56, 189, 248);
        public static readonly Color Ink = Color.FromArgb(244, 247, 252);
        public static readonly Color InkSoft = Color.FromArgb(196, 211, 234);
        public static readonly Color InkDim = Color.FromArgb(128, 150, 184);
        public static readonly Color Cyan = Color.FromArgb(56, 189, 248);
        public static readonly Color Teal = Color.FromArgb(45, 212, 191);
        public static readonly Color Indigo = Color.FromArgb(129, 140, 248);
        public static readonly Color Ok = Color.FromArgb(52, 211, 153);
        public static readonly Color Err = Color.FromArgb(248, 113, 113);

        public static GraphicsPath RoundedRect(Rectangle r, int radius)
        {
            GraphicsPath p = new GraphicsPath();
            int d = radius * 2;
            if (d <= 0) { p.AddRectangle(r); return p; }
            p.AddArc(r.X, r.Y, d, d, 180, 90);
            p.AddArc(r.Right - d, r.Y, d, d, 270, 90);
            p.AddArc(r.Right - d, r.Bottom - d, d, d, 0, 90);
            p.AddArc(r.X, r.Bottom - d, d, d, 90, 90);
            p.CloseFigure();
            return p;
        }
    }

    class InstallOptions
    {
        public string InstallDir = "";
        public bool CreateDesktopShortcut = true;
        public bool CreateStartMenuShortcut = true;
        public bool LaunchOnStartup = false;
    }

    static class InstallerEngine
    {
        [DllImport("shell32.dll")] static extern void SHChangeNotify(int wEventId, uint uFlags, IntPtr dwItem1, IntPtr dwItem2);

        private const string UninstallRegKey = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\Cosmic";
        private const string LegacyUninstallRegKey = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\FreefallDesktop";
        private const string RunRegKey = @"Software\Microsoft\Windows\CurrentVersion\Run";
        private const string RunValueName = "Cosmic";
        private const string LegacyRunValueName = "FreefallDesktop";
        private const string PythonEmbedUrl = "https://www.python.org/ftp/python/3.13.17/python-3.13.17-embed-amd64.zip";
        private const string GetPipUrl = "https://bootstrap.pypa.io/get-pip.py";
        public const string AppVersion = "0.4.0";

        public static string DefaultInstallDir()
        {
            string local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            return Path.Combine(Path.Combine(local, "Programs"), "Cosmic");
        }

        public static void RunInstall(InstallOptions opts, Action<int, string> report)
        {
            string targetDir = (opts.InstallDir ?? "").Trim();
            if (string.IsNullOrEmpty(targetDir))
                throw new InvalidOperationException("Installation folder cannot be empty.");
            Directory.CreateDirectory(targetDir);

            report(10, "Stopping any running Cosmic instances...");
            StopRunningApps();

            report(22, "Extracting Cosmic and runtime sources...");
            ExtractPayload(targetDir);

            report(36, "Checking runtime packages...");
            EnsureRuntimePackages(targetDir, report);

            string appExe = Path.Combine(targetDir, "Cosmic.exe");
            string iconPath = Path.Combine(targetDir, "cosmic.ico");
            string workDir = ResolveWorkingDir(targetDir);

            report(84, "Creating clean uninstaller & Windows Apps entry...");
            string uninstallScript = WriteUninstaller(targetDir);
            RegisterUninstallEntry(targetDir, appExe, iconPath, uninstallScript);

            string desktopDir = Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory);
            string startMenuDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.StartMenu), "Programs");

            RemoveLegacyShortcuts(desktopDir, startMenuDir);
            CleanupLegacyRegistry();

            if (opts.CreateDesktopShortcut)
            {
                report(91, "Creating Desktop shortcut...");
                CreateShortcut(Path.Combine(desktopDir, "Cosmic.lnk"), appExe, workDir, iconPath,
                    "Cosmic — Autonomous Desktop & Voice AI Partner");
            }
            if (opts.CreateStartMenuShortcut)
            {
                report(96, "Creating Start Menu shortcut...");
                Directory.CreateDirectory(startMenuDir);
                CreateShortcut(Path.Combine(startMenuDir, "Cosmic.lnk"), appExe, workDir, iconPath,
                    "Cosmic — Autonomous Desktop & Voice AI Partner");
            }
            if (opts.LaunchOnStartup)
            {
                report(98, "Enabling quiet launch on Windows startup...");
                RegisterStartupEntry(appExe);
            }
            try { SHChangeNotify(0x08000000, 0x0000, IntPtr.Zero, IntPtr.Zero); } catch { }

            report(100, "Cosmic is installed and ready.");
        }

        private static void EnsureRuntimePackages(string targetDir, Action<int, string> report)
        {
            string checkCode = "import freefall, httpx, websockets, PIL, mcp, uvicorn; print('OK')";
            string[] candidates = BuildPythonCandidates(targetDir);
            for (int i = 0; i < candidates.Length; i++)
            {
                string py = candidates[i];
                if (!File.Exists(py)) continue;
                report(44, "Verifying Python environment: " + Path.GetFileName(py));
                if (RunQuietCheck(py, "-c \"" + checkCode + "\""))
                {
                    report(56, "Verified core AI, HTTP & voice packages");
                    report(66, "Verified screen capture & MCP tool modules");
                    report(78, "Runtime environment ready (no download needed).");
                    return;
                }
            }

            // Fresh Windows PC bootstrap: ensure Python + install brain_src dependencies
            string brainSrc = Path.Combine(targetDir, "brain_src");
            if (!Directory.Exists(brainSrc))
            {
                report(75, "Note: bundled source folder not found; skipping package bootstrap.");
                return;
            }

            try
            {
                ServicePointManager.SecurityProtocol = (SecurityProtocolType)3072; // TLS 1.2
            }
            catch { }

            string brainDir = Path.Combine(targetDir, "brain");
            Directory.CreateDirectory(brainDir);
            string sysPy = FindSystemPython();
            string targetPy = "";

            if (!string.IsNullOrEmpty(sysPy))
            {
                string venvDir = Path.Combine(brainDir, "venv");
                report(46, "Creating isolated runtime environment...");
                RunProcessLogged(sysPy, "-m venv \"" + venvDir + "\"", targetDir, delegate(string ln) { });
                targetPy = Path.Combine(venvDir, "Scripts", "python.exe");
            }

            if (string.IsNullOrEmpty(targetPy) || !File.Exists(targetPy))
            {
                string pyDir = Path.Combine(brainDir, "python");
                Directory.CreateDirectory(pyDir);
                string zipPath = Path.Combine(brainDir, "python-embed.zip");
                report(46, "Downloading official Python 3.13 runtime...");
                using (WebClient wc = new WebClient())
                {
                    wc.DownloadFile(PythonEmbedUrl, zipPath);
                }
                report(56, "Extracting Python 3.13 runtime...");
                if (File.Exists(Path.Combine(pyDir, "python.exe")))
                {
                    try { Directory.Delete(pyDir, true); } catch { }
                    Directory.CreateDirectory(pyDir);
                }
                ZipFile.ExtractToDirectory(zipPath, pyDir);
                try { File.Delete(zipPath); } catch { }

                // Enable `import site` in python313._pth so pip and packages load
                string[] pths = Directory.GetFiles(pyDir, "*._pth");
                for (int i = 0; i < pths.Length; i++)
                {
                    string txt = File.ReadAllText(pths[i], Encoding.UTF8);
                    txt = txt.Replace("#import site", "import site");
                    if (txt.IndexOf("import site", StringComparison.Ordinal) < 0)
                        txt = txt.TrimEnd() + "\r\nimport site\r\n";
                    File.WriteAllText(pths[i], txt, new UTF8Encoding(false));
                }

                targetPy = Path.Combine(pyDir, "python.exe");
                string getPip = Path.Combine(brainDir, "get-pip.py");
                report(62, "Downloading pip package installer...");
                using (WebClient wc = new WebClient())
                {
                    wc.DownloadFile(GetPipUrl, getPip);
                }
                report(65, "Bootstrapping pip...");
                RunProcessLogged(targetPy, "\"" + getPip + "\" --no-warn-script-location", pyDir, delegate(string ln) { });
                try { File.Delete(getPip); } catch { }
            }

            report(68, "Downloading & installing Cosmic packages...");
            int pct = 68;
            int rc = RunProcessLogged(
                targetPy,
                "-m pip install --no-warn-script-location \"" + brainSrc + "\"",
                targetDir,
                delegate(string line)
                {
                    if (line.StartsWith("Collecting ", StringComparison.OrdinalIgnoreCase) ||
                        line.StartsWith("Installing ", StringComparison.OrdinalIgnoreCase) ||
                        line.StartsWith("Successfully ", StringComparison.OrdinalIgnoreCase))
                    {
                        if (pct < 81) pct += 1;
                        report(pct, line.Length > 72 ? line.Substring(0, 72) + "..." : line);
                    }
                }
            );
            if (rc != 0)
                throw new InvalidOperationException("Package installation failed (pip exit code " + rc + "). Check your internet connection and retry.");
            report(82, "All runtime packages installed cleanly.");
        }

        private static string[] BuildPythonCandidates(string targetDir)
        {
            List<string> list = new List<string>();
            list.Add(Path.Combine(targetDir, "brain", "venv", "Scripts", "python.exe"));
            list.Add(Path.Combine(targetDir, "brain", "python", "python.exe"));
            string work = ResolveWorkingDir(targetDir);
            if (!string.IsNullOrEmpty(work))
            {
                list.Add(Path.Combine(work, ".venv", "Scripts", "python.exe"));
            }
            return list.ToArray();
        }

        private static string FindSystemPython()
        {
            string[] probes = new string[] { "python", "py" };
            for (int i = 0; i < probes.Length; i++)
            {
                try
                {
                    string args = (probes[i] == "py")
                        ? "-3 -c \"import sys; print(sys.executable if sys.version_info >= (3,11) else '')\""
                        : "-c \"import sys; print(sys.executable if sys.version_info >= (3,11) else '')\"";
                    ProcessStartInfo psi = new ProcessStartInfo(probes[i], args);
                    psi.UseShellExecute = false;
                    psi.RedirectStandardOutput = true;
                    psi.RedirectStandardError = true;
                    psi.CreateNoWindow = true;
                    using (Process p = Process.Start(psi))
                    {
                        if (p == null) continue;
                        string outStr = p.StandardOutput.ReadToEnd().Trim();
                        p.WaitForExit(5000);
                        if (p.ExitCode == 0 && !string.IsNullOrEmpty(outStr) && File.Exists(outStr))
                            return outStr;
                    }
                }
                catch { }
            }
            return null;
        }

        private static bool RunQuietCheck(string exe, string args)
        {
            try
            {
                ProcessStartInfo psi = new ProcessStartInfo(exe, args);
                psi.UseShellExecute = false;
                psi.RedirectStandardOutput = true;
                psi.RedirectStandardError = true;
                psi.CreateNoWindow = true;
                using (Process p = Process.Start(psi))
                {
                    if (p == null) return false;
                    string output = p.StandardOutput.ReadToEnd();
                    if (!p.WaitForExit(15000)) { try { p.Kill(); } catch { } return false; }
                    return p.ExitCode == 0 && output.IndexOf("OK", StringComparison.Ordinal) >= 0;
                }
            }
            catch { return false; }
        }

        private static int RunProcessLogged(string exe, string args, string workDir, Action<string> onLine)
        {
            ProcessStartInfo psi = new ProcessStartInfo(exe, args);
            psi.WorkingDirectory = workDir;
            psi.UseShellExecute = false;
            psi.RedirectStandardOutput = true;
            psi.RedirectStandardError = true;
            psi.CreateNoWindow = true;
            using (Process p = Process.Start(psi))
            {
                if (p == null) return -1;
                p.OutputDataReceived += delegate(object s, DataReceivedEventArgs e)
                {
                    if (!string.IsNullOrEmpty(e.Data) && onLine != null) onLine(e.Data);
                };
                p.ErrorDataReceived += delegate(object s, DataReceivedEventArgs e)
                {
                    if (!string.IsNullOrEmpty(e.Data) && onLine != null) onLine(e.Data);
                };
                p.BeginOutputReadLine();
                p.BeginErrorReadLine();
                p.WaitForExit();
                return p.ExitCode;
            }
        }

        private static void StopRunningApps()
        {
            string[] names = new string[] { "Cosmic", "FreefallDesktop", "freefall-ui" };
            for (int i = 0; i < names.Length; i++)
            {
                try
                {
                    Process[] procs = Process.GetProcessesByName(names[i]);
                    for (int j = 0; j < procs.Length; j++)
                    {
                        try { procs[j].Kill(); procs[j].WaitForExit(1500); } catch { }
                    }
                }
                catch { }
            }
            Thread.Sleep(250);
        }

        private static void ExtractPayload(string targetDir)
        {
            Assembly asm = Assembly.GetExecutingAssembly();
            Stream res = asm.GetManifestResourceStream("CosmicSetup.payload.zip");
            if (res == null)
                throw new InvalidOperationException("Embedded installer payload not found.");

            using (res)
            using (ZipArchive zip = new ZipArchive(res, ZipArchiveMode.Read))
            {
                foreach (ZipArchiveEntry entry in zip.Entries)
                {
                    if (string.IsNullOrEmpty(entry.Name))
                    {
                        Directory.CreateDirectory(Path.Combine(targetDir, entry.FullName));
                        continue;
                    }
                    string destPath = Path.Combine(targetDir, entry.FullName);
                    string destParent = Path.GetDirectoryName(destPath);
                    if (!string.IsNullOrEmpty(destParent))
                        Directory.CreateDirectory(destParent);
                    entry.ExtractToFile(destPath, true);
                }
            }
        }

        public static string ResolveWorkingDir(string targetDir)
        {
            string locator = Path.Combine(targetDir, "workspace_root.txt");
            if (File.Exists(locator))
            {
                try
                {
                    string candidate = File.ReadAllText(locator, Encoding.UTF8).Trim().TrimStart('\uFEFF');
                    if (!string.IsNullOrEmpty(candidate) && Directory.Exists(candidate))
                        return candidate;
                }
                catch { }
            }
            return targetDir;
        }

        private static void RemoveLegacyShortcuts(string desktopDir, string startMenuDir)
        {
            string[] legacy = new string[]
            {
                Path.Combine(desktopDir, "Freefall Desktop.lnk"),
                Path.Combine(desktopDir, "Freefall.lnk"),
                Path.Combine(startMenuDir, "Freefall Desktop.lnk"),
                Path.Combine(startMenuDir, "Freefall.lnk")
            };
            for (int i = 0; i < legacy.Length; i++)
            {
                try { if (File.Exists(legacy[i])) File.Delete(legacy[i]); } catch { }
            }
        }

        private static void CleanupLegacyRegistry()
        {
            try { Registry.CurrentUser.DeleteSubKeyTree(LegacyUninstallRegKey, false); } catch { }
            try
            {
                using (RegistryKey rk = Registry.CurrentUser.OpenSubKey(RunRegKey, true))
                {
                    if (rk != null) rk.DeleteValue(LegacyRunValueName, false);
                }
            }
            catch { }
        }

        private static string WriteUninstaller(string targetDir)
        {
            string desktopLnk = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), "Cosmic.lnk");
            string startLnk = Path.Combine(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.StartMenu), "Programs"), "Cosmic.lnk");
            string cmdPath = Path.Combine(targetDir, "Uninstall.cmd");
            StringBuilder sb = new StringBuilder();
            sb.AppendLine("@echo off");
            sb.AppendLine("echo Uninstalling Cosmic...");
            sb.AppendLine("taskkill /F /IM Cosmic.exe >nul 2>&1");
            sb.AppendLine("taskkill /F /IM FreefallDesktop.exe >nul 2>&1");
            sb.AppendLine("taskkill /F /IM freefall-ui.exe >nul 2>&1");
            sb.AppendLine("if exist \"" + desktopLnk + "\" del /F /Q \"" + desktopLnk + "\"");
            sb.AppendLine("if exist \"" + startLnk + "\" del /F /Q \"" + startLnk + "\"");
            sb.AppendLine("reg delete \"HKCU\\" + UninstallRegKey + "\" /f >nul 2>&1");
            sb.AppendLine("reg delete \"HKCU\\" + LegacyUninstallRegKey + "\" /f >nul 2>&1");
            sb.AppendLine("reg delete \"HKCU\\" + RunRegKey + "\" /v " + RunValueName + " /f >nul 2>&1");
            sb.AppendLine("reg delete \"HKCU\\" + RunRegKey + "\" /v " + LegacyRunValueName + " /f >nul 2>&1");
            sb.AppendLine("start \"\" /b cmd /c \"timeout /t 1 /nobreak >nul & rmdir /s /q \\\"" + targetDir + "\\\"\"");
            sb.AppendLine("echo Cosmic removed cleanly.");
            File.WriteAllText(cmdPath, sb.ToString(), new UTF8Encoding(false));
            return cmdPath;
        }

        private static void RegisterUninstallEntry(string targetDir, string appExe, string iconPath, string uninstallCmd)
        {
            using (RegistryKey key = Registry.CurrentUser.CreateSubKey(UninstallRegKey))
            {
                if (key == null) return;
                key.SetValue("DisplayName", "Cosmic");
                key.SetValue("DisplayVersion", AppVersion);
                key.SetValue("Publisher", "Cosmic");
                key.SetValue("InstallLocation", targetDir);
                key.SetValue("DisplayIcon", iconPath);
                key.SetValue("UninstallString", "cmd.exe /c \"" + uninstallCmd + "\"");
                key.SetValue("NoModify", 1, RegistryValueKind.DWord);
                key.SetValue("NoRepair", 1, RegistryValueKind.DWord);
            }
        }

        private static void RegisterStartupEntry(string appExe)
        {
            using (RegistryKey key = Registry.CurrentUser.CreateSubKey(RunRegKey))
            {
                if (key == null) return;
                key.SetValue(RunValueName, "\"" + appExe + "\" --minimized", RegistryValueKind.String);
            }
        }

        private static void CreateShortcut(string lnkPath, string targetExe, string workDir, string iconPath, string desc)
        {
            Type shellType = Type.GetTypeFromProgID("WScript.Shell");
            if (shellType == null) return;
            object shell = Activator.CreateInstance(shellType);
            object shortcut = shellType.InvokeMember("CreateShortcut", BindingFlags.InvokeMethod, null, shell, new object[] { lnkPath });
            Type scType = shortcut.GetType();
            scType.InvokeMember("TargetPath", BindingFlags.SetProperty, null, shortcut, new object[] { targetExe });
            scType.InvokeMember("WorkingDirectory", BindingFlags.SetProperty, null, shortcut, new object[] { workDir });
            scType.InvokeMember("IconLocation", BindingFlags.SetProperty, null, shortcut, new object[] { iconPath + ",0" });
            scType.InvokeMember("Description", BindingFlags.SetProperty, null, shortcut, new object[] { desc });
            scType.InvokeMember("Save", BindingFlags.InvokeMethod, null, shortcut, null);
        }
    }

    // ── Custom Controls (Zero legacy WinForms chrome) ──
    class GlassButton : Control
    {
        public bool Primary;
        private bool _hover;
        private bool _down;

        public GlassButton(string text, bool primary)
        {
            Text = text;
            Primary = primary;
            Size = new Size(primary ? 132 : 96, 36);
            Cursor = Cursors.Hand;
            SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.UserPaint | ControlStyles.OptimizedDoubleBuffer | ControlStyles.SupportsTransparentBackColor, true);
            BackColor = Color.Transparent;
        }

        protected override void OnMouseEnter(EventArgs e) { _hover = true; Invalidate(); base.OnMouseEnter(e); }
        protected override void OnMouseLeave(EventArgs e) { _hover = false; _down = false; Invalidate(); base.OnMouseLeave(e); }
        protected override void OnMouseDown(MouseEventArgs e) { _down = true; Invalidate(); base.OnMouseDown(e); }
        protected override void OnMouseUp(MouseEventArgs e) { _down = false; Invalidate(); base.OnMouseUp(e); }

        protected override void OnPaint(PaintEventArgs e)
        {
            Graphics g = e.Graphics;
            g.SmoothingMode = SmoothingMode.AntiAlias;
            Rectangle r = new Rectangle(1, 1, Width - 2, Height - 2);
            using (GraphicsPath path = Theme.RoundedRect(r, Height / 2 - 1))
            {
                if (Primary)
                {
                    Color c1 = _hover ? Color.FromArgb(88, 204, 252) : Theme.Cyan;
                    Color c2 = _hover ? Color.FromArgb(74, 226, 206) : Theme.Teal;
                    using (LinearGradientBrush br = new LinearGradientBrush(r, c1, c2, 20f))
                        g.FillPath(br, path);
                    if (_down)
                        using (SolidBrush dim = new SolidBrush(Color.FromArgb(40, 0, 0, 0))) g.FillPath(dim, path);
                }
                else
                {
                    Color fill = _hover ? Color.FromArgb(30, 44, 74) : Color.FromArgb(20, 31, 56);
                    using (SolidBrush br = new SolidBrush(fill)) g.FillPath(br, path);
                    using (Pen p = new Pen(_hover ? Theme.Cyan : Theme.Border, 1f)) g.DrawPath(p, path);
                }
            }
            TextFormatFlags tf = TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter | TextFormatFlags.NoPrefix;
            using (Font f = new Font("Segoe UI", 9.5f, Primary ? FontStyle.Bold : FontStyle.Regular))
            {
                TextRenderer.DrawText(g, Text, f, r, Primary ? Color.FromArgb(5, 16, 28) : Theme.InkSoft, tf);
            }
        }
    }

    class GlassCheck : Control
    {
        public bool Checked = true;
        public event EventHandler CheckedChanged;
        public GlassCheck(string text, bool isChecked)
        {
            Text = text;
            Checked = isChecked;
            Size = new Size(420, 26);
            Cursor = Cursors.Hand;
            SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.UserPaint | ControlStyles.OptimizedDoubleBuffer | ControlStyles.SupportsTransparentBackColor, true);
            BackColor = Color.Transparent;
        }
        protected override void OnClick(EventArgs e)
        {
            Checked = !Checked;
            Invalidate();
            if (CheckedChanged != null) CheckedChanged(this, EventArgs.Empty);
            base.OnClick(e);
        }
        protected override void OnPaint(PaintEventArgs e)
        {
            Graphics g = e.Graphics;
            g.SmoothingMode = SmoothingMode.AntiAlias;
            Rectangle box = new Rectangle(1, (Height - 18) / 2, 18, 18);
            using (GraphicsPath bp = Theme.RoundedRect(box, 5))
            {
                if (Checked)
                {
                    using (LinearGradientBrush br = new LinearGradientBrush(box, Theme.Cyan, Theme.Teal, 45f)) g.FillPath(br, bp);
                    using (Pen chk = new Pen(Color.FromArgb(6, 16, 28), 2.1f))
                    {
                        chk.StartCap = LineCap.Round; chk.EndCap = LineCap.Round;
                        g.DrawLines(chk, new Point[] { new Point(box.X + 4, box.Y + 9), new Point(box.X + 8, box.Y + 13), new Point(box.X + 14, box.Y + 5) });
                    }
                }
                else
                {
                    using (SolidBrush br = new SolidBrush(Theme.Surface)) g.FillPath(br, bp);
                    using (Pen p = new Pen(Theme.Border, 1.2f)) g.DrawPath(p, bp);
                }
            }
            Rectangle tr = new Rectangle(28, 0, Width - 28, Height);
            using (Font f = new Font("Segoe UI", 9.5f))
                TextRenderer.DrawText(g, Text, f, tr, Theme.InkSoft, TextFormatFlags.Left | TextFormatFlags.VerticalCenter | TextFormatFlags.NoPrefix);
        }
    }

    class GlassProgressBar : Control
    {
        private int _val;
        public int Value
        {
            get { return _val; }
            set { _val = Math.Max(0, Math.Min(100, value)); Invalidate(); }
        }
        public GlassProgressBar()
        {
            Size = new Size(460, 8);
            SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.UserPaint | ControlStyles.OptimizedDoubleBuffer | ControlStyles.SupportsTransparentBackColor, true);
            BackColor = Color.Transparent;
        }
        protected override void OnPaint(PaintEventArgs e)
        {
            Graphics g = e.Graphics;
            g.SmoothingMode = SmoothingMode.AntiAlias;
            Rectangle bg = new Rectangle(0, 0, Width - 1, Height - 1);
            using (GraphicsPath bp = Theme.RoundedRect(bg, 4))
            {
                using (SolidBrush br = new SolidBrush(Color.FromArgb(24, 36, 64))) g.FillPath(br, bp);
            }
            int fillW = (int)Math.Round((Width - 1) * (_val / 100.0));
            if (fillW > 6)
            {
                Rectangle fr = new Rectangle(0, 0, fillW, Height - 1);
                using (GraphicsPath fp = Theme.RoundedRect(fr, 4))
                using (LinearGradientBrush br = new LinearGradientBrush(bg, Theme.Cyan, Theme.Teal, 0f))
                    g.FillPath(br, fp);
            }
        }
    }

    class WizardForm : Form
    {
        [DllImport("user32.dll")] static extern bool ReleaseCapture();
        [DllImport("user32.dll")] static extern IntPtr SendMessage(IntPtr h, int m, int w, int l);
        [DllImport("dwmapi.dll")] static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int val, int size);

        private readonly InstallOptions _opts = new InstallOptions();
        private readonly bool _autoStart;
        private readonly int _previewPct;
        private GlassProgressBar _prog;
        private Label _statusLbl;
        private Label _pctLbl;
        private Label _errLbl;
        private GlassButton _retryBtn;
        private GlassButton _closeBtnErr;
        private bool _installing;
        private bool _started;

        public WizardForm(int initialStep, bool autoStart)
        {
            _autoStart = autoStart;
            _previewPct = initialStep == 2 ? 100 : (initialStep == 1 ? 64 : 38);
            _opts.InstallDir = InstallerEngine.DefaultInstallDir();
            _opts.CreateDesktopShortcut = true;
            _opts.CreateStartMenuShortcut = true;
            _opts.LaunchOnStartup = false;

            FormBorderStyle = FormBorderStyle.None;
            StartPosition = FormStartPosition.CenterScreen;
            Size = new Size(428, 158);
            BackColor = Color.FromArgb(7, 8, 11);
            DoubleBuffered = true;
            Text = "Cosmic Setup";
            try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }

            int round = 2; // DWMWCP_ROUND
            try { DwmSetWindowAttribute(Handle, 33, ref round, 4); } catch { }
            int borderNone = unchecked((int)0xFFFFFFFE); // DWMWA_COLOR_NONE
            try { DwmSetWindowAttribute(Handle, 34, ref borderNone, 4); } catch { }

            BuildCompactLayout();
        }

        private void DragWindow(object sender, MouseEventArgs e)
        {
            if (e.Button == MouseButtons.Left)
            {
                ReleaseCapture();
                SendMessage(Handle, 0xA1, 0x2, 0);
            }
        }

        private void BuildCompactLayout()
        {
            Label closeBtn = new Label();
            closeBtn.Text = "\u00D7";
            closeBtn.Font = new Font("Segoe UI", 12f);
            closeBtn.ForeColor = Color.FromArgb(148, 163, 184);
            closeBtn.Size = new Size(28, 26);
            closeBtn.Location = new Point(Width - 34, 8);
            closeBtn.TextAlign = ContentAlignment.MiddleCenter;
            closeBtn.Cursor = Cursors.Hand;
            closeBtn.BackColor = Color.Transparent;
            closeBtn.Click += delegate { if (!_installing) Close(); };
            closeBtn.MouseEnter += delegate { closeBtn.ForeColor = Theme.Err; };
            closeBtn.MouseLeave += delegate { closeBtn.ForeColor = Color.FromArgb(148, 163, 184); };
            Controls.Add(closeBtn);

            Label minBtn = new Label();
            minBtn.Text = "\u2014";
            minBtn.Font = new Font("Segoe UI", 8.8f);
            minBtn.ForeColor = Color.FromArgb(148, 163, 184);
            minBtn.Size = new Size(26, 26);
            minBtn.Location = new Point(Width - 62, 8);
            minBtn.TextAlign = ContentAlignment.MiddleCenter;
            minBtn.Cursor = Cursors.Hand;
            minBtn.BackColor = Color.Transparent;
            minBtn.Click += delegate { WindowState = FormWindowState.Minimized; };
            Controls.Add(minBtn);

            Label titleLbl = new Label();
            titleLbl.Text = "Cosmic Setup";
            titleLbl.Font = new Font("Segoe UI", 12.2f, FontStyle.Bold);
            titleLbl.ForeColor = Color.FromArgb(244, 245, 248);
            titleLbl.BackColor = Color.Transparent;
            titleLbl.Location = new Point(88, 34);
            titleLbl.Size = new Size(260, 26);
            titleLbl.UseMnemonic = false;
            titleLbl.MouseDown += DragWindow;
            Controls.Add(titleLbl);

            _statusLbl = new Label();
            _statusLbl.Text = _autoStart ? "Installing, please wait..." : "Installing Cosmic, please wait...";
            _statusLbl.Font = new Font("Segoe UI", 9.0f, FontStyle.Regular);
            _statusLbl.ForeColor = Color.FromArgb(164, 178, 200);
            _statusLbl.BackColor = Color.Transparent;
            _statusLbl.Location = new Point(89, 60);
            _statusLbl.Size = new Size(264, 20);
            _statusLbl.AutoEllipsis = true;
            _statusLbl.UseMnemonic = false;
            _statusLbl.MouseDown += DragWindow;
            Controls.Add(_statusLbl);

            _pctLbl = new Label();
            _pctLbl.Text = _autoStart ? "0%" : (_previewPct + "%");
            _pctLbl.Font = new Font("Segoe UI", 9.0f, FontStyle.Bold);
            _pctLbl.ForeColor = Color.FromArgb(167, 223, 255);
            _pctLbl.BackColor = Color.Transparent;
            _pctLbl.Location = new Point(Width - 76, 60);
            _pctLbl.Size = new Size(50, 20);
            _pctLbl.TextAlign = ContentAlignment.MiddleRight;
            _pctLbl.UseMnemonic = false;
            Controls.Add(_pctLbl);

            _prog = new GlassProgressBar();
            _prog.Location = new Point(26, 106);
            _prog.Size = new Size(Width - 52, 8);
            _prog.Value = _autoStart ? 4 : _previewPct;
            Controls.Add(_prog);

            _errLbl = new Label();
            _errLbl.Text = "";
            _errLbl.Font = new Font("Segoe UI", 8.0f);
            _errLbl.ForeColor = Theme.Err;
            _errLbl.BackColor = Color.Transparent;
            _errLbl.Location = new Point(26, 98);
            _errLbl.Size = new Size(Width - 52, 22);
            _errLbl.AutoEllipsis = true;
            _errLbl.Visible = false;
            Controls.Add(_errLbl);

            _retryBtn = new GlassButton("Retry", true);
            _retryBtn.Size = new Size(88, 30);
            _retryBtn.Location = new Point(Width - 114, 118);
            _retryBtn.Visible = false;
            _retryBtn.Click += delegate { StartInstallAsync(); };
            Controls.Add(_retryBtn);

            _closeBtnErr = new GlassButton("Close", false);
            _closeBtnErr.Size = new Size(78, 30);
            _closeBtnErr.Location = new Point(Width - 200, 118);
            _closeBtnErr.Visible = false;
            _closeBtnErr.Click += delegate { Close(); };
            Controls.Add(_closeBtnErr);

            MouseDown += DragWindow;
        }

        protected override void OnShown(EventArgs e)
        {
            base.OnShown(e);
            if (_autoStart && !_started)
            {
                _started = true;
                StartInstallAsync();
            }
        }

        private void LaunchInstalledCosmicAndExit()
        {
            string exe = Path.Combine(_opts.InstallDir, "Cosmic.exe");
            if (File.Exists(exe))
            {
                try
                {
                    ProcessStartInfo psi = new ProcessStartInfo(exe);
                    psi.WorkingDirectory = InstallerEngine.ResolveWorkingDir(_opts.InstallDir);
                    psi.UseShellExecute = true;
                    Process.Start(psi);
                }
                catch { }
            }
            Close();
        }

        private void StartInstallAsync()
        {
            _installing = true;
            _errLbl.Visible = false;
            _retryBtn.Visible = false;
            _closeBtnErr.Visible = false;
            _prog.Visible = true;
            _statusLbl.ForeColor = Color.FromArgb(164, 178, 200);
            _statusLbl.Text = "Installing, please wait...";
            _prog.Value = 4;
            _pctLbl.Text = "4%";

            ThreadPool.QueueUserWorkItem(delegate
            {
                try
                {
                    InstallerEngine.RunInstall(_opts, delegate(int pct, string msg)
                    {
                        if (IsHandleCreated && !IsDisposed)
                        {
                            BeginInvoke((MethodInvoker)delegate
                            {
                                int clamped = Math.Max(0, Math.Min(100, pct));
                                if (_prog != null) _prog.Value = clamped;
                                if (_pctLbl != null) _pctLbl.Text = clamped + "%";
                                if (_statusLbl != null) _statusLbl.Text = msg;
                            });
                        }
                    });
                    if (IsHandleCreated && !IsDisposed)
                    {
                        BeginInvoke((MethodInvoker)delegate
                        {
                            _installing = false;
                            if (_prog != null) _prog.Value = 100;
                            if (_pctLbl != null) _pctLbl.Text = "100%";
                            if (_statusLbl != null) { _statusLbl.ForeColor = Theme.Ok; _statusLbl.Text = "Launching Cosmic..."; }
                            System.Windows.Forms.Timer launchTimer = new System.Windows.Forms.Timer();
                            launchTimer.Interval = 380;
                            launchTimer.Tick += delegate
                            {
                                launchTimer.Stop();
                                launchTimer.Dispose();
                                LaunchInstalledCosmicAndExit();
                            };
                            launchTimer.Start();
                        });
                    }
                }
                catch (Exception ex)
                {
                    if (IsHandleCreated && !IsDisposed)
                    {
                        BeginInvoke((MethodInvoker)delegate
                        {
                            _installing = false;
                            if (_prog != null) _prog.Visible = false;
                            if (_statusLbl != null) { _statusLbl.ForeColor = Theme.Err; _statusLbl.Text = "Installation failed."; }
                            if (_pctLbl != null) _pctLbl.Text = "";
                            if (_errLbl != null) { _errLbl.Text = ex.Message; _errLbl.Visible = true; }
                            if (_retryBtn != null) _retryBtn.Visible = true;
                            if (_closeBtnErr != null) _closeBtnErr.Visible = true;
                        });
                    }
                }
            });
        }

        protected override void OnPaint(PaintEventArgs e)
        {
            Graphics g = e.Graphics;
            g.SmoothingMode = SmoothingMode.AntiAlias;

            // Matte obsidian base (#07080B -> #0B0E16)
            using (LinearGradientBrush bg = new LinearGradientBrush(ClientRectangle, Color.FromArgb(12, 15, 22), Color.FromArgb(7, 8, 11), 135f))
                g.FillRectangle(bg, ClientRectangle);

            // Soft ice-blue atmospheric vignette behind logo
            using (GraphicsPath aura = new GraphicsPath())
            {
                aura.AddEllipse(-30, -30, 190, 190);
                using (PathGradientBrush pgb = new PathGradientBrush(aura))
                {
                    pgb.CenterColor = Color.FromArgb(34, 125, 211, 252);
                    pgb.SurroundColors = new Color[] { Color.Transparent };
                    g.FillPath(pgb, aura);
                }
            }

            // Razor-thin top hairline sheen (ice-blue -> solar-gold)
            using (LinearGradientBrush topSheen = new LinearGradientBrush(new Rectangle(0, 0, Width, 2), Color.FromArgb(125, 211, 252), Color.FromArgb(245, 199, 122), 0f))
                g.FillRectangle(topSheen, 0, 0, Width, 2);

            // Compact 48x48 rounded emblem badge with interlocking orbital rings (zero stars)
            Rectangle badge = new Rectangle(26, 30, 48, 48);
            using (GraphicsPath bp = Theme.RoundedRect(badge, 12))
            {
                using (SolidBrush bb = new SolidBrush(Color.FromArgb(14, 18, 28))) g.FillPath(bb, bp);
                using (Pen bpen = new Pen(Color.FromArgb(72, 125, 211, 252), 1f)) g.DrawPath(bpen, bp);
            }
            GraphicsState st1 = g.Save();
            g.TranslateTransform(50f, 54f);
            g.RotateTransform(28f);
            using (Pen ra = new Pen(Color.FromArgb(125, 211, 252), 2.2f))
                g.DrawEllipse(ra, -16f, -6f, 32f, 12f);
            g.Restore(st1);
            GraphicsState st2 = g.Save();
            g.TranslateTransform(50f, 54f);
            g.RotateTransform(-28f);
            using (Pen rb = new Pen(Color.FromArgb(245, 199, 122), 2.2f))
                g.DrawEllipse(rb, -16f, -6f, 32f, 12f);
            g.Restore(st2);
            using (SolidBrush core = new SolidBrush(Color.FromArgb(248, 251, 255)))
                g.FillEllipse(core, 47f, 51f, 6f, 6f);

            // Hairline border around frameless popup for crisp contrast over any desktop window
            using (Pen rim = new Pen(Color.FromArgb(32, 255, 255, 255), 1f))
                g.DrawRectangle(rim, 0, 0, Width - 1, Height - 1);

            // Footer caption beneath progress bar
            if (!_errLbl.Visible)
            {
                using (Font ff = new Font("Segoe UI", 7.8f))
                    TextRenderer.DrawText(g, "v" + InstallerEngine.AppVersion + "  ·  Cosmic will open automatically when finished", ff, new Point(26, 124), Color.FromArgb(110, 122, 144), TextFormatFlags.NoPrefix);
            }
        }

        public void CaptureScreenshot(string outPath)
        {
            Show();
            Application.DoEvents();
            Thread.Sleep(220);
            Application.DoEvents();
            using (Bitmap bmp = new Bitmap(Width, Height, PixelFormat.Format32bppArgb))
            {
                DrawToBitmap(bmp, new Rectangle(0, 0, Width, Height));
                string dir = Path.GetDirectoryName(outPath);
                if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);
                bmp.Save(outPath, ImageFormat.Png);
            }
        }
    }

    static class Program
    {
        [STAThread]
        static int Main(string[] args)
        {
            bool silent = false;
            int step = 0;
            string screenshot = null;
            for (int i = 0; i < args.Length; i++)
            {
                string a = args[i].ToLowerInvariant();
                if (a == "/silent" || a == "--silent") silent = true;
                else if (a == "/step" && i + 1 < args.Length) { int.TryParse(args[++i], out step); }
                else if (a == "/screenshot" && i + 1 < args.Length) { screenshot = args[++i]; }
            }

            if (silent)
            {
                try
                {
                    InstallOptions opts = new InstallOptions();
                    opts.InstallDir = InstallerEngine.DefaultInstallDir();
                    InstallerEngine.RunInstall(opts, delegate(int pct, string msg) { });
                    return 0;
                }
                catch { return 1; }
            }

            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            WizardForm f = new WizardForm(step, string.IsNullOrEmpty(screenshot));
            if (!string.IsNullOrEmpty(screenshot))
            {
                f.CaptureScreenshot(screenshot);
                f.Dispose();
                return 0;
            }
            Application.Run(f);
            return 0;
        }
    }
}
