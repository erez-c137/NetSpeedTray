"""
2.3 design §1.1 - ConnectionState, the one connection state C10 / C1a / C5 read. Table tests: scripted
LatencySample streams, a fake clock and fake Windows verdicts, one test per row of the §1.1 table plus
priority, since_ts across an escalation, 2-cycle entry / first-reply exit, the Windows edge rule,
stand-down, the wake-up quiet window and latency off. No network, no Qt event loop.
"""
import pytest

from netspeedtray import constants
from netspeedtray.core import connection_state as CS
from netspeedtray.core.connection_state import ConnKind as K, WindowsVerdict
from netspeedtray.core.latency_probe import LatencySample

LAT = constants.network.latency
CONN = constants.network.connection
T0 = 1_800_000_000.0
NET_A, NET_B = "adapter-1/net-a", "adapter-1/net-b"


def good(anchor=None):
    """A clean router cycle; ``anchor`` "good" / "lost" adds the internet check."""
    return _s("good", anchor)


def lost(anchor=None, **kw):
    return _s("lost", anchor, **kw)


def _s(gw, anchor=None, **kw):
    a = anchor is not None
    kw.setdefault("anchor_skipped", gw == "lost" and anchor == "lost")
    return LatencySample(
        gw_ms=3.0 if gw == "good" else None, anchor_ms=14.0 if anchor == "good" else None,
        gw_timed_out=gw == "lost", anchor_timed_out=anchor == "lost", anchor_enabled=a,
        gw_sent=4, gw_lost=4 if gw == "lost" else 0,
        anchor_sent=4 if a else 0, anchor_lost=4 if anchor == "lost" else 0, **kw)


def partial():
    """3 of 4 echoes lost: 0.75 >= OUTAGE_LOST_FRACTION, a lost cycle in the history too."""
    return LatencySample(gw_ms=4.0, anchor_ms=None, gw_timed_out=False, gw_sent=4, gw_lost=3)


def no_route(**kw):
    return LatencySample(gw_ms=None, anchor_ms=None, gw_timed_out=False, gw_sent=0, gw_lost=0, **kw)


def cable_out():
    """The route vanished under an answering router (route_outage): recorded lost, link down."""
    return lost(link_down=True)


def silent():
    """A router that has never answered since the network changed (F6): not measured."""
    return lost(gw_answered=False)


def quiet():
    """A lossy burst inside the wake-up quiet window: not measured."""
    return LatencySample(gw_ms=None, anchor_ms=None, gw_timed_out=True, gw_sent=0, gw_lost=0,
                         gw_excluded=True, quiet_window=True)


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


def make(clock, enabled=True, public=False):
    cs = CS.ConnectionState(enabled=enabled, public_enabled=public, host="1.1.1.1", clock=clock, mono=clock)
    seen = []
    cs.changed.connect(seen.append)
    cs.seen = seen
    return cs


def feed(cs, clock, *samples, every=3.0):
    for s in samples:
        cs.on_sample(s)
        clock.t += every
    return cs.state


def windows(cs, clock, level, key=NET_A, seconds=0.0, stand_down=False, every=1.0):
    """Windows' verdict on the stats tick, held for ``seconds``."""
    v = WindowsVerdict(level, key, stand_down)
    cs.on_windows(v)
    t_end = clock.t + seconds
    while clock.t < t_end:
        clock.t += every
        cs.on_windows(v)
    return cs.state


# --- NOT_CHECKED / STARTING / OK ----------------------------------------------------------------------

def test_latency_off_is_not_checked_and_ignores_everything(clock):
    cs = make(clock, enabled=False)
    feed(cs, clock, lost(), lost(), lost())
    windows(cs, clock, 1, seconds=30)
    assert cs.state.kind == K.NOT_CHECKED and cs.state.drop is None


def test_turning_checks_on_starts_then_first_measured_cycle_is_ok(clock):
    cs = make(clock, enabled=False)
    cs.set_config(True, False, "1.1.1.1")
    assert cs.state.kind == K.STARTING
    assert feed(cs, clock, good()).kind == K.OK
    assert CS.EV_ROUTER_OK in cs.state.evidence and CS.EV_INTERNET_OK not in cs.state.evidence


def test_ok_with_the_internet_check_names_both_hops(clock):
    cs = make(clock, public=True)
    st = feed(cs, clock, good("good"))
    assert st.kind == K.OK and st.host == "1.1.1.1"
    assert CS.EV_ROUTER_OK in st.evidence and CS.EV_INTERNET_OK in st.evidence


def test_internet_check_on_but_not_yet_measured_is_not_claimed(clock):
    cs = make(clock, public=True)
    st = feed(cs, clock, _s("good", "lost", anchor_answered=False))   # F6: never answered here
    assert st.kind == K.OK and CS.EV_INTERNET_UNCHECKED in st.evidence
    assert CS.EV_INTERNET_OK not in st.evidence


# --- ROUTER_LOST: 2-cycle entry, first-reply exit, since = first lost cycle ----------------------------

def test_router_lost_needs_two_lost_cycles_and_dates_from_the_first(clock):
    cs = make(clock)
    feed(cs, clock, good(), good())
    first = clock.t
    assert feed(cs, clock, lost()).kind == K.OK, "one lost cycle is a blip"
    st = feed(cs, clock, lost())
    assert st.kind == K.ROUTER_LOST and st.hop == CS.HOP_GATEWAY
    assert st.since_ts == first and st.drop == (first, first + 3)
    assert feed(cs, clock, good()).kind == K.OK, "the first reply ends it"
    assert cs.state.drop is None


def test_a_mostly_lost_cycle_is_still_lost(clock):
    """3 of 4 lost reads as lost in the history (>= OUTAGE_LOST_FRACTION), so it does not end the
    drop - the state follows the history, not "any reply"."""
    cs = make(clock)
    feed(cs, clock, good(), lost(), lost())
    assert feed(cs, clock, partial()).kind == K.ROUTER_LOST


def test_a_not_measured_cycle_neither_ends_nor_extends_a_drop(clock):
    cs = make(clock)
    feed(cs, clock, good(), lost(), lost())
    st = feed(cs, clock, LatencySample(gw_ms=None, anchor_ms=None, gw_timed_out=False, gw_sent=0,
                                       gw_lost=0, gw_excluded=True))
    assert st.kind == K.ROUTER_LOST and st.drop == (T0 + 3, T0 + 6)


def test_lost_unmeasured_lost_is_one_run(clock):
    """The persisted lost-run counter now reads the raw tier's way (fails with the 2.2.3 rule, where
    a not-measured cycle ended the run)."""
    runs = CS.LostRuns()
    stat = LAT.STAT_GW_TIMEOUT
    assert runs.step(stat, 1.0, T0) == 1
    assert runs.step(stat, None, T0 + 3) == 1
    assert runs.step(stat, 1.0, T0 + 6) == 2


def test_a_gap_splits_the_run_exactly_where_the_history_does():
    """outage_summary splits when ``t - prev > span + OUTAGE_GAP_SLACK_SEC`` with a raw row's span of
    1 s: 31 s still continues the run, 32 s splits it."""
    gap = CONN.RAW_ROW_SPAN_SEC + LAT.OUTAGE_GAP_SLACK_SEC
    stat = LAT.STAT_GW_TIMEOUT
    runs = CS.LostRuns()
    runs.step(stat, 1.0, T0)
    assert runs.step(stat, 1.0, T0 + gap) == 2
    runs = CS.LostRuns()
    runs.step(stat, 1.0, T0)
    assert runs.step(stat, 1.0, T0 + gap + 1) == 1


def test_the_raw_row_span_is_the_readers():
    from netspeedtray.core.db import history_reader
    assert CONN.RAW_ROW_SPAN_SEC == history_reader._LOSS_NATIVE_SPANS[0] == history_reader._LOSS_NATIVE_SPANS_V8[0]


def test_a_drop_with_no_rows_for_longer_than_the_slack_is_over(clock):
    cs = make(clock)
    feed(cs, clock, good(), lost(), lost())
    clock.t += LAT.OUTAGE_GAP_SLACK_SEC + 1
    cs.tick()
    assert cs.state.kind != K.ROUTER_LOST and cs.state.drop is None


# --- INTERNET_LOST ----------------------------------------------------------------------------------

def test_internet_lost_when_the_router_answers(clock):
    cs = make(clock, public=True)
    feed(cs, clock, good("good"))
    first = clock.t
    assert feed(cs, clock, good("lost")).kind == K.OK
    st = feed(cs, clock, good("lost"))
    assert st.kind == K.INTERNET_LOST and st.hop == CS.HOP_ANCHOR and st.since_ts == first
    assert CS.EV_ROUTER_OK in st.evidence
    assert feed(cs, clock, good("good")).kind == K.OK


def test_no_internet_lost_without_the_internet_check(clock):
    cs = make(clock, public=False)
    assert feed(cs, clock, good(), good("lost"), good("lost"), good("lost")).kind == K.OK


# --- DISCONNECTED + priority + since across escalation ------------------------------------------------

def test_disconnected_needs_two_cycles_and_leaves_on_link_and_reply(clock):
    cs = make(clock)
    feed(cs, clock, good())
    st = feed(cs, clock, no_route(link_down=True))
    assert st.kind == K.CANT_CHECK, "one cycle: not disconnected yet - and no route is not 'router OK'"
    assert feed(cs, clock, no_route(link_down=True)).kind == K.DISCONNECTED
    assert feed(cs, clock, no_route()).kind == K.DISCONNECTED, "link back, no reply yet"
    assert feed(cs, clock, good()).kind == K.OK


def test_priority_and_since_kept_across_escalation(clock):
    """Router lost -> cable out -> link back with the router still lost -> internet only: ONE outage,
    one since_ts, the highest kind at each moment."""
    cs = make(clock, public=True)
    feed(cs, clock, good("good"))
    start = clock.t
    assert feed(cs, clock, lost("lost"), lost("lost")).kind == K.ROUTER_LOST
    st = feed(cs, clock, cable_out(), cable_out())
    assert st.kind == K.DISCONNECTED and st.since_ts == start
    st = feed(cs, clock, good("lost"))
    assert st.kind == K.INTERNET_LOST and st.since_ts == start, "router back, internet still lost"
    assert st.drop[0] == start
    assert feed(cs, clock, good("good")).kind == K.OK


def test_router_lost_beats_internet_lost(clock):
    cs = make(clock, public=True)
    feed(cs, clock, good("good"))
    assert feed(cs, clock, lost("lost"), lost("lost")).kind == K.ROUTER_LOST


def test_an_internet_drop_soon_after_a_router_drop_is_the_same_outage(clock):
    """summaries' OUTAGE_HOP_JOIN_SEC: another hop's run starting within it is one outage."""
    cs = make(clock, public=True)
    feed(cs, clock, good("good"))
    start = clock.t
    feed(cs, clock, lost("lost"), lost("lost"), good("good"))
    st = feed(cs, clock, good("lost"), good("lost"))
    assert st.kind == K.INTERNET_LOST and st.since_ts == start and st.drop[0] == start


# --- CANT_CHECK / STARTING windows ---------------------------------------------------------------------

def test_a_silent_router_is_cant_check_after_the_quiet_window(clock):
    cs = make(clock)
    while clock.t - T0 < LAT.RESUME_QUIET_SEC - 3:
        assert feed(cs, clock, silent()).kind == K.STARTING
    feed(cs, clock, silent(), silent())
    st = cs.state
    assert st.kind == K.CANT_CHECK and CS.EV_ROUTER_SILENT in st.evidence and st.drop is None
    assert feed(cs, clock, good()).kind == K.OK


def test_no_route_ends_starting_at_the_cap(clock):
    cs = make(clock)
    while clock.t - T0 < CONN.STARTING_CAP_SEC - 3:
        assert feed(cs, clock, no_route()).kind == K.STARTING
    feed(cs, clock, no_route(), no_route())
    assert cs.state.kind == K.CANT_CHECK and CS.EV_NO_ROUTE in cs.state.evidence


def test_resume_quiet_window_is_starting_never_a_drop(clock):
    cs = make(clock)
    feed(cs, clock, good())
    cs.note_resume()
    for _ in range(6):
        assert feed(cs, clock, quiet()).kind == K.STARTING
    assert cs.state.drop is None
    # A real outage that outlasts the window is recorded - and shown - after it.
    assert feed(cs, clock, lost()).kind == K.OK, "measured: starting is over; one lost cycle"
    assert feed(cs, clock, lost()).kind == K.ROUTER_LOST


def _wake_with_router_still_lost(cs, clock, asleep=224.0):
    """The VM sleep test (2026-12-23, T2/T3): asleep for ``asleep`` s (no rows), a resume, then the
    probe's wake-up quiet window (not measured) - and the router is still unreachable."""
    clock.t += asleep
    cs.note_resume()
    start = clock.t
    while clock.t - start < LAT.RESUME_QUIET_SEC:
        feed(cs, clock, quiet())
    return len(cs.seen)


@pytest.mark.parametrize("lost_before", [48, 2, 1])
def test_a_fully_lost_cycle_right_after_waking_is_never_ok(clock, lost_before):
    """T2 (a drop held for minutes before the sleep), T3 (just entered it) and a blip: the sleep is a
    gap, so the lost-run counter restarts at 1 on the first post-wake row. That row is 100% lost - it
    must never read "ok (router_ok)" (it did for one 3 s cycle, opening and closing a phantom
    "back" between two drops). The second lost cycle is the drop, dated from the first."""
    cs = make(clock)
    feed(cs, clock, good(), *[lost()] * lost_before)
    mark = _wake_with_router_still_lost(cs, clock)
    first = clock.t
    st = feed(cs, clock, lost())
    assert cs.runs.count(LAT.STAT_GW_TIMEOUT) == 1, "the sleep split the run, as the history does"
    assert st.kind == K.CANT_CHECK and CS.EV_ROUTER_OK not in st.evidence
    feed(cs, clock, *[lost()] * 20)
    after = cs.seen[mark:]
    assert all(s.kind != K.OK for s in after), [s.kind for s in after]
    assert all(CS.EV_ROUTER_OK not in s.evidence for s in after)
    entered = [s for i, s in enumerate(after)
               if s.kind == K.ROUTER_LOST and (i == 0 or after[i - 1].kind != K.ROUTER_LOST)]
    assert len(entered) == 1, "one drop after the wake, never split by an OK cycle"
    assert cs.state.kind == K.ROUTER_LOST and cs.state.drop[0] == first
    assert feed(cs, clock, good()).kind == K.OK, "the first reply still ends it"


def test_a_lone_lost_cycle_right_after_waking_reads_cant_check_then_ok(clock):
    cs = make(clock)
    feed(cs, clock, good(), lost(), lost())
    _wake_with_router_still_lost(cs, clock)
    assert feed(cs, clock, lost()).kind == K.CANT_CHECK
    assert feed(cs, clock, good()).kind == K.OK


def test_a_lost_first_cycle_after_start_is_not_ok(clock):
    """App start with the router already down: no reply yet, so nothing to call OK."""
    cs = make(clock)
    st = feed(cs, clock, lost())
    assert st.kind == K.CANT_CHECK and CS.EV_ROUTER_OK not in st.evidence
    assert feed(cs, clock, lost()).kind == K.ROUTER_LOST


def test_a_lost_internet_cycle_right_after_waking_is_not_internet_ok(clock):
    cs = make(clock, public=True)
    feed(cs, clock, good("good"), *[good("lost")] * 5)
    assert cs.state.kind == K.INTERNET_LOST
    _wake_with_router_still_lost(cs, clock)
    st = feed(cs, clock, good("lost"))
    assert st.kind == K.OK and CS.EV_ROUTER_OK in st.evidence, "the router answers"
    assert CS.EV_INTERNET_OK not in st.evidence
    assert feed(cs, clock, good("lost")).kind == K.INTERNET_LOST


def test_a_blip_while_awake_still_reads_ok(clock):
    """The fix only refuses a lost cycle with no reply before it: one lost cycle right after an
    answered one is still a blip under OK (the 2-cycle drop rule)."""
    cs = make(clock)
    feed(cs, clock, good())
    st = feed(cs, clock, lost())
    assert st.kind == K.OK and CS.EV_ROUTER_OK in st.evidence


def test_lost_runs_know_whether_a_run_follows_a_reply():
    stat = LAT.STAT_GW_TIMEOUT
    gap = CONN.RAW_ROW_SPAN_SEC + LAT.OUTAGE_GAP_SLACK_SEC
    runs = CS.LostRuns()
    runs.step(stat, 0.0, T0)
    runs.step(stat, 1.0, T0 + 3)
    assert runs.answering(stat, T0 + 3), "one lost after a reply: a blip"
    runs.step(stat, 1.0, T0 + 6)
    assert not runs.answering(stat, T0 + 6), "two in a row: a drop"
    runs.step(stat, 1.0, T0 + 6 + gap + 1)
    assert runs.count(stat) == 1 and not runs.answering(stat, T0 + 6 + gap + 1), "after a gap"
    fresh = CS.LostRuns()
    fresh.step(stat, 1.0, T0)
    assert not fresh.answering(stat, T0), "the series' first row"


def test_the_probes_own_sleep_detector_also_starts(clock):
    """No resume message: the sample's quiet_window flag alone is enough."""
    cs = make(clock)
    feed(cs, clock, good(), good())
    assert feed(cs, clock, quiet()).kind == K.STARTING
    assert feed(cs, clock, _s("good", quiet_window=True)).kind == K.OK, "a clean burst is measured"
    assert feed(cs, clock, quiet()).kind == K.OK, "a measured cycle already ended this window"


def test_link_down_inside_the_quiet_window_is_not_disconnected(clock):
    cs = make(clock)
    feed(cs, clock, good())
    cs.note_resume()
    st = feed(cs, clock, *[no_route(link_down=True, quiet_window=True)] * 5)
    assert st.kind == K.STARTING


def test_network_change_starts_but_a_measured_drop_still_shows(clock):
    cs = make(clock)
    feed(cs, clock, good())
    cs.note_network_change()
    assert cs.state.kind == K.STARTING
    assert feed(cs, clock, lost(), lost()).kind == K.ROUTER_LOST


# --- Windows' verdict (internet check off) -----------------------------------------------------------

def _ok_router(cs, clock):
    feed(cs, clock, good())


def test_windows_no_internet_on_an_edge_after_the_hold(clock):
    cs = make(clock)
    windows(cs, clock, CONN.WINDOWS_LEVEL_INTERNET)
    _ok_router(cs, clock)
    flip = clock.t
    st = windows(cs, clock, CONN.WINDOWS_LEVEL_LOCAL, seconds=CONN.WINDOWS_HOLD_SEC - 2)
    assert st.kind == K.OK, "held < 10 s: a reconnect passes through LocalAccess"
    st = windows(cs, clock, CONN.WINDOWS_LEVEL_LOCAL, seconds=3)
    assert st.kind == K.WINDOWS_NO_INTERNET and st.since_ts == flip and st.windows_level == 1
    assert windows(cs, clock, CONN.WINDOWS_LEVEL_INTERNET).kind == K.OK


def test_windows_level_none_on_a_profile_is_no_internet_too(clock):
    cs = make(clock)
    windows(cs, clock, CONN.WINDOWS_LEVEL_INTERNET)
    _ok_router(cs, clock)
    assert windows(cs, clock, CONN.WINDOWS_LEVEL_NONE, seconds=11).kind == K.WINDOWS_NO_INTERNET


def test_windows_no_internet_from_the_join_is_the_quiet_kind(clock):
    """Pi-hole / blocked probe: LocalAccess from the moment the network joins - no edge."""
    cs = make(clock)
    _ok_router(cs, clock)
    assert windows(cs, clock, CONN.WINDOWS_LEVEL_LOCAL, seconds=11).kind == K.WINDOWS_NO_INTERNET_JOIN


def test_the_edge_is_per_network(clock):
    """Internet on network A says nothing about network B."""
    cs = make(clock)
    windows(cs, clock, CONN.WINDOWS_LEVEL_INTERNET, key=NET_A)
    _ok_router(cs, clock)
    st = windows(cs, clock, CONN.WINDOWS_LEVEL_LOCAL, key=NET_B, seconds=11)
    assert st.kind == K.WINDOWS_NO_INTERNET_JOIN
    st = windows(cs, clock, CONN.WINDOWS_LEVEL_LOCAL, key=NET_A, seconds=11)
    assert st.kind == K.WINDOWS_NO_INTERNET, "back on A, where Windows had said Internet"


def test_windows_limited(clock):
    cs = make(clock)
    _ok_router(cs, clock)
    assert windows(cs, clock, CONN.WINDOWS_LEVEL_CONSTRAINED, seconds=5).kind == K.OK
    assert windows(cs, clock, CONN.WINDOWS_LEVEL_CONSTRAINED, seconds=6).kind == K.WINDOWS_LIMITED


def test_windows_internet_never_makes_a_claim(clock):
    """InternetAccess is never evidence: with the router silent it stays "can't check"."""
    cs = make(clock)
    clock.t += LAT.RESUME_QUIET_SEC
    feed(cs, clock, silent(), silent())
    assert windows(cs, clock, CONN.WINDOWS_LEVEL_INTERNET, seconds=30).kind == K.CANT_CHECK


@pytest.mark.parametrize("stand_down", [True, False])
def test_stand_down_says_nothing(clock, stand_down):
    """Probing off (registry) -> ignored. No internet PROFILE while the router answers -> ignored."""
    cs = make(clock)
    windows(cs, clock, CONN.WINDOWS_LEVEL_INTERNET)
    _ok_router(cs, clock)
    if stand_down:
        st = windows(cs, clock, CONN.WINDOWS_LEVEL_LOCAL, seconds=20, stand_down=True)
    else:
        st = windows(cs, clock, None, key=None, seconds=20)
    assert st.kind == K.OK and CS.EV_WINDOWS_STAND_DOWN in st.evidence


def test_our_internet_check_beats_windows(clock):
    cs = make(clock, public=True)
    windows(cs, clock, CONN.WINDOWS_LEVEL_INTERNET)
    feed(cs, clock, good("good"))
    st = windows(cs, clock, CONN.WINDOWS_LEVEL_LOCAL, seconds=20)
    assert st.kind == K.OK and CS.EV_WINDOWS_NO_INTERNET in st.evidence and CS.EV_INTERNET_OK in st.evidence


def test_a_router_drop_beats_windows(clock):
    cs = make(clock)
    windows(cs, clock, CONN.WINDOWS_LEVEL_INTERNET)
    _ok_router(cs, clock)
    assert windows(cs, clock, CONN.WINDOWS_LEVEL_LOCAL, seconds=11).kind == K.WINDOWS_NO_INTERNET
    assert feed(cs, clock, lost(), lost()).kind == K.ROUTER_LOST


def test_windows_is_the_only_signal_behind_a_silent_router(clock):
    """S6 decision table, last row: a router that never answers ping - Windows' verdict is then our
    only signal, so "no internet" still shows (CANT_CHECK is the 'no other evidence' state)."""
    cs = make(clock)
    windows(cs, clock, CONN.WINDOWS_LEVEL_INTERNET)
    clock.t += LAT.RESUME_QUIET_SEC
    feed(cs, clock, silent(), silent())
    assert cs.state.kind == K.CANT_CHECK
    assert windows(cs, clock, CONN.WINDOWS_LEVEL_LOCAL, seconds=11).kind == K.WINDOWS_NO_INTERNET


def test_windows_without_router_evidence_adds_nothing(clock):
    cs = make(clock)
    windows(cs, clock, CONN.WINDOWS_LEVEL_LOCAL, seconds=30)
    assert cs.state.kind == K.STARTING


# --- latency off mid-outage, the signal ---------------------------------------------------------------

def test_latency_off_mid_outage_is_not_checked(clock):
    cs = make(clock)
    feed(cs, clock, good(), lost(), lost())
    assert cs.state.kind == K.ROUTER_LOST
    cs.set_config(False, False, "1.1.1.1")
    assert cs.state.kind == K.NOT_CHECKED and cs.state.drop is None
    cs.set_config(True, False, "1.1.1.1")
    assert cs.state.kind == K.STARTING, "back on: nothing carried over from before"
    st = feed(cs, clock, lost())
    assert st.kind == K.CANT_CHECK, "the old run did not survive - and one lost cycle is never OK"
    assert CS.EV_ROUTER_OK not in st.evidence


def test_changed_fires_only_on_change(clock):
    cs = make(clock)
    feed(cs, clock, good())
    n = len(cs.seen)
    feed(cs, clock, good(), good(), good())
    cs.tick()
    assert len(cs.seen) == n, "an unchanged state is not re-announced"
    feed(cs, clock, lost(), lost())
    assert cs.seen[-1].kind == K.ROUTER_LOST
    assert all(isinstance(s, CS.ConnState) for s in cs.seen)


def test_state_is_immutable(clock):
    st = make(clock).state
    with pytest.raises(Exception):
        st.kind = K.OK


# --- the probe fills the two fields the state reads ----------------------------------------------------

def test_the_probe_reports_link_down_and_the_quiet_window(monkeypatch):
    from netspeedtray.core import latency_probe as LP
    from netspeedtray.tests.unit.test_connection_data_honesty import GW, _Net
    net = _Net(monkeypatch)
    p = LP.LatencyProbe({})
    s = p._probe_cycle()
    assert not s.link_down and not s.quiet_window
    p.note_resume()
    assert p._probe_cycle().quiet_window
    net.advance(LAT.RESUME_QUIET_SEC + 1)
    assert not p._probe_cycle().quiet_window
    net.gateway = None                                  # cable out: no route,
    monkeypatch.setattr(LP, "link_state", lambda gw: LP.LINK_DOWN if gw is None else LP.LINK_UP)
    net.advance(3)
    p.invalidate_gateway()
    assert p._probe_cycle().link_down                   # and no adapter has a link
    net.gateway = GW
    net.answering = set()                               # the router's adapter itself is down
    monkeypatch.setattr(LP, "link_state", lambda gw: LP.LINK_DOWN)
    net.advance(3)
    p.invalidate_gateway()
    assert p._probe_cycle().link_down


# --- review fixes (PR #671) ----------------------------------------------------------------------------

def test_a_network_change_never_interrupts_an_outage(clock):
    """A lost route fires a primary-route change: "router lost -> starting -> router lost" would read
    to a notifier as a restore and a new drop. The outage carries on, same since_ts."""
    cs = make(clock)
    feed(cs, clock, good(), lost(), lost())
    before = cs.state
    assert before.kind == K.ROUTER_LOST
    cs.note_network_change()
    cs.note_resume()
    assert cs.state.kind == K.ROUTER_LOST and cs.state.since_ts == before.since_ts
    feed(cs, clock, lost())
    kinds = [s.kind for s in cs.seen]
    assert K.STARTING not in kinds[kinds.index(K.ROUTER_LOST):]


def test_a_network_change_keeps_a_disconnect(clock):
    cs = make(clock)
    feed(cs, clock, good(), no_route(link_down=True), no_route(link_down=True))
    assert cs.state.kind == K.DISCONNECTED
    cs.note_network_change()
    assert cs.state.kind == K.DISCONNECTED
    assert feed(cs, clock, good()).kind == K.OK


def test_one_failed_windows_read_keeps_the_hold(clock):
    """A transient failed read (None) must not restart the 10 s hold and flap the state."""
    cs = make(clock)
    windows(cs, clock, CONN.WINDOWS_LEVEL_INTERNET)
    _ok_router(cs, clock)
    windows(cs, clock, CONN.WINDOWS_LEVEL_LOCAL, seconds=7)
    cs.on_windows(None)
    clock.t += 1
    cs.on_windows(None)
    assert cs.state.kind == K.OK
    st = windows(cs, clock, CONN.WINDOWS_LEVEL_LOCAL, seconds=3)
    assert st.kind == K.WINDOWS_NO_INTERNET, "the hold ran on across the failed reads"
    cs.on_windows(None)
    assert cs.state.kind == K.WINDOWS_NO_INTERNET, "one failed read does not end it either"


def test_failed_windows_reads_drop_the_verdict_after_the_stale_limit(clock):
    cs = make(clock)
    windows(cs, clock, CONN.WINDOWS_LEVEL_INTERNET)
    _ok_router(cs, clock)
    assert windows(cs, clock, CONN.WINDOWS_LEVEL_LOCAL, seconds=11).kind == K.WINDOWS_NO_INTERNET
    t_end = clock.t + CONN.WINDOWS_STALE_SEC + 2
    while clock.t < t_end:
        feed(cs, clock, good(), every=1.0)
        cs.on_windows(None)
    assert cs.state.kind == K.OK and cs.state.windows_level is None


def test_a_failed_read_then_a_network_change_drops_the_old_networks_verdict(clock):
    cs = make(clock)
    windows(cs, clock, CONN.WINDOWS_LEVEL_INTERNET)
    _ok_router(cs, clock)
    windows(cs, clock, CONN.WINDOWS_LEVEL_LOCAL, seconds=11)
    cs.on_windows(None)
    cs.note_network_change()
    assert cs.state.windows_level is None


def test_disconnected_ends_when_the_link_is_back_on_a_network_without_a_router(clock):
    """No default gateway once the link is back (PPP-style on-link default, a bare switch): no
    router will ever reply, so after OUTAGE_MIN_CYCLES of link it says "can't check", not
    "disconnected" for good."""
    cs = make(clock)
    feed(cs, clock, good(), no_route(link_down=True), no_route(link_down=True))
    assert cs.state.kind == K.DISCONNECTED
    assert feed(cs, clock, no_route()).kind == K.DISCONNECTED
    st = feed(cs, clock, no_route())
    assert st.kind == K.CANT_CHECK and CS.EV_NO_ROUTE in st.evidence


def test_disconnected_ends_when_the_link_is_back_to_a_router_that_still_does_not_answer(clock):
    """Cable back in, the router (which answered before) still silent: after OUTAGE_MIN_CYCLES of
    link the state follows the normal rules - router lost, the SAME outage (its start kept) - never
    "Disconnected" for as long as the router stays dead."""
    cs = make(clock)
    feed(cs, clock, good())
    start = clock.t
    feed(cs, clock, cable_out(), cable_out(), cable_out())
    assert cs.state.kind == K.DISCONNECTED
    assert feed(cs, clock, lost()).kind == K.DISCONNECTED, "one cycle of link: not yet"
    st = feed(cs, clock, lost())
    assert st.kind == K.ROUTER_LOST and st.since_ts == start
    st = feed(cs, clock, *[lost()] * 100)
    assert st.kind == K.ROUTER_LOST
    assert feed(cs, clock, good()).kind == K.OK


def test_a_link_flap_inside_the_minimum_stays_disconnected(clock):
    """The link must be back for OUTAGE_MIN_CYCLES in a row: up for one cycle, then down again, is
    still the same disconnect."""
    cs = make(clock)
    feed(cs, clock, good(), cable_out(), cable_out(), lost(), cable_out())
    assert cs.state.kind == K.DISCONNECTED
    assert feed(cs, clock, lost()).kind == K.DISCONNECTED


def test_a_failing_write_never_leaves_the_state_behind(clock, monkeypatch):
    """_on_latency steps the lost-run counter before (and apart from) persistence: a raising
    add_hardware_stat must not leave it unstepped while the state still reads it."""
    import types
    from netspeedtray.core.latency_probe import LatencyLossWindows
    from netspeedtray.views.widget.main import NetworkSpeedWidget
    monkeypatch.setattr(CS, "wall_now", clock)

    def broken(*a, **k):
        raise OSError("disk full")
    cs = make(clock)
    w = types.SimpleNamespace(_latency_loss_windows=LatencyLossWindows(), connection_state=cs,
                              widget_state=types.SimpleNamespace(add_hardware_stat=broken))
    for s in (good(), lost(), lost()):
        NetworkSpeedWidget._on_latency(w, s)
        clock.t += 3
    assert cs.state.kind == K.ROUTER_LOST


def test_rows_and_the_state_share_one_timestamp(clock, monkeypatch):
    """Every row of a cycle and the state's drop carry the same whole second (review E)."""
    import types
    from netspeedtray.core.latency_probe import LatencyLossWindows
    from netspeedtray.views.widget.main import NetworkSpeedWidget
    clock.t = T0 + 0.999
    monkeypatch.setattr(CS, "wall_now", clock)
    rows = []
    cs = make(clock)
    w = types.SimpleNamespace(_latency_loss_windows=LatencyLossWindows(), connection_state=cs,
                              widget_state=types.SimpleNamespace(
                                  add_hardware_stat=lambda s, v, now=None, persist=True: rows.append((s, now))))
    for s in (good(), lost(), lost()):
        NetworkSpeedWidget._on_latency(w, s)
        clock.t += 3
    lost_rows = [int(now.timestamp()) for s, now in rows if s == LAT.STAT_GW_TIMEOUT][1:]
    assert cs.state.drop == (float(lost_rows[0]), float(lost_rows[1]))
    assert all(now is not None for _, now in rows)
