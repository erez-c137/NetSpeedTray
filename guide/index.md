---
description: "NetSpeedTray shows live upload and download speeds docked inside the Windows 11 and 10 taskbar. Free, open source, no telemetry."
title: Live network speeds on the Windows taskbar
hide:
  - navigation
  - toc
---

# NetSpeedTray

<div class="hero" markdown>

<picture>
  <source media="(prefers-reduced-motion: reduce)" srcset="assets/images/widget_everything_2.3.png">
  <img src="assets/images/widget_hero_2.3.gif" width="512" alt="NetSpeedTray on the Windows taskbar, next to the clock, cycling through its looks: speeds only, the Trend mini graph, the mirrored Bars graph, Trend + bars, the graph beside the numbers, CPU, GPU and RAM, everything at once, and a dropped connection - a small dot in place of the upload arrow, with traffic at 0.0">
</picture>

<p class="tagline"><strong>Live network speeds, CPU/GPU stats, temperatures and power draw, right on your Windows taskbar.</strong></p>

Free and open source (GPLv3) · Signed installer · No ads, no telemetry · 17 languages

</div>

Windows has shown network usage in Task Manager forever, but you have to open Task Manager to see it,
and it's gone the moment you click away. I wanted something on the taskbar I could just glance at to see
how my internet was doing, and I couldn't find a widget I trusted to do it cleanly. So I built one.

NetSpeedTray sits in your taskbar and shows your upload and download speeds, and if you like, CPU and
GPU use, temperatures, power, RAM and VRAM. Behind it there's a Monitor window with your history,
per-app connections and statistics, a data cap with alerts, and a connection check that tells you
whether a problem is your Wi-Fi or your internet. It never sends your data anywhere.

## See it in a minute

<video controls muted playsinline preload="none" poster="assets/demo-poster.jpg" width="100%" aria-label="A one-minute tour of NetSpeedTray with captions, no sound: the speeds on the taskbar, the Trend, Bars and Trend + bars graph styles, the graph beside the numbers, CPU, GPU and RAM, a dropped connection with its notice and Connection history, the Monitor, usage by day and by hour, and the Settings live preview">
  <source src="assets/demo-720p.mp4" type="video/mp4">
  <a href="assets/demo-720p.mp4">Watch the one-minute tour (MP4, 2.5 MB)</a>
</video>

*Captions only, no sound.*

## Start here

!!! warning "Official downloads only: GitHub Releases, Microsoft Store, WinGet"
    Anything else using the name isn't NetSpeedTray. It's free, has no paid version, and never asks you
    to run a script or turn off your antivirus. [Is my copy real?](is-my-copy-real.md)

<div class="grid cards" markdown>

-   :lucide-download:{ .lg .middle } __Install it__

    ---

    The Microsoft Store, WinGet, the signed Setup or the portable zip. One minute, no account.

    [:lucide-arrow-right: Install](install.md)

-   :lucide-mouse-pointer-click:{ .lg .middle } __Learn the basics__

    ---

    Hover, click, double-click, drag: the five things worth knowing on day one.

    [:lucide-arrow-right: Getting started](getting-started.md)

-   :lucide-wifi-off:{ .lg .middle } __Is it me or the internet?__

    ---

    What the drop mark, the latency verdicts, Check connection and the connection history tell you.

    [:lucide-arrow-right: Connection health](connection-health.md)

</div>

## What's in the guide

- [The widget](widget.md) - layouts, the mini graph, colors, positioning and every taskbar shape.
- [The Monitor](monitor.md) - history, per-app connections, hardware, statistics and export.
- [Data usage & caps](data-usage.md) - usage by day, month, year and hour, and monthly cap alerts.
- [Hardware & temperatures](hardware.md) - what works out of the box, and when you need LibreHardwareMonitor.
- [Settings reference](settings.md) - every page of Settings, one by one.
- [Is it me or the internet?](is-it-me-or-the-internet.md) - when the connection keeps dropping: your Wi-Fi, your router or your ISP, and evidence for a support ticket.
- [FAQ](faq.md) and [Troubleshooting](troubleshooting.md) - the questions people actually ask.
- [Compared with other apps](compare.md) - NetSpeedTray, TrafficMonitor and Net Speed Meter, and when to pick each.
- [Power users](power-users.md) and [Deploying](deploying.md) - the database, CSV/JSON export, Prometheus, silent installs and policies.

!!! tip "Found a gap in this guide?"
    Every page has an edit button at the top that opens it on GitHub. Fixes, even one-word ones, are
    welcome. Questions go to [Q&A in Discussions](https://github.com/erez-c137/NetSpeedTray/discussions/categories/q-a).
