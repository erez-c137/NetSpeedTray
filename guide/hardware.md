---
description: "Show CPU and GPU usage, temperatures, power, RAM and VRAM on the taskbar, for NVIDIA, AMD and Intel."
---

# Hardware and temperatures

NetSpeedTray can show CPU and GPU use beside your network speeds, with optional temperature (°C or °F),
power (watts), RAM and VRAM. It works with NVIDIA, AMD and Intel. Turn each one on in **Settings →
Hardware**.

## Usage is always free

CPU, RAM and VRAM **usage** are read natively through Windows performance counters and psutil. GPU usage
comes from your card maker's own library where it can - NVIDIA (NVML), AMD (ADL) or Intel Arc (Level
Zero) - so it matches their tool, with Windows' own counter as the fallback (Intel integrated graphics stay
on it). No admin, no helper, all vendors.

If a discrete NVIDIA or AMD card has to fall back to Windows' counter while hardware-accelerated GPU
scheduling is on, the hover card says so - that counter can read low then.

RAM and VRAM can show without CPU or GPU, too. An integrated GPU's shared memory shows as VRAM, and you see
"N/A" instead of a fake 0 when there's no counter.

## Temperatures and power: do I need LibreHardwareMonitor?

NetSpeedTray reads what Windows and your drivers expose on their own. When
[LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor) (LHM) is running, it
prefers LHM's sensors, which are the accurate ones for CPU temperature. Whether you need LHM depends on
your hardware:

| Reading | Works natively (no helper, no admin) | Needs LHM (run as admin) for full coverage |
|---|---|---|
| CPU / GPU / RAM / VRAM **usage %** | ✅ always | - |
| **GPU temperature** | ✅ NVIDIA, AMD and Intel Arc, from the card maker's library where the driver provides it (NVIDIA falls back to `nvidia-smi`) | Older AMD cards (before Overdrive 8), and AMD or Arc GPUs in a hybrid laptop |
| **GPU power** | ✅ NVIDIA, AMD, Intel Arc and Intel integrated graphics, where the driver provides it | Older AMD cards, and AMD or Arc GPUs in a hybrid laptop |
| **CPU temperature** | ⚠️ only if your motherboard reports it to Windows | AMD Ryzen, and boards that don't |
| **CPU power** | ✅ Intel | AMD CPUs |

**In plain terms:** with an NVIDIA, recent AMD or Intel Arc graphics card and an Intel CPU, you'll see most
temperatures and power without installing anything. With an AMD CPU, accurate CPU temperature and power
realistically need LHM.

### Turning on LHM

**Settings → Hardware → How to set it up** walks you through it and ticks each step off.

1. Install [LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor/releases/latest)
   (v0.9.5 or newer) and run it **as Administrator**.
2. In LHM, turn on **Options → Remote Web Server → Run** (port 8085). NetSpeedTray finds it on its own, and
   temperatures and power across all vendors light up.
3. If you turn on LHM's authentication, enter the same user name and password in **Settings → Hardware →
   LibreHardwareMonitor connection**. The status line there tells you whether it's connected.

!!! warning "Don't open LHM's port in your firewall"
    NetSpeedTray only ever asks `127.0.0.1`, but LHM up to v0.9.6 listens on every interface. Keep its port
    closed in your firewall, and pick 127.0.0.1 once a newer LHM offers it.

NetSpeedTray itself **never runs as admin and never ships a kernel driver.** Reading CPU and GPU die
temperatures needs a driver that Windows doesn't expose to normal apps. LHM provides that driver and
publishes the values, which NetSpeedTray simply reads - from LHM's local web server on v0.9.5 and newer
(`127.0.0.1` only, never through a proxy), or over WMI on v0.9.4 and older. Your choice, fully optional.

### Where each reading comes from

- **Temperatures** - CPU: the LHM web server, then LHM v0.9.4 / OpenHardwareMonitor (WMI), then ACPI
  thermal zones. GPU: LHM, then the card maker's library (NVIDIA, AMD, Intel Arc), then NVIDIA's
  `nvidia-smi`.
- **Power** - CPU: LHM, else Intel's built-in counter. GPU: LHM, else the card maker's library, else
  `nvidia-smi`, else Intel's integrated GPU. On a laptop running on battery you also get a whole-system
  figure. Desktops can't read true wall power in software.

## Two or more GPUs

Pick the one the widget shows with **Settings → Hardware → GPU to show** (**Automatic** follows the
busiest). Its temperature and power then come only from a sensor of that GPU's maker. Turn on **List every
GPU when hovering the widget** and the hover card lists every GPU with its own usage and memory, plus
temperature and power where you've turned them on.

## Hybrid (Optimus) laptops

The NVIDIA GPU is left to sleep. NetSpeedTray reads its temperature and power only while it's already
awake, and the hover card marks it **Idle** meanwhile - it won't wake the GPU just to read it.

## Labels and colors

The CPU and GPU labels can be **icons** or **text labels**, in brand colors (the **Soft**, **Vivid**,
**Muted** and **Pastel** palettes), the text color, or your own. You can also color-code CPU and GPU by
load. See [the widget](widget.md#hardware-label-palettes).
