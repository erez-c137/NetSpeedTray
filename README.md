<div align="center">

<img src="screenshots/NST_logo.PNG" alt="NetSpeedTray logo" width="88" />

# NetSpeedTray

**Live network speeds, CPU/GPU stats and temperatures, right on your Windows taskbar.**<br/>
The feature Windows forgot.

[![GitHub release](https://img.shields.io/github/v/release/erez-c137/NetSpeedTray?style=flat-square)](https://github.com/erez-c137/NetSpeedTray/releases/latest) [![Downloads](https://img.shields.io/github/downloads/erez-c137/NetSpeedTray/total?style=flat-square)](https://github.com/erez-c137/NetSpeedTray/releases) [![License](https://img.shields.io/github/license/erez-c137/NetSpeedTray?style=flat-square)](LICENSE) [![Microsoft Store](https://img.shields.io/badge/Microsoft%20Store-get-0078D6?style=flat-square&logo=windows&logoColor=white)](https://apps.microsoft.com/detail/XP9MHWQZJPLQM8) [![winget](https://img.shields.io/badge/winget-install-blue?style=flat-square&logo=windows&logoColor=white)](#install)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/widget_hero_2.3.gif" />
  <source media="(prefers-color-scheme: light)" srcset="screenshots/widget_hero_light_2.3.gif" />
  <img src="screenshots/widget_hero_2.3.gif" width="640" alt="NetSpeedTray on the Windows taskbar, next to the clock, cycling through its looks: upload and download speeds only, the Trend mini graph behind the numbers, the mirrored Bars graph, Trend + bars, the graph beside the numbers, CPU, GPU and RAM beside the speeds, everything at once, and a dropped connection - a small dot in place of the upload arrow, with traffic at 0.0" />
</picture>

Free & open source (GPLv3) · Signed · No ads, no telemetry · 17 languages

[**Install**](#install) · [**Features**](#features) · [**User guide**](https://erez-c137.github.io/NetSpeedTray/) · [**FAQ**](#faq) · [**Support**](#support)

</div>

---

## Install

**Easiest:** get it from the [**Microsoft Store**](https://apps.microsoft.com/detail/XP9MHWQZJPLQM8) - one click, the same free, signed app. (Store apps with similar names aren't this project.)

**With WinGet:**

```powershell
winget install --id erez-c137.NetSpeedTray
```

**Or download it** from [Releases](https://github.com/erez-c137/NetSpeedTray/releases/latest): **Setup.exe** installs it for you; **Portable.zip** runs from any folder and updates itself in place. Both are signed by the SignPath Foundation, so Windows shows a verified publisher instead of an "unknown publisher" warning. WinGet and the Store install the same signed Setup. [Code signing policy](#code-signing-policy)

> [!WARNING]
> **Official downloads are only here, in the Microsoft Store and in WinGet.** Copies of this page with their own download buttons exist on other GitHub accounts and Pages sites - they aren't NetSpeedTray. A real download is signed by the **SignPath Foundation** ([how to check](SECURITY.md#check-that-your-copy-is-real)).

**Requirements:** Windows 11 or 10 (64-bit), no admin rights for the widget. Windows 11 is the main target, Windows 10 is best-effort. Deploying to several PCs? Silent install, policies and every network connection the app makes are in [DEPLOYING.md](DEPLOYING.md).

## Quick start

1. **Right-click** the widget for Settings, the Monitor and Check connection.
2. **Double-click** it to open the Monitor - history, per-app connections, hardware and statistics.
3. **Hover** for the data you've used today and this month; click to pin the card open.
4. **Drag** it along the taskbar; it remembers the spot.
5. **Want temperatures?** Many NVIDIA, AMD and Intel PCs show some out of the box; for the rest, see [Do I need LibreHardwareMonitor?](#faq)

More in the guide: [Getting started →](https://erez-c137.github.io/NetSpeedTray/getting-started/)

## Coming in 2.3 - try the test build

> **"Is it me or the internet?"** When your connection drops, a small mark replaces the upload arrow, a notification tells you when it's down and when it's back, and a new **Connection history** shows when it dropped, where, and for how long - the thing you'd send your ISP. Plus a **Bars** and a **Trend + bars** graph style, the mini graph **beside the numbers**, and an **hourly view** in Usage history.
>
> It's in testing now: grab [the latest test build](https://github.com/erez-c137/NetSpeedTray/releases), or turn on **Settings → General → Get beta versions**, and tell me how it goes on the [testers thread](https://github.com/erez-c137/NetSpeedTray/issues/706). [Connection health in the guide →](https://erez-c137.github.io/NetSpeedTray/connection-health/)

## Features

- **Network on your taskbar.** Live upload and download speeds, every second by default (0.5 s to 10 s if you like). It finds your internet connection on its own or watches the adapters you pick, and color-codes heavy traffic. It's docked into the taskbar itself, so it stays put through the Start menu, Quick Settings and the tray overflow. [The widget →](https://erez-c137.github.io/NetSpeedTray/widget/)
- **Every taskbar, every position.** Bottom, top, left or right, and Windows 11's Small taskbar - it follows when you move or resize the taskbar, steps aside for your app buttons, and can show on every taskbar. [Positioning →](https://erez-c137.github.io/NetSpeedTray/widget/#positioning)
- **A mini graph your way.** A trend line behind the numbers (Bars, Trend + bars and a side position are in the 2.3 test build), in your colors, auto-scaled or fixed to your plan speed. [The mini graph →](https://erez-c137.github.io/NetSpeedTray/widget/#the-mini-graph)
- **Hardware stats too.** CPU and GPU usage, temperature, power, RAM and VRAM - NVIDIA, AMD and Intel, from the card maker's own library where it can. Two or more GPUs? Pick the one the taskbar shows; the hover card lists them all. [Hardware & temperatures →](https://erez-c137.github.io/NetSpeedTray/hardware/)
- **Is it me or the internet?** A light check of your own router gives a plain verdict - **Router: Good / OK / Slow**. **Check connection** tells you whether packet loss starts on your Wi-Fi or beyond it, and in 2.3 (in testing) drops get a mark, a notification and a history. [Connection health →](https://erez-c137.github.io/NetSpeedTray/connection-health/)
- **The Monitor.** One window, three tabs - **Overview, Network, Hardware** - with history charts, per-app connections, per-process resource use, and statistics you can export to CSV/JSON. [The Monitor →](https://erez-c137.github.io/NetSpeedTray/monitor/)
- **Usage & data caps.** Usage by day, month and year (by hour in 2.3, in testing), a monthly cap with your billing reset day, and 80% / 100% alerts. Your history is exact bytes in a local SQLite file you can back up, query or wipe. [Data usage →](https://erez-c137.github.io/NetSpeedTray/data-usage/)
- **Make it yours.** Fonts, colors for light and dark taskbars, arrow styles, speed units, layouts, and a live preview in Settings that shows the exact effect before you save. [Settings →](https://erez-c137.github.io/NetSpeedTray/settings/)

<p align="center">
  <img src="screenshots/widget_variants_2.3.png" width="31%" alt="Six widget looks on a dark taskbar: speeds only, the Trend graph, the mirrored Bars graph, Trend + bars, the graph beside the numbers, and everything with CPU, GPU and RAM" />
  <img src="screenshots/connection_history_2.3.png" width="31%" alt="The Connection history sheet over 7 days: lanes for Router, Internet, Windows' check and Adapter, a ping and packet-loss chart, and a list of each drop with its time and length" />
  <img src="screenshots/settings_widget_graph_2.3.png" width="31%" alt="Settings, Widget page, Mini graph section, with the Graph style list open on Trend, Bars and Trend + bars, and a live preview at the bottom" />
</p>

<p align="center">
  <img src="screenshots/monitor_overview_2.3.png" width="80%" alt="The Monitor's Overview tab: live network, CPU, GPU and memory, data usage, connection health, and the apps holding the most connections" />
</p>

## Why NetSpeedTray?

Windows has shown network usage in Task Manager since forever - but you have to *open Task Manager to see it*, and it's gone the moment you click away. I wanted something on the taskbar I could just glance at to see how my internet was doing, and I couldn't find a widget I trusted to do it cleanly. So I built NetSpeedTray: no browser tab, no telemetry, no ads, no tracking, just the numbers where you can glance at them without breaking your flow.

## Privacy

No analytics, no telemetry, no ads, no crash reporting - your history stays in a local file on your PC. The app connects to **GitHub** about once a day for the update check (you can turn it off), **your own router** for the latency check, **a public host** only if you turn on **Also check your internet**, and **LibreHardwareMonitor** on `127.0.0.1` if you run it. That's all. Updates are verified - signature, publisher and checksums - before anything runs.
Details: [Privacy Policy](privacy.md) · [Privacy in the guide](https://erez-c137.github.io/NetSpeedTray/privacy/) · [every connection, in DEPLOYING.md](DEPLOYING.md#network-activity)

## FAQ

<details>
<summary><b>Will it slow down my PC?</b></summary>

No. It idles at about **40-50 MB** of RAM and near-zero CPU (~0.1-0.2% at the default 1 s update), waking only to take its readings, so it's easy on a laptop battery. Opening the Monitor's charts adds roughly 50-60 MB until you close it. [More in the FAQ →](https://erez-c137.github.io/NetSpeedTray/faq/#will-it-slow-down-my-pc)

</details>

<details>
<summary><b>Do I need LibreHardwareMonitor?</b></summary>

Not for usage - CPU, GPU, RAM and VRAM **usage** always work, no helper, no admin. For **temperatures and power** it depends on your hardware: with an NVIDIA, recent AMD or Intel Arc graphics card and an Intel CPU you'll see most of them without installing anything. With an AMD CPU, accurate CPU temperature and power realistically need [LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor), and **Settings → Hardware → How to set it up** walks you through it. NetSpeedTray itself never runs as admin and never ships a kernel driver. [Hardware & temperatures →](https://erez-c137.github.io/NetSpeedTray/hardware/)

</details>

<details>
<summary><b>Is it really free?</b></summary>

Yes, and it always will be: no ads, no telemetry, no "Pro" tier, no upsells. And GPLv3 means that even if I lose interest or get hit by a bus, the code can't be bought, closed, or paywalled out from under you - anyone can fork it. [More in the FAQ →](https://erez-c137.github.io/NetSpeedTray/faq/#is-it-really-free)

</details>

<details>
<summary><b>Where do I get it safely?</b></summary>

Only from [GitHub Releases](https://github.com/erez-c137/NetSpeedTray/releases/latest), the [Microsoft Store](https://apps.microsoft.com/detail/XP9MHWQZJPLQM8) and WinGet. Anything else using the name isn't NetSpeedTray - it has no paid version, and never asks you to run a script or turn off your antivirus. Every real release is signed by the SignPath Foundation. [Is my copy real? →](https://erez-c137.github.io/NetSpeedTray/is-my-copy-real/)

</details>

More questions: [FAQ](https://erez-c137.github.io/NetSpeedTray/faq/) · [Troubleshooting](https://erez-c137.github.io/NetSpeedTray/troubleshooting/)

## Contribute

- **Something's broken:** the [bug report template](https://github.com/erez-c137/NetSpeedTray/issues/new?template=bug_report.yml), with a support bundle attached (**Export support bundle** at the bottom of Settings).
- **A question or an idea:** [Q&A](https://github.com/erez-c137/NetSpeedTray/discussions/categories/q-a) or [Ideas](https://github.com/erez-c137/NetSpeedTray/discussions/categories/ideas) in Discussions, or a [feature request](https://github.com/erez-c137/NetSpeedTray/issues/new?template=feature_request.yml) if it's well defined.
- **Translate:** reply on the [translation thread (#680)](https://github.com/erez-c137/NetSpeedTray/issues/680) or send a pull request - see [Translating](https://erez-c137.github.io/NetSpeedTray/translating/).
- **Build it yourself:** [Building from source](https://erez-c137.github.io/NetSpeedTray/building/) - Python 3.13, PyQt6, one `build.bat`.

Even small things - a typo, a clearer error message, a translation polish - are very welcome.

<a id="support"></a>
## Support NetSpeedTray

NetSpeedTray is free, and built and maintained by one person in spare time. If it has earned a permanent spot on your taskbar, a one-time tip goes directly to the time it takes to fix bugs, ship features, and answer issues. No pressure, ever - the app is never paywalled.

<p align="center">
  <a href="https://github.com/sponsors/erez-c137">
    <img src="https://img.shields.io/badge/GitHub%20Sponsors-Support%20Me-EA4AAA?style=for-the-badge&logo=githubsponsors&logoColor=white" alt="Sponsor on GitHub Sponsors">
  </a>
   
  <a href="https://ko-fi.com/erezc137">
    <img src="https://img.shields.io/badge/Ko--fi-Buy%20me%20a%20coffee-29ABE0?style=for-the-badge&logo=ko-fi&logoColor=white" alt="Tip on Ko-fi">
  </a>
   
  <a href="https://buymeacoffee.com/erez.c137">
    <img src="https://img.shields.io/badge/Buy%20Me%20a%20Coffee-Support%20Me-FFDD00?style=for-the-badge&logo=buy-me-a-coffee&logoColor=black" alt="Buy Me a Coffee">
  </a>
</p>

Money isn't the only way: **star the repo** - one click, and it genuinely helps others find the project.

<a id="sponsors"></a>
## Code signing policy

Free code signing provided by [**SignPath.io**](https://signpath.io/), certificate by [**SignPath Foundation**](https://signpath.org/).

<p align="center">
  <a href="https://signpath.io/">
    <img src="https://img.shields.io/badge/Code%20Signing-SignPath.io-4D4DFF?style=for-the-badge&logo=letsencrypt&logoColor=white" alt="Code signing by SignPath.io" />
  </a>
   
  <a href="https://signpath.org/">
    <img src="https://img.shields.io/badge/Certificate-SignPath%20Foundation-009688?style=for-the-badge&logo=shield&logoColor=white" alt="Certificate by SignPath Foundation" />
  </a>
</p>

Every release you download from this repo is signed - the installer, the portable exe and the installed app - with a verifiable chain showing it hasn't been tampered with since it left CI. SignPath donates this to qualifying open-source projects, and NetSpeedTray couldn't ship signed builds without them.

- **Committer, reviewer and approver:** [@erez-c137](https://github.com/erez-c137). I review every outside pull request before it's merged, and approve every signing request by hand.
- **Privacy:** what the app connects to and what stays on your PC is in the [privacy policy](privacy.md).

## Translators

NetSpeedTray speaks 17 languages thanks to the people who translated it - real time and care, every one. If you use it in your language, please give them a star and a thank-you: [meet the translators →](https://erez-c137.github.io/NetSpeedTray/translating/#thank-you)

## License

NetSpeedTray is licensed under the [GNU GPL v3.0](LICENSE). The app ships with its license (`LICENSE.txt`) and the licenses of everything it bundles (`THIRD-PARTY-NOTICES.txt`) next to `NetSpeedTray.exe`. Built on [PyQt6](https://www.riverbankcomputing.com/software/pyqt/), [matplotlib](https://matplotlib.org/), [psutil](https://github.com/giampaolo/psutil), [numpy](https://numpy.org/), [pywin32](https://github.com/mhammond/pywin32), [PyWinRT](https://github.com/pywinrt/pywinrt), [LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor) (when available) and [Inno Setup](https://jrsoftware.org/isinfo.php).
