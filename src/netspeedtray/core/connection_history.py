"""
The connection history (2.3 C5, design-signature §4): one read of everything the Connection history
sheet shows, into ONE immutable ``ConnectionHistory``. Pure logic over a ``WidgetState`` (or a fake with
the same accessors): no Qt widgets, no writes. Runs on the sheet's reader thread.

Where each part comes from, and the rules that keep it honest:

* **Summary** - ``window_outages``: the SAME call the Overview's connection-health line makes
  (``summaries.monitor_outages`` over ONE hop's loss series - the internet anchor while the internet
  check is on, else the router, #587), so a range both show always reads the same drops.
* **Router / Internet lanes** - each hop's own ``monitor_outages`` runs (the drop rule, never a second
  one). What the hop MEASURED is ``HistoryReader.metric_spans`` of its loss series, split by the drop
  count's own "nothing recorded" gap: time outside it (checks off, no route, the F4 wake-up quiet
  window, the app off or the PC asleep) is never "connected" - the sheet draws it as a neutral gap.
* **Windows' check** - spans of ``conn_windows_no_internet`` / ``conn_windows_limited`` (design §1.3,
  written only while Windows' verdict holds). Its own lane, "about" times (it lags 1-3 min, S6), never a
  drop, never in the summary's count (owner, 2026-12-07).
* **Adapter** - ``link_events`` of PHYSICAL adapters: the stretches when NO physical adapter had a link
  (the connection state's "Disconnected"; one adapter down while another carries the traffic is not a
  disconnect). A down that only spans a wake-up or an app start - the adapter re-associating, inside the
  wake quiet window - is collapsed away. Labeled "Adapter disconnected", never an outage.
* **App off / asleep** - ``coverage()`` (sessions) and ``measured_spans()`` (sessions minus sleep).
* **Graph** - ``metric_bins``: the bin's AVERAGE ping (the rollups keep no median) and loss as the bin's
  PEAK, never its average (an average hides a drop).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from netspeedtray import constants

Span = Tuple[float, float]

LANE_ROUTER = "router"
LANE_INTERNET = "internet"
LANE_WINDOWS = "windows"
LANE_ADAPTER = "adapter"

KIND_DROP = "drop"                       # a measured drop (router and / or internet)
KIND_WINDOWS = "windows"                 # Windows reported no internet (its own verdict)
KIND_WINDOWS_LIMITED = "windows_limited"  # Windows reported limited internet
KIND_ADAPTER = "adapter"                 # no physical adapter had a link

HOP_OFF = "off"   # the summary was read while connection checks were off (as the Overview's)

_RTT_FOR = {LANE_ROUTER: constants.network.latency.STAT_GW_RTT,
            LANE_INTERNET: constants.network.latency.STAT_ANCHOR_RTT}


class Summary(NamedTuple):
    """The summary line's facts - ``window_outages``' result, frozen."""
    hop: str                        # latency_probe.HOP_GATEWAY / HOP_ANCHOR, or HOP_OFF
    count: int
    total_down_seconds: float
    last_start: Optional[datetime]
    rows: int = 0                   # that hop's rows in the window: 0 = it measured nothing here
    first: Optional[datetime] = None          # that hop's first row in the window
    window_start: Optional[datetime] = None   # the window it was read for

    def covered_from(self) -> Optional[datetime]:
        """When the counted hop started checking, if that is well inside the window (turned on, or
        first installed, part-way through): the summary then says "steady since" that time, never
        "no drops in the last 7 days" (the Overview's _covered_since rule). None when it covers the
        window."""
        first, start = self.first, self.window_start
        if not isinstance(first, datetime) or not isinstance(start, datetime):
            return None
        slack = constants.network.latency.HEALTH_PARTIAL_SLACK_SEC
        return first if (first - start).total_seconds() > slack else None


@dataclass(frozen=True)
class Entry:
    """One row of the list (and one block in a lane). ``until``: where it ends on the timeline (now,
    while ``ongoing``). ``down_seconds``: the drop count's downtime for a drop; the measured length
    otherwise. ``hops``: LANE_ROUTER / LANE_INTERNET for a drop. ``name``: the adapter, for KIND_ADAPTER."""
    kind: str
    start: float
    until: float
    down_seconds: float
    hops: Tuple[str, ...] = ()
    ongoing: bool = False
    name: str = ""
    drops: int = 1   # the summary's drops it holds (two runs of the counted hop inside one outage: 2)

    @property
    def key(self) -> int:
        """The id a notification carries for it: its start, epoch seconds."""
        return int(self.start)


@dataclass(frozen=True)
class Lane:
    """One horizontal strip. ``blocks``: (from, to, kind). ``measured``: when it was checked (None =
    unknown - then nothing is drawn as checked)."""
    key: str
    blocks: Tuple[Tuple[float, float, str], ...]
    measured: Optional[Tuple[Span, ...]]


@dataclass(frozen=True)
class GraphSeries:
    hop: str
    rtt: Tuple[Tuple[int, float], ...]     # (bin start, average ms)
    loss: Tuple[Tuple[int, float], ...]    # (bin start, PEAK lost fraction 0-1)


@dataclass(frozen=True)
class ConnectionHistory:
    """Everything the sheet shows for one range - immutable, built off the GUI thread."""
    start: float
    end: float
    ok: bool                                  # False: history could not be read
    latency_enabled: bool
    public_enabled: bool
    host: str
    summary: Summary
    lanes: Tuple[Lane, ...]                   # only lanes with data in the range, top to bottom
    entries: Tuple[Entry, ...]                # newest first
    app_off: Tuple[Span, ...]                 # NetSpeedTray was not running (recorded sessions)
    asleep: Tuple[Span, ...]                  # running, but recorded nothing (standby, a stall)
    unknown_before: Optional[float]           # no record either way before this (pre-2.2 / new file)
    series: Tuple[GraphSeries, ...]
    bin_seconds: int
    reach_before: Optional[datetime]          # "Before {date}, only drops recorded by 2.2.3+"
    router_silent: bool                       # the router never answers ping (F6) - can't be checked
    has_data: bool                            # anything at all was recorded in the range
    pending_upgrade: bool = False             # a 2.1 file whose upgrade is deferred: nothing to show
    internet_checked: bool = False            # the internet hop has rows in the range (on now or not)

    @property
    def counted_lane(self) -> str:
        """The hop the summary counts - and so the hop whose drops are listed: the internet when its
        check is on, else the router (window_outages' rule)."""
        return LANE_INTERNET if self.public_enabled else LANE_ROUTER

    def lane(self, key: str) -> Optional[Lane]:
        return next((ln for ln in self.lanes if ln.key == key), None)


# --------------------------------------------------------------------------------------------- shared

def window_outages(ws, start: datetime, end: datetime, latency_enabled: bool,
                   public_enabled: bool) -> Dict[str, Any]:
    """The window's drops as the Overview's connection-health line reads them - THE call both the
    Overview and the connection history's summary make, so the two always agree. ONE hop decides: the
    internet anchor when the internet check is on (if it answered, the connection was up - and a real
    router failure loses it too), else the router. ``hop`` names it (HOP_OFF: read while checks were
    off - it says nothing about either hop). ``rows`` / ``first``: how much of the window that hop
    covers (its own read: loss_history holds only bad rows and their neighbours on v8)."""
    from netspeedtray.core.latency_probe import HOP_ANCHOR, HOP_GATEWAY
    from netspeedtray.utils import summaries as S
    events: Dict[str, Any] = {"hop": HOP_OFF}
    if not latency_enabled:
        return events
    lat = constants.network.latency
    stat = lat.STAT_ANCHOR_TIMEOUT if public_enabled else lat.STAT_GW_TIMEOUT
    rows = ws.get_loss_history([stat], start, end).get(stat, [])
    events = S.monitor_outages(rows)
    events["hop"] = HOP_ANCHOR if public_enabled else HOP_GATEWAY
    coverage_fn = getattr(ws, "get_metric_coverage", None)
    if callable(coverage_fn):
        n, first = coverage_fn(stat, start, end)
        events["rows"], events["first"] = int(n or 0), first
    else:
        events["rows"] = len(rows)
        events["first"] = min((r.ts for r in rows if getattr(r, "ts", None) is not None), default=None)
    events["window_start"], events["window_end"] = start, end
    return events


def _summary(events: Mapping[str, Any]) -> Summary:
    last, first, ws = events.get("last_start"), events.get("first"), events.get("window_start")
    return Summary(hop=str(events.get("hop", HOP_OFF)), count=int(events.get("count", 0) or 0),
                   total_down_seconds=float(events.get("total_down_seconds", 0.0) or 0.0),
                   last_start=last if isinstance(last, datetime) else None,
                   rows=int(events.get("rows", 0) or 0),
                   first=first if isinstance(first, datetime) else None,
                   window_start=ws if isinstance(ws, datetime) else None)


def _epoch(ts) -> float:
    return ts.timestamp() if hasattr(ts, "timestamp") else float(ts)


# ------------------------------------------------------------------------------------------ span math

def _clip(spans, lo: float, hi: float) -> List[Span]:
    return [(max(a, lo), min(b, hi)) for a, b in spans if min(b, hi) > max(a, lo)]


def _intersect(a_spans: Sequence[Span], b_spans: Sequence[Span]) -> List[Span]:
    out, j = [], 0
    b_sorted = sorted(b_spans)
    for a0, a1 in sorted(a_spans):
        for b0, b1 in b_sorted:
            if b1 <= a0:
                continue
            if b0 >= a1:
                break
            lo, hi = max(a0, b0), min(a1, b1)
            if hi > lo:
                out.append((lo, hi))
    return out


def _complement(spans: Sequence[Span], lo: float, hi: float) -> List[Span]:
    out, cur = [], lo
    for a, b in sorted(spans):
        if a > cur:
            out.append((cur, min(a, hi)))
        cur = max(cur, b)
        if cur >= hi:
            break
    if cur < hi:
        out.append((cur, hi))
    return [(a, b) for a, b in out if b > a]


def _union(spans: Sequence[Span]) -> List[Span]:
    out: List[List[float]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


# ------------------------------------------------------------------------------------------- adapters

def adapter_disconnects(events, st: float, et: float, measured: Optional[Sequence[Span]],
                        now: float) -> List[Entry]:
    """The stretches in [st, et] when NO physical adapter had a link, from ``link_events`` rows
    (HistoryReader.LinkEvent, each adapter's state before ``st`` included), as KIND_ADAPTER entries.

    * Known only from the first event on: before any adapter's first event there is no record
      either way - never "disconnected".
    * An adapter that never came up in the record (an unused Ethernet port) never makes the PC
      "disconnected" on its own: only the adapters that had a link at some point count.
    * A stretch that only spans a wake-up or an app start - it begins within the wake quiet window
      (RESUME_QUIET_SEC + one link poll) of a resume / start, or just before the sleep / exit, and
      the link is back within that window after the wake - is the adapter re-associating: collapsed.
    * Only the time the app was awake and running counts (``measured``: measured_spans); a stretch
      crossing a sleep is split there.
    * A link that went down BEFORE the window (its "up" before that is in ``events`` - the reader
      adds it) and stayed down is a disconnect from the window's start.
    ``measured`` None (unknown): only the window clip applies, and nothing is collapsed."""
    if not events:
        return []
    ups, names, known_from = _adapter_ups(events, st, et)
    if known_from >= et:
        return []
    down = _complement(_union(_clip(ups, st, et)), known_from, et)
    if not down:
        return []
    h = constants.network.history
    quiet = float(constants.network.latency.RESUME_QUIET_SEC) + float(h.ADAPTER_WAKE_POLL_SLACK_SEC)
    poll = float(h.ADAPTER_WAKE_POLL_SLACK_SEC)
    spans = sorted(measured) if measured is not None else None
    if spans is not None:
        wakes = [a for a, _b in spans if a > st]                 # a resume or an app start
        pairs = [(spans[i][1], spans[i + 1][0]) for i in range(len(spans) - 1)]   # (sleep/exit, wake)

        def collapsed(d: float, u: float) -> bool:
            if u >= et:
                return False   # still down: never a wake-up flap
            if any(r - poll <= d <= r + quiet and u <= r + quiet for r in wakes):
                return True
            return any(e - quiet <= d <= e and w <= u <= w + quiet for e, w in pairs)

        down = [(d, u) for d, u in down if not collapsed(d, u)]
        pieces = _intersect(down, spans)
    else:
        pieces = list(down)
    out = []
    for a, b in pieces:
        ongoing = b >= et and et >= now - h.ONGOING_LAG_SEC
        out.append(Entry(KIND_ADAPTER, a, (now if ongoing else b), b - a, ongoing=ongoing,
                         name=names.get(a, "")))
    return out


def adapter_known_from(events, st: float, et: float) -> float:
    """From when the adapter record says anything in [st, et] (``et``: nothing known) - the Adapter
    lane draws "Connected" only from there, never over time no adapter's state is known."""
    return _adapter_ups(events, st, et)[2] if events else et


def _adapter_ups(events, st: float, et: float) -> Tuple[List[Span], Dict[float, str], float]:
    """(spans some physical adapter had a link, adapter name per down time, known from)."""
    per: Dict[int, List[Any]] = {}
    for ev in sorted(events, key=lambda e: (e.ts, e.iface_id)):
        per.setdefault(ev.iface_id, []).append(ev)
    ups: List[Span] = []
    names: Dict[float, str] = {}
    known_from = et
    for evs in per.values():
        if not any(e.up for e in evs):
            continue   # never had a link in the record: not part of the connection
        first = evs[0]
        known_from = min(known_from, max(st, float(first.ts)))
        up_since: Optional[float] = None
        for e in evs:
            t = max(st, float(e.ts))
            if e.up and up_since is None:
                up_since = t
            elif not e.up:
                if up_since is not None:
                    ups.append((up_since, t))
                    up_since = None
                names.setdefault(t, e.name)
        if up_since is not None:
            ups.append((up_since, et))
    return ups, names, known_from


# ----------------------------------------------------------------------------------------------- read

def _empty(st: float, et: float, cfg: Mapping[str, Any], ok: bool, pending: bool = False) -> ConnectionHistory:
    return ConnectionHistory(
        start=st, end=et, ok=ok, latency_enabled=bool(cfg.get("latency_enabled", True)),
        public_enabled=bool(cfg.get("latency_public_enabled", False)),
        host=str(cfg.get("latency_public_host", "1.1.1.1") or "1.1.1.1"),
        summary=Summary(HOP_OFF, 0, 0.0, None), lanes=(), entries=(), app_off=(), asleep=(),
        unknown_before=None, series=(), bin_seconds=1, reach_before=None, router_silent=False,
        has_data=False, pending_upgrade=pending)


def graph_bin_seconds(st: float, et: float) -> int:
    lat = constants.network.latency
    return max(int(lat.OUTAGE_CYCLE_SEC), int((et - st) // max(1, constants.network.history.GRAPH_BINS)) or 1)


def read_connection_history(ws, start: datetime, end: datetime, config: Mapping[str, Any],
                            state=None, now: Optional[float] = None) -> ConnectionHistory:
    """The connection history for [start, end] (see the module docstring). ``config``: a snapshot of
    the app config (latency_enabled, latency_public_enabled, latency_public_host). ``state``: the live
    ``ConnState`` when the read was asked for - the live edge (an outage it still holds is "ongoing",
    and one whose rows have not reached the database yet is listed from it). Never raises for a read
    that fails: ``ok`` False instead."""
    from netspeedtray.core.connection_state import ConnKind, EV_NO_ROUTE, EV_ROUTER_SILENT, OUTAGE_KINDS
    from netspeedtray.utils import summaries as S
    st, et = start.timestamp(), end.timestamp()
    now = float(now if now is not None else et)
    if ws is None or not getattr(ws, "db_worker", None):
        return _empty(st, et, config, ok=False)
    latency_enabled = bool(config.get("latency_enabled", True))
    public = bool(config.get("latency_public_enabled", False))
    lat = constants.network.latency
    conn = constants.network.connection
    hcon = constants.network.history
    gw, an = lat.STAT_GW_TIMEOUT, lat.STAT_ANCHOR_TIMEOUT
    win_no, win_lim = conn.STAT_WINDOWS_NO_INTERNET, conn.STAT_WINDOWS_LIMITED
    reader = getattr(ws, "history_reader", None)
    available = getattr(ws, "usage_history_available", None)
    if callable(available) and not available():
        # A 2.1 (v7) file whose upgrade is deferred records no sessions, link events or Windows lane.
        return _empty(st, et, config, ok=False, pending=True)

    # 1. The summary: the Overview's own call.
    events = window_outages(ws, start, end, latency_enabled, public)

    # 2. Per-hop drops (each hop's own runs) and the list's outages: both hops merged, but only those
    # the summary counts - an outage holding a run of the counted hop (one run per hop per outage, so
    # the list has exactly the summary's count of drop rows). The other hop's lone runs (a router that
    # stops answering ping while the internet answers; the internet before its check was turned off)
    # stay on that hop's lane.
    loss = ws.get_loss_history([gw, an], start, end) or {}
    gw_rows, an_rows = list(loss.get(gw, []) or []), list(loss.get(an, []) or [])
    hop_runs = {LANE_ROUTER: S.monitor_outages(gw_rows)["outages"],
                LANE_INTERNET: S.monitor_outages(an_rows)["outages"]}
    counted = 1 if public else 0   # index of the counted hop's series in the merge below
    merged = [o for o in S.monitor_outages(gw_rows, an_rows)["outages"] if counted in o["hops"]]

    spans = reader.metric_spans([gw, an, win_no, win_lim], start, end) if reader is not None else None
    coverage = reader.coverage(start, end) if reader is not None else None
    measured = reader.measured_spans(start, end) if reader is not None else None
    links = reader.link_events(start, end, physical_only=True) if reader is not None else None
    bin_s = graph_bin_seconds(st, et)
    bins = (reader.metric_bins([_RTT_FOR[LANE_ROUTER], gw, _RTT_FOR[LANE_INTERNET], an], start, end, bin_s)
            if reader is not None else None) or {}

    # 3. The live edge: an outage the state still holds.
    live_drop = None
    live_windows = None
    if state is not None:
        if state.kind in OUTAGE_KINDS and state.kind != ConnKind.DISCONNECTED and state.drop:
            live_drop = (float(state.drop[0]), state.hop)
        # Never the "join" verdict (no internet since the network was joined): not recorded, not listed.
        if state.kind in (ConnKind.WINDOWS_NO_INTERNET, ConnKind.WINDOWS_LIMITED) and state.since_ts:
            live_windows = (float(state.since_ts),
                            KIND_WINDOWS_LIMITED if state.kind == ConnKind.WINDOWS_LIMITED else KIND_WINDOWS)
    lag = float(hcon.ONGOING_LAG_SEC)
    match = float(hcon.ENTRY_MATCH_SEC)
    hop_name = {0: LANE_ROUTER, 1: LANE_INTERNET}
    from netspeedtray.core.latency_probe import HOP_ANCHOR

    entries: List[Entry] = []
    for o in merged:
        s0, until = _epoch(o["start"]), float(o["until"])
        ongoing = (live_drop is not None and abs(s0 - live_drop[0]) <= match and until >= now - lag)
        entries.append(Entry(KIND_DROP, s0, now if ongoing else until, float(o["down_seconds"]),
                             tuple(hop_name[h] for h in o["hops"]), ongoing,
                             drops=int(o.get("hop_runs", {}).get(counted, 1))))
    if live_drop is not None and not any(e.ongoing for e in entries) \
            and live_drop[0] >= st and not any(e.start <= live_drop[0] <= e.until + lag for e in entries):
        hop = LANE_INTERNET if live_drop[1] == HOP_ANCHOR else LANE_ROUTER
        entries.append(Entry(KIND_DROP, live_drop[0], now, max(0.0, now - live_drop[0]), (hop,), True))

    # Windows' verdict: its own spans, never a drop.
    win_blocks: List[Tuple[float, float, str]] = []
    if spans is not None:
        for stat, kind in ((win_no, KIND_WINDOWS), (win_lim, KIND_WINDOWS_LIMITED)):
            for a, b in spans.get(stat, ()) or ():
                b = b + max(0.0, float(lat.OUTAGE_CYCLE_SEC) - float(conn.RAW_ROW_SPAN_SEC))
                b = min(b, et)
                ongoing = (live_windows is not None and live_windows[1] == kind
                           and a - match <= live_windows[0] <= b + lag and b >= now - lag)
                until = now if ongoing else b
                entries.append(Entry(kind, a, until, until - a, ongoing=ongoing))
                win_blocks.append((a, until, kind))
    if live_windows is not None and live_windows[0] >= st and not any(
            e.kind == live_windows[1] and e.ongoing for e in entries):
        a = live_windows[0]
        entries.append(Entry(live_windows[1], a, now, max(0.0, now - a), ongoing=True))
        win_blocks.append((a, now, live_windows[1]))

    # Adapters.
    adapter = adapter_disconnects(links or [], st, et, measured, now) if links else []
    entries.extend(adapter)

    # 4. Lanes: only those with data in the range.
    def measured_for(stat: str) -> Optional[Tuple[Span, ...]]:
        if spans is None:
            return None
        cycle_tail = max(0.0, float(lat.OUTAGE_CYCLE_SEC) - float(conn.RAW_ROW_SPAN_SEC))
        return tuple((a, min(et, b + cycle_tail)) for a, b in spans.get(stat, ()) or ())

    lanes: List[Lane] = []
    for key, stat, rows in ((LANE_ROUTER, gw, gw_rows), (LANE_INTERNET, an, an_rows)):
        m = measured_for(stat)
        blocks = tuple((_epoch(o["start"]), float(o["until"]), KIND_DROP) for o in hop_runs[key])
        live_here = [e for e in entries if e.kind == KIND_DROP and e.ongoing and key in e.hops]
        if live_here:
            blocks = tuple(b for b in blocks if not any(abs(b[0] - e.start) <= match for e in live_here)) \
                + tuple((e.start, e.until, KIND_DROP) for e in live_here)
        if (m or blocks or rows):
            lanes.append(Lane(key, tuple(sorted(blocks)), m))
    if win_blocks:
        # Windows' verdict is recorded on the connection-check cycle (the router hop's), so the time
        # that hop was checked is the time this lane could have shown something.
        lanes.append(Lane(LANE_WINDOWS, tuple(sorted(win_blocks)), measured_for(gw)))
    if links:
        # "Connected" only from when some adapter's state is known (an unused port's lone "down", or a
        # link whose earlier "up" has aged out, says nothing): before that, not checked.
        known = adapter_known_from(links, st, et)
        lanes.append(Lane(LANE_ADAPTER, tuple((e.start, e.until, KIND_ADAPTER) for e in adapter),
                          tuple(_clip(list(measured), known, et)) if measured is not None else None))

    # 5. App off / asleep / unknown.
    app_off: List[Span] = []
    asleep: List[Span] = []
    unknown_before = None
    if coverage is not None:
        known_from = float(coverage.start_ts + coverage.unknown_seconds)
        if coverage.unknown_seconds > 0:
            unknown_before = known_from
        app_off = _complement(list(coverage.sessions), known_from, float(coverage.end_ts))
        if measured is not None:   # inside a session, yet nothing measured: the PC slept (or stalled)
            asleep = _intersect(_complement(list(measured), st, float(coverage.end_ts)),
                                list(coverage.sessions))

    # 6. Graph series.
    series = []
    for key, stat in ((LANE_ROUTER, gw), (LANE_INTERNET, an)):
        rtt = tuple((int(t), float(avg)) for t, avg, _pk in bins.get(_RTT_FOR[key], []) or [])
        lossb = tuple((int(t), float(pk)) for t, _avg, pk in bins.get(stat, []) or [])
        if rtt or lossb:
            series.append(GraphSeries(key, rtt, lossb))

    # 7. The edge notes.
    reach = None
    if reader is not None:
        floor = reader.loss_rollup_floor()
        if floor is None:
            floor = datetime.fromtimestamp(et - constants.data.MINUTE_TIER_RETENTION_SECONDS)
        if st < floor.timestamp() - hcon.REACH_NOTE_MIN_SEC:
            reach = floor
    router_silent = bool(state is not None and latency_enabled and (
        EV_ROUTER_SILENT in (state.evidence or ())
        or (state.kind == ConnKind.CANT_CHECK and EV_NO_ROUTE in (state.evidence or ()))))
    has_data = bool(entries or any(ln.measured for ln in lanes if ln.key in (LANE_ROUTER, LANE_INTERNET))
                    or gw_rows or an_rows)
    internet = next((ln for ln in lanes if ln.key == LANE_INTERNET), None)
    internet_checked = bool(an_rows or (internet is not None and internet.measured))
    entries.sort(key=lambda e: (e.start, e.kind), reverse=True)
    return ConnectionHistory(
        start=st, end=et, ok=spans is not None, latency_enabled=latency_enabled,
        public_enabled=public, host=str(config.get("latency_public_host", "1.1.1.1") or "1.1.1.1"),
        summary=_summary(events), lanes=tuple(lanes), entries=tuple(entries), app_off=tuple(app_off),
        asleep=tuple(asleep), unknown_before=unknown_before, series=tuple(series), bin_seconds=bin_s,
        reach_before=reach, router_silent=router_silent, has_data=has_data,
        internet_checked=internet_checked)


def entry_for(entries: Sequence[Entry], outage_id: Optional[int]) -> Optional[int]:
    """The index of the entry a notification's outage id (its start, epoch s) names: the one it falls
    in, else the nearest start within ENTRY_MATCH_SEC; measured drops win over Windows / adapter rows
    at the same time. None when none matches (or no id)."""
    if not outage_id:
        return None
    oid = float(outage_id)
    match = float(constants.network.history.ENTRY_MATCH_SEC)
    best, best_key = None, None
    for i, e in enumerate(entries):
        inside = e.start - match <= oid <= e.until + match
        if not inside:
            continue
        key = (0 if e.kind == KIND_DROP else 1, abs(e.start - oid))
        if best_key is None or key < best_key:
            best, best_key = i, key
    return best
