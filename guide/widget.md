---
description: "The NetSpeedTray taskbar widget: speeds, units, colors, the mini graph, layouts and positioning on any taskbar."
---

# The widget

The widget is docked into the taskbar itself, so it stays put through the Start menu, Quick Settings and
the tray overflow instead of disappearing behind them. It shows your live upload and download speeds,
updated every second by default.

## What it can show

At its simplest, just your speeds. Add a mini graph, CPU, GPU and memory, temperatures and power, or all
of it at once.

| | |
|---|---|
| ![Up and download speeds only](assets/images/widget_network_2.2.png){ width="93" } | Just your up and down speeds |
| ![The mini graph in the Trend style](assets/images/widget_minigraph_trend_2.2.png){ width="101" } | A live mini graph |
| ![With CPU, GPU and RAM](assets/images/widget_hardware_2.2.png){ width="245" } | CPU, GPU and RAM, in brand colors |
| ![Everything at once, with temperatures, power, RAM and VRAM](assets/images/widget_full_2.2.png){ width="334" } | Everything at once, temperatures and power too |
| ![Everything at once on a light taskbar](assets/images/widget_full_light_2.2.png){ width="334" } | On a light taskbar |

In 2.3, with the dimmer units and the Soft palette:

![CPU, GPU and RAM beside the speeds, in the Soft palette](assets/images/widget_hardware_2.3.png){ width="310" }

![Everything at once: the Trend graph, the speeds, and CPU, GPU and RAM](assets/images/widget_everything_2.3.png){ width="310" }

### Layouts

**Settings → Widget → Widget display mode**:

- **Network only** - just the speeds.
- **Side-by-Side** - network, CPU and GPU next to each other.
- **Stacked** - the segments stacked in columns.
- **Auto-Cycle** - rotates Network, CPU and GPU in the same spot.

**Display order** sets which segment comes first. If you'd rather keep the taskbar to just your network
speed, turn on **Show hardware only when hovering the widget** (Settings → Hardware): CPU, GPU and memory
then appear in the hover card instead.

### The hover card

Point at the widget for today's and this month's data usage, and if you like, CPU, GPU, memory and, on a
laptop, battery power. Click to pin it open. It also says how your connection is - see
[Connection health](connection-health.md#on-the-widget). You can turn each part on or off in **Settings →
General** and **Settings → Hardware**.

## The mini graph

Turn it on in **Settings → Widget → Show mini graph**.

### Graph styles

!!! tip "New in 2.3 - in testing"
    This arrives with 2.3. Try it now in the [test build](https://github.com/erez-c137/NetSpeedTray/releases) or with **Settings → General → Get beta versions**.

**Graph style** has three choices:

- **Trend** (the default) - a calm, smoothed line.
- **Bars** - one bar per time slot, mirrored around a thin center line. The top row's direction grows up
  and the bottom row's grows down, so each half sits behind its own number, each on its own scale: a
  1 Mbps upload stays readable next to a 100 Mbps download. Each bar is the slot's average, so a
  one-second spike can't paint a full-height bar. Bars sit on wall-clock slots, so they hold still as the
  graph scrolls (only the newest one grows), and gaps from sleep stay gaps.
- **Trend + bars** - the bars of both directions on one shared scale, with the Trend lines drawn on top,
  lined up in time with their bars. This replaces 2.2's Detailed style; a saved Detailed choice becomes
  Trend + bars.

Bars and Trend + bars draw a history shorter than the timespan right-aligned instead of stretched (in the
first minutes after start, say); plain Trend stretches as before.

| Trend | Bars | Trend + bars |
|---|---|---|
| ![The Trend graph style](assets/images/widget_trend_2.3.png){ width="157" } | ![The Bars graph style, upload and download mirrored around a center line](assets/images/widget_bars_2.3.png){ width="157" } | ![The Trend + bars graph style](assets/images/widget_trendbars_2.3.png){ width="157" } |

### Graph position

!!! tip "New in 2.3 - in testing"
    This arrives with 2.3. Try it now in the [test build](https://github.com/erez-c137/NetSpeedTray/releases) or with **Settings → General → Get beta versions**.

**Graph position**: **Behind the numbers** (the default), **Left** or **Right**. Beside the numbers, the
widget grows by a narrow strip. Left and right are the physical sides in every language. On a side
taskbar, or with separate upload/download graphs, the graph stays behind the numbers and the setting
grays out.

![The Trend graph beside the numbers, on the right](assets/images/widget_right_2.3.png){ width="201" }

![The Trend graph beside the numbers, on the left](assets/images/widget_left_2.3.png){ width="201" }

### Separate graphs, scale and colors

- **Separate upload and download graphs** - each with its own scale: side by side on a horizontal
  taskbar, stacked on a vertical one. In Auto-Cycle, upload and download take turns. Bars are already
  split, so this grays out while Bars is picked (your choice is kept).

    ![Separate upload and download graphs](assets/images/widget_split_graphs_2.2.png){ width="188" }

- **Graph timespan** and **Graph opacity** - how much history it shows and how strongly it's drawn.
  Hardware graphs use the same opacity and timespan.
- **Upload graph color** and **Download graph color** - your own colors.
- **Fixed graph scale** - scale to your advertised plan speed (set on the Network page) instead of recent
  traffic. It stays automatic until you set a plan speed. Add **Headroom above plan speed** (+0, 10, 20 or
  30%), and with headroom above 0%, **Show plan speed line** draws a dotted line at your plan speed.

## Colors and text

Most of this is on **Settings → Appearance**, with a live preview at the bottom.

- **Font** - family, size and weight. Values can be fixed-width so the numbers don't jitter.
- **Default color** - the text color. Every color has a dark-taskbar and a light-taskbar version, and
  NetSpeedTray uses the one that matches your Windows mode. Accent-colored taskbars are kept readable.
- **Speed units** - one choice that shows the units themselves: fixed **Mbps · Gbps** (the default) or
  automatic **Kbps · Mbps · Gbps**, in bits or bytes, decimal or binary (MiB/s). Mbps matches internet
  plans, MB/s matches download apps. Automatic units never drop to B/s or bps: 300 B/s reads 0.3 KB/s, and
  idle reads 0.0 KB/s. **Decimal places**, **Hide unit suffix** and **Short unit labels** (Mb) are here too.
- Units are dimmer (2.3, in testing; automatic, no switch) - the unit ("KB/s", "Mbps") is drawn a step dimmer than the number, in the default
  color and the speed-band colors, on dark and light taskbars. Each unit color keeps at least 4.5:1
  contrast against its taskbar and falls back to the number's color where it wouldn't (an opaque or accent
  background). Custom text colors and High Contrast are left as they are.
- **Color coding** - Low / Medium / High speed levels with your own thresholds and colors, so heavy
  traffic stands out. Below Low, the text uses the default color. The default colors stay apart with
  red-green color blindness.
- **Background** - a color and opacity behind the widget.
- **Arrows** - Classic ↑↓, Solid ▲▼, Compact ▴▾, Outline △▽, Outline Compact ▵▿, Double ⇑⇓, or
  Custom, with optional custom arrow colors and font. **Hide arrows** removes them.
- **Swap upload/download order**, and **Line spacing** between the two rows, up to 4 px tighter or looser
  than the default.

| Dark taskbar | Light taskbar |
|---|---|
| ![Speeds with dimmer units on a dark taskbar](assets/images/widget_speeds_2.3.png){ width="157" } | ![Speeds with dimmer units on a light taskbar](assets/images/widget_speeds_light_2.3.png){ width="157" } |

### Hardware label palettes

!!! tip "New in 2.3 - in testing"
    This arrives with 2.3. Try it now in the [test build](https://github.com/erez-c137/NetSpeedTray/releases) or with **Settings → General → Get beta versions**.

The CPU and GPU labels come in four brand-color palettes (Settings → Hardware → **Indicator color**):

- **Soft** - the default for new installs. Each vendor keeps its hue, calmer and evenly bright, so no
  label is louder than the one next to it.
- **Vivid** - the 2.2 colors exactly.
- **Muted** and **Pastel** - in between, and softer still.

Soft, Muted and Pastel clear 4.5:1 contrast on every reference taskbar. You can also pick **Match text
color** or **Custom**, and color-code CPU and GPU by load. Upgrading doesn't change your colors: a saved
brand color keeps meaning Vivid.

![Settings, Hardware page, with the Indicator color list open: Brand colors Soft, Vivid, Muted and Pastel, Match text color, and Custom](assets/images/settings_hardware_palettes_2.3.png){ .shot }

### Wi-Fi band and name

**Settings → Network → Wi-Fi band and name** shows the Wi-Fi **band** (2.4G / 5G) and, if you choose, the
**network name (SSID)** as a small pill on the widget. Color-code it, or use **Alert only**, which keeps
the widget clean and flashes a red `2.4G` only when your PC has quietly dropped to the slow band. Neither
needs Location access; both are read locally and never sent (see the [FAQ](faq.md#does-the-network-name-need-location-access)).

## Positioning

- **Drag** the widget along the taskbar to move it. It remembers the spot.
- **Free move (no snapping)** lets you place it anywhere, including off the taskbar.
- **Lock position** keeps it where you put it. Dragging won't move it; clicks still work. A locked widget
  keeps its spot on screen, one per taskbar layout (edge, size, scale): if the tray or the Widgets button
  grows into it, it steps aside just enough and goes back when the tray shrinks; if the spot no longer
  fits, it falls back to normal placement until it does. You can add **Lock position** to the right-click
  menu.
- **Reset position** in the right-click menu puts it back (it shows once you've moved the widget).
- **Hide while app buttons cover the widget** (horizontal taskbars only) - when your app buttons reach
  the widget it steps aside, and comes back when there's room. It never sits on the weather button unless
  you drag it there. Turn this off to keep it visible.
- **Keep visible in fullscreen** - keeps it showing over fullscreen apps. Otherwise the widget hides while
  a fullscreen game or video fills its monitor, even when you're working on another monitor (2.3, in testing).
- **Dock at the left end of the taskbar** (2.3, in testing; top or bottom taskbars) - the widget sits just
  right of the Widgets button, or at the far left when Widgets is off. Drag it along the bar to move it;
  **Reset position** brings it back. It still steps aside for app buttons and hides for fullscreen apps.
  The switch is grayed out, with the reason, under **Free move**, on a side taskbar, and when your taskbar
  icons are left-aligned (Start already sits there, so the widget stays next to the clock).
- **Auto-hide taskbars** (2.3, in testing) - the widget slides out and back in with the taskbar instead of
  lingering on the desktop.

### Side and Small taskbars

The widget docks to the taskbar at the bottom, top, left or right, and to Windows 11's Small (32 px)
taskbar. Move or resize the taskbar and it follows, no restart. On a side taskbar it switches to a compact
layout and shows CPU, GPU and memory when you hover. It stays off Windows 10-style toolbars (Desktop,
Links). On Windows 10 and ExplorerPatcher taskbars it docks the way it always did, without the step-aside.

| | |
|---|---|
| ![Everything at once on a 32 px Small taskbar](assets/images/widget_full_small32_2.2.png){ width="331" } | On a Small (32 px) taskbar |
| ![The compact layout on a side taskbar](assets/images/widget_side_compact48_2.2.png){ width="48" } | On a side taskbar: compact, details on hover |

### Multiple monitors

- **Preferred monitor** pins the widget to a specific display. If that monitor has no taskbar, it sits on
  the primary monitor's taskbar - unless you turn on **Float on a display without a taskbar**.
- **Show on all taskbars** puts a copy on every taskbar. It needs Windows' "Show my taskbar on all
  displays".
- It survives sleep and resume, monitors being added, removed or swapped as primary, Explorer restarts,
  Remote Desktop sessions, and DPI scale changes while it runs.

## Accessibility

- **High Contrast** themes: the widget paints in the theme's text color, and the Monitor uses the system
  colors throughout.
- **Reduce motion** (Settings → Advanced) cuts animations app-wide, and NetSpeedTray also respects
  Windows' "Animation effects" setting.
- The connection drop mark tells states apart by shape (solid dot vs hollow ring), not just color, and
  Narrator reads a connection problem as the widget's name while it lasts.
- The Monitor is fully keyboard-navigable - see [The Monitor](monitor.md#keyboard-and-feel).
