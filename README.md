# Cosmic Desktop

**A calm, lightweight autonomous Windows AI desktop operator** — built with **Rust + WebView2 + Python**.

> Based on open-source [Freefall](https://github.com/walidboulanouar/freefall) (MIT License), redesigned and upgraded for Windows with a soft eye-friendly **Frost** studio UI, floating **58×58 Cosmic Orb**, **Refined Cosmic Comet Tail** cursor, bundled studio voice clips, and a 1-click installer.

---

## Download & Install (Windows)

Grab the latest release from **[Releases → v0.4.0](https://github.com/darkshadow585/cosmic-desktop/releases/latest)**:

| File | Purpose |
| --- | --- |
| `Cosmic-Setup-0.4.0.exe` | 1-click installer (`9.79 MB`) — installs Cosmic, shortcuts & Python 3.13 deps |
| `Cosmic-Setup-0.4.0.exe.sha256` | SHA-256 checksum to verify download integrity |
| `freefall-update.json` + `.sig` | Ed25519-signed auto-update manifest |

### Quick 3-Step Setup
1. Download `Cosmic-Setup-0.4.0.exe` from the [latest release](https://github.com/darkshadow585/cosmic-desktop/releases/latest).
2. *(Optional)* Verify SHA-256 in PowerShell:
   ```powershell
   Get-FileHash .\Cosmic-Setup-0.4.0.exe -Algorithm SHA256
   ```
   Compare the output against `Cosmic-Setup-0.4.0.exe.sha256`.
3. Run `Cosmic-Setup-0.4.0.exe` *(on early unsigned builds, Windows SmartScreen may show **More info → Run anyway**)*.
4. On first launch: watch the 15-second intro → paste your **Gemini API key** ([Google AI Studio](https://aistudio.google.com/apikey)) → complete quick voice onboarding.

---

## What's Included
- **460-Dot Cosmic Preloader** — sapphire-to-champagne-gold particles converging into a 3D sphere on launch
- **Soft Frost Default Theme** — calm slate-mist daylight UI engineered for low eye strain (plus dark themes)
- **58×58 Pure Circular Floating Orb** — tap to start/stop Cosmic live voice (or stop active task), double-click to open Studio, drag anywhere
- **Refined Cosmic Comet Tail Cursor** — smooth 4-layer Catmull-Rom champagne-gold → sapphire ribbon & concentric click rings during live screen automation
- **18 Bundled Studio Voice Clips** — instant natural voice greetings during first-run setup
- **1-Click Installer Bootstrap** — automatically sets up Python 3.13 embed + required packages on a fresh Windows PC
- **Ed25519 Auto-Update Verification** — public key (`cosmic-2026-12`) shipped in `src/freefall/update_keys.json`

## Quick Controls
- **Single Tap Orb** — Start / Stop Cosmic live voice (or stop running task)
- **Double-Click Orb** — Open full Cosmic Studio window
- **Drag Orb** — Move freely anywhere on screen
- **`Alt+Space`** — Toggle instant Spotlight command bar
- **`□` / Double-click top bar** — Maximize / Restore window
- **`Esc` twice** — Emergency stop active automation

## System Requirements
- Windows 11 (or Windows 10 x64 with Microsoft Edge WebView2 Runtime)
- 4 GB+ RAM, dual-core CPU+ (optimized for Intel i5 without GPU)
- Internet access for first-time installer bootstrap & AI API calls
- 1 API key: **Gemini** (`AIza...`, recommended for live voice + vision) — OpenAI / OpenRouter (`sk-...`) also auto-detected

## Privacy & Local Storage
Cosmic contains **zero developer keys, history, or personal data** in the release installer. Everything stays strictly on your PC with user-only ACL permissions:
- `%LOCALAPPDATA%\Freefall\` — UI preferences & run logs
- `%USERPROFILE%\.freefall\` — personal profile & skill memory

## Building From Source
```powershell
$env:CARGO_TARGET_DIR = "C:\ft"
Set-Location clients\windows\packaging
.\build-setup-exe.ps1
```

## Code Signing & License
See [`clients/windows/packaging/CODE_SIGNING.md`](clients/windows/packaging/CODE_SIGNING.md) for Authenticode signing (`sign-windows.ps1`) and Ed25519 manifest signing (`sign-update-manifest.py`).

Licensed under the [MIT License](LICENSE).
