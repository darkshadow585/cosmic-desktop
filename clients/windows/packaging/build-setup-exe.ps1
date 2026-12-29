<#
.SYNOPSIS
  Build the standalone, double-clickable Cosmic Windows Installer (.exe):
  `Cosmic-Setup-0.4.0.exe` with embedded Cosmic.exe (PE-injected interlocking orbital rings icon),
  `brain_src`, `assets\cosmic_launch.mp4`, custom `cosmic.ico`, and borderless Setup Wizard.
#>
param(
  [string] $Version = "0.4.0",
  [string] $CargoTargetDir = $(if ($env:CARGO_TARGET_DIR) { $env:CARGO_TARGET_DIR } else { "C:\ft" }),
  [switch] $SkipCargoBuild,
  [switch] $InstallNow,
  [switch] $CopyInstallerToDesktop,
  [string] $SignPfx = $env:FREEFALL_SIGN_PFX,
  [string] $SignPassword = $env:FREEFALL_SIGN_PASSWORD,
  [string] $SignThumbprint = $env:FREEFALL_SIGN_THUMBPRINT,
  [switch] $SignDevSelfSigned,
  [string] $TimestampServer = "http://timestamp.digicert.com"
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$Here = $PSScriptRoot
$Root = (Resolve-Path -LiteralPath (Join-Path $Here "..\..\..")).Path
$Out = Join-Path $Here "out-setup"
$Stage = Join-Path $Out "payload"
if (Test-Path -LiteralPath $Out) { Remove-Item -LiteralPath $Out -Recurse -Force }
New-Item -ItemType Directory -Force -Path $Stage | Out-Null

$Python = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $Python)) { $Python = "python" }

Write-Host "1/4 Generating Cosmic Interlocking Orbital Rings icon (.ico)"
$IconPath = Join-Path $Out "cosmic.ico"
$IconPreviewPath = Join-Path $Out "cosmic_icon_256.png"
$IconScript = @"
import math
from PIL import Image, ImageChops, ImageDraw, ImageFilter

S = 1024
cx = cy = S // 2
sizes = [16, 24, 32, 48, 64, 128, 256]

def make_ring_layer(rx, ry, width, rot_deg, color_outer, color_inner=None, glow_color=None):
    M = 1280
    mc = M // 2
    layer = Image.new('RGBA', (M, M), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    d.ellipse([mc - rx, mc - ry, mc + rx, mc + ry], outline=color_outer, width=width)
    if color_inner:
        inset = max(4, width // 3)
        d.ellipse([mc - rx + inset, mc - ry + inset, mc + rx - inset, mc + ry - inset], outline=color_inner, width=max(4, width // 3))
    rot = layer.rotate(-rot_deg, resample=Image.Resampling.BICUBIC)
    pad = (M - S) // 2
    cropped = rot.crop((pad, pad, pad + S, pad + S))
    if glow_color:
        glow = Image.new('RGBA', (M, M), (0, 0, 0, 0))
        ImageDraw.Draw(glow).ellipse([mc - rx, mc - ry, mc + rx, mc + ry], outline=glow_color, width=int(width * 1.45))
        glow = glow.rotate(-rot_deg, resample=Image.Resampling.BICUBIC).crop((pad, pad, pad + S, pad + S))
        glow = glow.filter(ImageFilter.GaussianBlur(28))
        return glow, cropped
    return None, cropped

def cut_gap(ring_under, ring_over_thick_alpha, px, py, r=70):
    pm = Image.new('L', (S, S), 0)
    ImageDraw.Draw(pm).ellipse([px - r, py - r, px + r, py + r], fill=255)
    pm = pm.filter(ImageFilter.GaussianBlur(8))
    cut_mask = ImageChops.multiply(ring_over_thick_alpha, pm)
    out = ring_under.copy()
    out.putalpha(ImageChops.subtract(out.split()[3], cut_mask))
    return out

base = Image.new('RGBA', (S, S), (0, 0, 0, 0))
mask = Image.new('L', (S, S), 0)
ImageDraw.Draw(mask).rounded_rectangle([40, 40, 984, 984], radius=228, fill=255)

bg = Image.new('RGBA', (S, S), (8, 11, 16, 255))
bg_d = ImageDraw.Draw(bg)
for i in range(64):
    t = i / 63.0
    col = (int(14 * (1 - t) + 7 * t), int(18 * (1 - t) + 10 * t), int(27 * (1 - t) + 15 * t), 255)
    y = int(40 + t * 944)
    bg_d.rectangle([0, y, S, y + 18], fill=col)

aura = Image.new('RGBA', (S, S), (0, 0, 0, 0))
ad = ImageDraw.Draw(aura)
ad.ellipse([cx - 320, cy - 320, cx + 320, cy + 320], fill=(28, 48, 78, 165))
ad.ellipse([cx - 190, cy - 190, cx + 190, cy + 190], fill=(125, 211, 252, 46))
ad.ellipse([cx - 150, cy - 150, cx + 150, cy + 150], fill=(245, 199, 122, 34))
aura = aura.filter(ImageFilter.GaussianBlur(76))
bg = Image.alpha_composite(bg, aura)

rim = Image.new('RGBA', (S, S), (0, 0, 0, 0))
ImageDraw.Draw(rim).rounded_rectangle([46, 46, 978, 978], radius=222, outline=(125, 211, 252, 54), width=6)
bg = Image.alpha_composite(bg, rim)

rx, ry, rot_deg = 350, 134, 28.0
glow_a, ring_a = make_ring_layer(rx, ry, 42, rot_deg, (125, 211, 252, 255), (224, 242, 254, 175), (125, 211, 252, 135))
glow_b, ring_b = make_ring_layer(rx, ry, 42, -rot_deg, (245, 199, 122, 255), (254, 240, 204, 175), (245, 199, 122, 125))
_, thick_a = make_ring_layer(rx, ry, 68, rot_deg, (255, 255, 255, 255))
_, thick_b = make_ring_layer(rx, ry, 68, -rot_deg, (255, 255, 255, 255))

# Exact algebraic symmetry crossings of +28 deg and -28 deg ellipses
th = math.radians(rot_deg)
ix_right = cx + 1.0 / math.sqrt((math.cos(th) / rx) ** 2 + (math.sin(th) / ry) ** 2)
ix_left = cx - (ix_right - cx)
iy_top = cy - 1.0 / math.sqrt((math.sin(th) / rx) ** 2 + (math.cos(th) / ry) ** 2)
iy_bot = cy + (cy - iy_top)

# Alternating weave:
# Top & Bottom -> Gold (B) over Blue (A)  (carve clean gap from A)
# Left & Right -> Blue (A) over Gold (B)  (carve clean gap from B)
ring_a_cut = cut_gap(ring_a, thick_b.split()[3], cx, iy_top, r=68)
ring_a_cut = cut_gap(ring_a_cut, thick_b.split()[3], cx, iy_bot, r=68)
ring_b_cut = cut_gap(ring_b, thick_a.split()[3], ix_right, cy, r=68)
ring_b_cut = cut_gap(ring_b_cut, thick_a.split()[3], ix_left, cy, r=68)

comp = Image.alpha_composite(bg, glow_a)
comp = Image.alpha_composite(comp, glow_b)
comp = Image.alpha_composite(comp, ring_a_cut)
comp = Image.alpha_composite(comp, ring_b_cut)

# Radiant pure-white core sphere (zero stars)
core_glow = Image.new('RGBA', (S, S), (0, 0, 0, 0))
cgd = ImageDraw.Draw(core_glow)
cgd.ellipse([cx - 88, cy - 88, cx + 88, cy + 88], fill=(186, 230, 253, 185))
cgd.ellipse([cx - 60, cy - 60, cx + 60, cy + 60], fill=(255, 248, 232, 150))
core_glow = core_glow.filter(ImageFilter.GaussianBlur(26))
comp = Image.alpha_composite(comp, core_glow)

core = Image.new('RGBA', (S, S), (0, 0, 0, 0))
ImageDraw.Draw(core).ellipse([cx - 46, cy - 46, cx + 46, cy + 46], fill=(248, 251, 255, 255))
comp = Image.alpha_composite(comp, core)

base.paste(comp, (0, 0), mask)
preview = base.resize((256, 256), Image.Resampling.LANCZOS)
preview.save(r'$IconPreviewPath', format='PNG')
base.save(r'$IconPath', format='ICO', sizes=[(s, s) for s in sizes])
print('ICON_OK')
"@
& $Python -c $IconScript
if ($LASTEXITCODE -ne 0) { throw "Failed to generate cosmic.ico" }

if (-not $SkipCargoBuild) {
  Write-Host "2/4 Building release Rust binaries (freefall-ui + freefall-windows, x86-64-v3 AVX2)"
  $PrevTarget = $env:CARGO_TARGET_DIR
  $PrevRustFlags = $env:RUSTFLAGS
  try {
    $env:CARGO_TARGET_DIR = $CargoTargetDir
    if ([string]::IsNullOrWhiteSpace($env:RUSTFLAGS)) {
      $env:RUSTFLAGS = "-C target-cpu=x86-64-v3"
    }
    cargo build --release --manifest-path (Join-Path $Root "clients\windows\Cargo.toml") --bin freefall-ui --bin freefall-windows
    if ($LASTEXITCODE -ne 0) { throw "cargo build failed" }
  } finally {
    $env:CARGO_TARGET_DIR = $PrevTarget
    $env:RUSTFLAGS = $PrevRustFlags
  }
}

$UiExe = Join-Path $CargoTargetDir "release\freefall-ui.exe"
$CliExe = Join-Path $CargoTargetDir "release\freefall-windows.exe"
if (-not (Test-Path -LiteralPath $UiExe)) { throw "Missing $UiExe" }

$StagedCosmicExe = Join-Path $Stage "Cosmic.exe"
Copy-Item -LiteralPath $UiExe -Destination $StagedCosmicExe
if (Test-Path -LiteralPath $CliExe) {
  Copy-Item -LiteralPath $CliExe -Destination (Join-Path $Stage "freefall-windows.exe")
}
Copy-Item -LiteralPath $IconPath -Destination (Join-Path $Stage "cosmic.ico")

Write-Host "    Embedding cosmic.ico into Cosmic.exe PE Win32 resources"
$InjectorCs = @"
using System;
using System.IO;
using System.Runtime.InteropServices;

public static class CosmicIconInjector
{
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr BeginUpdateResourceW(string pFileName, bool bDeleteExistingResources);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool UpdateResourceW(IntPtr hUpdate, IntPtr lpType, IntPtr lpName, ushort wLanguage, byte[] lpData, uint cbData);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool EndUpdateResourceW(IntPtr hUpdate, bool fDiscard);

    public static void Inject(string exePath, string icoPath)
    {
        byte[] ico = File.ReadAllBytes(icoPath);
        if (ico.Length < 6) throw new InvalidDataException("Invalid .ico header");
        ushort reserved = BitConverter.ToUInt16(ico, 0);
        ushort type = BitConverter.ToUInt16(ico, 2);
        ushort count = BitConverter.ToUInt16(ico, 4);
        if (reserved != 0 || type != 1 || count == 0)
            throw new InvalidDataException("Unsupported .ico format");
        if (ico.Length < 6 + count * 16)
            throw new InvalidDataException("Truncated .ico directory");

        IntPtr hUpdate = BeginUpdateResourceW(exePath, false);
        if (hUpdate == IntPtr.Zero)
            throw new InvalidOperationException("BeginUpdateResourceW failed: " + Marshal.GetLastWin32Error());

        bool ok = false;
        try
        {
            byte[] grp = new byte[6 + count * 14];
            Buffer.BlockCopy(ico, 0, grp, 0, 6);
            for (int i = 0; i < count; i++)
            {
                int srcOff = 6 + i * 16;
                int dstOff = 6 + i * 14;
                uint bytesInRes = BitConverter.ToUInt32(ico, srcOff + 8);
                uint imgOffset = BitConverter.ToUInt32(ico, srcOff + 12);
                if (imgOffset + bytesInRes > (uint)ico.Length)
                    throw new InvalidDataException("ICO entry out of bounds at index " + i);
                byte[] img = new byte[bytesInRes];
                Buffer.BlockCopy(ico, (int)imgOffset, img, 0, (int)bytesInRes);
                ushort iconId = (ushort)(i + 1);
                if (!UpdateResourceW(hUpdate, (IntPtr)3, (IntPtr)iconId, 0, img, (uint)img.Length))
                    throw new InvalidOperationException("UpdateResourceW(RT_ICON) failed: " + Marshal.GetLastWin32Error());
                Buffer.BlockCopy(ico, srcOff, grp, dstOff, 12);
                byte[] idBytes = BitConverter.GetBytes(iconId);
                grp[dstOff + 12] = idBytes[0];
                grp[dstOff + 13] = idBytes[1];
            }
            if (!UpdateResourceW(hUpdate, (IntPtr)14, (IntPtr)1, 0, grp, (uint)grp.Length))
                throw new InvalidOperationException("UpdateResourceW(RT_GROUP_ICON) failed: " + Marshal.GetLastWin32Error());
            ok = true;
        }
        finally
        {
            bool ended = EndUpdateResourceW(hUpdate, !ok);
            if (ok && !ended)
                throw new InvalidOperationException("EndUpdateResourceW failed: " + Marshal.GetLastWin32Error());
        }
    }
}
"@
Add-Type -TypeDefinition $InjectorCs -Language CSharp
[CosmicIconInjector]::Inject($StagedCosmicExe, $IconPath)

$LaunchVideo = Join-Path $Root "clients\windows\assets\cosmic_launch.mp4"
if (Test-Path -LiteralPath $LaunchVideo) {
  $AssetsStage = Join-Path $Stage "assets"
  New-Item -ItemType Directory -Force -Path $AssetsStage | Out-Null
  Copy-Item -LiteralPath $LaunchVideo -Destination (Join-Path $AssetsStage "cosmic_launch.mp4") -Force
$VoiceSrc = Join-Path $Root "clients\windows\assets\voice"
if (Test-Path $VoiceSrc) {
  $VoiceStage = Join-Path $AssetsStage "voice"
  New-Item -ItemType Directory -Force -Path $VoiceStage | Out-Null
  Copy-Item -Path (Join-Path $VoiceSrc "*.wav") -Destination $VoiceStage -Force
}
}
[IO.File]::WriteAllText((Join-Path $Stage "workspace_root.txt"), $Root, [Text.UTF8Encoding]::new($false))
[IO.File]::WriteAllText((Join-Path $Stage "version.txt"), "$Version`n", [Text.UTF8Encoding]::new($false))

$ShouldSign = $SignDevSelfSigned -or (-not [string]::IsNullOrWhiteSpace($SignPfx)) -or (-not [string]::IsNullOrWhiteSpace($SignThumbprint))
$SignScript = Join-Path $Here "sign-windows.ps1"
if ($ShouldSign) {
  $binTargets = @($StagedCosmicExe)
  $stagedCli = Join-Path $Stage "freefall-windows.exe"
  if (Test-Path -LiteralPath $stagedCli) { $binTargets += $stagedCli }
  $signArgs = @{ Files = $binTargets; TimestampServer = $TimestampServer }
  if ($SignDevSelfSigned) { $signArgs.CreateSelfSignedDevCert = $true }
  elseif (-not [string]::IsNullOrWhiteSpace($SignPfx)) {
    $signArgs.PfxPath = $SignPfx
    $signArgs.PfxPassword = $SignPassword
  } else {
    $signArgs.CertThumbprint = $SignThumbprint
  }
  & $SignScript @signArgs
}

# Bundle complete Python brain source so installer works on fresh Windows PCs too!
$BrainSrcStage = Join-Path $Stage "brain_src\src\freefall"
New-Item -ItemType Directory -Force -Path $BrainSrcStage | Out-Null
$SrcFreefall = Join-Path $Root "src\freefall"
if (Test-Path -LiteralPath $SrcFreefall) {
  Get-ChildItem -LiteralPath $SrcFreefall -Recurse -File | Where-Object {
    $_.FullName -notmatch '\\__pycache__\\' -and $_.Extension -ne '.pyc'
  } | ForEach-Object {
    $rel = $_.FullName.Substring($SrcFreefall.Length).TrimStart('\')
    $dest = Join-Path $BrainSrcStage $rel
    $destDir = Split-Path -Parent $dest
    if (-not (Test-Path -LiteralPath $destDir)) { New-Item -ItemType Directory -Force -Path $destDir | Out-Null }
    Copy-Item -LiteralPath $_.FullName -Destination $dest -Force
  }
}
$PyProject = Join-Path $Root "pyproject.toml"
if (Test-Path -LiteralPath $PyProject) {
  Copy-Item -LiteralPath $PyProject -Destination (Join-Path $Stage "brain_src\pyproject.toml") -Force
}
$WinLock = Join-Path $Root "scripts\brain-lock-windows.txt"
if (Test-Path -LiteralPath $WinLock) {
  Copy-Item -LiteralPath $WinLock -Destination (Join-Path $Stage "brain_src\brain-lock-windows.txt") -Force
}

Write-Host "3/4 Packing embedded payload archive (binaries + brain_src + launch film)"
$PayloadZip = Join-Path $Out "payload.zip"
Add-Type -AssemblyName System.IO.Compression.FileSystem
[System.IO.Compression.ZipFile]::CreateFromDirectory($Stage, $PayloadZip, [System.IO.Compression.CompressionLevel]::Optimal, $false)

Write-Host "4/4 Compiling native Cosmic Windows Setup Wizard (.exe)"
$Csc = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if (-not (Test-Path -LiteralPath $Csc)) { throw "Built-in .NET compiler not found at $Csc" }

$SetupExe = Join-Path $Out "Cosmic-Setup-$Version.exe"
$WizardCs = Join-Path $Here "FreefallSetupWizard.cs"
& $Csc /nologo /optimize+ /target:winexe `
  "/out:$SetupExe" `
  "/win32icon:$IconPath" `
  "/resource:$PayloadZip,CosmicSetup.payload.zip" `
  /r:System.dll `
  /r:System.Drawing.dll `
  /r:System.Windows.Forms.dll `
  /r:System.IO.Compression.dll `
  /r:System.IO.Compression.FileSystem.dll `
  $WizardCs
if ($LASTEXITCODE -ne 0) { throw "csc compilation failed" }

if ($ShouldSign) {
  $setupSignArgs = @{ Files = @($SetupExe); TimestampServer = $TimestampServer }
  if ($SignDevSelfSigned) { $setupSignArgs.CreateSelfSignedDevCert = $true }
  elseif (-not [string]::IsNullOrWhiteSpace($SignPfx)) {
    $setupSignArgs.PfxPath = $SignPfx
    $setupSignArgs.PfxPassword = $SignPassword
  } else {
    $setupSignArgs.CertThumbprint = $SignThumbprint
  }
  & $SignScript @setupSignArgs
} else {
  $hash = (Get-FileHash -LiteralPath $SetupExe -Algorithm SHA256).Hash.ToLowerInvariant()
  $leaf = Split-Path -Leaf $SetupExe
  [IO.File]::WriteAllText("$SetupExe.sha256", "$hash  $leaf`n", [Text.UTF8Encoding]::new($false))
}

$SizeMb = [Math]::Round((Get-Item -LiteralPath $SetupExe).Length / 1MB, 2)
Write-Host "BUILT_SETUP_EXE=$SetupExe ($SizeMb MB)"

$DesktopDir = [Environment]::GetFolderPath("Desktop")
if ($CopyInstallerToDesktop) {
  Get-ChildItem -LiteralPath $DesktopDir -Filter "FreefallDesktop-Setup-*.exe" -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue
  $DeskSetup = Join-Path $DesktopDir "Cosmic-Setup-$Version.exe"
  Copy-Item -LiteralPath $SetupExe -Destination $DeskSetup -Force
  Write-Host "DESKTOP_INSTALLER=$DeskSetup"
}

if ($InstallNow) {
  Write-Host "Running clean silent install to stage Cosmic + Desktop/Start Menu shortcuts..."
  $p = Start-Process -FilePath $SetupExe -ArgumentList "/silent" -Wait -PassThru
  if ($p.ExitCode -ne 0) { throw "Silent install returned exit code $($p.ExitCode)" }
  Write-Host "INSTALL_VERIFIED=True"
}
