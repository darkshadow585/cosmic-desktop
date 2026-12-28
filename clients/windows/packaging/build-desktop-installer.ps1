<#
.SYNOPSIS
  Build the full Freefall Desktop Studio Windows x64 MSI installer:
  `freefall-ui.exe` + `freefall-windows.exe` + PSF-signed embeddable Python brain
  + Start Menu & Desktop shortcuts.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File clients/windows/packaging/build-desktop-installer.ps1 -HostPython .venv\Scripts\python.exe
#>
param(
  [ValidatePattern('^3\.\d+\.\d+$')] [string] $PythonVersion = "3.13.17",
  [ValidatePattern('^[0-9a-fA-F]{64}$')] [string] $PythonSha256 = "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38",
  [string] $HostPython = "python",
  [string] $Version = "0.4.0",
  [string] $WixVersion = "5.0.2",
  [string] $CargoTargetDir = $(if ($env:CARGO_TARGET_DIR) { $env:CARGO_TARGET_DIR } else { "C:\ft" })
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$Here = $PSScriptRoot
$Root = (Resolve-Path -LiteralPath (Join-Path $Here "..\..\..")).Path
$Out = Join-Path $Here "out-desktop"
$Stage = Join-Path $Out "stage"

if (Test-Path -LiteralPath $Stage) { Remove-Item -LiteralPath $Stage -Recurse -Force }
New-Item -ItemType Directory -Force -Path (Join-Path $Stage "bin"), (Join-Path $Stage "brain") | Out-Null

Write-Host "1/4 Building release binaries (freefall-ui + freefall-windows)"
$PrevTarget = $env:CARGO_TARGET_DIR
try {
  $env:CARGO_TARGET_DIR = $CargoTargetDir
  cargo build --release --manifest-path (Join-Path $Root "clients\windows\Cargo.toml") --bin freefall-ui --bin freefall-windows
  if ($LASTEXITCODE -ne 0) { throw "cargo build failed" }
} finally {
  $env:CARGO_TARGET_DIR = $PrevTarget
}

Copy-Item -LiteralPath (Join-Path $CargoTargetDir "release\freefall-ui.exe") -Destination (Join-Path $Stage "bin\freefall-ui.exe")
Copy-Item -LiteralPath (Join-Path $CargoTargetDir "release\freefall-windows.exe") -Destination (Join-Path $Stage "bin\freefall-windows.exe")
Copy-Item -LiteralPath (Join-Path $Here "freefall.cmd") -Destination (Join-Path $Stage "freefall.cmd")
Copy-Item -LiteralPath (Join-Path $Here "freefall-brain.cmd") -Destination (Join-Path $Stage "freefall-brain.cmd")
Copy-Item -LiteralPath (Join-Path $Here "bin\freefall-brain.cmd") -Destination (Join-Path $Stage "bin\freefall-brain.cmd")
if (Test-Path -LiteralPath (Join-Path $Root "LICENSE")) {
  Copy-Item -LiteralPath (Join-Path $Root "LICENSE") -Destination (Join-Path $Stage "LICENSE.txt")
}

Write-Host "2/4 Downloading & verifying PSF-signed embeddable Python $PythonVersion"
$Archive = Join-Path $Out "python-embed.zip"
if (-not (Test-Path -LiteralPath $Archive)) {
  Invoke-WebRequest -Uri "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-embed-amd64.zip" -OutFile $Archive -UseBasicParsing
}
$Actual = (Get-FileHash -Algorithm SHA256 -LiteralPath $Archive).Hash
if ($Actual -ne $PythonSha256.ToUpperInvariant()) {
  throw "Python archive SHA-256 mismatch: $Actual != $PythonSha256"
}
$PyDir = Join-Path $Stage "brain\python"
Expand-Archive -LiteralPath $Archive -DestinationPath $PyDir -Force
$Pth = Get-ChildItem -LiteralPath $PyDir -Filter "python*._pth" | Select-Object -First 1
if ($Pth) {
  Add-Content -LiteralPath $Pth.FullName -Value "`n..\site-packages`nimport site"
}

Write-Host "3/4 Installing Freefall brain package into staged site-packages"
$Site = Join-Path $Stage "brain\site-packages"
New-Item -ItemType Directory -Force -Path $Site | Out-Null
& $HostPython -m pip install --no-build-isolation --no-deps --target $Site $Root
if ($LASTEXITCODE -ne 0) { throw "pip install freefall into stage failed" }

Write-Host "4/4 Building WiX $WixVersion Desktop MSI"
$Tools = Join-Path $Out "tools-$WixVersion"
$Wix = Join-Path $Tools "wix.exe"
if (-not (Test-Path -LiteralPath $Wix)) {
  dotnet tool install --tool-path $Tools wix --version $WixVersion
  if ($LASTEXITCODE -ne 0) { throw "dotnet tool install wix failed" }
}
& $Wix extension add -g "WixToolset.UI.wixext/$WixVersion" 2>$null | Out-Null

$LicenseRtf = Join-Path $Out "license.rtf"
$LicText = if (Test-Path (Join-Path $Stage "LICENSE.txt")) { Get-Content -Raw (Join-Path $Stage "LICENSE.txt") } else { "Freefall Desktop Studio License" }
$RtfEsc = $LicText.Replace("\", "\\").Replace("{", "\{").Replace("}", "\}").Replace("`r`n", "\par ").Replace("`n", "\par ")
[IO.File]::WriteAllText($LicenseRtf, "{\rtf1\ansi\deff0{\fonttbl{\f0 Segoe UI;}}\fs18 $RtfEsc}", [Text.UTF8Encoding]::new($false))

$Msi = Join-Path $Out "FreefallDesktop-$Version-x64.msi"
& $Wix build (Join-Path $Here "FreefallDesktop.wxs") `
  -ext "WixToolset.UI.wixext" `
  -d "Version=$Version" `
  -d "StageDir=$Stage" `
  -d "LicenseRtf=$LicenseRtf" `
  -o $Msi
if ($LASTEXITCODE -ne 0) { throw "wix build failed" }
Write-Host "Built installer: $Msi"
