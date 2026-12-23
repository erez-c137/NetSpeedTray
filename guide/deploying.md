---
description: "Deploy NetSpeedTray to many PCs: silent install and uninstall, Group Policy settings, and every network connection the app makes."
---

# Deploying

For admins and power users installing NetSpeedTray on more than one PC. The full reference is
[DEPLOYING.md](https://github.com/erez-c137/NetSpeedTray/blob/main/DEPLOYING.md) on GitHub; this is the
short version.

## What you can install

- **Setup.exe** - per-machine, into `C:\Program Files\NetSpeedTray` by default, needs admin. 64-bit only.
- **Portable.zip** - no installer, no admin.
- **WinGet** `erez-c137.NetSpeedTray` and the **Microsoft Store** `XP9MHWQZJPLQM8` - both run the same
  Setup.exe.

There's no per-user install, MSI or MSIX. The program files are shared, but each Windows user gets their
own settings, history and startup entry, and runs their own copy (Remote Desktop sessions included).

## Silent install and uninstall

```
NetSpeedTray-<version>-x64-Setup.exe /VERYSILENT /SUPPRESSMSGBOXES /NORESTART
```

```
"C:\Program Files\NetSpeedTray\unins000.exe" /VERYSILENT /SUPPRESSMSGBOXES
```

A running copy is closed first. A silent uninstall keeps user data; add `/PURGE=true` to delete
`%APPDATA%\NetSpeedTray` for the account running it.

## Policies

Each is a DWORD under `HKLM\SOFTWARE\Policies\NetSpeedTray` (the same value under `HKCU` is honored too).
Any nonzero value turns the feature off; where there's a Settings switch, it shows "Managed by your
organization".

| Value | Turns off |
|---|---|
| `DisableUpdateCheck` | All update checks, manual ones included |
| `DisableBetaUpdates` | Get beta versions |
| `DisableConnectionAlerts` | Drop notifications |
| `DisableTips` | The app's unprompted cards: the first-run tip, "what's new", the one-time support card, the Monitor's "Also check your internet" offer and the temperature setup that opens on its own |

```
reg add "HKLM\SOFTWARE\Policies\NetSpeedTray" /v DisableUpdateCheck /t REG_DWORD /d 1 /f
```

## Everything else in DEPLOYING.md

- Detecting an install, and where settings, history, logs and backups live (and roaming profile sizes)
- The **Start with Windows** registry entry and its exact format
- How updates are checked, offered and verified, and how to pin a version
- [Every network connection the app makes](https://github.com/erez-c137/NetSpeedTray/blob/main/DEPLOYING.md#network-activity)
- The metrics endpoint, LibreHardwareMonitor, signing and rollback
