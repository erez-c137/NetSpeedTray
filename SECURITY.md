# Security

## Where to get NetSpeedTray

NetSpeedTray is only published in three places:

- **GitHub Releases** of this repository: https://github.com/erez-c137/NetSpeedTray/releases
- **Microsoft Store:** https://apps.microsoft.com/detail/XP9MHWQZJPLQM8
- **WinGet:** `winget install --id erez-c137.NetSpeedTray`

Anything else using the name - another GitHub account, a GitHub Pages site other than
erez-c137.github.io/NetSpeedTray, a download site with its own
installer, a "pro" or "premium" version - isn't from me. NetSpeedTray is free, has no paid version, and never
asks you to run a script or turn off your antivirus to install it.

If you find a copy pretending to be NetSpeedTray, please [open an issue](https://github.com/erez-c137/NetSpeedTray/issues)
or report it to GitHub (the "..." menu on the repository → Report repository).

## Check that your copy is real

The installer (`Setup.exe`) and `NetSpeedTray.exe` - installed, or inside the portable zip - are signed by
the **SignPath Foundation**. The uninstaller and the bundled third-party libraries aren't. A `.zip` can't
carry a signature at all, so check the zip against `checksums.txt` (below). To check a file:

1. Right-click it → **Properties** → **Digital Signatures**. The signer should be **SignPath Foundation** and
   the signature should be valid.
2. Or in PowerShell:

   ```powershell
   Get-AuthenticodeSignature .\NetSpeedTray-*-Setup.exe | Format-List Status, SignerCertificate
   ```

   `Status` should be `Valid` and the certificate's subject should start with `CN=SignPath Foundation`.

3. Each GitHub release also has a `checksums.txt`. Compare it with `Get-FileHash .\<file> -Algorithm SHA256`.

The in-app updater does all of this on its own before it installs anything.

## Reporting a vulnerability

Please report security problems privately through
[GitHub's private vulnerability reporting](https://github.com/erez-c137/NetSpeedTray/security/advisories/new),
not in a public issue. I'll reply as soon as I can and credit you in the fix unless you'd rather I didn't.
