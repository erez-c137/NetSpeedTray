---
description: "NetSpeedTray has no telemetry: what stays on your PC, and the only network connections the app makes."
---

# Privacy

**NetSpeedTray doesn't collect, store or send any personal data or network traffic content.** No
analytics, no telemetry, no ads, no crash reporting. The full policy is
[privacy.md](https://github.com/erez-c137/NetSpeedTray/blob/main/privacy.md) on GitHub; here's the short
version.

## What it connects to

That's the whole list:

- **GitHub**, about once a day, to check for updates (you can turn it off). It adds nothing but its own
  version number to the request.
- **Your own router**, for the latency check (you can turn it off). Normally that never leaves your LAN.
- **A public host** (1.1.1.1 unless you pick another) - only if you turn on **Also check your internet**.
- **LibreHardwareMonitor** on `127.0.0.1`, if you run it.

The per-connection details are in
[DEPLOYING.md](https://github.com/erez-c137/NetSpeedTray/blob/main/DEPLOYING.md#network-activity).

## What stays on your PC

- **Speeds** are measured as volume (bytes per second) - it never looks at what's in your traffic.
- **Settings** in `NetSpeedTray_Config.json` and **history** in `speed_history.db`, both in
  `%APPDATA%\NetSpeedTray\`. Never sent. You can back up or delete the history from Settings.
- **Per-app connections** in the Monitor are computed live only - never written to disk, never stored in
  the history, never in a support bundle.
- **Wi-Fi band and name** are read locally for display, never stored or sent, and don't need Location
  access.
- **Hardware history** is recorded only for the figures you choose to monitor.
- **Drop notifications** are built from checks it already runs; nothing is sent to show them.

## Logs and support bundles

Logs are scrubbed of paths, IP addresses (IPv6 too), MAC addresses, hostnames and adapter IDs. Network
adapter names are replaced with stable pseudonyms, so repeated log lines still correlate for debugging
without carrying the names you gave your adapters.

A **support bundle** (Settings → **Export support bundle**) is a zip you can *choose* to attach to a bug
report: logs, your settings and basic system info, redacted, with a `MANIFEST.txt` of exactly what's
inside. Nothing is uploaded automatically.

## Open source

NetSpeedTray is open source under the GPLv3, so you can check every claim here against the
[code](https://github.com/erez-c137/NetSpeedTray). And it stays free: GPLv3 means that even if I lose
interest or get hit by a bus, the code can't be bought, closed or paywalled out from under you - anyone
can fork it.
