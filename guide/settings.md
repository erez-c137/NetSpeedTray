---
description: "Every NetSpeedTray setting explained, page by page: General, Widget, Appearance, Hardware, Network and Advanced."
---

# Settings reference

Right-click the widget → **Settings**. Six pages: **General · Widget · Appearance · Hardware · Network ·
Advanced**, with a live preview of the widget at the bottom that updates as you change things.

Settings applies switches live while it's open. Close it with unsaved changes (X, Alt+F4 or Esc) and it
asks **Save your changes?** (Save / Don't save / Cancel). The footer's **Cancel** discards without asking.
The footer also has **Export support bundle** - see [Troubleshooting](troubleshooting.md#reporting-a-bug).

A setting shown as **Managed by your organization** is locked by an IT policy (see
[Deploying](deploying.md)).

## General

![Settings, General page](assets/images/settings_general_2.3.png){ .shot }

| Setting | What it does |
|---|---|
| **Language** | Auto-detect (follows Windows) or one of 17 languages. |
| **Update interval** | Real-time (0.5s), Standard (1s), Balanced (2s), Efficient (5s) or Power saver (10s). Standard is the default. 0.5 s uses more CPU; history is still saved once a second. |
| **Start with Windows** | Starts NetSpeedTray when you sign in. On by default. |
| **Check for updates automatically** | About once a day. See [Install → Updates](install.md#updates). |
| **Get beta versions** | Offers betas too. Off by default; turning it off never downgrades. |
| **Double-click action** / **Middle-click action** | Open Monitor, Open Settings, Pause / Resume, or Nothing. |
| **Right-click menu items** | Show or hide Show Monitor, Check connection, Reset position, Check for updates and Support this project, and add Pause / Resume, Usage history and Lock position. Settings and Exit always show. |
| **Show data usage when hovering the widget** | The hover card's Today / This month. |
| **Show battery power when hovering the widget** | On a laptop. |
| **Show right-click / double-click tips** | The gesture hints in the hover card. |

## Widget

| Setting | What it does |
|---|---|
| **Widget display mode** | Network only, Side-by-Side, Stacked or Auto-Cycle. See [layouts](widget.md#layouts). |
| **Display order** | Which segment (Network, CPU, GPU) comes first. |
| **Preferred monitor** | Primary (auto) or a specific display. |
| **Show on all taskbars** | A copy on every taskbar. Needs "Show my taskbar on all displays" in Windows. |
| **Free move (no snapping)** | Place it anywhere, including off the taskbar. |
| **Lock position** | Dragging won't move it; clicks still work. See [positioning](widget.md#positioning). |
| **Dock at the left end of the taskbar** | 2.3, in testing. Top or bottom taskbars: sits beside the Widgets button instead of the clock. See [positioning](widget.md#positioning). |
| **Float on a display without a taskbar** | Keeps it on a taskbar-less preferred monitor. |
| **Keep visible in fullscreen** | Shows it over fullscreen apps. |
| **Hide while app buttons cover the widget** | Horizontal taskbars only: steps aside for your app buttons, back when there's room. |
| **Show mini graph** | Turns on the [mini graph](widget.md#the-mini-graph). |
| **Graph style** | Trend, Bars or Trend + bars. |
| **Graph position** | Behind the numbers, Left or Right. |
| **Graph timespan** / **Graph opacity** | How much history, how strongly drawn. Hardware graphs share them. |
| **Upload graph color** / **Download graph color** | Your own colors. |
| **Separate upload and download graphs** | Each on its own scale. Grayed out with Bars. |
| **Fixed graph scale**, **Headroom above plan speed**, **Show plan speed line** | Scale to your plan speed (set on the Network page) instead of recent traffic. |

## Appearance

![Settings, Appearance page](assets/images/settings_appearance_2.3.png){ .shot }

| Setting | What it does |
|---|---|
| **Font**, **Font size**, **Weight** | The widget's text. |
| **Default color** | Text color, with a dark-taskbar and a light-taskbar version. |
| **Background color** / **Opacity** | Behind the widget. |
| **Arrow styling** | Arrow style, custom arrow font, custom upload/download arrow colors. |
| **Speed units** | Fixed Mbps · Gbps (default) or automatic, bits or bytes, decimal or binary. |
| **Decimal places** | How many after the point. |
| **Swap upload/download order**, **Hide arrows**, **Hide unit suffix**, **Short unit labels** | Speed text layout. |
| **Line spacing** | Gap between the two rows, up to 4 px either way. |
| **Enable color coding** | Low / Medium / High speed thresholds and colors. Medium is optional and must sit between the other two. |

## Hardware

| Setting | What it does |
|---|---|
| **Show CPU usage**, **Show GPU usage**, **Show RAM usage**, **Show VRAM usage** | On the widget, and kept in the Monitor's history. |
| **GPU to show** | With two or more GPUs: Automatic (busiest) or a specific one. |
| **List every GPU when hovering the widget** | Every GPU in the hover card. |
| **Show RAM/VRAM labels** | Labels next to the memory figures. |
| **Show CPU/GPU temperature**, **Temperature unit** | °C or °F. See [Hardware & temperatures](hardware.md). |
| **Show CPU/GPU power (watts)** | Power draw next to usage. |
| **Throttle temp (stats)** | The temperature the Statistics sheet counts as throttling. |
| **Show hardware only when hovering the widget** | Keeps the taskbar to network speed; hardware moves to the hover card. |
| **Indicator style** | Icons or text labels (CPU, GPU). |
| **Indicator color** | Brand colors (Soft, Vivid, Muted, Pastel), Match text color, or Custom. |
| **Color-code by load** | CPU and GPU high/low load thresholds. |
| **LibreHardwareMonitor connection** | Web server port, user name and password, with a live status line. **How to set it up** walks you through LHM. |

## Network

| Setting | What it does |
|---|---|
| **Network adapters** | Automatic (the adapter you're using now), Physical adapters only, All adapters, or Choose adapters. See [what the cap counts](data-usage.md#what-the-cap-counts). |
| **Connection latency** | The router check, on by default. See [Connection health](connection-health.md). |
| **Show connection problems on the widget** | The [drop mark](connection-health.md#on-the-widget). |
| **Tell me when the connection drops** | [Notifications](connection-health.md#notifications). On by default. |
| **Also check your internet**, **Internet test server** | Adds a public host (1.1.1.1 unless you pick another). Off by default. |
| **Advertised plan speed** | Download and upload, in Mbps. Flags time below your plan in the Statistics sheet (0 = off), and feeds Fixed graph scale. |
| **Data usage** | Monthly cap, reset day, what to count, and the 80% / 100% alerts. See [Data usage & caps](data-usage.md). |
| **Wi-Fi band and name** | Band only, network name, or both; Always, Color-coded or Alert only. |

## Advanced

| Setting | What it does |
|---|---|
| **Keep history for** | 1, 3 or 6 months, 1 year (default), 2 or 5 years, or keep everything. |
| **Record hardware history** | Only for the hardware stats you turn on. |
| **Back up history** | Saves a verified copy of your history to a file. |
| **Delete all history** | Speed, hardware and connection history, including the backup kept from the 2.2 upgrade (not files you saved with **Back up history**). Settings are kept. |
| **Reduce motion (fewer animations)** | App-wide. |
| **Keep Settings and Monitor windows on top** | Above other windows. |
| **Local metrics endpoint**, **Port** | Off by default. See [Power users](power-users.md#prometheus-and-grafana). |
| **Reset this page** / **Reset all to defaults** | Can't be undone. |
