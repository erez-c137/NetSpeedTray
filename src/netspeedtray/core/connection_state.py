"""
ConnectionState - the ONE connection state the widget mark, the drop notifications and the
connection history read (2.3 design §1.1). Pure logic on the GUI thread: no I/O, no network, no
strings; every clock is injectable.

Inputs: each ``LatencySample`` (from the widget's ``_on_latency``, after it has persisted the sample),
Windows' own verdict from the stats tick (``WindowsVerdict``, read by ``ConnectivityWatcher`` on the
stats worker), start / resume / network-change notices and the latency config. Output: an immutable
``ConnState`` and a ``changed`` signal whenever it changes.

One drop definition everywhere. A hop's drop is the persisted rule, from the persisted values:
``LostRuns`` counts each hop's lost cycles in a row exactly as the history's lost-run metric is
written (the widget's persistence steps the SAME object), and ``summaries.monitor_outages``' rules -
``OUTAGE_LOST_FRACTION``, ``OUTAGE_MIN_CYCLES``, ``OUTAGE_GAP_SLACK_SEC``, ``OUTAGE_HOP_JOIN_SEC`` - decide
when a run is a drop, when it ends and when two hops' runs are one outage. So the live state and
the history's drop list are the same events by construction (pinned by test_connection_state_agreement).

Kinds, highest priority first when several hold:
  DISCONNECTED > ROUTER_LOST > INTERNET_LOST > WINDOWS_NO_INTERNET(_JOIN) > WINDOWS_LIMITED
  > CANT_CHECK > OK. NOT_CHECKED (checks off) and STARTING (start / resume / network change, until a
  measured cycle) override everything. ``since_ts`` is kept across an escalation inside one outage.

Windows' verdict is a one-way hint, used only with the internet check OFF: it can add "Windows
reports no internet" / "limited"; ``InternetAccess`` never produces a claim. It is ignored when
Windows' active probing is off (stand-down) or when it reports no internet profile while our router
answers. "No internet" counts as an EDGE only when Windows said ``InternetAccess`` on the same
network earlier this session; otherwise it is the quieter ``_JOIN`` kind (Pi-hole / blocked-probe
networks read LocalAccess from the moment they join).
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, Dict, NamedTuple, Optional, Set, Tuple

from PyQt6.QtCore import QObject, pyqtSignal

from netspeedtray import constants

HOP_GATEWAY = "gateway"     # the same strings as latency_probe.HOP_GATEWAY / HOP_ANCHOR
HOP_ANCHOR = "anchor"


class ConnKind:
    """The state's kinds (plain strings: comparable, loggable, stable for later /metrics use)."""
    NOT_CHECKED = "not_checked"
    STARTING = "starting"
    OK = "ok"
    CANT_CHECK = "cant_check"
    DISCONNECTED = "disconnected"
    ROUTER_LOST = "router_lost"
    INTERNET_LOST = "internet_lost"
    WINDOWS_NO_INTERNET = "windows_no_internet"
    WINDOWS_NO_INTERNET_JOIN = "windows_no_internet_join"
    WINDOWS_LIMITED = "windows_limited"


# Kinds that are one outage: since_ts carries across them (router lost -> cable out is ONE outage).
OUTAGE_KINDS = frozenset({ConnKind.DISCONNECTED, ConnKind.ROUTER_LOST, ConnKind.INTERNET_LOST})
WINDOWS_KINDS = frozenset({ConnKind.WINDOWS_NO_INTERNET, ConnKind.WINDOWS_NO_INTERNET_JOIN,
                           ConnKind.WINDOWS_LIMITED})

# ConnState.evidence tokens: what the state rests on (for the hover card / detail lines; no strings).
EV_ROUTER_OK = "router_ok"                    # the router's last measured cycle answered
EV_INTERNET_OK = "internet_ok"                # the internet check's last measured cycle answered
EV_INTERNET_UNCHECKED = "internet_unchecked"  # the internet check is on, but has nothing measured yet
EV_ROUTER_SILENT = "router_silent"            # a router exists but has never answered ping (F6)
EV_NO_ROUTE = "no_route"                      # no default route through a router
EV_WINDOWS_STAND_DOWN = "windows_stand_down"  # Windows' verdict ignored: probing off / no profile
EV_WINDOWS_NO_INTERNET = "windows_no_internet"  # Windows says no internet (a detail only, e.g. while
#                                                 our own internet check answers - never the state)


class WindowsVerdict(NamedTuple):
    """Windows' own connectivity verdict, as ``stats["conn_windows"]`` carries it.

    ``level``: the internet profile's NetworkConnectivityLevel (0 None, 1 LocalAccess,
    2 ConstrainedInternetAccess, 3 InternetAccess), or None when Windows has NO internet profile.
    ``profile_key``: identifies the network (adapter id + network id) for the edge rule, or None.
    ``stand_down``: Windows' active probing is off (EnableActiveProbing=0 / NoActiveProbe=1)."""
    level: Optional[int]
    profile_key: Optional[str]
    stand_down: bool = False


@dataclass(frozen=True)
class ConnState:
    """One immutable reading of the connection state.

    ``since_ts``: wall-clock epoch seconds the current kind (or, for an outage, the outage) began -
    for a drop, the FIRST lost cycle's time, the same start the history lists. ``hop``: the hop a drop
    is on (HOP_GATEWAY / HOP_ANCHOR), else None. ``host``: the internet check's host while it is on.
    ``windows_level``: Windows' last reported level (None = no profile / not read). ``evidence``:
    EV_* tokens. ``drop``: (first lost, last lost) epoch seconds of the measured drop in progress -
    the one ``monitor_outages`` will list - or None."""
    kind: str
    since_ts: Optional[float] = None
    hop: Optional[str] = None
    host: Optional[str] = None
    windows_level: Optional[int] = None
    evidence: Tuple[str, ...] = ()
    drop: Optional[Tuple[float, float]] = None


def wall_now() -> float:
    """The wall clock the state and the persisted lost-run counter share (epoch seconds)."""
    return time.time()


def _gap_sec() -> int:
    """outage_summary's split: the next row starts more than the last row's span + the gap slack
    after it (``t - prev > span + max_gap``; a raw row's span is RAW_ROW_SPAN_SEC)."""
    return (constants.network.connection.RAW_ROW_SPAN_SEC
            + constants.network.latency.OUTAGE_GAP_SLACK_SEC)


@dataclass
class _Run:
    count: int = 0                       # lost cycles in a row (the lost-run metric's value)
    start_ts: Optional[int] = None       # the run's first lost row
    last_bad_ts: Optional[int] = None    # its latest lost row
    last_row_ts: Optional[int] = None    # this hop's latest row of any value
    # The run began right after a measured, answered row of this hop (no history gap between them).
    # False for a run that opened the series - the first row ever, or the first after a gap split
    # (a sleep, the app off, checks off): its lost cycles then have no reply before them to lean on.
    follows_reply: bool = False


class LostRuns:
    """Per hop, lost checks in a row - the value of the persisted lost-run metric (2.2.3 F7) and the
    live state's drop counter, as ONE object (the widget steps it once per sample and both read it).

    The rule is the history's raw-tier rule (``summaries._loss_runs`` with ``monitor_outages``'
    constants): a measured cycle with loss >= OUTAGE_LOST_FRACTION extends the run, a measured cycle
    below it ends it, and a cycle with NO row (not measured) neither extends nor ends it - unless no
    row came for longer than RAW_ROW_SPAN_SEC + OUTAGE_GAP_SLACK_SEC (31 s), where the history splits
    the run too. (Until 2.3 a
    not-measured cycle ended the in-memory run while the raw tier's reading carried it on, so "lost,
    not measured, lost" was a drop raw and not at the minute tier.) Timestamps are whole epoch seconds,
    as the rows are stored."""

    def __init__(self) -> None:
        self._runs: Dict[str, _Run] = {}

    def run(self, stat: str) -> _Run:
        r = self._runs.get(stat)
        if r is None:
            r = self._runs[stat] = _Run()
        return r

    def count(self, stat: str) -> int:
        r = self._runs.get(stat)
        return r.count if r is not None else 0

    def step(self, stat: str, loss: Optional[float], ts: float) -> int:
        """One cycle of ``stat``'s loss series (``loss`` None = not measured, no row). Returns the run
        length to persist beside the row (0 = none)."""
        r = self.run(stat)
        if loss is None:
            return r.count
        t = int(ts)
        lat = constants.network.latency
        fresh = r.last_row_ts is not None and t - r.last_row_ts <= _gap_sec()
        if not fresh:
            r.count = 0   # nothing recorded for too long (or ever): the history splits here
        r.last_row_ts = t
        if float(loss) >= lat.OUTAGE_LOST_FRACTION:
            if r.count == 0:
                r.start_ts = t
                r.follows_reply = fresh   # count 0 with a fresh row before: that row answered
            r.count += 1
            r.last_bad_ts = t
        else:
            r.count = 0
        return r.count

    def answering(self, stat: str, now: float) -> bool:
        """The hop reads as answering: its latest row answered, or it has lost fewer than
        OUTAGE_MIN_CYCLES in a row right after one that did (a blip, not yet a drop). A lost row with
        no answered row before it - the first after a start, a wake or any history gap - is never
        "answering": that hop has no reply to vouch for it yet (the VM sleep test, 2026-12-23: the
        first post-wake cycle, 100% lost, read "ok (router_ok)" for one cycle)."""
        if self.expired(stat, now):
            return False
        r = self.run(stat)
        if r.count == 0:
            return True
        return r.follows_reply and r.count < constants.network.latency.OUTAGE_MIN_CYCLES

    def expired(self, stat: str, now: float) -> bool:
        """No row for longer than the history's gap slack: a run open now is over (its next row,
        whatever it holds, starts a new one)."""
        r = self._runs.get(stat)
        return (r is None or r.last_row_ts is None
                or int(now) - r.last_row_ts > _gap_sec())

    def reset(self) -> None:
        self._runs.clear()


def _hop_stats() -> Dict[str, str]:
    lat = constants.network.latency
    return {HOP_GATEWAY: lat.STAT_GW_TIMEOUT, HOP_ANCHOR: lat.STAT_ANCHOR_TIMEOUT}


@dataclass
class _Outage:
    start: float
    last_bad: float
    reach: Dict[str, float] = field(default_factory=dict)   # hop -> last lost row + hop-join slack
    open: bool = True


# ConnectionState.disrupted reasons: what reset the measurements' footing (start / wake / new network).
DISRUPT_START = "start"
DISRUPT_RESUME = "resume"
DISRUPT_NETWORK = "network"


class ConnectionState(QObject):
    """The state machine (see the module docstring). GUI thread only."""

    changed = pyqtSignal(object)   # ConnState
    # App start (or the checks turned on), a resume from sleep (the system's notice or the probe's
    # own sleep detector) or a new primary route - emitted EVEN while an outage holds the state (the
    # state itself then stays put). The drop notifications' quiet window reads it (C1a): one source
    # for "something just changed under the measurements", never a second detector.
    disrupted = pyqtSignal(str)

    def __init__(self, enabled: bool = True, public_enabled: bool = False, host: str = "1.1.1.1",
                 clock: Optional[Callable[[], float]] = None,
                 mono: Optional[Callable[[], float]] = None, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._clock = clock or (lambda: wall_now())
        self._mono = mono or time.monotonic
        self._enabled = bool(enabled)
        self._public = bool(public_enabled)
        self._host = str(host or "")
        self._own_runs = LostRuns()
        self._runs = self._own_runs
        self._outage: Optional[_Outage] = None
        self._sample = None                           # the last LatencySample
        self._starting_since: Optional[float] = None  # monotonic; None = not starting
        self._in_quiet = False                        # the last sample was in the probe's quiet window
        self._link_down_cycles = 0
        self._link_down_since: Optional[float] = None
        self._disconnected = False
        self._verdict: Optional[WindowsVerdict] = None
        self._win_class: Optional[str] = None
        self._win_key: Optional[str] = None
        self._win_since_mono = 0.0
        self._win_since_wall = 0.0
        self._internet_keys: Set[str] = set()         # networks Windows said InternetAccess on
        self._win_failed_since: Optional[float] = None  # monotonic: reads failing since (None = ok)
        self._link_up_cycles = 0
        self._state = ConnState(ConnKind.NOT_CHECKED, self._clock())
        if self._enabled:
            self._begin_starting()
        self._evaluate()

    # --- reading -----------------------------------------------------------------------------------
    @property
    def state(self) -> ConnState:
        return self._state

    @property
    def runs(self) -> LostRuns:
        return self._runs

    # --- inputs -------------------------------------------------------------------------------------
    def set_config(self, enabled: bool, public_enabled: bool, host: str) -> None:
        """The latency config (startup and every settings apply)."""
        enabled, public_enabled, host = bool(enabled), bool(public_enabled), str(host or "")
        was_enabled = self._enabled
        # The internet check switched off / to another host: its rows stop (or wait for the new host
        # to answer, F6). Its run is left to the history's own gap rule (LostRuns.expired), so a
        # quick off-on reads exactly as monitor_outages reads the rows.
        self._enabled, self._public, self._host = enabled, public_enabled, host
        if not enabled:
            self._reset_measurements()
        elif not was_enabled:
            self._reset_measurements()
            self._begin_starting()
            self.disrupted.emit(DISRUPT_START)
        self._evaluate()

    def note_start(self, reason: str = DISRUPT_START) -> None:
        """App start (the constructor already does this) or a fresh probe."""
        if self._enabled:
            self._begin_starting()
            self.disrupted.emit(reason)
            self._evaluate()

    def note_resume(self) -> None:
        """Resume from sleep: "starting" until the first measured cycle (the probe's quiet window)."""
        self.note_start(DISRUPT_RESUME)

    def note_network_change(self) -> None:
        """A new primary route (the probe re-resolves its gateway). A Windows verdict kept only across
        failed reads belongs to the old network: dropped."""
        if self._win_failed_since is not None:
            self._clear_windows()
        self.note_start(DISRUPT_NETWORK)

    def on_sample(self, sample, ts: Optional[float] = None, runs: Optional[LostRuns] = None) -> None:
        """One LatencySample. ``runs``: the widget's LostRuns, ALREADY stepped with this sample by
        its persistence (the one counter both read). Without it the state steps its own (tests and
        stand-alone use)."""
        if not self._enabled:
            return
        now = self._clock() if ts is None else float(ts)
        stats = _hop_stats()
        if runs is None:
            runs = self._own_runs
            runs.step(stats[HOP_GATEWAY], sample.gw_loss_to_record, now)
            if self._public:
                runs.step(stats[HOP_ANCHOR], sample.anchor_loss_to_record, now)
        self._runs = runs
        self._sample = sample
        measured = (sample.gw_loss_to_record is not None
                    or (self._public and sample.anchor_loss_to_record is not None))
        quiet = bool(getattr(sample, "quiet_window", False))
        if measured:
            self._starting_since = None
        elif quiet and not self._in_quiet:
            self._begin_starting()   # the probe's own sleep detector opened the quiet window
        opened_quiet = quiet and not self._in_quiet
        self._in_quiet = quiet
        if opened_quiet:
            self.disrupted.emit(DISRUPT_RESUME)
        # Disconnected: the adapter has no link for OUTAGE_MIN_CYCLES cycles in a row, counted
        # outside the wake-up quiet window (reconnecting after sleep is not "disconnected").
        link_down = bool(getattr(sample, "link_down", False))
        if link_down:
            self._link_up_cycles = 0
        if link_down and not quiet:
            if self._link_down_cycles == 0:
                self._link_down_since = now
            self._link_down_cycles += 1
            if self._link_down_cycles >= constants.network.latency.OUTAGE_MIN_CYCLES:
                self._disconnected = True
        elif not link_down:
            self._link_down_cycles = 0
            self._link_up_cycles += 1
            if self._disconnected and (
                    self._router_answered(sample) or self._router_silent(sample)
                    or self._link_up_cycles >= constants.network.latency.OUTAGE_MIN_CYCLES):
                # Link back and the router replies, or can't be asked - or the link has been back
                # for OUTAGE_MIN_CYCLES whatever the router does: then the normal rules say what is
                # known (router lost if a router that answered stays silent, "can't check" with no
                # route), never a disconnect that cannot end. (Until 2.3.0-alpha.2 only a missing
                # route ended it: a link back to a dead router read "Disconnected" for good.)
                self._disconnected = False
        self._update_outage(now)
        self._evaluate(now)

    def on_windows(self, verdict: Optional[WindowsVerdict]) -> None:
        """Windows' verdict from the stats tick (None = could not be read)."""
        if not self._enabled:
            return
        now_m = self._mono()
        if verdict is not None:
            level = verdict.level
            key = verdict.profile_key
            c = constants.network.connection
            if level == c.WINDOWS_LEVEL_INTERNET and key:
                self._internet_keys.add(key)
            if level is None:
                cls = "no_profile"
            elif level in (c.WINDOWS_LEVEL_NONE, c.WINDOWS_LEVEL_LOCAL):
                cls = "no_internet"
            elif level == c.WINDOWS_LEVEL_CONSTRAINED:
                cls = "limited"
            else:
                cls = "internet"
            if cls != self._win_class or key != self._win_key:
                self._win_class, self._win_key = cls, key
                self._win_since_mono, self._win_since_wall = now_m, self._clock()
            self._win_failed_since = None
            self._verdict = verdict
        else:
            # A failed read (the watcher returns None) keeps the last verdict - and its hold - for
            # WINDOWS_STALE_SEC: one transient failure must not restart the 10 s hold and flap the
            # state. Longer, or a network change, and the verdict is gone.
            if self._win_failed_since is None:
                self._win_failed_since = now_m
            if now_m - self._win_failed_since > constants.network.connection.WINDOWS_STALE_SEC:
                self._clear_windows()
        self._evaluate()

    def _clear_windows(self) -> None:
        self._verdict = None
        self._win_class = self._win_key = None

    def tick(self) -> None:
        """Time passes (the stats tick): holds, the starting cap and run expiry are re-checked."""
        if self._enabled:
            self._update_outage(self._clock())
            self._evaluate()

    # --- internals ----------------------------------------------------------------------------------
    def _begin_starting(self) -> None:
        """Start / resume / network change: "starting" until a measured cycle - but never over an
        outage or a disconnect in progress. A lost route fires a primary-route change; starting there
        read "router lost -> starting -> router lost", which a notifier would take for a restore and
        a new drop. The drop's own rows (or their absence past the gap slack) end it instead."""
        if self._state.kind in OUTAGE_KINDS and self._enabled:
            return
        self._starting_since = self._mono()
        self._link_down_cycles = 0

    def _reset_measurements(self) -> None:
        self._own_runs.reset()
        self._runs = self._own_runs
        self._outage = None
        self._sample = None
        self._starting_since = None
        self._in_quiet = False
        self._link_down_cycles = 0
        self._link_down_since = None
        self._disconnected = False
        self._link_up_cycles = 0
        self._clear_windows()
        self._win_failed_since = None

    @staticmethod
    def _router_answered(sample) -> bool:
        loss = sample.gw_loss_to_record
        return loss is not None and loss < constants.network.latency.OUTAGE_LOST_FRACTION

    @staticmethod
    def _router_silent(sample) -> bool:
        """A router exists and was pinged, but has never answered since the network changed (F6)."""
        return bool(sample.gw_sent) and not sample.gw_answered and not sample.gw_excluded

    def _hop_dropping(self, hop: str, now: float) -> bool:
        stat = _hop_stats()[hop]
        if hop == HOP_ANCHOR and not self._public:
            return False
        return (self._runs.count(stat) >= constants.network.latency.OUTAGE_MIN_CYCLES
                and not self._runs.expired(stat, now))

    def _update_outage(self, now: float) -> None:
        """monitor_outages' clustering, live: qualifying runs of different hops that overlap - or one
        starting within RAW_ROW_SPAN_SEC + OUTAGE_HOP_JOIN_SEC of the other's last lost row - are one
        outage."""
        lat = constants.network.latency
        stats = _hop_stats()
        active = {hop: self._runs.run(stats[hop]) for hop in (HOP_GATEWAY, HOP_ANCHOR)
                  if self._hop_dropping(hop, now)}
        o = self._outage
        if not active:
            if o is not None:
                o.open = False
            return
        if o is None or not o.open:
            joins = o is not None and any(
                other != hop and run.start_ts <= reach
                for hop, run in active.items() for other, reach in o.reach.items())
            if not joins:
                first = min(r.start_ts for r in active.values())
                o = self._outage = _Outage(start=first, last_bad=first)
            o.open = True
        for hop, run in active.items():
            o.start = min(o.start, run.start_ts)
            o.last_bad = max(o.last_bad, run.last_bad_ts)
            # outage_summary's reach: the run's last row + its span + the hop-join slack (11 s raw).
            reach = run.last_bad_ts + constants.network.connection.RAW_ROW_SPAN_SEC + lat.OUTAGE_HOP_JOIN_SEC
            o.reach[hop] = max(o.reach.get(hop, 0.0), reach)

    def _router_fresh_good(self, now: float) -> bool:
        s = self._sample
        stat = _hop_stats()[HOP_GATEWAY]
        # A cycle with no default route at all is not "router OK", however fresh its last row.
        no_route = s is not None and not s.gw_sent and not s.gw_excluded
        return s is not None and not no_route and self._runs.answering(stat, now)

    def _anchor_fresh_good(self, now: float) -> bool:
        stat = _hop_stats()[HOP_ANCHOR]
        return self._public and self._runs.answering(stat, now)

    def _starting(self) -> bool:
        if self._starting_since is None:
            return False
        elapsed = self._mono() - self._starting_since
        if elapsed >= constants.network.connection.STARTING_CAP_SEC:
            self._starting_since = None
            return False
        s = self._sample
        if (elapsed >= constants.network.latency.RESUME_QUIET_SEC and not self._in_quiet
                and (self._disconnected or (s is not None and self._router_silent(s)))):
            # Past the quiet window with a conclusive answer that is not a measurement: say it.
            self._starting_since = None
            return False
        return True

    def _windows_kind(self, now: float, evidence: list) -> Optional[str]:
        v = self._verdict
        if v is None or self._win_class is None:
            return None
        c = constants.network.connection
        if self._win_class == "no_internet" and self._public:
            evidence.append(EV_WINDOWS_NO_INTERNET)   # our own check wins; Windows is a detail
        if self._public:
            return None
        s = self._sample
        router_ok = self._router_fresh_good(now)
        # The design (§1.1) says "router answering". This ALSO allows a router that has never answered
        # ping since the network changed (F6 "can't check"): the S6 decision table's last row - Windows'
        # verdict is then the only signal there is. A router that WAS answering and stopped is a
        # drop of ours (router lost / disconnected), which outranks Windows anyway.
        if not (router_ok or (s is not None and self._router_silent(s))):
            return None   # no router evidence: Windows adds nothing (its verdict needs ours)
        if v.stand_down or self._win_class == "no_profile":
            # Probing is off, or no internet profile while our router answers (odd VPN / virtual
            # setups): say nothing rather than guess.
            evidence.append(EV_WINDOWS_STAND_DOWN)
            return None
        if self._win_class not in ("no_internet", "limited"):
            return None
        if self._mono() - self._win_since_mono < c.WINDOWS_HOLD_SEC:
            return None
        if self._win_class == "limited":
            return ConnKind.WINDOWS_LIMITED
        if self._win_key and self._win_key in self._internet_keys:
            return ConnKind.WINDOWS_NO_INTERNET
        return ConnKind.WINDOWS_NO_INTERNET_JOIN

    def _evaluate(self, now: Optional[float] = None) -> None:
        now = self._clock() if now is None else now
        prev = self._state
        evidence: list = []
        hop = None
        drop = None
        o = self._outage
        if o is not None and o.open:
            drop = (float(o.start), float(o.last_bad))
        win_kind = None
        if not self._enabled:
            kind = ConnKind.NOT_CHECKED
            drop = None
        elif self._starting():
            kind = ConnKind.STARTING
        elif self._disconnected:
            kind = ConnKind.DISCONNECTED
        elif self._hop_dropping(HOP_GATEWAY, now):
            kind, hop = ConnKind.ROUTER_LOST, HOP_GATEWAY
        elif self._hop_dropping(HOP_ANCHOR, now):
            # The internet check failed twice in a row while the router did not (it answers, or
            # can't be asked - F6): the same event the history counts.
            kind, hop = ConnKind.INTERNET_LOST, HOP_ANCHOR
        else:
            win_kind = self._windows_kind(now, evidence)
            if win_kind is not None:
                kind = win_kind
            elif self._router_fresh_good(now):
                kind = ConnKind.OK
            else:
                kind = ConnKind.CANT_CHECK
        if self._enabled:
            s = self._sample
            if self._router_fresh_good(now):
                evidence.insert(0, EV_ROUTER_OK)
            elif s is not None and self._router_silent(s):
                evidence.insert(0, EV_ROUTER_SILENT)
            elif s is not None and not s.gw_sent and not s.gw_excluded:
                evidence.insert(0, EV_NO_ROUTE)
            if self._public:
                if self._anchor_fresh_good(now):
                    evidence.append(EV_INTERNET_OK)
                elif not self._hop_dropping(HOP_ANCHOR, now):
                    evidence.append(EV_INTERNET_UNCHECKED)
            if kind not in WINDOWS_KINDS and kind != ConnKind.OK:
                # The Windows lines are details of OK / Windows kinds only.
                evidence = [e for e in evidence if e not in (EV_WINDOWS_STAND_DOWN,)]

        # since_ts: an outage keeps its start across escalations; a drop starts at its first lost
        # cycle (the history's start); Windows kinds at the verdict's change; others on entry.
        if kind in OUTAGE_KINDS:
            starts = []
            if drop is not None:
                starts.append(drop[0])
            if kind == ConnKind.DISCONNECTED and self._link_down_since is not None:
                starts.append(self._link_down_since)
            if prev.kind in OUTAGE_KINDS and prev.since_ts is not None:
                starts.append(prev.since_ts)
            since = min(starts) if starts else now
        elif kind in WINDOWS_KINDS:
            since = self._win_since_wall
        elif kind == prev.kind and prev.since_ts is not None:
            since = prev.since_ts
        else:
            since = now
        v = self._verdict
        new = ConnState(kind=kind, since_ts=since, hop=hop,
                        host=self._host if (self._enabled and self._public) else None,
                        windows_level=(v.level if (v is not None and self._enabled) else None),
                        evidence=tuple(dict.fromkeys(evidence)), drop=drop)
        if new != prev:
            self._state = new
            self.changed.emit(new)
