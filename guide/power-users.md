---
description: "For power users: headless CSV export, Prometheus and Grafana metrics, the SQLite history database, silent installs and policies."
---

# Power users

## The database

Your history is a plain SQLite file at `%APPDATA%\NetSpeedTray\speed_history.db`. Paste that path into
Explorer's address bar to find it. It opens in any SQLite tool ([DB Browser for
SQLite](https://sqlitebrowser.org/) is the usual choice) or from Python's standard library.

!!! warning "Read it, don't write to it"
    The database is in WAL mode, so reading alongside the running app is safe. Writing to it underneath
    the app is not. From Python, open it read-only.

The schema, units, example queries, how to restore a backup and how to move your history to a new PC are
all in [DATABASE.md](https://github.com/erez-c137/NetSpeedTray/blob/main/DATABASE.md).

## Export to CSV and JSON

In the Monitor, **Copy** or **Export** any window to a CSV + JSON bundle: a summary of the statistics and
the raw CSV. Usage history has its own **Export CSV**, for days, months, years or one day's hours.

For scripts and automation, export without opening a window:

```powershell
Start-Process -Wait "C:\Program Files\NetSpeedTray\NetSpeedTray.exe" `
  -ArgumentList '--export-csv','--period','24h','--out',"$env:USERPROFILE\Documents"
```

`--period` is one of `session`, `30m`, `1h`, `4h`, `8h`, `12h`, `24h` (the default), `48h`, `week`,
`month` or `all`. `--out` is the folder for the files (default: the current folder). `Start-Process -Wait`
matters: the app has no console window, so PowerShell wouldn't wait for it otherwise. For the portable
build, use the path to its `NetSpeedTray.exe`.

## Prometheus and Grafana

A local metrics endpoint, off by default. Turn it on in **Settings → Advanced → Integrations**, and
NetSpeedTray serves [Prometheus text format](https://prometheus.io/docs/instrumenting/exposition_formats/)
at `http://127.0.0.1:9184/metrics` (the port is configurable). It answers **this PC only** - it binds the
loopback address and refuses everything else - and it never sends anything anywhere.

What's in it: live download and upload rates (the widget's numbers and the raw measured ones, total and
per monitored adapter), the data usage odometer for the current period and since it began, the data cap
if you set one, router (and, if you turned it on, internet) latency and loss, and CPU / GPU / RAM / VRAM
use for whatever you already monitor. Names follow Prometheus conventions (`netspeedtray_*`, bytes,
seconds, `_total` counters).

```yaml
# prometheus.yml - Prometheus running on the same PC
scrape_configs:
  - job_name: netspeedtray
    scrape_interval: 15s
    static_configs:
      - targets: ["127.0.0.1:9184"]
```

```promql
rate(netspeedtray_period_receive_bytes_total[5m]) * 8   # download, bits/s, from the odometer
netspeedtray_period_receive_bytes_total / netspeedtray_data_cap_bytes   # share of your cap used
```

**Grafana** reads it through that Prometheus data source. **Home Assistant, or a Prometheus/Grafana on
another machine,** can't reach `127.0.0.1` on this PC - by design. Run a small agent here (Prometheus in
agent mode, or Grafana Alloy) that scrapes the endpoint and `remote_write`s to your server.

!!! note "What other programs can see"
    The response includes your network adapter names as labels, so anything running on this PC can read
    them while it's on. Any local program, or a web page by probing, can also tell the port is open. Web
    pages are refused before they count against the request limit, but a local program could use it up.
    See [Privacy](privacy.md).

## Silent installs and policies

Silent install and uninstall switches, where everything lives, update and notification policies, and
every network connection the app makes are on the [Deploying](deploying.md) page.
