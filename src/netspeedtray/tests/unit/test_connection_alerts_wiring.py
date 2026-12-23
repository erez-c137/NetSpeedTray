"""
2.3 C1a wiring: the notifier on the REAL ConnectionState (one source of truth, scripted LatencySample
streams), its Qt wrapper (switch / checks / IT policy / timer / teardown), the notification texts
(incl. Hebrew), the installer's identity + protocol keys, the build pins, the second-launch forward of
a toast click and the Settings switch. The toast API is never called (a fake delivery).
"""
import re
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtWidgets import QApplication

from netspeedtray import constants
from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.core import connection_alerts as CA
from netspeedtray.core import connection_state as CS
from netspeedtray.core.connection_state import ConnKind as K, ConnState, EV_ROUTER_OK
from netspeedtray.core.latency_probe import LatencySample
from netspeedtray.core.toast_notifier import POST_SHOWN

REPO = Path(__file__).resolve().parents[4]
A = constants.network.alerts
T0 = 1_800_000_000.0


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t


def good():
    return LatencySample(gw_ms=3.0, anchor_ms=None, gw_timed_out=False, gw_sent=4, gw_lost=0)


def lost():
    return LatencySample(gw_ms=None, anchor_ms=None, gw_timed_out=True, gw_sent=4, gw_lost=4)


def quiet():
    return LatencySample(gw_ms=None, anchor_ms=None, gw_timed_out=True, gw_sent=0, gw_lost=0,
                         gw_excluded=True, quiet_window=True)


class FakeDelivery:
    def __init__(self, native=True):
        self.native = native
        self.posts = []
        self.removed = []
        self.closed = False

    def post(self, tag, title, body, outage_id, action_text, popup=True):
        self.posts.append(dict(tag=tag, title=title, body=body, id=outage_id, action=action_text,
                               popup=popup))
        return POST_SHOWN

    def remove(self, tag):
        self.removed.append(tag)

    def shutdown(self):
        self.closed = True


class Rig:
    """The real ConnectionState and ConnectionAlerts on one fake clock; the probe's 3 s cycle."""

    def __init__(self, config=None, policy=lambda: False, native=True):
        self.clock = Clock()
        self.config = {"connection_alerts_enabled": True, "latency_enabled": True}
        self.config.update(config or {})
        self.cs = CS.ConnectionState(enabled=True, public_enabled=False, host="1.1.1.1",
                                     clock=self.clock, mono=self.clock)
        self.delivery = FakeDelivery(native)
        self.saved = []
        self.alerts = CA.ConnectionAlerts(self.cs, lambda: self.config, I18nStrings("en_US"),
                                          self.delivery, clock=self.clock, policy=policy,
                                          save_open_tag=self.saved.append)

    def feed(self, sample, secs, every=3.0):
        end = self.clock.t + secs
        while self.clock.t < end:
            self.cs.on_sample(sample)
            self.alerts._on_tick()           # the wrapper's own timer (every 5 s in the app)
            self.clock.t += every


@pytest.fixture
def rig(q_app):
    r = Rig()
    yield r
    r.alerts.shutdown()


def test_a_real_router_drop_notifies_once_then_says_back(rig):
    rig.feed(good(), 120)
    rig.feed(lost(), 75)
    assert len(rig.delivery.posts) == 1
    p = rig.delivery.posts[0]
    assert p["popup"] and p["title"] == "Lost contact with your router"
    assert p["body"].startswith("No reply for about 1m.") and p["action"] == "Show history"
    assert p["tag"] == f"drop-{p['id']}"
    # the outage id is the drop's first lost cycle - the start the history lists
    assert p["id"] == int(rig.cs.state.since_ts)
    assert rig.saved == [p["tag"]]
    assert rig.alerts._timer.isActive()
    rig.feed(good(), 20)
    back = rig.delivery.posts[-1]
    assert back["tag"] == p["tag"] and back["title"] == "Back online" and back["popup"]
    assert re.fullmatch(r"Your connection was down for about \dm\.", back["body"]), back["body"]
    rig.feed(good(), A.COALESCE_SEC + 10)
    assert not rig.alerts._timer.isActive()   # nothing runs while all is well


def test_twenty_sleep_resume_cycles_never_notify(rig):
    """The M4 gate in miniature: each wake opens the probe's quiet window and the Wi-Fi takes a while
    to come back - up to 80 s of lost cycles after the window. 0 notifications."""
    rig.feed(good(), 120)
    for _ in range(20):
        rig.clock.t += 1800                  # asleep
        rig.cs.note_resume()
        rig.feed(quiet(), 20)
        rig.feed(lost(), 60)
        rig.feed(good(), 60)
    assert rig.delivery.posts == []


def silent():
    """A router that has never answered since start / the network changed (F6): not measured."""
    return LatencySample(gw_ms=None, anchor_ms=None, gw_timed_out=True, gw_sent=4, gw_lost=4,
                         gw_answered=False)


def _sleep_and_wake(rig, asleep):
    rig.clock.t += asleep
    woke = rig.clock.t
    rig.cs.note_resume()
    rig.feed(quiet(), 21)                 # the probe's wake-up quiet window
    return woke


def _kinds(rig):
    seen = []
    rig.cs.changed.connect(lambda s: seen.append((rig.clock.t, s.kind)))
    return seen


def test_t3_replay_drop_pending_at_sleep_still_down_after_wake_notifies_once(rig):
    """The VM sleep test's T3, end to end: the router stops answering 30 s before the sleep (a drop
    still pending), the PC sleeps 150 s, wakes with the router still dead for ~5 min. Before the fix:
    no notification at all. Now: one "lost" a minute after the wake's quiet window, one "back"."""
    rig.feed(good(), 120)
    rig.feed(lost(), 30)
    kinds = _kinds(rig)
    woke = _sleep_and_wake(rig, 150)
    rig.feed(lost(), A.QUIET_AFTER_CHANGE_SEC + A.MIN_DOWN_SEC - 21 - 6)
    assert rig.delivery.posts == [], "quiet window + minute not over yet"
    rig.feed(lost(), 290 - (A.QUIET_AFTER_CHANGE_SEC + A.MIN_DOWN_SEC - 21 - 6))
    assert [p["title"] for p in rig.delivery.posts] == ["Lost contact with your router"]
    assert all(k != K.OK for _t, k in kinds), kinds
    rig.feed(good(), 60)
    assert [p["title"] for p in rig.delivery.posts] == ["Lost contact with your router", "Back online"]
    assert rig.delivery.posts[0]["tag"] == rig.delivery.posts[1]["tag"]
    assert woke < rig.delivery.posts[0]["id"], "the post-wake drop, dated after the wake"


def test_waking_into_a_dead_router_notifies_once_after_the_window(rig):
    rig.feed(good(), 120)
    woke = _sleep_and_wake(rig, 150)
    rig.feed(lost(), A.QUIET_AFTER_CHANGE_SEC + A.MIN_DOWN_SEC - 21 - 6)
    assert rig.delivery.posts == []
    rig.feed(lost(), 200)
    assert [p["title"] for p in rig.delivery.posts] == ["Lost contact with your router"]
    rig.feed(good(), 30)
    assert [p["title"] for p in rig.delivery.posts] == ["Lost contact with your router", "Back online"]
    assert "down for about" in rig.delivery.posts[1]["body"], "post-wake time only, never the sleep"
    assert rig.clock.t - woke < 600


def test_t2_replay_an_outage_shown_before_sleep_is_one_lost_and_one_back(rig):
    rig.feed(good(), 120)
    rig.feed(lost(), 140)
    assert len(rig.delivery.posts) == 1
    kinds = _kinds(rig)
    _sleep_and_wake(rig, 224)
    rig.feed(lost(), 20)
    assert all(k != K.OK for _t, k in kinds), kinds
    rig.feed(good(), 60)
    assert [p["title"] for p in rig.delivery.posts] == ["Lost contact with your router", "Back online"]


def test_starting_into_a_router_that_never_answers_is_cant_check_and_silent(rig):
    """Honest about what is known: a router that has not answered once since start is "can't check"
    (F6), never a drop - so no notification, however long."""
    rig.feed(silent(), 400)
    assert rig.cs.state.kind == K.CANT_CHECK
    assert rig.delivery.posts == []


def test_a_router_that_dies_right_after_start_notifies_once_after_the_window(rig):
    rig.feed(good(), 6)
    rig.feed(lost(), A.QUIET_AFTER_CHANGE_SEC + A.MIN_DOWN_SEC - 6 - 6)
    assert rig.delivery.posts == []
    rig.feed(lost(), 200)
    assert [p["title"] for p in rig.delivery.posts] == ["Lost contact with your router"]


def test_a_link_back_to_a_dead_router_notifies_once_not_disconnected_forever(rig):
    """Cable out for 2 min (never notified), back in to a router that still does not answer: the
    state leaves "Disconnected" for router lost, and a minute of that is one notification."""
    rig.feed(good(), 120)
    cable = LatencySample(gw_ms=None, anchor_ms=None, gw_timed_out=True, gw_sent=4, gw_lost=4,
                          link_down=True)
    rig.feed(cable, 120)
    assert rig.delivery.posts == []
    rig.feed(lost(), 9)
    assert rig.cs.state.kind == K.ROUTER_LOST
    rig.feed(lost(), A.MIN_DOWN_SEC - 9)
    assert rig.delivery.posts == [], "the minute counts from router lost, not from the cable"
    rig.feed(lost(), 60)
    assert [p["title"] for p in rig.delivery.posts] == ["Lost contact with your router"]


def test_an_adapter_disconnect_never_notifies(rig):
    rig.feed(good(), 120)
    cable = LatencySample(gw_ms=None, anchor_ms=None, gw_timed_out=True, gw_sent=4, gw_lost=4,
                          link_down=True)
    rig.feed(cable, 600)
    assert rig.cs.state.kind == K.DISCONNECTED
    rig.feed(good(), 60)
    assert rig.delivery.posts == []


@pytest.mark.parametrize("cfg", [{"connection_alerts_enabled": False}, {"latency_enabled": False}])
def test_switch_or_checks_off_means_no_notification(q_app, cfg):
    r = Rig(config=cfg)
    r.feed(good(), 120)
    r.feed(lost(), 120)
    assert r.delivery.posts == []
    r.alerts.shutdown()


def test_it_policy_turns_notifications_off(q_app):
    r = Rig(policy=lambda: True)
    r.feed(good(), 120)
    r.feed(lost(), 120)
    assert r.delivery.posts == []
    r.alerts.shutdown()


def test_the_policy_value_name(monkeypatch):
    seen = []
    import netspeedtray.core.update_checker as uc
    monkeypatch.setattr(uc, "policy_value_set", lambda name: seen.append(name) or True)
    assert CA.alerts_disabled_by_policy() is True
    assert seen == ["DisableConnectionAlerts"]
    assert CA.alerts_enabled({"connection_alerts_enabled": True, "latency_enabled": True}) is False


def test_turning_it_off_in_settings_removes_the_open_notification(rig):
    rig.feed(good(), 120)
    rig.feed(lost(), 75)
    tag = rig.delivery.posts[0]["tag"]
    rig.config["connection_alerts_enabled"] = False
    rig.alerts.reconsider()
    assert rig.delivery.removed == [tag] and rig.saved[-1] is None


def test_an_earlier_runs_notification_comes_from_config_for_native_toasts_only(q_app):
    r = Rig(config={"connection_alert_open": "drop-42"})
    assert r.alerts.policy.needs_ticks()
    r.feed(good(), 120)
    assert r.delivery.removed == ["drop-42"] and r.saved[-1] is None
    r.alerts.shutdown()
    card = Rig(config={"connection_alert_open": "drop-42"}, native=False)
    assert not card.alerts.policy.needs_ticks()
    card.alerts.shutdown()


def test_shutdown_releases_the_delivery_and_stops_listening(rig):
    rig.feed(good(), 120)
    rig.feed(lost(), 30)
    rig.alerts.shutdown()
    assert rig.delivery.closed and not rig.alerts._timer.isActive()
    rig.feed(lost(), 120)                   # the state goes on; the notifier is gone
    assert rig.delivery.posts == []


def test_disrupted_is_emitted_even_while_an_outage_holds_the_state(q_app):
    clock = Clock()
    cs = CS.ConnectionState(enabled=True, clock=clock, mono=clock)
    seen = []
    cs.disrupted.connect(seen.append)
    for _ in range(40):
        cs.on_sample(good())
        clock.t += 3
    for _ in range(3):
        cs.on_sample(lost())
        clock.t += 3
    assert cs.state.kind == K.ROUTER_LOST
    cs.note_resume()
    cs.note_network_change()
    assert cs.state.kind == K.ROUTER_LOST          # the state itself stays put
    cs.on_sample(quiet())                           # the probe's own sleep detector
    assert seen == [CS.DISRUPT_RESUME, CS.DISRUPT_NETWORK, CS.DISRUPT_RESUME]
    cs.set_config(False, False, "1.1.1.1")
    cs.set_config(True, False, "1.1.1.1")
    assert seen[-1] == CS.DISRUPT_START


# --- texts ----------------------------------------------------------------------------------------------

EN = I18nStrings("en_US")
HE = I18nStrings("he_IL")


def _st(kind, *ev, host=None):
    return ConnState(kind, T0, evidence=ev, host=host)


def test_texts_say_the_router_answers_only_when_it_did():
    t, b = CA.lost_text(_st(K.INTERNET_LOST, EV_ROUTER_OK, host="1.1.1.1"), 61, EN)
    assert (t, b) == ("Can't reach the internet", "Your router answers, but 1.1.1.1 hasn't answered for about 1m.")
    _t, b = CA.lost_text(_st(K.INTERNET_LOST, host="1.1.1.1"), 61, EN)
    assert b == "1.1.1.1 hasn't answered for about 1m."
    t, b = CA.lost_text(_st(K.WINDOWS_NO_INTERNET, EV_ROUTER_OK), 125, EN)
    assert t == "Windows reports no internet" and b.endswith("failed for about 2m.") and "router" in b
    _t, b = CA.lost_text(_st(K.WINDOWS_NO_INTERNET), 125, EN)
    assert b == "Windows' own check has failed for about 2m."
    t, b = CA.lost_text(_st(K.ROUTER_LOST, EV_ROUTER_OK), 3700, EN)
    assert t == "Lost contact with your router" and b.startswith("No reply for about 1h 2m.")
    assert CA.back_text(None, EN) == ("Back online", "Your connection is back.")
    assert CA.back_text(301, EN) == ("Back online", "Your connection was down for about 5m.")
    t, b = CA.repeated_text(4, T0, EN)
    assert t == "Your connection keeps dropping" and b.startswith("4 drops in the last hour.")


def test_hebrew_texts_are_rtl_paragraphs_with_ltr_runs():
    t, b = CA.lost_text(_st(K.INTERNET_LOST, host="1.1.1.1"), 61, HE)
    assert t.startswith("‏") and b.startswith("‏")
    assert "‪1.1.1.1‬" in b and "‪1m‬" in b
    t, _b = CA.lost_text(_st(K.WINDOWS_NO_INTERNET, EV_ROUTER_OK), 61, HE)
    assert t.startswith("‏Windows")       # a Hebrew line that starts with a Latin word
    assert CA.action_text(HE).startswith("‏")
    assert not any(ch in CA.lost_text(_st(K.ROUTER_LOST), 61, EN)[1] for ch in "‏‪‬")


def test_the_keeps_dropping_time_is_in_the_languages_own_clock():
    """12 h where the language writes 12 h, 24 h where it writes 24 h; Western digits always."""
    from datetime import datetime
    ts = datetime(2026, 12, 9, 15, 5).timestamp()
    assert "until 3:05 PM -" in CA.repeated_text(4, ts, EN)[1]
    assert "15:05" in CA.repeated_text(4, ts, I18nStrings("de_DE"))[1]
    assert "오후 3:05" in CA.repeated_text(4, ts, I18nStrings("ko_KR"))[1]
    he = CA.repeated_text(4, ts, HE)[1]
    assert "‪15:05‬" in he and he.startswith("‏")
    assert "3:05 PM" in CA.repeated_text(4, ts, I18nStrings("bn_BD"))[1]   # Western digits


def test_clock_label_falls_back_to_24_h():
    from datetime import datetime
    from netspeedtray.utils.helpers import clock_label
    assert clock_label(datetime(2026, 1, 1, 9, 7), "xx_NOPE") in ("09:07", "9:07 AM")
    assert clock_label(datetime(2026, 1, 1, 0, 30), "en_US") == "12:30 AM"
    assert clock_label(datetime(2026, 1, 1, 23, 59), "fr_FR") == "23:59"


def test_rounded_durations_say_about_in_english():
    """Every duration shown is rounded to the minute, so every sentence with one says "about"."""
    import json
    en = json.loads((REPO / "src" / "netspeedtray" / "constants" / "locales" / "en_US.json")
                    .read_text(encoding="utf-8"))
    for k, v in en.items():
        if k.startswith("ALERT_") and "{duration}" in v:
            assert "about {duration}" in v, k


def test_every_alert_key_has_its_placeholders_in_every_locale():
    import json
    loc_dir = REPO / "src" / "netspeedtray" / "constants" / "locales"
    en = json.loads((loc_dir / "en_US.json").read_text(encoding="utf-8"))
    keys = [k for k in en if k.startswith("ALERT_") or k.startswith("CONN_ALERTS_")]
    assert len(keys) == 16
    for f in loc_dir.glob("*.json"):
        d = json.loads(f.read_text(encoding="utf-8"))
        for k in keys:
            want = sorted(re.findall(r"\{\w+\}", en[k]))
            assert sorted(re.findall(r"\{\w+\}", d[k])) == want, (f.name, k)


# --- installer + build pins -------------------------------------------------------------------------------

def _iss():
    return (REPO / "build" / "setup.iss").read_text(encoding="utf-8")


def test_installer_registers_the_same_identity_and_protocol():
    iss = _iss()
    assert f'#define MyAppAUMID "{constants.app.APP_USER_MODEL_ID}"' in iss
    assert f'#define MyAppUriScheme "{constants.app.URI_SCHEME}"' in iss
    reg = [ln for ln in iss.splitlines() if ln.startswith("Root: HKLM; Subkey: \"Software\\Classes\\")]
    aumid = [ln for ln in reg if "AppUserModelId\\{#MyAppAUMID}" in ln]
    assert any('ValueName: "DisplayName"' in ln and "uninsdeletekey" in ln for ln in aumid)
    assert any('ValueName: "IconUri"' in ln and "{app}\\_internal\\assets\\NetSpeedTray.ico" in ln
               for ln in aumid)
    proto = [ln for ln in reg if "Classes\\{#MyAppUriScheme}" in ln]
    assert any('ValueName: "URL Protocol"' in ln for ln in proto)
    assert any(ln.startswith('Root: HKLM; Subkey: "Software\\Classes\\{#MyAppUriScheme}";')
               and "uninsdeletekey" in ln for ln in proto)
    cmd = [ln for ln in proto if "shell\\open\\command" in ln]
    assert len(cmd) == 1 and '"""{app}\\{#MyAppExeName}"" ""%1"""' in cmd[0]


def test_installer_sets_no_shortcut_aumid():
    """The spike: a shortcut identity silences toasts once the shortcut is deleted, and pairing it with
    a process AUMID regroups the taskbar button - neither is used."""
    icons = _iss().split("[Icons]", 1)[1].split("\n[", 1)[0]
    assert "AppUserModelID" not in icons
    src = "\n".join(p.read_text(encoding="utf-8", errors="ignore")
                    for p in (REPO / "src").rglob("*.py") if "tests" not in p.parts)
    assert "SetCurrentProcessExplicitAppUserModelID" not in src


def test_build_bundles_and_pins_the_toast_packages():
    spec = (REPO / "build" / "netspeedtray.spec").read_text(encoding="utf-8")
    for mod in ("winrt.windows.data.xml.dom", "winrt.windows.ui.notifications"):
        assert f"'{mod}'," in spec.split("my_hidden_imports", 1)[1].split("]", 1)[0]
        assert re.search(r"for _need in \([^)]*'" + re.escape(mod) + "'", spec)
    req = (REPO / "requirements.txt").read_text(encoding="utf-8")
    req_in = (REPO / "requirements.in").read_text(encoding="utf-8")
    for pkg in ("winrt-windows-data-xml-dom", "winrt-windows-ui-notifications"):
        assert f'{pkg}==3.2.1 ; sys_platform == "win32"' in req
    for pkg in ("winrt-Windows.Data.Xml.Dom", "winrt-Windows.UI.Notifications"):
        assert f'{pkg}==3.2.1 ; sys_platform == "win32"' in req_in


# --- a toast click: the second-launch forward ------------------------------------------------------------

@pytest.fixture
def sc(monkeypatch):
    from netspeedtray.core import shutdown_channel as sc
    monkeypatch.setattr(sc, "_session_seconds_since_logon", lambda: 10_000.0)
    monkeypatch.setattr(sc, "_startup_link_name", lambda: None)
    monkeypatch.setattr(sc, "_startup_monitor_center", lambda: None)
    monkeypatch.setattr(sc, "_launched_by_explorer", lambda: False)
    return sc


def test_a_toast_click_asks_for_the_history(sc):
    app = constants.app
    assert sc.activation_kind(["netspeedtray:history?outage=1800000000"]) == app.ACTIVATE_WPARAM_SHOW_HISTORY
    assert sc.activation_kind(["netspeedtray:open"]) == app.ACTIVATE_WPARAM_SHOW_HISTORY
    # junk is not a toast click; flags keep their meaning
    assert sc.activation_kind(["netspeedtray:shutdown"]) == app.ACTIVATE_WPARAM_BACKGROUND
    assert sc.activation_kind(["--autostart", "netspeedtray:history"]) == app.ACTIVATE_WPARAM_SIGN_IN_DUPLICATE
    assert sc.activation_kind(["--relaunch", "netspeedtray:history"]) == app.ACTIVATE_WPARAM_RELAUNCH


def test_the_outage_id_travels_in_lparam_and_the_app_may_take_the_foreground(sc, monkeypatch):
    monkeypatch.setattr(sc, "_enum_top_level_windows", lambda: [0x20])
    monkeypatch.setattr(sc, "_has_target_prop", lambda h: True)
    monkeypatch.setattr(sc, "_window_pid", lambda h: 200)
    monkeypatch.setattr(sc.os, "getpid", lambda: 999)
    monkeypatch.setattr(sc, "_other_user_pids", lambda: set())
    post = MagicMock(return_value=True)
    allow = MagicMock(return_value=True)
    monkeypatch.setattr(sc, "_post", post)
    monkeypatch.setattr(sc, "_allow_foreground", allow)
    assert sc.request_activate(["netspeedtray:history?outage=1800000000"]) is True
    post.assert_called_once_with(0x20, sc.activate_message_id(),
                                 constants.app.ACTIVATE_WPARAM_SHOW_HISTORY, 1800000000)
    allow.assert_called_once_with(200)


def test_the_running_widget_opens_the_history_for_a_toast_click():
    from netspeedtray.views.widget.main import NetworkSpeedWidget
    fake = types.SimpleNamespace(logger=MagicMock(), show_from_second_launch=MagicMock(),
                                 open_connection_history=MagicMock(), show_running_panel=MagicMock(),
                                 _app_is_quitting=lambda: False)
    NetworkSpeedWidget.handle_activate_request(fake, constants.app.ACTIVATE_WPARAM_SHOW_HISTORY, 1800000000)
    fake.show_from_second_launch.assert_called_once_with(sign_in_duplicate=False, explain_yield=False)
    fake.open_connection_history.assert_called_once_with(1800000000)
    fake.show_running_panel.assert_not_called()
    fake.open_connection_history.reset_mock()
    fake._app_is_quitting = lambda: True
    NetworkSpeedWidget.handle_activate_request(fake, constants.app.ACTIVATE_WPARAM_SHOW_HISTORY, 5)
    fake.open_connection_history.assert_not_called()


def test_history_opens_the_c5_sheet_over_the_monitor(monkeypatch):
    """C5 exists: "Show history" opens the Monitor, then (next event-loop turn) the connection history
    sheet on that outage - no longer the Overview as an interim target."""
    from netspeedtray.views.widget import main as M
    from netspeedtray.views.monitor import connection_history_sheet as CHS
    window = MagicMock()
    fake = types.SimpleNamespace(logger=MagicMock(), _app_is_quitting=lambda: False, monitor_window=None,
                                 config={}, i18n=None)

    def open_monitor():
        fake.monitor_window = window
    fake.open_monitor_window = open_monitor
    fake._show_connection_history = types.MethodType(M.NetworkSpeedWidget._show_connection_history, fake)
    monkeypatch.setattr(M.QTimer, "singleShot", lambda ms, fn: fn())
    got = {}
    monkeypatch.setattr(CHS, "open_connection_history",
                        lambda mw, cfg, i18n, parent=None, outage_id=0, range_key=None:
                        got.update(parent=parent, outage_id=outage_id))
    M.NetworkSpeedWidget.open_connection_history(fake, 42)
    assert got == {"parent": window, "outage_id": 42}
    window.select_tab.assert_not_called()


def test_a_first_launch_from_a_click_opens_the_history():
    src = (REPO / "src" / "monitor.py").read_text(encoding="utf-8")
    body = src.split("8c.", 1)[1].split("# 9.", 1)[0]
    assert "find_activation(sys.argv[1:])" in body and "open_connection_history" in body


# --- which delivery -------------------------------------------------------------------------------------

@pytest.mark.parametrize("portable,registered,native", [(False, True, True), (True, True, False),
                                                        (False, False, False)])
def test_portable_or_unregistered_copies_never_use_the_toast_api(monkeypatch, q_app, portable,
                                                                 registered, native):
    from netspeedtray.views.widget import main as M
    from netspeedtray.utils import helpers
    from netspeedtray.core import toast_notifier as TN
    monkeypatch.setattr(helpers, "is_portable_install", lambda: portable)
    monkeypatch.setattr(TN, "identity_registered", lambda: registered)
    widget = types.SimpleNamespace(_connection_card_blocked=lambda: False,
                                   open_connection_history=lambda oid: None)
    delivery = M._connection_alert_delivery(widget)
    assert delivery.native is native
    delivery.shutdown()


# --- Settings ---------------------------------------------------------------------------------------------

@pytest.fixture
def section(q_app, monkeypatch):
    from netspeedtray.core import connection_alerts
    monkeypatch.setattr(connection_alerts, "alerts_disabled_by_policy", lambda: False)
    from netspeedtray.views.settings.pages.connection_section import ConnectionSettings
    return ConnectionSettings(lambda: None, EN)


def test_settings_switch_round_trips(section):
    section.load_settings({"connection_alerts_enabled": False})
    assert section.get_settings()["connection_alerts_enabled"] is False
    section.load_settings({})
    assert section.get_settings()["connection_alerts_enabled"] is True        # on by default
    assert section.anchor_widgets("connection_alerts_enabled") == [section._alerts]


def test_settings_switch_is_locked_by_policy_and_keeps_the_users_choice(section, monkeypatch):
    from netspeedtray.core import connection_alerts
    monkeypatch.setattr(connection_alerts, "alerts_disabled_by_policy", lambda: True)
    section.load_settings({"connection_alerts_enabled": True})
    assert not section._alerts.isEnabled() and not section._alerts.isChecked()
    assert section.get_settings()["connection_alerts_enabled"] is True        # kept underneath
    monkeypatch.setattr(connection_alerts, "alerts_disabled_by_policy", lambda: False)
    section.load_settings({"connection_alerts_enabled": True})
    assert section._alerts.isEnabled() and section._alerts.isChecked()


def test_config_defaults_and_schema():
    d = constants.config.defaults
    assert d.DEFAULT_CONFIG["connection_alerts_enabled"] is True
    assert d.DEFAULT_CONFIG["connection_alert_open"] == ""
    schema = d.VALIDATION_SCHEMA
    assert schema["connection_alerts_enabled"] == {"type": bool, "default": True}
    assert schema["connection_alert_open"] == {"type": str, "default": ""}


# --- end to end: the portable card on the real policy (2.3 review of 777040e2) ---------------------------

class _E2ECard(QObject):
    action_clicked = pyqtSignal()

    def __init__(self, title, body, action):
        super().__init__()
        self.title, self.body, self.action = title, body, action
        self.visible = False

    def show_at(self, point):
        self.visible = True

    def isVisible(self):
        return self.visible

    def underMouse(self):
        return False

    def close(self):
        self.visible = False


class _E2EAnchor:
    def frameGeometry(self):
        from PyQt6.QtCore import QRect
        return QRect(100, 100, 80, 30)


class CardRig:
    """The real ConnectionState, ConnectionAlerts (AlertPolicy) and CardDelivery on one clock; only the
    card window and the user's presence are fakes."""

    def __init__(self):
        from netspeedtray.views.widget.conn_alert_card import CardDelivery
        self.clock = Clock()
        self.away = False
        self.cards = []
        self.opened = []
        self.delivery = CardDelivery(
            _E2EAnchor(), self.opened.append, blocked=lambda: False, quiet_mode=lambda: False,
            card_factory=lambda t, b, a: self.cards.append(_E2ECard(t, b, a)) or self.cards[-1],
            away=lambda: self.away, clock=self.clock, wall=self.clock, cursor=lambda: None)
        self.sent = []                                  # what the policy handed the delivery
        real_post = self.delivery.post

        def spy(tag, title, body, outage_id, action_text, popup=True, **kw):
            self.sent.append((tag, title, popup, outage_id))
            return real_post(tag, title, body, outage_id, action_text, popup=popup, **kw)
        self.delivery.post = spy
        self.config = {"connection_alerts_enabled": True, "latency_enabled": True}
        self.cs = CS.ConnectionState(enabled=True, public_enabled=False, host="1.1.1.1",
                                     clock=self.clock, mono=self.clock)
        self.alerts = CA.ConnectionAlerts(self.cs, lambda: self.config, I18nStrings("en_US"),
                                          self.delivery, clock=self.clock, policy=lambda: False)

    def feed(self, sample, secs, every=3.0):
        end = self.clock.t + secs
        while self.clock.t < end:
            self.cs.on_sample(sample)
            self.alerts._on_tick()
            self.delivery.tick()                        # the card's own 1 s timer, coarser here
            self.clock.t += every

    def visible(self):
        return [c for c in self.cards if c.visible]


@pytest.fixture
def card_rig(q_app):
    r = CardRig()
    yield r
    r.alerts.shutdown()


def test_e2e_away_lost_then_back_shows_back_when_the_user_returns(card_rig):
    r = card_rig
    r.feed(good(), 120)
    r.away = True                                         # the user steps away
    r.feed(lost(), 75 + 600)                              # a drop, notified (held), lasting ~11 min
    assert [s[1] for s in r.sent] == ["Lost contact with your router"]
    assert r.cards == []                                  # nothing on screen while away
    r.feed(good(), 30)                                    # back: the policy still sends its "back"
    assert [s[1] for s in r.sent] == ["Lost contact with your router", "Back online"]
    assert r.sent[1][2] is True and r.cards == []
    r.feed(good(), 3600)                                  # an hour later, still away
    assert r.cards == []
    r.away = False                                        # the first input
    r.feed(good(), 3)
    shown = r.visible()
    assert len(r.cards) == 1 and len(shown) == 1          # only the latest state, never the "lost"
    assert shown[0].title == "Back online" and shown[0].action == "Show history"
    assert re.fullmatch(r"Your connection was down for about 1[01]m\.", shown[0].body), shown[0].body
    shown[0].action_clicked.emit()
    QApplication.processEvents()
    assert r.opened == [r.sent[1][3]] and r.sent[1][3] == r.sent[0][3]   # the outage's history row


def test_e2e_still_down_when_the_user_returns_says_the_true_duration(card_rig):
    r = card_rig
    r.feed(good(), 120)
    r.away = True
    r.feed(lost(), 75)                                    # notified at ~1m, held
    r.feed(lost(), 3 * 3600)                              # still down three hours later
    assert r.cards == []
    r.away = False
    r.feed(lost(), 3)
    shown = r.visible()
    assert len(shown) == 1 and shown[0].title == "Lost contact with your router"
    assert shown[0].body.startswith("No reply for about 3h"), shown[0].body
