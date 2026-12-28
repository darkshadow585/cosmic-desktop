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

    class VsCodeProgressBar : Control
    {
        private int _val;
        public int Value
        {
            get { return _val; }
            set { _val = Math.Max(0, Math.Min(100, value)); Invalidate(); }
        }
        public VsCodeProgressBar()
        {
            Size = new Size(460, 18);
            SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.UserPaint | ControlStyles.OptimizedDoubleBuffer, true);
        }
        protected override void OnPaint(PaintEventArgs e)
        {
            Graphics g = e.Graphics;
            Rectangle outer = new Rectangle(0, 0, Width - 1, Height - 1);
            using (SolidBrush bg = new SolidBrush(Color.FromArgb(230, 230, 230)))
                g.FillRectangle(bg, outer);
            using (Pen border = new Pen(Color.FromArgb(188, 188, 188), 1f))
                g.DrawRectangle(border, outer);
            int fillW = (int)Math.Round((Width - 2) * (_val / 100.0));
            if (fillW > 0)
            {
                Rectangle fr = new Rectangle(1, 1, fillW, Height - 2);
                using (LinearGradientBrush green = new LinearGradientBrush(fr, Color.FromArgb(20, 198, 56), Color.FromArgb(6, 168, 38), 90f))
                    g.FillRectangle(green, fr);
                using (Pen gloss = new Pen(Color.FromArgb(95, 255, 255, 255), 1f))
                    g.DrawLine(gloss, 1, 2, fillW, 2);
            }
        }
    }

    class WizardForm : Form
    {
        private readonly InstallOptions _opts = new InstallOptions();
        private readonly bool _autoPreview;
        private int _step;
        private bool _installing;
        private bool _installFinished;

        private Panel _headerPanel;
        private Label _hdrTitle;
        private Label _hdrSub;
        private Panel _finishSidePanel;
        private Panel _footerPanel;
        private Button _backBtn;
        private Button _nextBtn;
        private Button _cancelBtn;

        private Panel[] _pages = new Panel[5];
        private RadioButton _acceptRadio;
        private RadioButton _declineRadio;
        private TextBox _dirBox;
        private CheckBox _chkDesktop;
        private CheckBox _chkStartMenu;
        private CheckBox _chkStartup;
        private Label _instStatus;
        private Label _instPct;
        private VsCodeProgressBar _instBar;
        private TextBox _instLog;
        private CheckBox _chkLaunchNow;

        private const string MitLicenseText =
            "MIT License\r\n\r\n" +
            "Copyright (c) 2026 Cosmic Desktop Contributors (based on Freefall)\r\n\r\n" +
            "Permission is hereby granted, free of charge, to any person obtaining a copy " +
            "of this software and associated documentation files (the \"Software\"), to deal " +
            "in the Software without restriction, including without limitation the rights " +
            "to use, copy, modify, merge, publish, distribute, sublicense, and/or sell " +
            "copies of the Software, and to permit persons to whom the Software is " +
            "furnished to do so, subject to the following conditions:\r\n\r\n" +
            "The above copyright notice and this permission notice shall be included in all " +
            "copies or substantial portions of the Software.\r\n\r\n" +
            "THE SOFTWARE IS PROVIDED \"AS IS\", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR " +
            "IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, " +
            "FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE " +
            "AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER " +
            "LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, " +
            "OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE " +
            "SOFTWARE.";

        public WizardForm(int initialStep, bool normalRun)
        {
            _autoPreview = !normalRun;
            _step = Math.Max(0, Math.Min(4, initialStep));
            _opts.InstallDir = InstallerEngine.DefaultInstallDir();
            _opts.CreateDesktopShortcut = true;
            _opts.CreateStartMenuShortcut = true;
            _opts.LaunchOnStartup = false;

            FormBorderStyle = FormBorderStyle.FixedDialog;
            MaximizeBox = false;
            MinimizeBox = true;
            StartPosition = FormStartPosition.CenterScreen;
            ClientSize = new Size(524, 376);
            BackColor = Color.FromArgb(240, 240, 240);
            Font = new Font("Segoe UI", 9f);
            Text = "Setup - Cosmic Desktop";
            try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }

            BuildChrome();
            BuildPages();

            if (_autoPreview && _step == 3)
            {
                _instStatus.Text = "Installing packages and runtime components...";
                _instPct.Text = "64%";
                _instBar.Value = 64;
                _instLog.Text =
                    "Extracting Cosmic.exe (3.53 MB)...\r\n" +
                    "Extracting freefall-windows.exe...\r\n" +
                    "Copying bundled studio voice clips (18 files)...\r\n" +
                    "Verifying Python 3.13 runtime environment...\r\n" +
                    "Collecting httpx, websockets, Pillow, mcp, uvicorn...\r\n" +
                    "Installing Cosmic brain_src package...\r\n" +
                    "Creating Start Menu and Desktop shortcuts...";
                _instLog.SelectionStart = _instLog.Text.Length;
            }
            ShowStep(_step);
        }

        private void PaintCosmicEmblem(Graphics g, float cx, float cy, float scale, bool darkBg)
        {
            g.SmoothingMode = SmoothingMode.AntiAlias;
            GraphicsState s1 = g.Save();
            g.TranslateTransform(cx, cy);
            g.RotateTransform(28f);
            using (Pen pa = new Pen(darkBg ? Color.FromArgb(125, 211, 252) : Color.FromArgb(14, 74, 163), 2.3f * scale))
                g.DrawEllipse(pa, -16f * scale, -6f * scale, 32f * scale, 12f * scale);
            g.Restore(s1);
            GraphicsState s2 = g.Save();
            g.TranslateTransform(cx, cy);
            g.RotateTransform(-28f);
            using (Pen pb = new Pen(darkBg ? Color.FromArgb(245, 199, 122) : Color.FromArgb(184, 120, 32), 2.3f * scale))
                g.DrawEllipse(pb, -16f * scale, -6f * scale, 32f * scale, 12f * scale);
            g.Restore(s2);
            using (SolidBrush core = new SolidBrush(darkBg ? Color.FromArgb(248, 251, 255) : Color.FromArgb(15, 23, 42)))
                g.FillEllipse(core, cx - 3f * scale, cy - 3f * scale, 6f * scale, 6f * scale);
        }

        private void BuildChrome()
        {
            _headerPanel = new Panel();
            _headerPanel.Location = new Point(0, 0);
            _headerPanel.Size = new Size(ClientSize.Width, 64);
            _headerPanel.BackColor = Color.White;
            _headerPanel.Paint += delegate(object s, PaintEventArgs e)
            {
                using (Pen div = new Pen(Color.FromArgb(212, 212, 212), 1f))
                    e.Graphics.DrawLine(div, 0, _headerPanel.Height - 1, _headerPanel.Width, _headerPanel.Height - 1);
                PaintCosmicEmblem(e.Graphics, _headerPanel.Width - 40f, 32f, 1.0f, false);
            };
            Controls.Add(_headerPanel);

            _hdrTitle = new Label();
            _hdrTitle.Location = new Point(24, 12);
            _hdrTitle.Size = new Size(410, 22);
            _hdrTitle.Font = new Font("Segoe UI", 10.5f, FontStyle.Bold);
            _hdrTitle.ForeColor = Color.FromArgb(18, 24, 38);
            _hdrTitle.BackColor = Color.White;
            _headerPanel.Controls.Add(_hdrTitle);

            _hdrSub = new Label();
            _hdrSub.Location = new Point(36, 35);
            _hdrSub.Size = new Size(400, 18);
            _hdrSub.Font = new Font("Segoe UI", 8.8f);
            _hdrSub.ForeColor = Color.FromArgb(72, 82, 98);
            _hdrSub.BackColor = Color.White;
            _headerPanel.Controls.Add(_hdrSub);

            _finishSidePanel = new Panel();
            _finishSidePanel.Location = new Point(0, 0);
            _finishSidePanel.Size = new Size(164, ClientSize.Height - 48);
            _finishSidePanel.BackColor = Color.FromArgb(13, 21, 38);
            _finishSidePanel.Visible = false;
            _finishSidePanel.Paint += delegate(object s, PaintEventArgs e)
            {
                using (LinearGradientBrush bg = new LinearGradientBrush(_finishSidePanel.ClientRectangle,
                    Color.FromArgb(16, 26, 48), Color.FromArgb(9, 13, 24), 125f))
                    e.Graphics.FillRectangle(bg, _finishSidePanel.ClientRectangle);
                PaintCosmicEmblem(e.Graphics, 82f, 118f, 2.0f, true);
                using (Font f = new Font("Segoe UI", 14f, FontStyle.Bold))
                    TextRenderer.DrawText(e.Graphics, "Cosmic", f, new Rectangle(0, 166, 164, 28), Color.White,
                        TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter);
                using (Font f2 = new Font("Segoe UI", 8.2f))
                    TextRenderer.DrawText(e.Graphics, "Version " + InstallerEngine.AppVersion, f2, new Rectangle(0, 194, 164, 20),
                        Color.FromArgb(156, 178, 208), TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter);
            };
            Controls.Add(_finishSidePanel);

            _footerPanel = new Panel();
            _footerPanel.Location = new Point(0, ClientSize.Height - 48);
            _footerPanel.Size = new Size(ClientSize.Width, 48);
            _footerPanel.BackColor = Color.FromArgb(240, 240, 240);
            _footerPanel.Paint += delegate(object s, PaintEventArgs e)
            {
                using (Pen div = new Pen(Color.FromArgb(212, 212, 212), 1f))
                    e.Graphics.DrawLine(div, 0, 0, _footerPanel.Width, 0);
            };
            Controls.Add(_footerPanel);

            _backBtn = new Button();
            _backBtn.Text = "< Back";
            _backBtn.Size = new Size(78, 26);
            _backBtn.Location = new Point(ClientSize.Width - 266, 11);
            _backBtn.UseVisualStyleBackColor = true;
            _backBtn.Click += delegate { if (_step > 0 && !_installing) ShowStep(_step - 1); };
            _footerPanel.Controls.Add(_backBtn);

            _nextBtn = new Button();
            _nextBtn.Text = "Next >";
            _nextBtn.Size = new Size(80, 26);
            _nextBtn.Location = new Point(ClientSize.Width - 182, 11);
            _nextBtn.UseVisualStyleBackColor = true;
            _nextBtn.Click += OnNextClicked;
            _footerPanel.Controls.Add(_nextBtn);

            _cancelBtn = new Button();
            _cancelBtn.Text = "Cancel";
            _cancelBtn.Size = new Size(78, 26);
            _cancelBtn.Location = new Point(ClientSize.Width - 92, 11);
            _cancelBtn.UseVisualStyleBackColor = true;
            _cancelBtn.Click += delegate { if (!_installing) Close(); };
            _footerPanel.Controls.Add(_cancelBtn);
        }

        private Panel NewBodyPage(bool fullHeight)
        {
            Panel p = new Panel();
            p.BackColor = fullHeight ? Color.White : Color.FromArgb(240, 240, 240);
            if (fullHeight)
            {
                p.Location = new Point(164, 0);
                p.Size = new Size(ClientSize.Width - 164, ClientSize.Height - 48);
            }
            else
            {
                p.Location = new Point(0, 64);
                p.Size = new Size(ClientSize.Width, ClientSize.Height - 112);
            }
            p.Visible = false;
            Controls.Add(p);
            return p;
        }

        private void BuildPages()
        {
            // Step 0: License Agreement
            Panel p0 = NewBodyPage(false);
            Label l0 = new Label();
            l0.Text = "Please read the following License Agreement. You must accept the terms of this agreement before continuing with the installation.";
            l0.Location = new Point(26, 14);
            l0.Size = new Size(472, 34);
            p0.Controls.Add(l0);

            TextBox licBox = new TextBox();
            licBox.Multiline = true;
            licBox.ReadOnly = true;
            licBox.ScrollBars = ScrollBars.Vertical;
            licBox.BackColor = Color.White;
            licBox.Location = new Point(26, 52);
            licBox.Size = new Size(472, 148);
            licBox.Font = new Font("Consolas", 8.2f);
            licBox.Text = MitLicenseText;
            p0.Controls.Add(licBox);

            _acceptRadio = new RadioButton();
            _acceptRadio.Text = "I accept the agreement";
            _acceptRadio.Location = new Point(26, 208);
            _acceptRadio.Size = new Size(260, 22);
            _acceptRadio.Checked = true;
            _acceptRadio.CheckedChanged += delegate { if (_step == 0) _nextBtn.Enabled = _acceptRadio.Checked; };
            p0.Controls.Add(_acceptRadio);

            _declineRadio = new RadioButton();
            _declineRadio.Text = "I do not accept the agreement";
            _declineRadio.Location = new Point(26, 231);
            _declineRadio.Size = new Size(260, 22);
            p0.Controls.Add(_declineRadio);
            _pages[0] = p0;

            // Step 1: Select Destination Location
            Panel p1 = NewBodyPage(false);
            Label l1 = new Label();
            l1.Text = "Setup will install Cosmic Desktop into the following folder.";
            l1.Location = new Point(26, 24);
            l1.Size = new Size(472, 22);
            p1.Controls.Add(l1);

            Label l1b = new Label();
            l1b.Text = "To continue, click Next. If you would like to select a different folder, click Browse.";
            l1b.Location = new Point(26, 50);
            l1b.Size = new Size(472, 22);
            l1b.ForeColor = Color.FromArgb(64, 72, 84);
            p1.Controls.Add(l1b);

            _dirBox = new TextBox();
            _dirBox.Location = new Point(26, 86);
            _dirBox.Size = new Size(376, 24);
            _dirBox.Text = _opts.InstallDir;
            p1.Controls.Add(_dirBox);

            Button browseBtn = new Button();
            browseBtn.Text = "Browse...";
            browseBtn.Location = new Point(410, 84);
            browseBtn.Size = new Size(88, 26);
            browseBtn.UseVisualStyleBackColor = true;
            browseBtn.Click += delegate
            {
                using (FolderBrowserDialog fbd = new FolderBrowserDialog())
                {
                    fbd.SelectedPath = Directory.Exists(_dirBox.Text) ? _dirBox.Text : InstallerEngine.DefaultInstallDir();
                    fbd.Description = "Select destination folder for Cosmic Desktop";
                    if (fbd.ShowDialog(this) == DialogResult.OK && !string.IsNullOrEmpty(fbd.SelectedPath))
                        _dirBox.Text = Path.Combine(fbd.SelectedPath, "Cosmic");
                }
            };
            p1.Controls.Add(browseBtn);

            Label spInfo = new Label();
            spInfo.Text = "At least 180 MB of free disk space is required (includes Python 3.13 runtime & packages).";
            spInfo.Location = new Point(26, 224);
            spInfo.Size = new Size(472, 22);
            spInfo.ForeColor = Color.FromArgb(82, 92, 108);
            p1.Controls.Add(spInfo);
            _pages[1] = p1;

            // Step 2: Select Additional Tasks
            Panel p2 = NewBodyPage(false);
            Label l2 = new Label();
            l2.Text = "Select the additional tasks you would like Setup to perform while installing Cosmic Desktop, then click Next.";
            l2.Location = new Point(26, 20);
            l2.Size = new Size(472, 36);
            p2.Controls.Add(l2);

            _chkDesktop = new CheckBox();
            _chkDesktop.Text = "Create a desktop icon";
            _chkDesktop.Location = new Point(40, 72);
            _chkDesktop.Size = new Size(420, 24);
            _chkDesktop.Checked = true;
            p2.Controls.Add(_chkDesktop);

            _chkStartMenu = new CheckBox();
            _chkStartMenu.Text = "Create a Start Menu shortcut";
            _chkStartMenu.Location = new Point(40, 104);
            _chkStartMenu.Size = new Size(420, 24);
            _chkStartMenu.Checked = true;
            p2.Controls.Add(_chkStartMenu);

            _chkStartup = new CheckBox();
            _chkStartup.Text = "Launch Cosmic automatically when Windows starts";
            _chkStartup.Location = new Point(40, 136);
            _chkStartup.Size = new Size(420, 24);
            _chkStartup.Checked = false;
            p2.Controls.Add(_chkStartup);
            _pages[2] = p2;

            // Step 3: Installing (VS Code-style green progress bar + rolling package log)
            Panel p3 = NewBodyPage(false);
            _instStatus = new Label();
            _instStatus.Text = "Preparing to install Cosmic Desktop...";
            _instStatus.Location = new Point(26, 18);
            _instStatus.Size = new Size(410, 20);
            _instStatus.AutoEllipsis = true;
            p3.Controls.Add(_instStatus);

            _instPct = new Label();
            _instPct.Text = "0%";
            _instPct.Location = new Point(442, 18);
            _instPct.Size = new Size(56, 20);
            _instPct.TextAlign = ContentAlignment.MiddleRight;
            _instPct.Font = new Font("Segoe UI", 9f, FontStyle.Bold);
            _instPct.ForeColor = Color.FromArgb(6, 146, 34);
            p3.Controls.Add(_instPct);

            _instBar = new VsCodeProgressBar();
            _instBar.Location = new Point(26, 44);
            _instBar.Size = new Size(472, 18);
            p3.Controls.Add(_instBar);

            _instLog = new TextBox();
            _instLog.Multiline = true;
            _instLog.ReadOnly = true;
            _instLog.ScrollBars = ScrollBars.Vertical;
            _instLog.BackColor = Color.White;
            _instLog.Location = new Point(26, 76);
            _instLog.Size = new Size(472, 168);
            _instLog.Font = new Font("Consolas", 8.2f);
            p3.Controls.Add(_instLog);
            _pages[3] = p3;

            // Step 4: Completing the Setup Wizard
            Panel p4 = NewBodyPage(true);
            Label fTitle = new Label();
            fTitle.Text = "Completing the Cosmic Desktop\r\nSetup Wizard";
            fTitle.Location = new Point(28, 28);
            fTitle.Size = new Size(308, 52);
            fTitle.Font = new Font("Segoe UI", 12.5f, FontStyle.Bold);
            fTitle.ForeColor = Color.FromArgb(18, 24, 38);
            p4.Controls.Add(fTitle);

            Label fBody = new Label();
            fBody.Text = "Setup has finished installing Cosmic Desktop on your computer. The application may be launched by selecting the installed shortcuts.\r\n\r\nClick Finish to exit Setup.";
            fBody.Location = new Point(28, 92);
            fBody.Size = new Size(304, 86);
            fBody.ForeColor = Color.FromArgb(52, 62, 76);
            p4.Controls.Add(fBody);

            _chkLaunchNow = new CheckBox();
            _chkLaunchNow.Text = "Launch Cosmic Desktop";
            _chkLaunchNow.Location = new Point(28, 198);
            _chkLaunchNow.Size = new Size(280, 24);
            _chkLaunchNow.Checked = true;
            p4.Controls.Add(_chkLaunchNow);
            _pages[4] = p4;
        }

        private void ShowStep(int step)
        {
            _step = step;
            for (int i = 0; i < _pages.Length; i++) _pages[i].Visible = (i == step);
            bool isFinish = (step == 4);
            _headerPanel.Visible = !isFinish;
            _finishSidePanel.Visible = isFinish;

            if (step == 0)
            {
                _hdrTitle.Text = "License Agreement";
                _hdrSub.Text = "Please read the following important information before continuing.";
                _backBtn.Visible = false;
                _nextBtn.Text = "Next >";
                _nextBtn.Enabled = _acceptRadio.Checked;
                _cancelBtn.Enabled = true;
            }
            else if (step == 1)
            {
                _hdrTitle.Text = "Select Destination Location";
                _hdrSub.Text = "Where should Cosmic Desktop be installed?";
                _backBtn.Visible = true;
                _backBtn.Enabled = true;
                _nextBtn.Text = "Next >";
                _nextBtn.Enabled = true;
                _cancelBtn.Enabled = true;
            }
            else if (step == 2)
            {
                _hdrTitle.Text = "Select Additional Tasks";
                _hdrSub.Text = "Which additional tasks should be performed?";
                _backBtn.Visible = true;
                _backBtn.Enabled = true;
                _nextBtn.Text = "Install";
                _nextBtn.Enabled = true;
                _cancelBtn.Enabled = true;
            }
            else if (step == 3)
            {
                _hdrTitle.Text = "Installing";
                _hdrSub.Text = "Please wait while Setup installs Cosmic Desktop on your computer.";
                _backBtn.Visible = true;
                _backBtn.Enabled = false;
                _nextBtn.Text = "Next >";
                _nextBtn.Enabled = false;
                _cancelBtn.Enabled = !_installing;
            }
            else
            {
                _backBtn.Visible = false;
                _nextBtn.Text = "Finish";
                _nextBtn.Enabled = true;
                _cancelBtn.Enabled = false;
            }
            AcceptButton = _nextBtn;
        }

        private void OnNextClicked(object sender, EventArgs e)
        {
            if (_step == 0)
            {
                if (!_acceptRadio.Checked) return;
                ShowStep(1);
            }
            else if (_step == 1)
            {
                string d = (_dirBox.Text ?? "").Trim();
                if (string.IsNullOrEmpty(d))
                {
                    MessageBox.Show(this, "Please select a valid installation folder.", "Cosmic Setup", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                    return;
                }
                _opts.InstallDir = d;
                ShowStep(2);
            }
            else if (_step == 2)
            {
                _opts.CreateDesktopShortcut = _chkDesktop.Checked;
                _opts.CreateStartMenuShortcut = _chkStartMenu.Checked;
                _opts.LaunchOnStartup = _chkStartup.Checked;
                ShowStep(3);
                if (!_autoPreview) StartInstallAsync();
            }
            else if (_step == 4)
            {
                if (_chkLaunchNow.Checked && !_autoPreview) LaunchInstalledCosmicAndExit();
                else Close();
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
            _installFinished = false;
            _cancelBtn.Enabled = false;
            _instLog.Clear();
            _instBar.Value = 4;
            _instPct.Text = "4%";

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
                                _instBar.Value = clamped;
                                _instPct.Text = clamped + "%";
                                _instStatus.Text = msg;
                                _instLog.AppendText(msg + "\r\n");
                            });
                        }
                    });
                    if (IsHandleCreated && !IsDisposed)
                    {
                        BeginInvoke((MethodInvoker)delegate
                        {
                            _installing = false;
                            _installFinished = true;
                            _instBar.Value = 100;
                            _instPct.Text = "100%";
                            ShowStep(4);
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
                            _cancelBtn.Enabled = true;
                            _backBtn.Enabled = true;
                            _instStatus.ForeColor = Color.FromArgb(185, 28, 28);
                            _instStatus.Text = "Installation failed.";
                            _instLog.AppendText("ERROR: " + ex.Message + "\r\n");
                            MessageBox.Show(this, ex.Message, "Cosmic Setup Error", MessageBoxButtons.OK, MessageBoxIcon.Error);
                        });
                    }
                }
            });
        }

        protected override void OnFormClosing(FormClosingEventArgs e)
        {
            if (_installing && !_installFinished) { e.Cancel = true; return; }
            base.OnFormClosing(e);
        }

        public void CaptureScreenshot(string outPath)
        {
            Show();
            Application.DoEvents();
            Thread.Sleep(240);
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
