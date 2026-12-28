<#
.SYNOPSIS
  Authenticode code-signing pipeline for Freefall Desktop Windows executables and installers.
  Supports:
    - Production PFX certificate (`-PfxPath` + `-PfxPassword` or env vars `FREEFALL_SIGN_PFX` / `FREEFALL_SIGN_PASSWORD`)
    - Windows Certificate Store thumbprint (`-CertThumbprint` or `FREEFALL_SIGN_THUMBPRINT`, ideal for EV USB/HSM certs)
    - Local developer self-signed certificate (`-CreateSelfSignedDevCert`) for testing Authenticode verification locally
  Uses `signtool.exe` when available (Windows SDK), or falls back cleanly to built-in PowerShell `Set-AuthenticodeSignature`.
  Always writes a lowercase `.sha256` sidecar checksum file beside each signed binary.
#>
param(
  [Parameter(Mandatory = $true)]
  [string[]] $Files,
  [string] $PfxPath = $env:FREEFALL_SIGN_PFX,
  [string] $PfxPassword = $env:FREEFALL_SIGN_PASSWORD,
  [string] $CertThumbprint = $env:FREEFALL_SIGN_THUMBPRINT,
  [switch] $CreateSelfSignedDevCert,
  [string] $DevCertSubject = "CN=Freefall Desktop Local Dev",
  [string] $TimestampServer = "http://timestamp.digicert.com",
  [string] $ExportPublicCerPath = ""
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

function Find-SignTool {
  $cmd = Get-Command signtool.exe -ErrorAction SilentlyContinue
  if ($cmd) { return $cmd.Source }
  $kitRoot = "C:\Program Files (x86)\Windows Kits\10\bin"
  if (Test-Path -LiteralPath $kitRoot) {
    $found = Get-ChildItem -LiteralPath $kitRoot -Recurse -Filter signtool.exe -ErrorAction SilentlyContinue |
      Where-Object { $_.FullName -match '\\x64\\' } |
      Sort-Object FullName -Descending |
      Select-Object -First 1
    if ($found) { return $found.FullName }
  }
  return $null
}

$CertObj = $null
$SignMode = ""

if (-not [string]::IsNullOrWhiteSpace($PfxPath)) {
  if (-not (Test-Path -LiteralPath $PfxPath)) { throw "PFX certificate not found: $PfxPath" }
  $SignMode = "pfx"
  if ([string]::IsNullOrEmpty($PfxPassword)) {
    $CertObj = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2($PfxPath)
  } else {
    $sec = ConvertTo-SecureString -String $PfxPassword -AsPlainText -Force
    $CertObj = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2($PfxPath, $sec)
  }
} elseif (-not [string]::IsNullOrWhiteSpace($CertThumbprint)) {
  $tp = ($CertThumbprint -replace '\s+', '').ToUpperInvariant()
  $SignMode = "store"
  $CertObj = Get-Item -LiteralPath "Cert:\CurrentUser\My\$tp" -ErrorAction SilentlyContinue
  if (-not $CertObj) {
    $CertObj = Get-Item -LiteralPath "Cert:\LocalMachine\My\$tp" -ErrorAction SilentlyContinue
  }
  if (-not $CertObj) { throw "Certificate thumbprint not found in CurrentUser/LocalMachine My store: $tp" }
} elseif ($CreateSelfSignedDevCert) {
  $SignMode = "dev-self-signed"
  $CertObj = Get-ChildItem -LiteralPath Cert:\CurrentUser\My -CodeSigningCert -ErrorAction SilentlyContinue |
    Where-Object { $_.Subject -eq $DevCertSubject -and $_.NotAfter -gt (Get-Date).AddDays(7) } |
    Sort-Object NotAfter -Descending |
    Select-Object -First 1
  if (-not $CertObj) {
    $CertObj = New-SelfSignedCertificate `
      -Type CodeSigningCert `
      -Subject $DevCertSubject `
      -KeyAlgorithm RSA `
      -KeyLength 3072 `
      -HashAlgorithm SHA256 `
      -CertStoreLocation "Cert:\CurrentUser\My" `
      -NotAfter (Get-Date).AddYears(2)
  }
  if (-not [string]::IsNullOrWhiteSpace($ExportPublicCerPath)) {
    Export-Certificate -Cert $CertObj -FilePath $ExportPublicCerPath -Force | Out-Null
    Write-Host "EXPORTED_DEV_CER=$ExportPublicCerPath"
  }
} else {
  throw "Provide -PfxPath, -CertThumbprint, or -CreateSelfSignedDevCert."
}

$SignTool = Find-SignTool
Write-Host "SIGN_MODE=$SignMode SIGNTOOL=$(if ($SignTool) { $SignTool } else { 'Set-AuthenticodeSignature' }) CERT_TP=$($CertObj.Thumbprint)"

foreach ($f in $Files) {
  $resolved = (Resolve-Path -LiteralPath $f).Path
  $signed = $false
  if ($SignTool) {
    $stArgs = @("sign", "/fd", "SHA256")
    if ($SignMode -eq "pfx") {
      $stArgs += @("/f", $PfxPath)
      if (-not [string]::IsNullOrEmpty($PfxPassword)) { $stArgs += @("/p", $PfxPassword) }
    } else {
      $stArgs += @("/sha1", $CertObj.Thumbprint)
    }
    if (-not [string]::IsNullOrWhiteSpace($TimestampServer)) {
      $stArgs += @("/tr", $TimestampServer, "/td", "SHA256")
    }
    $stArgs += $resolved
    & $SignTool @stArgs | Out-Null
    if ($LASTEXITCODE -eq 0) {
      $signed = $true
    } elseif (-not [string]::IsNullOrWhiteSpace($TimestampServer)) {
      # Retry without timestamp server when building offline
      $offlineArgs = @("sign", "/fd", "SHA256")
      if ($SignMode -eq "pfx") {
        $offlineArgs += @("/f", $PfxPath)
        if (-not [string]::IsNullOrEmpty($PfxPassword)) { $offlineArgs += @("/p", $PfxPassword) }
      } else {
        $offlineArgs += @("/sha1", $CertObj.Thumbprint)
      }
      $offlineArgs += $resolved
      & $SignTool @offlineArgs | Out-Null
      if ($LASTEXITCODE -eq 0) { $signed = $true }
    }
  }
  if (-not $signed) {
    $res = $null
    if (-not [string]::IsNullOrWhiteSpace($TimestampServer)) {
      try {
        $res = Set-AuthenticodeSignature -FilePath $resolved -Certificate $CertObj -HashAlgorithm SHA256 -TimestampServer $TimestampServer -ErrorAction Stop
      } catch {
        $res = $null
      }
    }
    if ($null -eq $res -or $res.Status -eq "UnknownError") {
      $res = Set-AuthenticodeSignature -FilePath $resolved -Certificate $CertObj -HashAlgorithm SHA256 -ErrorAction Stop
    }
  }

  $sig = Get-AuthenticodeSignature -LiteralPath $resolved
  if ($null -eq $sig.SignerCertificate) {
    throw "Authenticode signature missing on $resolved (status=$($sig.Status))"
  }
  $hash = (Get-FileHash -LiteralPath $resolved -Algorithm SHA256).Hash.ToLowerInvariant()
  $leaf = Split-Path -Leaf $resolved
  [IO.File]::WriteAllText("$resolved.sha256", "$hash  $leaf`n", [Text.UTF8Encoding]::new($false))
  Write-Host "SIGNED_FILE=$resolved SIG_TYPE=$($sig.SignatureType) STATUS=$($sig.Status) THUMBPRINT=$($sig.SignerCertificate.Thumbprint) SUBJECT=$($sig.SignerCertificate.Subject)"
}
