---
description: "Answers to common NetSpeedTray questions: accuracy, CPU use, admin rights, updates, languages and more."
---

# FAQ

## Will it slow down my PC?

No. It idles at about **40-50 MB** of RAM and near-zero CPU (about 0.1-0.2% at the default 1 s update, a
bit more at 0.5 s), waking only to take its readings, so it's easy on a laptop battery. Opening the
Monitor's Network or Hardware **charts** adds roughly **50-60 MB** until you close the Monitor; the
Overview tab stays light. (40-50 MB is the figure Task Manager shows. The full working set, which counts
shared Windows and Qt libraries, is about 100 MB.)

For longer battery life, pick **Efficient (5s)** or **Power saver (10s)** in Settings → General → Update
interval.

## Why does it show 0.0 when something is downloading?

With the default **Mbps · Gbps** units and one decimal place, anything under 0.05 Mbps (light background
traffic) reads a steady **0.0** instead of jumping between units every second. To see small speeds, pick
**Kbps · Mbps · Gbps** under **Settings → Appearance → Speed units**. The automatic units step up right
away and only step back down after 5 seconds, so they stay calm too. Bytes (MB/s) and binary units (MiB/s)
are in the same list.

## Does it work with a top, side or Small taskbar?

Yes - bottom, top, left or right, and the Small (32 px) taskbar, and it follows when you move or resize
the taskbar. On a side taskbar it switches to a compact layout with the details on hover. See
[Side and Small taskbars](widget.md#side-and-small-taskbars).

## Does it show per-app speeds?

No - per-app *connections*. Windows can't split network bytes by app without a kernel driver, and
NetSpeedTray doesn't ship one. The Monitor shows which apps hold connections, how many, and the hosts they
reach.

## Can I set a data limit and get warned?

Yes - **Settings → Network → Data usage**: a monthly cap, a billing reset day, and 80% / 100% alerts. See
[Data usage & caps](data-usage.md).

## Does the latency check phone home?

Only if you ask it to. The default target is your own **router**, which normally never leaves your LAN - a
burst of four small pings every 3 seconds, about 1.3 packets a second. Pinging a public host is a
separate, explicit opt-in: **1.1.1.1 (Cloudflare)** unless you pick another server, and you're told
exactly what's sent and who sees it before it's turned on. **Check connection** sends 20 pings to your
router, and to the public host only if that opt-in is on or you tick the box that names it, just for that
check. Nothing about your network is sent anywhere else, and there's no telemetry of any kind.

## My connection keeps dropping - is it my Wi-Fi or my ISP?

NetSpeedTray's router check and **Check connection** tell the two apart: loss at your router points to
Wi-Fi or the local network, a router that answers while the internet doesn't points past it. The full
walk-through, including checks that don't need the app and how to collect evidence for your ISP, is
[Is it me or the internet?](is-it-me-or-the-internet.md)

## Do the connection notifications send anything?

No. They're built from the checks NetSpeedTray already runs (and Windows' own verdict, which Windows works
out anyway). See [Notifications](connection-health.md#notifications).

## Does the network name need "Location" access?

No. The Wi-Fi **band** (2.4G / 5G) never needed a permission, and the **network name (SSID)** comes from a
Windows API that doesn't need **Location** either - it doesn't scan nearby networks, and nothing shows up
under Location's recent activity. It's read **locally**, only to show it on the widget, and never stored
or sent. 2.2.0 and older did need Location for the name.

## Where does it store data and settings?

In `%APPDATA%\NetSpeedTray\`: `NetSpeedTray_Config.json` for settings, `speed_history.db` (SQLite) for
network and hardware history, and rotated logs. Everything stays local. The database's schema, example
queries and how to restore a backup are in
[DATABASE.md](https://github.com/erez-c137/NetSpeedTray/blob/main/DATABASE.md).

## My history totals dropped after updating to 2.2 - did I lose data?

No. 2.1.x over-counted quiet minutes; 2.2 stores the exact bytes measured, and marks the days before the
upgrade as estimates. Nothing was deleted, your data cap figure doesn't change, and the first 2.2 launch
keeps your old history file as a backup.

## Does it need admin rights?

No. NetSpeedTray never runs as admin and never ships a kernel driver. Only the Setup needs admin, once, to
install into Program Files. For full CPU temperatures on some PCs, *LibreHardwareMonitor* runs as admin -
see [Hardware & temperatures](hardware.md).

## How is it different from TrafficMonitor or Net Speed Meter?

TrafficMonitor has skins and plugins and a floating window; Net Speed Meter bundles a speed test and
network tools, with an optional paid Premium. NetSpeedTray docks into the taskbar itself, with hardware
stats and a Wi-Fi-vs-ISP connection check. An honest side-by-side: [Compared with other apps](compare.md).

## Is it really free?

Yes, and it always will be: no ads, no telemetry, no "Pro" tier, no upsells. It's built and maintained by
one person in spare time. If it's earned a spot on your taskbar, you can chip in through
[GitHub Sponsors](https://github.com/sponsors/erez-c137), [Ko-fi](https://ko-fi.com/erezc137) or
[Buy Me a Coffee](https://buymeacoffee.com/erez.c137) - and starring the repo helps others find it.
