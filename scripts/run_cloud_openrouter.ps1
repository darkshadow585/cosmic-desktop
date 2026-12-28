<#
.SYNOPSIS
Load .env keys into this process only and run Freefall with OpenRouter (dry-run by default).
Keeps hardened-desktop.toml local-only untouched.
#>
param(
    [string]$Model = "openrouter:nvidia/nemotron-3.5-super-vl:free",
    [string]$Task = "describe what is open on screen using say, then finish",
    [ValidateSet("dry-run", "background", "live", "voice-dry", "voice-live", "doctor", "ui")]
    [string]$Mode = "dry-run",
    [string]$App = "",
    [string]$Stt = "gemini:gemini-3.5-flash-lite",
    [string]$Language = "auto",
    [int]$MaxTurns = 4
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$Py = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$EnvFile = Join-Path $RepoRoot ".env"

if (Test-Path $EnvFile) {
    Get-Content $EnvFile | ForEach-Object {
        $line = $_.Trim()
        if ($line -and -not $line.StartsWith("#") -and $line -match '^([A-Za-z_][A-Za-z0-9_]*)=(.*)$') {
            $k = $Matches[1].Trim()
            $v = $Matches[2].Trim().Trim('"').Trim("'")
            if ($v) {
                Set-Item -Path "Env:$k" -Value $v
            }
        }
    }
}

if (-not $env:OPENROUTER_API_KEY) {
    Write-Host "OPENROUTER_API_KEY is empty." -ForegroundColor Yellow
    Write-Host "1. Get a free API key at: https://openrouter.ai/keys"
    Write-Host "2. Paste it into $EnvFile as: OPENROUTER_API_KEY=sk-or-..."
    exit 1
}

$env:FREEFALL_DECIDER = "local"
$env:FREEFALL_STT = "off"

switch ($Mode) {
    "doctor" {
        $env:FREEFALL_PROVIDER = $Model
        & $Py -m freefall.cli doctor --ping --ping-spec $Model
    }
    "ui" {
        $UiExe = "C:\ft\debug\freefall-ui.exe"
        $CliExe = "C:\ft\debug\freefall-windows.exe"
        $UiArgs = @()
        if ($PSBoundParameters.ContainsKey("Model")) { $UiArgs += @("--provider", $Model) }
        if ($PSBoundParameters.ContainsKey("Stt")) { $UiArgs += @("--stt", $Stt) }
        if ($PSBoundParameters.ContainsKey("Language")) { $UiArgs += @("--stt-language", $Language) }
        if (Test-Path $UiExe) {
            Start-Process -FilePath $UiExe -ArgumentList $UiArgs
        } elseif (Test-Path $CliExe) {
            Start-Process -FilePath $CliExe -ArgumentList (@("--ui") + $UiArgs) -WindowStyle Hidden
        } else {
            throw "Windows UI client not found at $UiExe or $CliExe"
        }
    }
    "dry-run" {
        & $Py -m freefall.cli run --provider $Model --decider local --stt off --dry-run --no-tap --max-turns $MaxTurns --text $Task
    }
    "live" {
        & $Py -m freefall.cli run --provider $Model --decider local --stt off --live --text $Task
    }
    "voice-dry" {
        & $Py -m freefall.cli run --provider $Model --decider local --stt $Stt --stt-language $Language --voice --dry-run --no-tap --max-turns $MaxTurns
    }
    "voice-live" {
        & $Py -m freefall.cli run --provider $Model --decider local --stt $Stt --stt-language $Language --voice --live
    }
    "background" {
        if (-not $App) { throw "Provide -App (e.g. chrome or notepad) for background mode." }
        $Exe = "C:\ft\debug\freefall-windows.exe"
        if (!(Test-Path $Exe)) { throw "Windows client not found at $Exe" }
        $srv = Start-Process -FilePath $Py -ArgumentList @(
            "-m", "freefall.cli", "serve",
            "--provider", $Model, "--decider", "local", "--stt", "off",
            "--host", "127.0.0.1", "--port", "18767"
        ) -PassThru -WindowStyle Hidden
        try {
            $ready = $false
            for ($i = 0; $i -lt 40; $i++) {
                try {
                    $tcp = New-Object System.Net.Sockets.TcpClient("127.0.0.1", 18767)
                    $tcp.Close(); $ready = $true; break
                } catch { Start-Sleep -Milliseconds 150 }
            }
            if (-not $ready) { throw "Freefall server failed to start on 127.0.0.1:18767" }
            & $Exe --brain "ws://127.0.0.1:18767/v1/session" --mode background --private $App --text $Task
        } finally {
            if ($srv -and !$srv.HasExited) { Stop-Process -Id $srv.Id -Force }
        }
    }
}
