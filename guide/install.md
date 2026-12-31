---
description: "Install NetSpeedTray from the Microsoft Store, WinGet or GitHub, use the portable build, update it, or uninstall it."
---

# Install

NetSpeedTray is free and comes four ways. They all install the same signed app.

!!! warning "Official downloads only: GitHub Releases, Microsoft Store, WinGet"
    Anything else using the name isn't NetSpeedTray. It's free, has no paid version, and never asks you
    to run a script or turn off your antivirus. [Is my copy real?](is-my-copy-real.md)

## Microsoft Store

The easiest: get it from the [**Microsoft Store**](https://apps.microsoft.com/detail/XP9MHWQZJPLQM8).
One click, and the app keeps itself up to date like the other installs. Store apps with similar names aren't this project.

## WinGet

```powershell
winget install --id erez-c137.NetSpeedTray
```

To update later: `winget upgrade erez-c137.NetSpeedTray`. WinGet runs the same signed Setup, so it asks
for admin rights.

## Setup or Portable

Download from the [latest release](https://github.com/erez-c137/NetSpeedTray/releases/latest):

- **Setup.exe** installs it for you, for every user of the PC (in `C:\Program Files\NetSpeedTray` by
  default). It needs admin rights once, to install.
- **Portable.zip** runs from any folder, without installing and without admin rights. It updates itself
  in place. Settings and history still live in `%APPDATA%\NetSpeedTray\`, the same as an installed copy.

Each release also has a `checksums.txt` with the SHA-256 of every file, if you like to check.

## Requirements

- **Windows 11 or 10, 64-bit.** Windows 11 is the main target; Windows 10 is best-effort. Windows 7 and 8
  aren't supported. On Windows 11 on ARM, the x64 build runs under Windows' own emulation.
- **No admin rights** to run the widget.
- CPU and GPU **temperatures** work out of the box on many PCs. Some need an optional helper - see
  [Hardware & temperatures](hardware.md).

## Signing and SmartScreen

The Setup, the portable `NetSpeedTray.exe` and the installed app are all signed by the
[SignPath Foundation](https://signpath.org/), so Windows shows a verified publisher instead of an
"unknown publisher" warning, and a clean install runs with Smart App Control on. If SmartScreen or Smart
App Control blocks it, you probably grabbed an unsigned dev build - get the official one from the
[releases page](https://github.com/erez-c137/NetSpeedTray/releases/latest).

### Code signing policy

Free code signing provided by [SignPath.io](https://signpath.io/), certificate by
[SignPath Foundation](https://signpath.org/). Every release is signed with a verifiable chain showing it hasn't been
tampered with since it left the build server.

- **Committer, reviewer and approver:** [@erez-c137](https://github.com/erez-c137). I review every outside
  pull request before it's merged, and approve every signing request by hand.
- **Privacy:** see the [privacy page](privacy.md).

## Updates

NetSpeedTray checks GitHub for a new release at most once a day: shortly after it starts, and while it
runs it looks every 3 hours (and after your PC wakes) whether a check is due. When there is one, a small notice appears by the widget; it waits
while you're in a fullscreen app, away from the PC or the screen is locked. **Check for updates** in the
right-click menu checks right away (if you've hidden it, turn it back on in **Settings → General**).

Every download is checked before anything runs: its Windows signature, its publisher, and the release's
published checksums. The portable build checks every file it installs against a list signed into the
new exe. If any check fails, nothing is installed and the release page opens instead. **Not Now** holds
that version back for 3 days; a newer release is still offered.

To stop the automatic checks, turn off **Settings → General → Check for updates automatically**.

### Get beta versions

Betas are only offered if you turn on **Settings → General → Get beta versions** (off by default). They
get new features first, and they can have bugs. A final release still outranks its own betas, so you
move on to it when it's out. Turning the switch off never downgrades you: you keep your beta until a
newer stable release is out. WinGet and the Store never offer betas.

IT can turn update checks or beta versions off across many PCs - see [Deploying](deploying.md).

## Uninstall

- **Installed with Setup, WinGet or the Store:** **Settings → Apps → Installed apps → NetSpeedTray →
  Uninstall**. The uninstaller asks whether to delete your settings and history too.
- **Portable:** turn off **Start with Windows** in Settings, exit NetSpeedTray, and delete the folder.

Your settings and history live in `%APPDATA%\NetSpeedTray\`. Delete that folder to remove them.
