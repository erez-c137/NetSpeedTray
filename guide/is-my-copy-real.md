---
description: "Where to download NetSpeedTray safely, how to check its digital signature and checksums, and how to report a fake copy."
---

# Is my copy real?

## Where NetSpeedTray comes from

NetSpeedTray is only published in three places:

- **GitHub Releases:** [github.com/erez-c137/NetSpeedTray/releases](https://github.com/erez-c137/NetSpeedTray/releases)
- **Microsoft Store:** [apps.microsoft.com/detail/XP9MHWQZJPLQM8](https://apps.microsoft.com/detail/XP9MHWQZJPLQM8)
- **WinGet:** `winget install --id erez-c137.NetSpeedTray`

Anything else using the name - another GitHub account, a GitHub Pages site other than
erez-c137.github.io/NetSpeedTray, a download site with its own
installer, a "pro" or "premium" version - isn't from me. NetSpeedTray is free, has no paid version, and
never asks you to run a script or turn off your antivirus to install it.

## Check the signature

The installer (`Setup.exe`) and `NetSpeedTray.exe` - installed, or inside the portable zip - are signed by
the **SignPath Foundation**. The uninstaller and the bundled third-party libraries aren't. A `.zip` can't
carry a signature at all, so check the zip against `checksums.txt` (below).

1. Right-click the file → **Properties** → **Digital Signatures**. The signer should be **SignPath
   Foundation**, and the signature should be valid.
2. Or in PowerShell:

    ```powershell
    Get-AuthenticodeSignature .\NetSpeedTray-*-Setup.exe | Format-List Status, SignerCertificate
    ```

    `Status` should be `Valid`, and the certificate's subject should start with `CN=SignPath Foundation`.

## Check the checksum

Each GitHub release also has a `checksums.txt` with the SHA-256 of every file. Compare it with:

```powershell
Get-FileHash .\NetSpeedTray-2.2.3-x64-Setup.exe -Algorithm SHA256
```

## Updates check themselves

The in-app updater does all of this on its own - the signature, the publisher and the release's checksums -
before it installs anything. If a check fails, nothing is installed and the release page opens instead.

## Found a fake copy?

Please [open an issue](https://github.com/erez-c137/NetSpeedTray/issues), or report it to GitHub (the
**Report repository** link at the bottom of the repository's About sidebar).

A security problem in NetSpeedTray itself goes through
[private vulnerability reporting](https://github.com/erez-c137/NetSpeedTray/security/advisories/new), not
a public issue.
