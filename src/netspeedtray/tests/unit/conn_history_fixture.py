"""
Synthetic v8 history files for the connection history (2.3 C5) - temp files only, never the live one.

``ConnHistoryDB`` lays a probe stream out the way the v8 writer and its roll-ups leave it: one loss row
(0..1) and, when answered, one ping row per hop per 3 s cycle in ``hw_raw`` for the last day; older
cycles rolled into ``hw_minute`` (avg / min / max / count), older than 30 days into ``hw_hour``; the
per-hop lost-run metric (F7) written only while > 0 and kept as MAX by the roll-ups; the four
watermarks; ``app_sessions``; ``net_raw`` rows flagged FLAG_GAP where the PC woke up; the Windows lane
(``conn_windows_*`` = 1.0 per cycle while it holds); ``link_events`` with ``interfaces.is_physical``.

Everything is generated from plain lists, so a test states the history it means.
"""
from __future__ import annotations

import random
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from netspeedtray import constants
from netspeedtray.core.db import schema_v8 as S8

CYCLE = 3
DAY = 86400
GW, AN = "latency_gw_timeout", "latency_anchor_timeout"
GW_RTT, AN_RTT = "latency_gw", "latency_anchor"
GW_RUN, AN_RUN = "latency_gw_lost_run", "latency_anchor_lost_run"
WIN_NO = constants.network.connection.STAT_WINDOWS_NO_INTERNET
WIN_LIM = constants.network.connection.STAT_WINDOWS_LIMITED


def _in(ts: float, spans) -> bool:
    return any(a <= ts < b for a, b in spans)


class ConnHistoryDB:
    """Build one file. ``now_ts``: the reader's frozen clock. Rows newer than ``now - 1 day`` stay raw,
    older ones become minute rows, older than ``now - 30 days`` hour rows (the watermarks say so)."""

    def __init__(self, path: Path, now_ts: int, seed: int = 7) -> None:
        self.path = Path(path)
        self.now_ts = int(now_ts)
        self.conn = sqlite3.connect(self.path)
        S8.create_v8_schema(self.conn)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("INSERT INTO metadata (key, value) VALUES ('db_version', '8')")
        self.rng = random.Random(seed)
        self._metrics: Dict[str, int] = {}
        self._ifaces: Dict[str, int] = {}
        self.wm_raw = (self.now_ts - DAY) // 60 * 60
        self.wm_minute = (self.now_ts - 30 * DAY) // 3600 * 3600
        self._hw: List[Tuple[int, str, float]] = []

    # ---------------------------------------------------------------- dimensions
    def metric(self, name: str) -> int:
        if name not in self._metrics:
            mid = 40 + 3 * len(self._metrics)
            self.conn.execute(f"INSERT INTO {S8.METRICS} (metric_id, name, entity, unit) VALUES (?, ?, '', '')",
                              (mid, name))
            self._metrics[name] = mid
        return self._metrics[name]

    def iface(self, name: str, physical: bool = True) -> int:
        if name not in self._ifaces:
            iid = 200 + 11 * len(self._ifaces)
            self.conn.execute(f"INSERT INTO {S8.INTERFACES} (iface_id, stable_key, name, is_physical, first_seen, "
                              "last_seen, alias_of) VALUES (?, ?, ?, ?, 0, 0, NULL)",
                              (iid, f"luid:{iid:x}", name, 1 if physical else 0))
            self._ifaces[name] = iid
        return self._ifaces[name]

    # ---------------------------------------------------------------- facts
    def sessions(self, spans: Sequence[Tuple[int, Optional[int]]]) -> None:
        """App runs: (start, end) - end None = still running (heartbeat = now)."""
        for a, b in spans:
            self.conn.execute(f"INSERT INTO {S8.APP_SESSIONS} (started_ts, last_seen_ts, ended_ts, version, poll_ms, "
                              "clean_exit) VALUES (?, ?, ?, '2.3.0', 1000, ?)",
                              (int(a), int(b if b is not None else self.now_ts), b, 1 if b is not None else 0))

    def wakes(self, sleeps: Sequence[Tuple[int, int]], iface: str = "Wi-Fi") -> None:
        """A FLAG_GAP net_raw row (or its minute) where each sleep ended - measured_spans' holes."""
        iid = self.iface(iface)
        for a, b in sleeps:
            if b >= self.wm_raw:
                self.conn.execute(f"INSERT OR REPLACE INTO {S8.NET_RAW} (ts, iface_id, up_bytes, down_bytes, dt_ms, "
                                  "flags) VALUES (?, ?, 0, 0, ?, ?)", (int(b), iid, int((b - a) * 1000), S8.FLAG_GAP))
            else:
                self.conn.execute(f"INSERT OR REPLACE INTO {S8.NET_MINUTE} (ts, iface_id, up_bytes, down_bytes, up_avg, "
                                  "down_avg, up_max, down_max, sample_count, covered_ms, flags) "
                                  "VALUES (?, ?, 0, 0, 0, 0, 0, 0, 60, 60000, ?)", (int(b) // 60 * 60, iid, S8.FLAG_GAP))

    def links(self, events: Iterable[Tuple[int, str, bool]], physical: Dict[str, bool] = None) -> None:
        physical = physical or {}
        for ts, name, up in events:
            iid = self.iface(name, physical.get(name, True))
            self.conn.execute(f"INSERT OR REPLACE INTO {S8.LINK_EVENTS} (iface_id, ts, event) VALUES (?, ?, ?)",
                              (iid, int(ts), 1 if up else 0))

    def probe(self, start: int, end: int, *, gw_lost=(), an_lost=(), anchor_from: Optional[int] = None,
              not_measured=(), windows=(), limited=(), gw_ms: float = 3.0, an_ms: float = 14.0,
              partial=(), anchor_until: Optional[int] = None, gw_only=()) -> None:
        """Probe cycles every 3 s in [start, end). ``gw_lost`` / ``an_lost``: spans where that hop lost
        every echo (a router drop loses the anchor too, as the probe records it). ``anchor_from``: the
        internet check runs from then (None = off) until ``anchor_until`` (None = to the end).
        ``gw_only``: spans where the router loses every echo while the internet still answers (a router
        that drops ping under load). ``not_measured``: spans with NO rows (no route,
        quiet window, asleep, app off). ``windows`` / ``limited``: spans the Windows lane holds.
        ``partial``: spans where one echo in four is lost (0.25 - never a drop)."""
        runs = {GW: 0, AN: 0}
        for t in range(int(start), int(end), CYCLE):
            if _in(t, not_measured):
                runs = {GW: 0, AN: 0}
                continue
            g_lost = _in(t, gw_lost) or _in(t, gw_only)
            g = 1.0 if g_lost else (0.25 if _in(t, partial) else 0.0)
            self._hw.append((t, GW, g))
            if g < 1.0:
                self._hw.append((t, GW_RTT, gw_ms + self.rng.random() * 2))
            runs[GW] = runs[GW] + 1 if g >= 0.5 else 0
            if runs[GW]:
                self._hw.append((t, GW_RUN, float(runs[GW])))
            if anchor_from is not None and t >= anchor_from and (anchor_until is None or t < anchor_until):
                a_lost = _in(t, gw_lost) or _in(t, an_lost)
                a = 1.0 if a_lost else 0.0
                self._hw.append((t, AN, a))
                if not a_lost:
                    self._hw.append((t, AN_RTT, an_ms + self.rng.random() * 6))
                runs[AN] = runs[AN] + 1 if a >= 0.5 else 0
                if runs[AN]:
                    self._hw.append((t, AN_RUN, float(runs[AN])))
            if _in(t, windows):
                self._hw.append((t, WIN_NO, 1.0))
            if _in(t, limited):
                self._hw.append((t, WIN_LIM, 1.0))

    def hardware_noise(self, start: int, end: int, metrics=("cpu", "gpu", "ram", "gpu_temp"),
                       not_measured=()) -> None:
        """Hardware rows beside the latency series - the bulk a real hw_raw / hw_minute holds: 1 Hz raw
        rows for the last day, one minute row per metric before that (written directly)."""
        rows = []
        for t in range(int(max(start, self.wm_raw)), int(end)):
            if not _in(t, not_measured):
                for m in metrics:
                    rows.append((t, self.metric(m), float(self.rng.randint(0, 100))))
        self.conn.executemany(f"INSERT OR IGNORE INTO {S8.HW_RAW} (ts, metric_id, value) VALUES (?, ?, ?)", rows)
        mins = []
        for t in range(int(start) // 60 * 60, int(min(end, self.wm_raw)), 60):
            if t < self.wm_minute or _in(t, not_measured):
                continue
            for m in metrics:
                v = float(self.rng.randint(0, 100))
                mins.append((t, self.metric(m), v, v, min(100.0, v + 5), 60))
        self.conn.executemany(f"INSERT OR IGNORE INTO {S8.HW_MINUTE} (ts, metric_id, avg_value, min_value, max_value, "
                              "sample_count) VALUES (?, ?, ?, ?, ?, ?)", mins)

    def traffic(self, start: int, end: int, ifaces=("Wi-Fi",), not_measured=()) -> None:
        """Per-second net_raw rows for the last day, one minute row per adapter before that."""
        for name in ifaces:
            iid = self.iface(name)
            raw = [(t, iid, self.rng.randint(1, 5000), self.rng.randint(1, 50000), 1000)
                   for t in range(int(max(start, self.wm_raw)), int(end)) if not _in(t, not_measured)]
            self.conn.executemany(f"INSERT OR IGNORE INTO {S8.NET_RAW} (ts, iface_id, up_bytes, down_bytes, dt_ms) "
                                  "VALUES (?, ?, ?, ?, ?)", raw)
            mins = []
            for t in range(int(start) // 60 * 60, int(min(end, self.wm_raw)), 60):
                if t < self.wm_minute or _in(t, not_measured):
                    continue
                u, d = self.rng.randint(1, 5000) * 60, self.rng.randint(1, 50000) * 60
                mins.append((t, iid, u, d, u / 60, d / 60, u / 30, d / 30, 60, 60000))
            self.conn.executemany(
                f"INSERT OR IGNORE INTO {S8.NET_MINUTE} (ts, iface_id, up_bytes, down_bytes, up_avg, down_avg, up_max, "
                "down_max, sample_count, covered_ms, flags) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)", mins)

    # ---------------------------------------------------------------- write
    def close(self) -> Path:
        raw, minute, hour = [], defaultdict(list), defaultdict(list)
        for t, name, v in self._hw:
            if t >= self.wm_raw:
                raw.append((t, self.metric(name), v))
            elif t >= self.wm_minute:
                minute[(t // 60 * 60, name)].append(v)
            else:
                hour[(t // 3600 * 3600, name)].append(v)
        self.conn.executemany(f"INSERT OR REPLACE INTO {S8.HW_RAW} (ts, metric_id, value) VALUES (?, ?, ?)", raw)
        for table, rows in ((S8.HW_MINUTE, minute), (S8.HW_HOUR, hour)):
            self.conn.executemany(
                f"INSERT OR REPLACE INTO {table} (ts, metric_id, avg_value, min_value, max_value, sample_count) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [(ts, self.metric(name), sum(vs) / len(vs), min(vs), max(vs), len(vs))
                 for (ts, name), vs in rows.items()])
        for key, val in ((S8.WATERMARK_RAW_KEY, self.wm_raw), (S8.WATERMARK_MINUTE_KEY, self.wm_minute),
                         (S8.HW_WATERMARK_RAW_KEY, self.wm_raw), (S8.HW_WATERMARK_MINUTE_KEY, self.wm_minute)):
            self.conn.execute("INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)", (key, str(val)))
        self.conn.commit()
        self.conn.close()
        self._hw = []
        return self.path


def reader_for(path: Path, now_ts: float):
    """A read-only V8HistoryReader on ``path`` at a frozen clock, and its connection (close it)."""
    from netspeedtray.core.db.history_reader import V8HistoryReader
    from netspeedtray.tests.unit.v8_twin_fixture import ro_conn
    conn = ro_conn(path)
    return V8HistoryReader(lambda: conn, lambda: path, clock=lambda: float(now_ts)), conn


class ThreadedReads:
    """Read connections per thread, as the app's HistoryReader has them: ``conn()`` opens one for the
    calling thread; ``release()`` (a reader thread's ``finished``, via WidgetState.release_read_conn)
    closes the calling thread's. A sheet's reader thread never shares the test thread's connection -
    closing that one under a running read crashed SQLite (access violation)."""

    def __init__(self, path: Path):
        import threading
        self.path = Path(path)
        self._local = threading.local()
        self._all: List[sqlite3.Connection] = []

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "c", None)
        if c is None:
            from netspeedtray.tests.unit.v8_twin_fixture import ro_conn
            c = self._local.c = ro_conn(self.path)
            self._all.append(c)
        return c

    def release(self) -> None:
        c = getattr(self._local, "c", None)
        if c is not None:
            self._local.c = None
            c.close()

    def close_all(self) -> None:
        for c in self._all:
            try:
                c.close()
            except Exception:
                pass


def threaded_ws(path: Path, now_ts: float) -> Tuple["FakeWS", ThreadedReads]:
    """A FakeWS whose reader opens a connection per thread (release_read_conn closes the caller's)."""
    from netspeedtray.core.db.history_reader import V8HistoryReader
    reads = ThreadedReads(path)
    ws = FakeWS(V8HistoryReader(reads.conn, lambda: Path(path), clock=lambda: float(now_ts)))
    ws.release_read_conn = reads.release
    return ws, reads


class FakeWS:
    """WidgetState's real history accessors over a temp-file reader (no DB worker thread, no Qt)."""

    def __init__(self, reader, available: bool = True):
        from netspeedtray.core.widget_state import WidgetState
        self.history_reader = reader
        self.db_worker = object()
        self._available = available
        self.get_loss_history = WidgetState.get_loss_history.__get__(self)
        self.get_metric_coverage = WidgetState.get_metric_coverage.__get__(self)

    def usage_history_available(self) -> bool:
        return self._available


def week_of_drops(path: Path, now_ts: int, public: bool = True, days: float = 7.0,
                  noise: bool = False, seed: int = 11):
    """A realistic week (or longer) for the images and the perf gate: the app running with two nights
    asleep and one evening off, a handful of router / internet drops, a Windows "no internet" span, a
    Wi-Fi adapter flap after every wake (collapsed) and one real disconnect. Returns the db and the
    spans it used (for asserts)."""
    db = ConnHistoryDB(path, now_ts, seed=seed)
    start = int(now_ts - days * DAY)
    day0 = start // DAY * DAY
    sleeps, off = [], []
    for k in range(int(days) + 1):
        base = day0 + k * DAY
        s0, s1 = base + 1 * 3600 + 1800, base + 7 * 3600   # asleep 01:30 - 07:00 (UTC-ish base)
        if s1 < now_ts - 3600 and s0 > start and k % 3 != 2:
            sleeps.append((s0, s1))
    off_a = int(now_ts - 3.4 * DAY)
    off.append((off_a, off_a + 5 * 3600))
    not_measured = sleeps + off
    sess, cur = [], start - 600
    for a, b in sorted(off):
        sess.append((cur, a))
        cur = b
    sess.append((cur, None))
    db.sessions(sess)
    db.wakes(sleeps)
    rng = random.Random(seed)
    gw_lost, an_lost = [], []
    t = start + 4 * 3600
    while t < now_ts - 2 * 3600:
        t += rng.randint(9, 30) * 3600
        if t >= now_ts - 2 * 3600 or _in(t, not_measured) or _in(t + 600, not_measured):
            continue
        dur = rng.choice([9, 15, 42, 75, 130, 260, 600])
        (gw_lost if rng.random() < 0.4 else an_lost).append((t, t + dur))
    anchor_from = start if public else None
    # Windows' own check said "no internet" once while our pings got through (its own lane, never a drop).
    win = [(int(now_ts - 1.6 * DAY), int(now_ts - 1.6 * DAY + 7 * 60))]
    db.probe(start, now_ts, gw_lost=gw_lost, an_lost=an_lost, anchor_from=anchor_from,
             not_measured=not_measured, windows=win,
             partial=[(int(now_ts - 2.2 * DAY), int(now_ts - 2.2 * DAY + 900))])
    events = [(start - 3600, "Wi-Fi", True), (start - 3600, "Ethernet", False)]
    for a, b in sleeps:
        events += [(b + 2, "Wi-Fi", False), (b + 9, "Wi-Fi", True)]   # re-associating after the wake
    real = int(now_ts - 0.8 * DAY)
    events += [(real, "Wi-Fi", False), (real + 340, "Wi-Fi", True)]
    db.links(events)
    if noise:
        db.hardware_noise(max(start, db.wm_raw), now_ts, not_measured=not_measured)
        db.hardware_noise(start, min(now_ts, db.wm_raw), metrics=("cpu", "gpu", "ram"), not_measured=not_measured)
    # Speed rows whenever the app was measuring, as the real app writes them: measured_spans dates a
    # roll-up wake hole from the previous stored speed bucket, so without them every sleep would
    # stretch back to the start of the window.
    db.traffic(start, now_ts, not_measured=not_measured)
    return db, {"sleeps": sleeps, "off": off, "gw_lost": gw_lost, "an_lost": an_lost, "windows": win,
                "real_disconnect": (real, real + 340)}
