---
title: NetSpeedTray vs TrafficMonitor vs Net Speed Meter
description: An honest comparison of three Windows network speed meters for the taskbar - NetSpeedTray, TrafficMonitor and Net Speed Meter - with what each does best and when to pick it.
---

# NetSpeedTray vs TrafficMonitor vs Net Speed Meter

*Checked December 2026. Facts about the other apps come from their own pages, linked inline. If
something here is out of date, the edit button at the top of the page is the fastest way to tell me.*

I make NetSpeedTray, so read this with that in mind. I've tried to be fair: all three are good at what
they set out to do, and they set out to do slightly different things. If one of the others fits you
better, use it.

## The short version

- **TrafficMonitor** - the veteran. A floating window and a taskbar display, with **skins** and
  **plugins** that let you make it look and do almost anything. Free and open source, with a huge
  community.
- **Net Speed Meter** - a Microsoft Store app with a floating speed widget and a toolkit around it: a
  **built-in speed test**, data plan tracking, Wi-Fi and network info. Free, with an optional paid
  Premium.
- **NetSpeedTray** - docks into the taskbar itself and stays there, with CPU/GPU stats, temperatures and
  power, a data cap, and a **connection check** that tells your Wi-Fi from your ISP. Free and open source,
  no paid tier.

## TrafficMonitor

[TrafficMonitor](https://github.com/zhongyang219/TrafficMonitor) by zhongyang219 shows your network
speed, CPU and RAM in a floating window, and can embed the same in the taskbar.

- **Skins.** Change the floating window's look with skins, download more, or make your own; PNG
  backgrounds with transparency since 1.85
  ([README](https://github.com/zhongyang219/TrafficMonitor/blob/master/README_en-us.md#customizable-skin)).
- **Plugins.** A plugin system since 1.82
  ([README](https://github.com/zhongyang219/TrafficMonitor/blob/master/README_en-us.md#plug-in-system)),
  with a long list of community plugins - weather, date and time, battery, ping, IP address, stocks and
  more ([plugin downloads](https://github.com/zhongyang219/TrafficMonitorPlugins/blob/main/download/plugin_download_en.md)).
- **Hardware.** CPU frequency, GPU and disk usage in both editions; temperatures through
  [LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor). The **standard**
  edition, with temperatures, needs admin rights; the **Lite** edition doesn't. The README says future
  versions will ship Lite only, with temperatures moving to the Hardware Monitor plugin
  ([README, Version description](https://github.com/zhongyang219/TrafficMonitor/blob/master/README_en-us.md#version-description)).
- **Also:** historical traffic statistics, network connection details, and notifications
  ([README](https://github.com/zhongyang219/TrafficMonitor/blob/master/README_en-us.md#main-features)).
  1.86 added the taskbar window on secondary monitors and more languages
  ([1.86 release notes](https://github.com/zhongyang219/TrafficMonitor/releases/tag/V1.86)).
- **Community.** Around 47,000 stars on GitHub - one of the most popular tools of its kind.
- **The details:** free and source-available under the Anti 996 License (not an OSI-approved license)
  ([LICENSE](https://github.com/zhongyang219/TrafficMonitor/blob/master/LICENSE)). Portable zips for
  x86, x64 and ARM64EC; latest release 1.86, March 2026
  ([releases](https://github.com/zhongyang219/TrafficMonitor/releases/latest)). It needs the Microsoft
  Visual C++ runtime. The detailed wiki is in Chinese
  ([README](https://github.com/zhongyang219/TrafficMonitor/blob/master/README_en-us.md#instructions-for-use)).
  On Windows 11 the help page covers settings to keep the taskbar window from overlapping Widgets and
  taskbar icons ([Help](https://github.com/zhongyang219/TrafficMonitor/blob/master/Help_en-us.md)).

**Pick it if** you want to customize the look, add things like weather or a clock through plugins, or
prefer a floating window on the desktop.

## Net Speed Meter

[Net Speed Meter](https://apps.microsoft.com/detail/9NMBX01PXZ4L) by Zero Byte Software Solutions is a
Microsoft Store app. Everything below is from its Store listing.

- **Live speed widget.** A floating, always-on-top widget you can drag anywhere and lock, with a "Keep
  in Taskbar" option to dock it on the taskbar.
- **Built-in speed test** (download, upload, ping, jitter, latency under load), free.
- **A toolkit around it,** free: a live dashboard with latency, jitter and packet loss, 7-day data usage
  per network with the top app, a data plan tracker with an alert at 90%, saved Wi-Fi networks, network
  info (IPs, gateway, DNS, MAC), and a data stopwatch.
- **Premium** (yearly subscription or a one-time 1-year pass, with a 7-day free trial) adds speed test
  history, 30- and 90-day usage with a per-app breakdown, more data plan alerts, Wi-Fi passwords and QR
  sharing, network tools (ping, traceroute, DNS and IP lookup), widget layouts and a mini graph, and
  removes promotional ads.
- **The details:** Windows 10 (version 17763) or later, on x86, x64 and ARM64; English. The listing says
  no telemetry.

**Pick it if** you want a speed test, Wi-Fi and network info in the same app as your speed meter, and
you're happy with the Store's install and updates.

## NetSpeedTray

NetSpeedTray is this project. It shows upload and download speeds **inside the taskbar**, docked as part
of it, and moves with it - top, bottom, side, Small taskbar, multiple monitors
([The widget](widget.md)).

- **Hardware:** CPU, GPU, RAM and VRAM, temperatures and power, from NVIDIA, AMD and Intel's own
  libraries with no admin; LibreHardwareMonitor optional for full CPU temperatures
  ([Hardware & temperatures](hardware.md)).
- **Connection health:** a router check, Check connection's "where does the loss start" verdict, and in
  2.3 (in testing) a drop mark, notifications and a connection history
  ([Connection health](connection-health.md)).
- **History and data:** a Monitor window with history, per-app connections and statistics, a monthly
  data cap with alerts, CSV/JSON export ([The Monitor](monitor.md), [Data usage](data-usage.md)).
- **The details:** free, GPLv3, no paid tier, no ads, no telemetry. A signed installer or portable zip
  from GitHub, the Microsoft Store or WinGet ([Install](install.md)). Windows 11 first, Windows 10
  best-effort, x64. 17 languages. No admin rights to run (Setup needs admin once to install).

What it doesn't do: no skins or plugins, no speed test, and no per-app *speeds* (per-app connections
only - see the [FAQ](faq.md#does-it-show-per-app-speeds)).

**Pick it if** you want the numbers to live in the taskbar like part of Windows, want hardware stats
alongside them, or want to know whether a drop is your Wi-Fi or your ISP
([Is it me or the internet?](is-it-me-or-the-internet.md)).

## At a glance

| | TrafficMonitor | Net Speed Meter | NetSpeedTray |
|---|---|---|---|
| Price | Free | Free + Premium | Free |
| Open source | Yes | No | Yes |
| Shows on | Desktop + taskbar | Desktop + taskbar | Taskbar |
| Skins, plugins | Yes | Not listed | No |
| Speed test | Not built in | Yes | No |
| Temperatures | Standard edition or plugin | Not listed | Yes (AMD CPUs need LibreHardwareMonitor) |
| Loss / Wi-Fi vs ISP | Ping plugin | Loss on the dashboard | Built in |

## What about NetSpeedMonitor and Windows 11's speed test?

**NetSpeedMonitor**, the old taskbar toolbar many people remember, is no longer supported and isn't
meant for Windows 11 ([MajorGeeks](https://www.majorgeeks.com/files/details/netspeedmonitor.html)); its
taskbar toolbar doesn't work on Windows 11's new taskbar
([GIGA, in German](https://www.giga.de/tipp/windows-11-netspeedmonitor-alternative-nutzen-so-gehts/)).
Any of the three apps above is a replacement.

**Windows 11's speed test** runs a one-off test - download, upload and ping - from Quick Settings or the
network icon. It's a check you run, not a live meter that sits on the taskbar. In late 2026 the in-panel
version was still rolling out to Windows Insiders
([Windows Latest](https://www.windowslatest.com/2026/10/24/microsoft-was-using-windows-11s-speed-test-to-push-bing-now-its-quietly-backing-down/)).
