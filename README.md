<h1 align="center">Cosmic Desktop</h1>

<p align="center">
  <b>Calm, lightweight autonomous Windows AI desktop operator</b> — built with <b>Rust + WebView2 + Python</b>.
</p>

<p align="center">
  <a href="https://github.com/darkshadow585/cosmic-desktop/releases/latest"><img src="https://img.shields.io/badge/Download-Cosmic%20v0.4.0%20(.exe)-0e3e8a?style=for-the-badge&logo=windows" alt="Download Cosmic v0.4.0"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-4f46e5?style=for-the-badge" alt="MIT License"></a>
</p>

<p align="center">
  <img src="assets/cosmic/cosmic-launch-demo.gif" alt="Cosmic Desktop Launch Film Preview" width="560" />
  <br>
  <sub>First-run launch intro · <a href="clients/windows/assets/cosmic_launch.mp4">Watch full 1080p MP4 demo</a></sub>
</p>

> Based on open-source [Freefall](https://github.com/walidboulanouar/freefall) (MIT License), redesigned for Windows with multiple curated themes (**Soft Frost**, **Cosmic**, **Aurora**, **Ocean**, **Sunset**), a refined **Cosmic Comet Tail** cursor, bundled studio voice clips, and a classic **VS Code-style Setup Wizard**.

---

## Screenshots

<table>
  <tr>
    <td align="center" width="50%">
      <img src="assets/cosmic/cosmic-home-frost.png" alt="Cosmic Home — Soft Frost" width="100%" /><br>
      <sub><b>Home — Soft Frost</b> (calm slate-mist daylight UI)</sub>
    </td>
    <td align="center" width="50%">
      <img src="assets/cosmic/cosmic-home-cosmic.png" alt="Cosmic Home — Cosmic Dark" width="100%" /><br>
      <sub><b>Home — Cosmic Dark</b> (deep obsidian dot orb)</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="assets/cosmic/cosmic-home-ocean.png" alt="Cosmic Home — Ocean" width="100%" /><br>
      <sub><b>Home — Ocean</b> (deep marine glass)</sub>
    </td>
    <td align="center" width="50%">
      <img src="assets/cosmic/cosmic-home-sunset.png" alt="Cosmic Home — Sunset" width="100%" /><br>
      <sub><b>Home — Sunset</b> (muted plum twilight)</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="assets/cosmic/cosmic-preloader-dots.png" alt="460-Dot Cosmic Preloader" width="100%" /><br>
      <sub><b>460-Dot Cosmic Preloader</b> (assembles on launch)</sub>
    </td>
    <td align="center" width="50%">
      <img src="assets/cosmic/cosmic-unlock-api.png" alt="Unlock Cosmic API Key Screen" width="100%" /><br>
      <sub><b>API-Key-Only Setup</b> (Gemini <code>AIza...</code> / OpenAI <code>sk-...</code>)</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="assets/cosmic/cosmic-setup-vscode.png" alt="Cosmic Setup Wizard — Installing" width="100%" /><br>
      <sub><b>Windows Setup Wizard</b> (live package log &amp; green progress bar)</sub>
    </td>
    <td align="center" width="50%">
      <img src="assets/cosmic/cosmic-setup-finish.png" alt="Cosmic Setup Wizard — Complete" width="100%" /><br>
      <sub><b>Setup Complete</b> (License → Location → Tasks → Install → Launch)</sub>
    </td>
  </tr>
</table>

---

## Download & Install (Windows)

Grab the latest release from **[Releases → v0.4.0](https://github.com/darkshadow585/cosmic-desktop/releases/latest)**:

| File | Purpose |
| --- | --- |
| `Cosmic-Setup-0.4.0.exe` | VS Code-style Windows Setup Wizard (`9.8 MB`) — installs Cosmic, shortcuts & Python 3.13 deps |
| `Cosmic-Setup-0.4.0.exe.sha256` | SHA-256 checksum to verify download integrity |
| `freefall-update.json` + `.sig` | Ed25519-signed auto-update manifest |

### Quick 3-Step Setup
1. Download `Cosmic-Setup-0.4.0.exe` from the [latest release](https://github.com/darkshadow585/cosmic-desktop/releases/latest).
   - *If Microsoft Edge says `"isn't commonly downloaded"` on early unsigned builds:* hover the download → click **`⋯` (More actions)** → **`Keep`** → **`Show more`** → **`Keep anyway`**.
2. *(Optional)* Verify integrity in PowerShell:
   ```powershell
   Get-FileHash .\Cosmic-Setup-0.4.0.exe -Algorithm SHA256
   ```
   Match the output against `Cosmic-Setup-0.4.0.exe.sha256`.
3. Run `Cosmic-Setup-0.4.0.exe` *(if SmartScreen appears, click **More info → Run anyway**)*, step through **License → Folder → Tasks → Install → Finish**, then paste your **Gemini API key** ([Google AI Studio](https://aistudio.google.com/apikey)).

---

## Quick Controls
- **Single Tap Floating Orb** — Start / Stop Cosmic live voice (or stop active task)
- **Double-Click Orb** — Open full Cosmic Studio window
- **Drag Orb** — Move freely anywhere on screen
- **`Alt+Space`** — Toggle instant Spotlight command bar
- **`□` / Double-click top bar** — Maximize / Restore full screen
- **`Esc` twice** — Emergency stop active automation

## System Requirements
- Windows 11 (or Windows 10 x64 with Microsoft Edge WebView2 Runtime)
- 4 GB+ RAM, dual-core CPU+ (optimized for Intel i5 without GPU)
- Internet access for first-time installer bootstrap & AI API calls
- 1 API key: **Gemini** (`AIza...`, recommended for live voice + vision) — OpenAI / OpenRouter (`sk-...`) also auto-detected

## Privacy & Local Storage
Release installers contain **zero developer keys, history, or personal data**. Everything stays strictly local with user-only ACL permissions:
- `%LOCALAPPDATA%\Freefall\` — UI preferences & run logs
- `%USERPROFILE%\.freefall\` — personal profile & skill memory

## Code Signing Policy
Free code signing provided by [SignPath.io](https://about.signpath.io/), certificate by [SignPath Foundation](https://signpath.org/) *(application pending — current v0.4.0 is verified via SHA-256 + Ed25519 manifest key `cosmic-2026-12`)*.

- **Committers & Reviewers:** [`@darkshadow585`](https://github.com/darkshadow585)
- **Approvers:** [`@darkshadow585`](https://github.com/darkshadow585)
- **Privacy Policy:** Cosmic sends requests only to the AI provider endpoint configured by the user's own API key; zero telemetry is collected by this project.

## Building From Source
```powershell
$env:CARGO_TARGET_DIR = "C:\ft"
Set-Location clients\windows\packaging
.\build-setup-exe.ps1
```

Licensed under the [MIT License](LICENSE).
