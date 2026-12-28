# Windows Code Signing & Signed Auto-Update Guide

Freefall Desktop uses two independent layers of trust on Windows:

1. **Ed25519 Signed Update Manifest (`freefall-update.json` + `.sig`)** — verified by `src/freefall/update.py` against the public keys in `src/freefall/update_keys.json`, plus hard streaming size cap and SHA-256 verification.
2. **Windows Authenticode PE Signing (`sign-windows.ps1`)** — embeds an X.509 SHA-256 signature inside `FreefallDesktop.exe`, `freefall-windows.exe`, and `FreefallDesktop-Setup-<version>.exe` (and writes `.sha256` sidecars).

## 1. Local Developer Self-Signed Certificate

Creates or reuses a 3072-bit RSA SHA-256 code-signing certificate in `Cert:\CurrentUser\My` (`CN=Freefall Desktop Local Dev`):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File clients\windows\packaging\build-setup-exe.ps1 `
  -SkipCargoBuild -SignDevSelfSigned -InstallNow -CopyInstallerToDesktop
```

> **Note:** A self-signed dev certificate proves the binary has not been modified after build and exercises the full Authenticode pipeline, but Windows SmartScreen shows `UnknownError` / untrusted publisher on other PCs until the certificate comes from a public CA (OV/EV) or is explicitly trusted in Local Machine / Current User Trusted Root.

## 2. Production Signing (OV / EV Certificate)

### Option A — PFX File (CI / GitHub Actions Secret)
Set environment variables (never commit `.pfx` or passwords):
- `FREEFALL_SIGN_PFX` — path to `.pfx` file
- `FREEFALL_SIGN_PASSWORD` — PFX password

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File clients\windows\packaging\build-setup-exe.ps1 `
  -SignPfx $env:FREEFALL_SIGN_PFX -SignPassword $env:FREEFALL_SIGN_PASSWORD -CopyInstallerToDesktop
```

### Option B — Hardware Token / Windows Cert Store Thumbprint (EV)
```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File clients\windows\packaging\build-setup-exe.ps1 `
  -SignThumbprint "<40-HEX-THUMBPRINT>" -CopyInstallerToDesktop
```

## 3. Verifying Any Installer Locally

```powershell
Get-AuthenticodeSignature C:\path\to\FreefallDesktop-Setup-0.4.0.exe | Format-List Status, SignatureType, SignerCertificate
Get-Content C:\path\to\FreefallDesktop-Setup-0.4.0.exe.sha256
```

## 4. Publishing a Verified Auto-Update Release

1. Build and sign `FreefallDesktop-Setup-<X.Y.Z>.exe`.
2. Record its exact byte size, lowercase SHA-256, and signer `CN=...` publisher in `freefall-update.json` under `assets["windows-x64"]`.
3. Sign `freefall-update.json` offline with your Ed25519 release key to produce `freefall-update.json.sig`.
4. Upload the installer, `freefall-update.json`, and `freefall-update.json.sig` to the GitHub release `v<X.Y.Z>`.
5. Freefall Desktop's background updater checks every 6 hours (or on click in **Settings → Startup & Updates**), verifies Ed25519 + SHA-256 + Authenticode publisher match, and stages the installer safely in `%LOCALAPPDATA%\Freefall\updates\`.
