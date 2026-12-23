"""
2.3 C1a - drop / restore notifications: AlertPolicy's rules (design-signature §3.1 + the owner's answers
of 2026-12-07). A fake clock and a recording sink; the states are ConnState values as the ONE
ConnectionState emits them. Each rule has a test that fails without it.
"""
import pytest

from netspeedtray import constants
from netspeedtray.core import connection_alerts as CA
from netspeedtray.core.connection_alerts import AlertPolicy, AlertSink, outage_tag
from netspeedtray.core.connection_state import (ConnKind as K, ConnState, DISRUPT_NETWORK,
                                                DISRUPT_RESUME, EV_INTERNET_OK,
                                                EV_INTERNET_UNCHECKED, EV_ROUTER_OK)

A = constants.network.alerts
T0 = 1_800_000_000.0


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t


class Sink(AlertSink):
    def __init__(self):
        self.calls = []
        self.ok = True

    def lost(self, tag, outage_id, state, down_sec, popup):
        self.calls.append(("lost", tag, state.kind, round(down_sec), popup))
        return self.ok

    def back(self, tag, outage_id, down_sec, popup):
        self.calls.append(("back", tag, None if down_sec is None else round(down_sec), popup))
        return self.ok

    def repeated(self, count, until_ts):
        self.calls.append(("repeated", count, until_ts))
        return self.ok

    def remove(self, tag):
        self.calls.append(("remove", tag))


def ok(*ev):
    return ConnState(K.OK, T0, evidence=ev or (EV_ROUTER_OK,))


def st(kind, since, *ev, host=None):
    return ConnState(kind, since, evidence=ev or (EV_ROUTER_OK,), host=host)


class Rig:
    def __init__(self, orphans=None):
        self.clock = Clock()
        self.sink = Sink()
        self.on = True
        self.tags = []
        self.p = AlertPolicy(self.sink, lambda: self.on, clock=self.clock,
                             on_open_tag=self.tags.append, orphans=orphans)

    @property
    def calls(self):
        return self.sink.calls

    def state(self, s):
        self.p.on_state(s)

    def run(self, secs, step=5.0):
        """Time passes; the wrapper's timer ticks every ``step`` seconds."""
        end = self.clock.t + secs
        while self.clock.t + step <= end + 1e-9:
            self.clock.t += step
            self.p.tick()
        self.clock.t = end
        self.p.tick()

    def settle(self, secs=100.0):
        """Past the start's quiet window, all well."""
        self.state(ok())
        self.run(secs)

    def drop(self, kind=K.ROUTER_LOST, *ev, lead=6.0, host=None):
        """A drop whose first lost cycle was ``lead`` s ago (the state enters after 2 cycles)."""
        since = self.clock.t - lead
        self.state(st(kind, since, *ev, host=host))
        return since


@pytest.fixture
def rig():
    return Rig()


def lost_calls(calls):
    return [c for c in calls if c[0] == "lost"]


# --- when a "lost" notification is sent -----------------------------------------------------------

def test_router_drop_is_notified_once_after_a_minute(rig):
    rig.settle()
    since = rig.drop()
    rig.run(50)
    assert rig.calls == []                       # 56 s: not yet
    rig.run(10)
    # the first 5 s tick at or past the minute (61 s after the first lost cycle)
    assert rig.calls == [("lost", outage_tag(int(since)), K.ROUTER_LOST, 61, True)]
    rig.run(300)
    assert len(rig.calls) == 1                   # one outage, one notification
    assert rig.tags == [outage_tag(int(since))]  # recorded for the next run's clean-up


def test_a_short_drop_is_history_only(rig):
    rig.settle()
    rig.drop()
    rig.run(40)
    rig.state(ok())
    rig.run(300)
    assert rig.calls == []


@pytest.mark.parametrize("kind", [K.DISCONNECTED, K.STARTING, K.CANT_CHECK, K.WINDOWS_NO_INTERNET_JOIN,
                                  K.WINDOWS_LIMITED])
def test_kinds_that_never_notify(rig, kind):
    rig.settle()
    rig.state(st(kind, rig.clock.t))
    rig.run(900)
    rig.state(ok())
    rig.run(60)
    assert rig.calls == []


def test_time_disconnected_does_not_count_towards_the_minute(rig):
    """Cable pulled 30 s into a router drop: the adapter disconnect is never notified (Windows' own
    icon shows it), and the minute restarts if the router drop comes back."""
    rig.settle()
    since = rig.drop()
    rig.run(30)
    rig.state(st(K.DISCONNECTED, since))
    rig.run(600)
    assert rig.calls == []
    rig.state(st(K.ROUTER_LOST, since))
    rig.run(55)
    assert rig.calls == []
    rig.run(10)
    assert lost_calls(rig.calls) and lost_calls(rig.calls)[0][4] is True


@pytest.mark.parametrize("kind,ev", [(K.INTERNET_LOST, (EV_ROUTER_OK,)),
                                     (K.WINDOWS_NO_INTERNET, (EV_ROUTER_OK,))])
def test_internet_and_windows_drops_notify(rig, kind, ev):
    rig.settle()
    rig.drop(kind, *ev, lead=10.0)
    rig.run(55)
    assert [c[2] for c in lost_calls(rig.calls)] == [kind]


# --- quiet after start / resume / network switch --------------------------------------------------

def _quiet_then_minute(rig, opened_at):
    """The quiet window's end + the minute, measured from ``opened_at`` (the window's start)."""
    return opened_at + A.QUIET_AFTER_CHANGE_SEC + A.MIN_DOWN_SEC


def test_a_router_that_dies_right_after_start_notifies_once_after_the_quiet_window():
    """The router answered after start, then died inside the start's window (the VM sleep test's
    BUG 1, app-start variant): quiet for the window, then the usual minute from its end, then exactly
    one notification. (A router that never answered at all is "can't check", never a drop - see
    test_connection_alerts_wiring.)"""
    rig = Rig()
    rig.state(st(K.STARTING, T0))
    rig.run(3)
    rig.state(ok())
    rig.run(9)
    since = rig.drop()
    due = _quiet_then_minute(rig, T0)
    rig.run(due - rig.clock.t - 1)
    assert rig.calls == [], "quiet window + minute not over yet"
    rig.run(5)
    assert rig.calls == [("lost", outage_tag(int(since)), K.ROUTER_LOST, round(rig.clock.t - since), True)]
    rig.run(900)
    assert len(rig.calls) == 1


def test_a_drop_beginning_right_after_start_notifies_only_after_the_window():
    rig = Rig()
    rig.state(ok())
    rig.run(30)
    rig.drop()
    rig.run(A.QUIET_AFTER_CHANGE_SEC - 30 + A.MIN_DOWN_SEC - 1)
    assert rig.calls == []
    rig.run(900)
    assert len(lost_calls(rig.calls)) == 1


@pytest.mark.parametrize("reason", [DISRUPT_RESUME, DISRUPT_NETWORK])
def test_a_drop_beginning_inside_the_quiet_window_waits_for_its_end(rig, reason):
    rig.settle()
    opened = rig.clock.t
    rig.p.on_disrupted(reason)
    rig.run(80)
    rig.drop()
    rig.run(_quiet_then_minute(rig, opened) - rig.clock.t - 1)
    assert rig.calls == [], "the window only delays: 60 s from its end, not from the drop"
    rig.run(900)
    assert len(lost_calls(rig.calls)) == 1 and lost_calls(rig.calls)[0][4] is True


def test_waking_into_a_dead_router_notifies_once_a_minute_after_the_window(rig):
    """BUG 1 of the VM sleep test (T3): the drop the state reports after the wake began inside the
    wake's window. Before 2.3.0-alpha.2 it was never notified, however long it lasted."""
    rig.settle()
    rig.clock.t += 150                    # asleep
    woke = rig.clock.t
    rig.p.on_disrupted(DISRUPT_RESUME)
    rig.state(st(K.CANT_CHECK, woke))
    rig.run(21)
    since = rig.drop()
    rig.run(A.QUIET_AFTER_CHANGE_SEC - 21 - 1)
    assert rig.calls == [], "quiet inside the window"
    rig.run(_quiet_then_minute(rig, woke) - rig.clock.t - 1)
    assert rig.calls == []
    rig.run(5)
    assert rig.calls == [("lost", outage_tag(int(since)), K.ROUTER_LOST, round(rig.clock.t - since), True)]
    rig.run(600)
    rig.state(ok())
    rig.run(20)
    assert [c[0] for c in rig.calls] == ["lost", "back"]


def test_a_drop_that_recovers_inside_the_window_stays_silent(rig):
    rig.settle()
    rig.p.on_disrupted(DISRUPT_RESUME)
    rig.run(20)
    rig.drop()
    rig.run(50)
    rig.state(ok())
    rig.run(900)
    assert rig.calls == []


def test_an_adapter_down_at_wake_never_notifies(rig):
    rig.settle()
    rig.clock.t += 150
    woke = rig.clock.t
    rig.p.on_disrupted(DISRUPT_RESUME)
    rig.state(st(K.DISCONNECTED, woke))
    rig.run(900)
    assert rig.calls == []


@pytest.mark.parametrize("reason", [DISRUPT_RESUME, DISRUPT_NETWORK])
def test_the_quiet_window_ends_after_90_s(rig, reason):
    rig.settle()
    rig.p.on_disrupted(reason)
    rig.run(A.QUIET_AFTER_CHANGE_SEC + 6)
    rig.drop()
    rig.run(60)
    assert len(lost_calls(rig.calls)) == 1


def test_a_network_switch_during_a_drop_does_not_hide_it(rig):
    """The quiet window is about drops BEGINNING in it; a route change caused by the outage itself
    must not swallow the outage."""
    rig.settle()
    rig.drop()
    rig.run(20)
    rig.p.on_disrupted(DISRUPT_NETWORK)
    rig.run(40)
    assert len(lost_calls(rig.calls)) == 1


def test_a_drop_still_pending_at_sleep_is_notified_once_after_the_wakes_window(rig):
    """Never shown before the sleep, still down after it: one notification, a minute after the wake's
    quiet window - its duration counted from the wake, never across the sleep. A SHORT sleep: the
    real state holds router lost only across a gap the history does not split (<= 31 s; a longer
    one reads "can't check" at the wake and the post-wake drop is a new episode - the wiring tests
    replay that)."""
    rig.settle()
    since = rig.drop()
    rig.run(30)
    rig.clock.t += 5                      # asleep
    woke = rig.clock.t
    rig.p.on_disrupted(DISRUPT_RESUME)
    rig.run(_quiet_then_minute(rig, woke) - rig.clock.t - 1)
    assert rig.calls == []
    rig.run(5)
    assert rig.calls == [("lost", outage_tag(int(since)), K.ROUTER_LOST, round(rig.clock.t - woke), True)]
    rig.run(600)
    assert len(rig.calls) == 1
    rig.state(ok())
    rig.run(20)
    assert rig.calls[-1][0] == "back" and rig.calls[-1][2] is None, "slept: no duration"


def test_a_drop_pending_at_sleep_that_ends_after_the_wake_is_never_notified(rig):
    rig.settle()
    rig.drop()
    rig.run(30)
    rig.p.on_disrupted(DISRUPT_RESUME)
    rig.run(40)
    rig.state(ok())
    rig.run(600)
    assert rig.calls == []


def test_a_long_silence_between_checks_reads_as_a_sleep(rig):
    """The wrapper's timer ticks every 5 s while an outage is open: a much longer gap is a sleep the
    resume notice has not reached us for yet - the pending drop is not news after it."""
    rig.settle()
    rig.drop()
    rig.run(30)
    rig.clock.t += 600            # asleep: no tick
    rig.p.tick()
    rig.run(120)
    assert rig.calls == []


# --- restore --------------------------------------------------------------------------------------

def _shown(rig, kind=K.ROUTER_LOST, *ev):
    rig.settle()
    since = rig.drop(kind, *ev)
    rig.run(60)
    assert len(lost_calls(rig.calls)) == 1
    return since


def test_back_after_15_s_with_how_long_it_was_down(rig):
    since = _shown(rig)
    rig.run(60)                               # down 126 s in all
    rig.state(ok())
    rig.run(10)
    assert rig.calls[-1][0] == "lost"         # not yet: flap debounce
    rig.run(5)
    assert rig.calls[-1] == ("back", outage_tag(int(since)), 126, True)
    assert rig.tags[-1] is None               # nothing stale left to clear next run


def test_a_flap_inside_the_debounce_is_still_one_outage(rig):
    since = _shown(rig)
    rig.state(ok())
    rig.run(10)
    rig.state(st(K.ROUTER_LOST, since))
    rig.run(30)
    rig.state(ok())
    rig.run(15)
    assert [c[0] for c in rig.calls] == ["lost", "back"]


def test_an_outage_spanning_sleep_restores_with_no_duration(rig):
    _shown(rig)
    rig.p.on_disrupted(DISRUPT_RESUME)
    rig.state(ok())
    rig.run(20)
    assert rig.calls[-1][0] == "back" and rig.calls[-1][2] is None


def test_internet_drop_is_back_only_once_the_internet_answers(rig):
    """Router OK is not "back" after an internet drop - the internet check must answer again."""
    _shown(rig, K.INTERNET_LOST, EV_ROUTER_OK)
    rig.state(ok(EV_ROUTER_OK, EV_INTERNET_UNCHECKED))
    rig.run(120)
    assert [c[0] for c in rig.calls] == ["lost"]
    rig.state(ok(EV_ROUTER_OK, EV_INTERNET_OK))
    rig.run(15)
    assert rig.calls[-1][0] == "back"


def test_a_windows_only_outage_is_removed_silently_never_back(rig):
    since = _shown(rig, K.WINDOWS_NO_INTERNET, EV_ROUTER_OK)
    rig.state(ok())
    rig.run(10)
    assert rig.calls[-1][0] == "lost"
    rig.run(5)
    assert rig.calls[-1] == ("remove", outage_tag(int(since)))
    assert not [c for c in rig.calls if c[0] == "back"]


def test_escalation_rewrites_the_same_entry_without_a_banner(rig):
    since = _shown(rig, K.INTERNET_LOST, EV_ROUTER_OK)
    tag = outage_tag(int(since))
    rig.state(st(K.ROUTER_LOST, since))
    assert rig.calls[-1][:3] == ("lost", tag, K.ROUTER_LOST) and rig.calls[-1][4] is False
    rig.state(st(K.DISCONNECTED, since))          # cable out: the entry stays as it is
    rig.run(60)
    assert len(rig.calls) == 2
    rig.state(ok())
    rig.run(15)
    assert rig.calls[-1][:2] == ("back", tag)


def test_an_open_notification_nobody_can_confirm_is_removed(rig):
    since = _shown(rig)
    rig.state(st(K.CANT_CHECK, rig.clock.t))     # another network, a router that never answers
    rig.run(A.STALE_REMOVE_SEC - 10)
    assert rig.calls[-1][0] == "lost"
    rig.run(15)
    assert rig.calls[-1] == ("remove", outage_tag(int(since)))


# --- coalescing -----------------------------------------------------------------------------------

def test_a_drop_soon_after_back_continues_the_same_entry(rig):
    since = _shown(rig)
    tag = outage_tag(int(since))
    rig.state(ok())
    rig.run(15)
    assert rig.calls[-1][:2] == ("back", tag)
    rig.run(60)
    s2 = rig.drop()
    assert rig.calls[-1][:2] == ("lost", tag) and rig.calls[-1][4] is False   # silent rewrite
    rig.run(60)
    assert rig.calls[-1][:2] == ("lost", tag) and rig.calls[-1][4] is True    # lasted the minute
    rig.state(ok())
    rig.run(15)
    assert rig.calls[-1][0] == "back" and rig.calls[-1][1] == tag and rig.calls[-1][3] is True
    assert {c[1] for c in rig.calls if c[0] in ("lost", "back")} == {tag}
    assert s2 > since


def test_a_short_reflap_after_back_is_rewritten_silently_both_ways(rig):
    _shown(rig)
    rig.state(ok())
    rig.run(15)
    rig.run(30)
    rig.drop()
    rig.run(20)
    rig.state(ok())
    rig.run(15)
    assert rig.calls[-1][0] == "back" and rig.calls[-1][3] is False   # no banner for a flap
    assert sum(1 for c in rig.calls if c[0] == "lost" and c[4]) == 1


def test_a_drop_after_the_coalescing_window_is_a_new_outage(rig):
    since = _shown(rig)
    rig.state(ok())
    rig.run(15)
    rig.run(A.COALESCE_SEC + 10)
    s2 = rig.drop()
    rig.run(60)
    assert rig.calls[-1][:2] == ("lost", outage_tag(int(s2))) and rig.calls[-1][4] is True
    assert int(s2) != int(since)


# --- rate limit -----------------------------------------------------------------------------------

def _outage(rig, down=70.0, up=200.0):
    rig.drop()
    rig.run(down)
    rig.state(ok())
    rig.run(up)


def test_at_most_three_per_hour_then_one_notice_then_silence(rig):
    rig.settle()
    first = rig.clock.t
    for _ in range(3):
        _outage(rig)
    assert sum(1 for c in rig.calls if c[0] == "lost") == 3
    _outage(rig)
    rep = [c for c in rig.calls if c[0] == "repeated"]
    assert len(rep) == 1 and rep[0][1] == 4
    # silence until the first banner (the 5 s tick 61 s after its drop began, at first + 55) is an
    # hour old
    assert rep[0][2] == first + 55 + A.RATE_WINDOW_SEC
    _outage(rig)
    assert sum(1 for c in rig.calls if c[0] == "lost") == 3        # silence
    assert len([c for c in rig.calls if c[0] == "repeated"]) == 1
    rig.run(3600)
    _outage(rig)
    assert sum(1 for c in rig.calls if c[0] == "lost") == 4        # the hour cleared


def test_a_refused_notification_is_never_retried_and_never_restored(rig):
    rig.sink.ok = False                          # Windows has NetSpeedTray's notifications off
    rig.settle()
    rig.drop()
    rig.run(300)
    rig.state(ok())
    rig.run(60)
    assert [c[0] for c in rig.calls] == ["lost"]


# --- off --------------------------------------------------------------------------------------------

def test_turning_alerts_off_removes_the_open_notification(rig):
    since = _shown(rig)
    rig.on = False
    rig.p.reconsider()
    assert rig.calls[-1] == ("remove", outage_tag(int(since)))
    rig.on = True
    rig.p.reconsider()
    rig.run(300)
    assert [c[0] for c in rig.calls] == ["lost", "remove"]   # the same outage is not re-notified


def test_while_off_nothing_is_notified(rig):
    rig.on = False
    rig.settle()
    rig.drop()
    rig.run(600)
    assert rig.calls == []


def test_checks_turned_off_mid_outage_removes_it_silently(rig):
    since = _shown(rig)
    rig.state(ConnState(K.NOT_CHECKED, rig.clock.t))
    assert rig.calls[-1] == ("remove", outage_tag(int(since)))
    assert not [c for c in rig.calls if c[0] == "back"]


# --- an earlier run's notification ------------------------------------------------------------------

def test_an_earlier_runs_notification_is_cleared_once_back_never_restored():
    rig = Rig(orphans={"drop-123"})
    assert rig.p.needs_ticks()
    rig.state(ok())
    rig.run(10)
    assert rig.calls == []
    rig.run(10)
    assert rig.calls == [("remove", "drop-123")]
    assert rig.tags[-1] is None and not rig.p.needs_ticks()


def test_an_earlier_runs_notification_gives_way_to_a_new_one():
    rig = Rig(orphans={"drop-123"})
    rig.state(st(K.STARTING, T0))
    rig.run(100)
    rig.drop()
    rig.run(60)
    assert [c[0] for c in rig.calls] == ["remove", "lost"]


def test_timer_is_needed_only_while_an_outage_is_open(rig):
    rig.settle()
    assert not rig.p.needs_ticks()
    rig.drop()
    assert rig.p.needs_ticks()
    rig.run(20)
    rig.state(ok())
    assert not rig.p.needs_ticks()


# --- review fixes (C1a review 2026-12-09) -----------------------------------------------------------

def test_an_escalation_after_sleep_counts_from_the_resume_not_across_it(rig):
    """A shown outage that spans an 8 h sleep, then escalates: the silent rewrite says how long since
    the wake, never "8h" (durations exclude sleep - design §3.1 / §6)."""
    since = _shown(rig)
    rig.clock.t += 8 * 3600                       # asleep
    rig.p.on_disrupted(DISRUPT_RESUME)
    rig.run(30)
    rig.state(st(K.INTERNET_LOST, since, EV_ROUTER_OK, host="1.1.1.1"))
    last = rig.calls[-1]
    assert last[:3] == ("lost", outage_tag(int(since)), K.INTERNET_LOST) and last[4] is False
    assert last[3] == 30


class SplitRig(Rig):
    """Separate wall and monotonic clocks, so the PC's clock can be changed under the policy."""

    def __init__(self):
        self.clock = Clock()                      # wall
        self.mono = Clock()
        self.mono.t = 5000.0
        self.sink = Sink()
        self.on = True
        self.tags = []
        self.p = AlertPolicy(self.sink, lambda: self.on, clock=self.clock, mono=self.mono,
                             on_open_tag=self.tags.append)

    def run(self, secs, step=5.0):
        end = self.mono.t + secs
        while self.mono.t + step <= end + 1e-9:
            self.mono.t += step
            self.clock.t += step
            self.p.tick()
        self.clock.t += end - self.mono.t
        self.mono.t = end
        self.p.tick()


def test_a_clock_set_back_an_hour_mid_drop_does_not_delay_the_alert():
    rig = SplitRig()
    rig.settle()
    rig.drop()
    rig.run(30)
    rig.clock.t -= 3600                           # the user (or a time sync) sets the clock back
    rig.run(30)
    assert len(lost_calls(rig.calls)) == 1


def test_a_clock_set_forward_is_not_a_sleep_and_not_a_longer_outage():
    rig = SplitRig()
    rig.settle()
    since = rig.drop()
    rig.run(60)
    assert len(lost_calls(rig.calls)) == 1
    rig.clock.t += 2 * 3600                       # forward 2 h: no gap on the monotonic clock
    rig.run(5)
    rig.state(ok())
    rig.run(15)
    back = rig.calls[-1]
    assert back[:2] == ("back", outage_tag(int(since)))
    assert back[2] is not None and back[2] < 120  # a real duration (not "slept"), not 2 h


def test_a_clock_set_forward_mid_drop_does_not_fire_the_alert_early():
    rig = SplitRig()
    rig.settle()
    rig.drop()
    rig.run(10)
    rig.clock.t += 3600
    rig.run(10)
    assert lost_calls(rig.calls) == []


def test_the_keeps_dropping_notice_shows_a_wall_time():
    rig = SplitRig()
    rig.settle()
    first_wall = rig.clock.t
    for _ in range(4):
        _outage(rig)
    rep = [c for c in rig.calls if c[0] == "repeated"]
    assert len(rep) == 1 and rep[0][2] == first_wall + 55 + A.RATE_WINDOW_SEC


def test_switching_on_mid_outage_never_announces_it(rig):
    """Turned on during a 10-minute outage: no banner "down for 10m" at the click."""
    rig.on = False
    rig.settle()
    rig.drop()
    rig.run(600)
    rig.on = True
    rig.p.reconsider()
    rig.run(600)
    rig.state(ok())
    rig.run(60)
    assert rig.calls == []
    rig.drop()                                    # the next outage is watched from its start
    rig.run(60)
    assert len(lost_calls(rig.calls)) == 1
