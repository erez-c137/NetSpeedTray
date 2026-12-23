---
description: "Fix common NetSpeedTray problems: the widget is missing or misplaced, SmartScreen blocks it, temperatures or speeds look wrong."
---

# Troubleshooting

## The widget disappeared, or it's in the wrong spot

- **You dragged it somewhere odd:** right-click it and pick **Reset position** (it shows in the menu once
  you've moved the widget).
- **It vanished while your taskbar filled up with app buttons:** it stepped aside so it wouldn't cover them.
  It comes back when there's room, or turn off **Hide while app buttons cover the widget** in **Settings →
  Widget** to keep it visible.
- **Not sure it's running?** Open NetSpeedTray from the Start menu. If it's running, a small panel shows
  your live speeds, says why the widget is hidden if it is, and opens the Monitor and Settings. If it
  isn't, it starts.
- **Gone after a restart:** turn on **Start with Windows** in **Settings → General**, and check it isn't
  disabled in Task Manager's Startup tab.

## It landed in the middle of the taskbar after standby

On a scaled screen (say 4K at 175%), Qt could keep reporting 100% after a wake while Windows said 175%.
In 2.3 (in testing), the widget is placed by the scale Qt actually uses once the two disagree for 5 seconds. It can
still draw small until Qt picks the scale up again - a restart fixes that.

## SmartScreen or Smart App Control blocks it

You probably grabbed an unsigned dev build. The official releases
([Setup.exe / Portable.zip](https://github.com/erez-c137/NetSpeedTray/releases/latest)) are signed by the
SignPath Foundation and shouldn't trip SmartScreen, and the installed app itself is signed too, so a clean
install runs with Smart App Control on.

## No temperatures, or the CPU temperature is missing

Most often you need LibreHardwareMonitor (AMD CPUs especially). **Settings → Hardware → How to set it up**
walks you through it, and the **LibreHardwareMonitor connection** status line tells you what's wrong:
not running, the web server off, nothing on that port, or a wrong user name or password. See
[Hardware & temperatures](hardware.md).

## The GPU usage looks low

If a discrete NVIDIA or AMD card had to fall back to Windows' counter while hardware-accelerated GPU
scheduling is on, that counter can read low; the hover card tells you when that's the case.

## It shows 0.0 while something downloads

That's the default Mbps units hiding light traffic. See the [FAQ](faq.md#why-does-it-show-00-when-something-is-downloading).

## The router check says "can't check"

Some routers never answer pings. That alone isn't packet loss, and NetSpeedTray won't mark it as a drop.
Turn on **Also check your internet** to measure beyond the router instead.

## Reporting a bug

1. In Settings, click **Export support bundle** at the bottom. It's a zip of your logs, settings and basic
   system info, with paths, IP and MAC addresses, hostnames and adapter names redacted. A `MANIFEST.txt`
   inside lists exactly what's in it.
2. Open a [bug report](https://github.com/erez-c137/NetSpeedTray/issues/new?template=bug_report.yml) and
   attach it.

Other ways to get in touch:

- **A question, or "how do I...?":** [Q&A in Discussions](https://github.com/erez-c137/NetSpeedTray/discussions/categories/q-a).
- **An idea to talk through**, or to see whether others want it too:
  [Ideas in Discussions](https://github.com/erez-c137/NetSpeedTray/discussions/categories/ideas). A
  concrete, well-defined request can go straight to the
  [feature request template](https://github.com/erez-c137/NetSpeedTray/issues/new?template=feature_request.yml).
- **A translation fix:** see [Translating](translating.md).

Even small things - a typo, a clearer error message - are very welcome.
