---
description: "Track how much data you use by day, month and year, set a monthly data cap with alerts, and export your usage history."
---

# Data usage and caps

NetSpeedTray keeps exact bytes, as measured, in a local history file. Hover over the widget for today's
and this month's usage; open **Usage history** for the rest.

## Usage history

Open it from the right-click menu (add **Usage history** in Settings → General → Right-click menu items)
or the **Usage by day** link on the Monitor's data usage card. It shows usage by **day, month and year**, as a chart and a table.

- **By hour** (new in 2.3, in testing): double-click a day (or select it and press Enter, or click **Usage by hour**) to see that
  day's hours as a chart and a table, with its own CSV export. **Back to days** or Esc goes back. It works
  in High Contrast.
- **Export CSV** saves what you're looking at.
- **Months** follow your data cap's billing period, if you set a reset day.

Usage history counts what was recorded while NetSpeedTray was running, for the adapters your data usage
counts. Your data cap count can be higher: it also counts traffic while the app was closed. Hours show all
recorded traffic, so they can differ from the cap count too.

![Usage history, the hourly view of one day: a bar per hour and a table of download, upload and total](assets/images/usage_history_hourly_2.3.png){ .shot }

## A monthly data cap

**Settings → Network → Data usage**:

- **Monthly cap** - your limit.
- **Reset day of month** - your billing cycle's reset day (1-28).
- **Count** - Total, Down or Up.
- **Alert at 80% and 100%** - on by default; turn it off if you just want the numbers.

The alert is a quiet flyout above the widget - no extra tray icon. The hover card and the Monitor show how
much of the cap you've used and a projection for the period, and the Monitor's data usage card adds
your average per day.

### What the cap counts

The cap counts what **Network adapters** (Settings → Network) counts, on this PC only:

- **Automatic** meters just the adapter your traffic is routed through right now. With a VPN connected that
  is usually the VPN's, so its overhead and any traffic that bypasses it are left out.
- **Physical adapters only** adds up every real adapter and leaves VPN, tunnel and virtual adapters out,
  so nothing is counted twice. This is the closer match to your provider's bill.
- **All adapters** includes VPNs and virtual adapters too; **Choose adapters** lets you pick.

The cap counter saves your adapters' byte counters as it goes, so traffic while NetSpeedTray was closed
can still be counted when it starts again. The Monitor's data usage card notes how much of the period NetSpeedTray was running.

## Your history file

Everything lives in `%APPDATA%\NetSpeedTray\speed_history.db`, a plain SQLite file. It's tiered: raw
samples for 24 hours, per-minute for 30 days, then hourly for as long as you keep history (Settings →
Advanced → **Keep history for**: 1 month to 5 years, or keep everything). That's for network *and*
hardware.

From **Settings → Advanced** you can **Back up history** to a file (to keep it safe or move to a new PC),
or **Delete all history**. Deleting keeps your settings, and keeps the data cap counter unless you tick
the option to reset it too.

!!! question "My history totals dropped after updating to 2.2 - did I lose data?"
    No. 2.1.x over-counted quiet minutes; 2.2 stores the exact bytes measured, and marks the days before
    the upgrade as estimates. Nothing was deleted, your data cap figure doesn't change, and the first 2.2
    launch keeps your old history file as a backup.

The schema, example queries and how to restore a backup are in
[DATABASE.md](https://github.com/erez-c137/NetSpeedTray/blob/main/DATABASE.md). See also
[Power users](power-users.md).
