<#
.SYNOPSIS
Launch Freefall on Windows in hardened local-only mode for Dark Shadow MCP or background automation.
#>
param(
    [ValidateSet("mcp-stdio", "mcp-http", "windows-dry-run", "windows-background")]
    [string]$Mode = "mcp-stdio",
    [string]$App = "",
    [string]$Task = "",
    [string]$Provider = "",
    [int]$Port = 8766
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$Py = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$Config = Join-Path $RepoRoot "hardened-desktop.toml"

if (!(Test-Path $Py)) {
    throw "Python venv not found at $Py. Run uv pip install first."
}

$env:FREEFALL_LOCAL_ONLY = "1"
if ($Provider) {
    $env:FREEFALL_PROVIDER = $Provider
}
$env:FREEFALL_DECIDER = "local"
$env:FREEFALL_STT = "off"

switch ($Mode) {
    "mcp-stdio" {
        & $Py -m freefall.cli mcp --config $Config
    }
    "mcp-http" {
        if (-not $env:FREEFALL_MCP_TOKEN -or $env:FREEFALL_MCP_TOKEN.Length -lt 32) {
            $bytes = New-Object byte[] 24
            [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
            $env:FREEFALL_MCP_TOKEN = [Convert]::ToBase64String($bytes) -replace '[+/=]', 'x'
            Write-Host "Generated session FREEFALL_MCP_TOKEN (keep secret): $($env:FREEFALL_MCP_TOKEN)"
        }
        & $Py -m freefall.cli mcp --config $Config --http "127.0.0.1:$Port"
    }
    "windows-dry-run" {
        if (-not $Task) { throw "Provide -Task for windows-dry-run mode." }
        $Exe = "C:\ft\debug\freefall-windows.exe"
        if (!(Test-Path $Exe)) {
            $env:CARGO_TARGET_DIR = "C:\ft"
            cargo build --locked --manifest-path (Join-Path $RepoRoot "clients\Cargo.toml") -p freefall-windows
        }
        $argsList = @("--mode", "dry-run", "--text", $Task)
        if ($App) { $argsList += @("--private", $App) }
        & $Exe @argsList
    }
    "windows-background" {
        if (-not $App -or -not $Task) { throw "Provide both -App (e.g. notepad) and -Task for windows-background mode." }
        $Exe = "C:\ft\debug\freefall-windows.exe"
        if (!(Test-Path $Exe)) {
            $env:CARGO_TARGET_DIR = "C:\ft"
            cargo build --locked --manifest-path (Join-Path $RepoRoot "clients\Cargo.toml") -p freefall-windows
        }
        & $Exe --mode background --private $App --text $Task
    }
}
