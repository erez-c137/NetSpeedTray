---
description: "The NetSpeedTray Monitor window: speed history charts, per-app connections, hardware graphs and exportable statistics."
---

# The Monitor

Double-click the widget (or pick **Show Monitor** from the right-click menu) for the whole story behind
the numbers: one window, three tabs - **Overview, Network, Hardware** - on one shared timeline.

## Overview

![The Monitor's Overview tab over 24 hours: live download and upload with a history graph, the health line "Internet: Good - 17 ms", CPU, GPU and RAM cards, data usage for today and this month, and the apps holding the most connections](assets/images/monitor_overview_2.3.png){ .shot }

Live network, CPU, GPU and memory at a glance, your data usage, your connection's health, and which apps
hold the most connections. Click any card for details. The health line opens the
[connection history](connection-health.md#connection-history) for the same period, so the counts match.

## Network

![The Monitor's Network tab](assets/images/monitor_network_2.3.png){ .shot }

Your up/down history over a live per-app **connection** list: how many connections each program holds and
how many are active (click one for the hosts it reaches). An adapter filter scopes the graph and the
totals. No admin needed.

!!! note "Per-app connections, not per-app speeds"
    Windows can't split network bytes by app without a kernel driver, so the Monitor shows which apps
    hold connections, not how fast each one is downloading. The per-app list is computed live only -
    it's never written to disk or sent anywhere.

## Hardware

![The Monitor's Hardware tab](assets/images/monitor_hardware_2.3.png){ .shot }

A combined CPU + GPU + RAM history graph (separate axes or one at a time, optional smoothing, fixed or
auto scale) over a live per-process **CPU / RAM / GPU%** list, plus a band of temperatures, power and
memory. Desktops can't read true wall power in software, so the Monitor shows the CPU + GPU breakdown; on
a laptop running on battery you also get a whole-system figure.

## Statistics and export

Click any card for a **Statistics** sheet: the real distribution (min / avg / peak, with percentiles shown
only where they're exact), peak vs off-peak, throttle time, time spent below your advertised plan speed
(if you set one on the Network page), and connection drops.

A drop is at least two failed checks in a row (about 6 seconds) for the last day or so, and about four
(12 seconds) in older history, which is kept as per-minute summaries - so a single blip is never counted
as an outage.

**Copy** or **Export** the window to a CSV + JSON bundle. For scripts there's a headless
`NetSpeedTray.exe --export-csv` - see [Power users](power-users.md#export-to-csv-and-json).

## Check connection and Usage history

Two sheets open from the Monitor (and from the right-click menu):

- **Check connection** - where packet loss starts, your Wi-Fi or beyond. See
  [Connection health](connection-health.md#check-connection).
- **Usage history** - your data by day, month, year and hour. See [Data usage & caps](data-usage.md).

## Keyboard and feel

- **Live / Pause** - freeze a chart to read a moment, then resume.
- A Windows 11 feel: native dark title bar and rounded corners, a Fluent tab strip, remembered size,
  position and last tab, and a default size that fits the whole Overview without scrolling.
- Full keyboard navigation: Tab to the cards and tabs (with an accent focus ring), Enter or Space to drill
  in, and accessible names for screen readers.
- **High Contrast**: the window, tabs, charts, menus and every sheet use the system colors, with Highlight
  fills for hover, focus and selection.

Opening the Network or Hardware charts adds roughly 50-60 MB of memory until you close the Monitor; the
Overview tab stays light.
