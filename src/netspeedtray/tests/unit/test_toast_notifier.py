"""
2.3 C1a delivery layer (core/toast_notifier.py) - the toast spike's three conditions as tests, with the
winrt API mocked (a fake backend; no toast is ever shown):

1. identity = the installer's HKLM AppUserModelId key, and only THIS installation's (IconUri inside the
   running exe's folder); never a run from source, a copied exe or the portable build;
2. every winrt toast object released on aboutToQuit (the frozen exe crashed on exit otherwise);
3. clicks are protocol activations, allow-listed: open / history + an integer outage id only.

Plus the setting matrix (DISABLED_* = nothing, ERROR_NOT_FOUND = unknown = post), XML escaping and the
in-app card fallback (views/widget/conn_alert_card.py).
"""
import xml.etree.ElementTree as ET

import pytest
from PyQt6.QtCore import QObject, QPoint, QRect, pyqtSignal

from netspeedtray import constants
from netspeedtray.core import toast_notifier as TN
from netspeedtray.core.toast_notifier import (POST_DISABLED, POST_FAILED, POST_SHOWN, ToastDelivery,
                                              build_toast_xml, parse_activation_uri)


class FakeBackend:
    def __init__(self, setting=0):
        self.setting_value = setting
        self.shown = []
        self.removed = []
        self.history = set()
        self.released = 0

    def setting(self):
        if isinstance(self.setting_value, Exception):
            raise self.setting_value
        return self.setting_value

    def show(self, xml, tag, group, popup, expiry):
        self.shown.append((xml, tag, group, popup, expiry))
        self.history.add(tag)

    def remove(self, tag, group):
        self.removed.append((tag, group))
        self.history.discard(tag)

    def release(self):
        self.released += 1


# --- URI allow-list -----------------------------------------------------------------------------------

@pytest.mark.parametrize("arg,expected", [
    ("netspeedtray:history?outage=1800000000", ("history", 1800000000)),
    ("netspeedtray:open?outage=42", ("open", 42)),
    ("netspeedtray:open", ("open", 0)),
    ("NetSpeedTray:HISTORY?outage=7", ("history", 7)),
    ("netspeedtray://history/?outage=7", ("history", 7)),      # a browser's normalised form
    ("netspeedtray:history/", ("history", 0)),
])
def test_uri_parser_accepts_only_the_allow_list(arg, expected):
    assert parse_activation_uri(arg) == expected


@pytest.mark.parametrize("arg", [
    None, 42, "", "netspeedtray:", "netspeedtray:shutdown", "netspeedtray:delete?outage=1",
    "netspeedtray:history?outage=-1", "netspeedtray:history?outage=1x", "netspeedtray:history?outage=",
    "netspeedtray:history?outage=99999999999", "netspeedtray:history?outage=4294967296",
    "netspeedtray:history?outage=1&cmd=calc", "netspeedtray:history?id=1", "netspeedtray:history/../x",
    "netspeedtray:history%3Foutage=1", "netspeedtray:history?outage=%31", "http://netspeedtray:history",
    "netspeedtray:history?outage=1;calc", "netspeedtray:history\x00", "netspeedtray:history " ,
    "netspeedtray:" + "a" * 200, "--export-csv", "netspeedtray:history?outage=１",   # a full-width digit
])
def test_uri_parser_rejects_everything_else(arg):
    assert parse_activation_uri(arg) is None


def test_uri_parser_never_raises_on_fuzz():
    import random
    rnd = random.Random(1234)
    alphabet = "netspdryhiorqu:/?=&%0123456789-._ \x00‮"
    for _ in range(3000):
        arg = "netspeedtray:" + "".join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 40)))
        got = parse_activation_uri(arg)
        assert got is None or (got[0] in TN.URI_VERBS and 0 <= got[1] <= 0xFFFFFFFF)


def test_find_activation_takes_the_first_valid_uri():
    assert TN.find_activation(["--autostart", "netspeedtray:junk", "netspeedtray:history?outage=5"]) == \
        ("history", 5)
    assert TN.find_activation(["--relaunch"]) is None
    assert TN.find_activation(None) is None


# --- XML -----------------------------------------------------------------------------------------------

def test_toast_xml_escapes_text_and_uses_protocol_activation_only():
    xml = build_toast_xml('Router <b> & "x"', "1.1.1.1 \x01\x0b hasn't", 1800000000, "Show <history>")
    root = ET.fromstring(xml)                      # well-formed, whatever the text held
    assert root.get("activationType") == "protocol"
    assert root.get("launch") == "netspeedtray:open?outage=1800000000"
    texts = [t.text for t in root.iter("text")]
    assert texts == ['Router <b> & "x"', "1.1.1.1  hasn't"]
    (action,) = list(root.iter("action"))
    assert action.get("activationType") == "protocol"
    assert action.get("arguments") == "netspeedtray:history?outage=1800000000"
    assert action.get("content") == "Show <history>"
    # every activation the toast can produce parses back through the allow-list
    assert parse_activation_uri(root.get("launch")) == ("open", 1800000000)
    assert parse_activation_uri(action.get("arguments")) == ("history", 1800000000)


def test_toast_xml_keeps_rtl_marks():
    xml = build_toast_xml("‏כותרת", "‏‪1m‬", 1, "‏הצג")
    assert [t.text for t in ET.fromstring(xml).iter("text")] == ["‏כותרת", "‏‪1m‬"]


# --- setting matrix ------------------------------------------------------------------------------------

def test_enabled_posts_with_tag_group_and_expiry():
    b = FakeBackend(setting=0)
    d = ToastDelivery(backend=b)
    assert d.post("drop-1", "t", "b", 1, "Show history") == POST_SHOWN
    (_xml, tag, group, popup, expiry), = b.shown
    assert (tag, group, popup) == ("drop-1", constants.network.alerts.TOAST_GROUP, True)
    assert expiry == constants.network.alerts.TOAST_EXPIRY_SEC
    d.post("drop-1", "t2", "b2", 1, "Show history", popup=False)
    assert b.shown[-1][1:4] == ("drop-1", "connection", False)      # same entry, no banner


@pytest.mark.parametrize("setting", [1, 2, 3, 4])
def test_disabled_by_windows_posts_nothing(setting):
    b = FakeBackend(setting=setting)
    assert ToastDelivery(backend=b).post("drop-1", "t", "b", 1, "a") == POST_DISABLED
    assert b.shown == []


def test_setting_not_found_is_unknown_and_posts():
    err = OSError("not found")
    err.winerror = -2147023728          # 0x80070490 as a signed HRESULT
    b = FakeBackend(setting=None)
    assert ToastDelivery(backend=b).post("drop-1", "t", "b", 1, "a") == POST_SHOWN

    class NotFound(TN._WinrtBackend):
        def __init__(self):
            super().__init__("x")

            class N:
                @property
                def setting(self_inner):
                    raise err
            self._notifier = N()

        def _modules(self):
            return None, None, None
    assert NotFound().setting() is None


def test_a_failing_backend_never_raises():
    class Boom(FakeBackend):
        def show(self, *a):
            raise RuntimeError("winrt")

        def remove(self, *a):
            raise RuntimeError("winrt")
    d = ToastDelivery(backend=Boom())
    assert d.post("drop-1", "t", "b", 1, "a") == POST_FAILED
    d.remove("drop-1")


def test_remove_and_history():
    b = FakeBackend()
    d = ToastDelivery(backend=b)
    d.post("drop-1", "t", "b", 1, "a")
    assert b.history == {"drop-1"}
    d.remove("drop-1")
    assert b.removed == [("drop-1", "connection")] and b.history == set()


# --- teardown on aboutToQuit (spike condition 2) --------------------------------------------------------

class _FakeApp(QObject):
    aboutToQuit = pyqtSignal()


def test_about_to_quit_releases_every_winrt_object(q_app):
    b = FakeBackend()
    d = ToastDelivery(backend=b)
    app = _FakeApp()
    d.connect_quit(app)
    d.post("drop-1", "t", "b", 1, "a")
    app.aboutToQuit.emit()
    assert b.released == 1
    assert d.post("drop-1", "t", "b", 1, "a") == POST_FAILED   # nothing posted after teardown
    assert len(b.shown) == 1


def test_real_backend_keeps_no_toast_and_drops_the_notifier_on_release(monkeypatch):
    """The real backend with the winrt classes faked: show() keeps no reference to the toast or its
    document, and release() drops the one cached notifier."""
    import gc
    import weakref
    made = []

    class Doc:
        def load_xml(self, xml):
            self.xml = xml

    class Toast:
        def __init__(self, doc):
            self.doc = doc
            made.append(weakref.ref(self))

    class Notifier:
        setting = 0

        def show(self, toast):
            self.last_kind = type(toast).__name__

    class Manager:
        @staticmethod
        def create_toast_notifier_with_id(aumid):
            return Notifier()
    backend = TN._WinrtBackend("NetSpeedTray.NetSpeedTray")
    monkeypatch.setattr(backend, "_modules", lambda: (Doc, Toast, Manager))
    d = ToastDelivery(backend=backend)
    assert d.post("drop-1", "t", "b", 1, "a") == POST_SHOWN
    gc.collect()
    assert made and all(r() is None for r in made)
    notifier = weakref.ref(backend._notifier)
    d.shutdown()
    gc.collect()
    assert backend._notifier is None and notifier() is None


# --- identity ---------------------------------------------------------------------------------------------

def test_identity_needs_a_frozen_installed_copy_with_its_own_key(tmp_path):
    app = tmp_path / "NetSpeedTray"
    exe = app / "NetSpeedTray.exe"
    icon = str(app / "_internal" / "assets" / "NetSpeedTray.ico")
    reg = lambda aumid: icon  # noqa: E731
    assert TN.identity_registered(exe_path=str(exe), frozen=True, read_identity=reg) is True
    # a run from source never borrows an installed identity
    assert TN.identity_registered(exe_path=str(exe), frozen=False, read_identity=reg) is False
    # no key / a key without IconUri
    assert TN.identity_registered(exe_path=str(exe), frozen=True, read_identity=lambda a: None) is False
    assert TN.identity_registered(exe_path=str(exe), frozen=True, read_identity=lambda a: "") is False
    # a copied / portable exe elsewhere: the key belongs to another installation
    other = tmp_path / "Downloads" / "NetSpeedTray" / "NetSpeedTray.exe"
    assert TN.identity_registered(exe_path=str(other), frozen=True, read_identity=reg) is False
    # a sibling folder whose name merely starts the same
    twin = tmp_path / "NetSpeedTray2" / "NetSpeedTray.exe"
    assert TN.identity_registered(exe_path=str(twin), frozen=True, read_identity=reg) is False


def test_identity_reads_the_installer_key_name(monkeypatch):
    import winreg
    opened = []

    def fake_open(hive, path, *a):
        opened.append((hive, path))
        raise OSError("no key")
    monkeypatch.setattr(winreg, "OpenKey", fake_open)
    assert TN._read_identity(constants.app.APP_USER_MODEL_ID) is None
    assert opened == [(winreg.HKEY_LOCAL_MACHINE,
                       r"Software\Classes\AppUserModelId\NetSpeedTray.NetSpeedTray")]


# --- the in-app card (portable / no identity) -----------------------------------------------------------

class FakeCard(QObject):
    action_clicked = pyqtSignal()

    def __init__(self, title, body, action):
        super().__init__()
        self.title, self.body, self.action = title, body, action
        self.visible = False
        self.closed = False
        self.hover = False

    def underMouse(self):
        return self.hover

    def show_at(self, point):
        self.visible = True

    def isVisible(self):
        return self.visible

    def close(self):
        self.closed = True
        self.visible = False


class Anchor:
    def frameGeometry(self):
        return QRect(100, 100, 80, 30)


def _card(blocked=False, quiet=False, away=False, clock=None):
    """``away``: a bool, or a callable (the tests' user presence; never the real machine's idle)."""
    from netspeedtray.views.widget.conn_alert_card import CardDelivery
    made, opened = [], []

    def factory(t, b, a):
        made.append(FakeCard(t, b, a))
        return made[-1]
    kwargs = {} if clock is None else {"clock": clock}
    d = CardDelivery(Anchor(), opened.append, blocked=lambda: blocked, quiet_mode=lambda: quiet,
                     card_factory=factory, away=away if callable(away) else (lambda: away), **kwargs)
    return d, made, opened


def test_card_shows_with_its_history_button(q_app):
    d, made, opened = _card()
    assert d.native is False
    assert d.post("drop-1", "Lost", "No reply", 77, "Show history") == POST_SHOWN
    assert made[0].visible and made[0].action == "Show history"
    made[0].action_clicked.emit()
    q_app.processEvents()
    assert opened == [77]


@pytest.mark.parametrize("blocked,quiet", [(True, False), (False, True)])
def test_card_that_cannot_be_seen_is_dropped_not_queued(q_app, blocked, quiet):
    d, made, _ = _card(blocked=blocked, quiet=quiet)
    assert d.post("drop-1", "Lost", "x", 1, "a") == POST_FAILED
    assert made == []


def test_card_silent_update_only_rewrites_a_card_on_screen(q_app):
    d, made, _ = _card()
    assert d.post("drop-1", "Lost", "x", 1, "a", popup=False) == POST_SHOWN
    assert made == []                                          # nothing opened by a silent update
    d.post("drop-1", "Lost", "x", 1, "a")
    d.post("drop-1", "Lost", "y", 1, "a", popup=False)
    assert len(made) == 2 and made[0].closed and made[1].body == "y"


def test_card_back_replaces_and_remove_closes(q_app):
    d, made, _ = _card()
    d.post("drop-1", "Lost", "x", 1, "a")
    d.post("drop-1", "Back", "y", 1, "a")
    assert made[0].closed and made[1].visible
    d.remove("drop-1")
    assert made[1].closed
    d.shutdown()
    assert d.post("drop-2", "Lost", "x", 2, "a") == POST_FAILED


# --- review fixes (C1a review 2026-12-09) -----------------------------------------------------------

def test_no_dead_history_reading_api():
    """Nothing reads Notification Center back (an earlier run's toast is tracked by its saved tag)."""
    from netspeedtray.core.toast_notifier import _WinrtBackend
    from netspeedtray.views.widget.conn_alert_card import CardDelivery
    assert not hasattr(ToastDelivery, "shown_tags")
    assert not hasattr(CardDelivery, "shown_tags")
    assert not hasattr(_WinrtBackend, "tags")


@pytest.mark.parametrize("uri", ["netspeedtray:open\n", "netspeedtray:history?outage=5\n",
                                 "netspeedtray:open/\n", "netspeedtray:history\r\n"])
def test_a_trailing_newline_is_not_a_valid_uri(uri):
    assert parse_activation_uri(uri) is None
    assert TN.find_activation([uri]) is None


# --- the portable card waits for the user (2.3, owner 2026-12-10; VM test 12-10 F3) -------------------

class _Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class _Presence:
    def __init__(self, away=False):
        self.away = away

    def __call__(self):
        return self.away


def _waiting_card(blocked=False, quiet=False):
    clock, presence = _Clock(), _Presence()
    d, made, opened = _card(blocked=blocked, quiet=quiet, away=presence, clock=clock)
    return d, made, opened, clock, presence


def _run(d, clock, seconds, step=1.0):
    """Advance the clock ``seconds`` in timer-sized steps, ticking the delivery each step."""
    n = int(round(seconds / step))
    for _ in range(n):
        clock.t += step
        d.tick()


_DISMISS_S = constants.network.alerts.CARD_DISMISS_MS / 1000.0


def test_card_for_an_active_user_still_hides_after_the_dismiss_time(q_app):
    d, made, _, clock, _p = _waiting_card()
    assert d.post("drop-1", "Lost", "x", 1, "a") == POST_SHOWN
    _run(d, clock, _DISMISS_S - 2)
    assert made[0].visible
    _run(d, clock, 3)
    assert made[0].closed


def test_card_posted_while_away_is_held_and_shown_on_the_first_input(q_app):
    d, made, _, clock, presence = _waiting_card()
    presence.away = True
    assert d.post("drop-1", "Lost", "x", 1, "a") == POST_SHOWN   # held: the policy tracks its "back"
    assert made == []
    _run(d, clock, 3600)                                         # an hour away: still held, not shown
    assert made == []
    presence.away = False                                        # the first input
    _run(d, clock, 1)
    assert len(made) == 1 and made[0].visible and made[0].title == "Lost"
    _run(d, clock, _DISMISS_S + 1)                               # then the usual countdown
    assert made[0].closed


def test_only_the_latest_state_is_held_back_replaces_lost(q_app):
    d, made, opened, clock, presence = _waiting_card()
    presence.away = True
    d.post("drop-1", "Lost", "router", 1, "a")
    d.post("drop-1", "Lost", "internet", 1, "a", popup=False)    # an escalation rewrites the held one
    _run(d, clock, 60)
    d.post("drop-1", "Back online", "down for about 1m", 1, "Show history")
    _run(d, clock, 60)
    presence.away = False
    _run(d, clock, 1)
    assert [c.title for c in made] == ["Back online"]            # never the stale "lost"
    assert made[0].action == "Show history"
    made[0].action_clicked.emit()
    q_app.processEvents()
    assert opened == [1]


def test_a_silent_escalation_rewrites_the_held_card(q_app):
    d, made, _, clock, presence = _waiting_card()
    presence.away = True
    d.post("drop-1", "Lost", "router", 1, "a")
    d.post("drop-1", "Lost", "internet", 1, "a", popup=False)
    presence.away = False
    _run(d, clock, 1)
    assert [(c.title, c.body) for c in made] == [("Lost", "internet")]


def test_several_outages_while_away_show_only_the_latest(q_app):
    d, made, _, clock, presence = _waiting_card()
    presence.away = True
    d.post("drop-1", "Lost", "a", 1, "x")
    d.post("drop-1", "Back online", "a", 1, "x")
    d.post("drop-2", "Lost", "b", 2, "x")
    d.post("drop-2", "Back online", "b", 2, "x")
    d.post("repeat", "Keeps dropping", "c", None, "x")           # the rate limit's notice, as toasts
    presence.away = False
    _run(d, clock, 1)
    assert [c.title for c in made] == ["Keeps dropping"]


def test_a_silent_update_for_another_tag_never_replaces_the_held_card(q_app):
    d, made, _, clock, presence = _waiting_card()
    presence.away = True
    d.post("drop-2", "Lost", "b", 2, "x")
    d.post("drop-1", "Lost", "old", 1, "x", popup=False)
    presence.away = False
    _run(d, clock, 1)
    assert [(c.title, c.body) for c in made] == [("Lost", "b")]


def test_a_held_card_removed_by_the_policy_is_never_shown(q_app):
    d, made, _, clock, presence = _waiting_card()
    presence.away = True
    d.post("drop-1", "Lost", "x", 1, "a")
    d.remove("drop-1")                                           # e.g. Windows' verdict cleared
    presence.away = False
    _run(d, clock, 2)
    assert made == []


def test_a_held_card_past_the_expiry_is_dropped_silently(q_app):
    d, made, _, clock, presence = _waiting_card()
    presence.away = True
    d.post("drop-1", "Lost", "x", 1, "a")
    clock.t += constants.network.alerts.TOAST_EXPIRY_SEC - 5
    d.tick()
    _run(d, clock, 10)
    presence.away = False
    _run(d, clock, 2)
    assert made == []


def test_a_held_card_just_inside_the_expiry_is_shown(q_app):
    d, made, _, clock, presence = _waiting_card()
    presence.away = True
    d.post("drop-1", "Lost", "x", 1, "a")
    clock.t += constants.network.alerts.TOAST_EXPIRY_SEC - 10
    d.tick()
    presence.away = False
    _run(d, clock, 1)
    assert len(made) == 1 and made[0].visible


def test_countdown_runs_only_while_the_user_is_active(q_app):
    d, made, _, clock, presence = _waiting_card()
    d.post("drop-1", "Lost", "x", 1, "a")
    _run(d, clock, 5)
    presence.away = True                                         # walked away with the card up
    _run(d, clock, 600)
    assert made[0].visible and not made[0].closed
    presence.away = False
    _run(d, clock, _DISMISS_S - 2)                               # a full countdown from the return
    assert made[0].visible
    _run(d, clock, 3)
    assert made[0].closed


def test_hovering_the_card_pauses_the_countdown(q_app):
    d, made, _, clock, _p = _waiting_card()
    d.post("drop-1", "Lost", "x", 1, "a")
    _run(d, clock, 10)
    made[0].hover = True
    _run(d, clock, 50)                                           # under the 60 s cap
    assert made[0].visible
    made[0].hover = False                                        # resumes where it stopped (~5 s left)
    _run(d, clock, 3)
    assert made[0].visible
    _run(d, clock, 3)
    assert made[0].closed


def test_a_late_tick_does_not_eat_the_countdown(q_app):
    """A sleep / hung GUI between two ticks is not reading time."""
    d, made, _, clock, _p = _waiting_card()
    d.post("drop-1", "Lost", "x", 1, "a")
    clock.t += 3600
    d.tick()
    assert made[0].visible


@pytest.mark.parametrize("blocked,quiet", [(True, False), (False, True)])
def test_a_held_card_refused_on_return_keeps_waiting(q_app, blocked, quiet):
    """Back into a fullscreen app / a presentation / a modal: the held card waits until that ends."""
    gate = {"blocked": False, "quiet": False}
    from netspeedtray.views.widget.conn_alert_card import CardDelivery
    made = []
    clock, presence = _Clock(), _Presence(True)
    d = CardDelivery(Anchor(), lambda o: None, blocked=lambda: gate["blocked"],
                     quiet_mode=lambda: gate["quiet"],
                     card_factory=lambda t, b, a: made.append(FakeCard(t, b, a)) or made[-1],
                     away=presence, clock=clock)
    d.post("drop-1", "Lost", "x", 1, "a")
    gate["blocked"], gate["quiet"] = blocked, quiet
    presence.away = False
    _run(d, clock, 600)                                          # ten minutes in fullscreen
    assert made == []
    gate["blocked"] = gate["quiet"] = False
    _run(d, clock, 1)
    assert len(made) == 1 and made[0].visible


def test_a_held_card_refused_until_the_expiry_is_dropped(q_app):
    from netspeedtray.views.widget.conn_alert_card import CardDelivery
    made = []
    clock, presence, gate = _Clock(), _Presence(True), {"no": False}
    d = CardDelivery(Anchor(), lambda o: None, blocked=lambda: gate["no"], quiet_mode=lambda: False,
                     card_factory=lambda t, b, a: made.append(FakeCard(t, b, a)) or made[-1],
                     away=presence, clock=clock)
    d.post("drop-1", "Lost", "x", 1, "a")
    presence.away, gate["no"] = False, True
    _run(d, clock, 1)
    clock.t += constants.network.alerts.TOAST_EXPIRY_SEC
    d.tick()
    gate["no"] = False
    _run(d, clock, 2)
    assert made == []


def test_a_new_card_while_away_replaces_the_one_on_screen(q_app):
    d, made, _, clock, presence = _waiting_card()
    d.post("drop-1", "Lost", "x", 1, "a")
    presence.away = True
    d.post("drop-1", "Back online", "y", 1, "a")
    assert made[0].closed and len(made) == 1                     # the stale "lost" is gone at once
    presence.away = False
    _run(d, clock, 1)
    assert len(made) == 2 and made[1].title == "Back online" and made[1].visible


def test_the_card_timer_runs_only_while_a_card_is_held_or_shown(q_app):
    d, made, _, clock, presence = _waiting_card()
    assert d._timer is None
    presence.away = True
    d.post("drop-1", "Lost", "x", 1, "a")
    assert d._timer is not None and d._timer.isActive()
    assert d._timer.interval() == constants.network.alerts.CARD_TICK_MS
    presence.away = False
    _run(d, clock, _DISMISS_S + 3)
    assert made[0].closed and not d._timer.isActive()
    d.post("drop-2", "Lost", "x", 2, "a")
    made[1].close()                                              # the user closed it (X)
    d.tick()
    assert not d._timer.isActive()
    d.shutdown()
    assert d._timer is None


def test_shutdown_drops_a_held_card(q_app):
    d, made, _, clock, presence = _waiting_card()
    presence.away = True
    d.post("drop-1", "Lost", "x", 1, "a")
    d.shutdown()
    presence.away = False
    d.tick()
    assert made == []


def test_the_real_card_has_no_flyout_timer_of_its_own(q_app, monkeypatch):
    """The Flyout's own auto-dismiss would close the card on time even while the user is away."""
    from netspeedtray.views import flyout as flyout_mod
    from netspeedtray.views.widget.conn_alert_card import CardDelivery
    seen = {}

    class _Spy:
        def __init__(self, title, body, action_text=None, auto_dismiss_ms=12000, **kw):
            seen["ms"] = auto_dismiss_ms
    monkeypatch.setattr(flyout_mod, "Flyout", _Spy)
    CardDelivery(Anchor(), lambda o: None, away=lambda: False)._make("t", "b", "a")
    assert seen["ms"] == 0


def test_user_away_is_locked_or_idle_never_busy(monkeypatch):
    from netspeedtray.utils import user_presence as up
    monkeypatch.setattr(up, "idle_seconds", lambda: 5.0)
    monkeypatch.setattr(up, "notification_state", lambda: up.QUNS_NOT_PRESENT)
    assert up.user_away(120) is True                              # locked / screen saver
    for busy in (up.QUNS_BUSY, up.QUNS_RUNNING_D3D_FULL_SCREEN, up.QUNS_PRESENTATION_MODE):
        monkeypatch.setattr(up, "notification_state", lambda b=busy: b)
        assert up.user_away(120) is False                         # someone IS there: the gate's call
    monkeypatch.setattr(up, "notification_state", lambda: None)
    monkeypatch.setattr(up, "idle_seconds", lambda: 120.0)
    assert up.user_away(120) is True
    monkeypatch.setattr(up, "idle_seconds", lambda: None)
    assert up.user_away(120) is False                             # fails open


def test_the_default_away_probe_uses_the_card_idle_limit(monkeypatch):
    from netspeedtray.utils import user_presence as up
    from netspeedtray.views.widget import conn_alert_card as cac
    monkeypatch.undo()                                            # the autouse "user present" stub
    seen = []
    monkeypatch.setattr(up, "user_away", lambda s: seen.append(s) or True)
    assert cac.user_away() is True
    assert seen == [constants.network.alerts.CARD_MAX_IDLE_S]


def test_the_real_flyout_card_closes_on_the_delivery_countdown_and_pauses_under_the_pointer(qtbot):
    from PyQt6.QtCore import Qt
    from netspeedtray.views.widget.conn_alert_card import CardDelivery
    clock, presence = _Clock(), _Presence()
    d = CardDelivery(Anchor(), lambda o: None, blocked=lambda: False, quiet_mode=lambda: False,
                     away=presence, clock=clock)
    assert d.post("drop-1", "Lost", "x", 1, "Show history") == POST_SHOWN
    card = d._card
    assert card.isVisible() and not card._timer.isActive()        # no Flyout timer: ours only
    card.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)       # the pointer is on it
    _run(d, clock, _DISMISS_S + 5)
    assert card.isVisible()
    card.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, False)
    _run(d, clock, _DISMISS_S + 1)
    assert d._card is None
    from PyQt6 import sip
    qtbot.waitUntil(lambda: sip.isdeleted(card) or not card.isVisible())
    d.shutdown()


def test_the_autouse_fixture_makes_the_default_probe_present(q_app, monkeypatch):
    """A delivery built without ``away`` never reads this machine's idle time in a test."""
    from netspeedtray.utils import user_presence as up
    from netspeedtray.views.widget.conn_alert_card import CardDelivery
    monkeypatch.setattr(up, "user_away", lambda s: True)          # an idle runner
    monkeypatch.setattr(TN, "windows_notification_mode", lambda: 1)  # ... in Do not disturb
    made = []
    d = CardDelivery(Anchor(), lambda o: None, blocked=lambda: False,
                     card_factory=lambda t, b, a: made.append(FakeCard(t, b, a)) or made[-1])
    assert d.post("drop-1", "Lost", "x", 1, "a") == POST_SHOWN and made[0].visible
    d.shutdown()


def test_a_card_on_screen_past_the_expiry_is_closed(q_app):
    """The on-screen half of the 24 h expiry: a card left up while the user is away."""
    d, made, _, clock, presence = _waiting_card()
    d.post("drop-1", "Lost", "x", 1, "a")
    presence.away = True
    clock.t += constants.network.alerts.TOAST_EXPIRY_SEC - 5
    d.tick()
    assert made[0].visible
    _run(d, clock, 10)
    assert made[0].closed


def test_the_late_tick_cap_is_two_intervals(q_app):
    """Three ticks 5 s apart count 2 s each (6 s of the countdown), not 15 s."""
    d, made, _, clock, _p = _waiting_card()
    d.post("drop-1", "Lost", "x", 1, "a")
    for _ in range(3):
        clock.t += 5
        d.tick()
    assert made[0].visible
    _run(d, clock, _DISMISS_S - 6 + 1)
    assert made[0].closed


def test_a_card_posted_while_present_supersedes_a_held_one(q_app):
    """The user is back but the tick has not run yet: the new post wins, the held state is gone."""
    d, made, _, clock, presence = _waiting_card()
    presence.away = True
    d.post("drop-1", "Lost", "x", 1, "a")
    presence.away = False
    d.post("drop-1", "Back online", "y", 1, "a")
    _run(d, clock, 3)
    assert [c.title for c in made] == ["Back online"]


@pytest.mark.parametrize("held", [True, False])
def test_a_silent_rewrite_does_not_restart_the_expiry(q_app, held):
    d, made, _, clock, presence = _waiting_card()
    presence.away = held
    d.post("drop-1", "Lost", "router", 1, "a")
    presence.away = True                                          # the on-screen one waits too
    clock.t += constants.network.alerts.TOAST_EXPIRY_SEC - 10
    d.tick()
    d.post("drop-1", "Lost", "internet", 1, "a", popup=False)     # an escalation, 24 h in
    _run(d, clock, 20)
    presence.away = False
    _run(d, clock, 2)
    assert all(c.closed for c in made)                           # nothing left on screen
    assert not any(c.visible for c in made)


def test_a_refused_post_leaves_another_card_on_screen(q_app):
    gate = {"no": False}
    from netspeedtray.views.widget.conn_alert_card import CardDelivery
    made = []
    clock = _Clock()
    d = CardDelivery(Anchor(), lambda o: None, blocked=lambda: gate["no"], quiet_mode=lambda: False,
                     card_factory=lambda t, b, a: made.append(FakeCard(t, b, a)) or made[-1],
                     away=lambda: False, clock=clock)
    d.post("drop-1", "Back online", "x", 1, "a")
    gate["no"] = True                                             # e.g. a modal dialog of ours opens
    assert d.post("repeat", "Keeps dropping", "y", None, "a") == POST_FAILED
    assert made[0].visible and len(made) == 1
    assert d.post("drop-1", "Lost", "z", 1, "a") == POST_FAILED   # the same tag: the stale one goes
    assert made[0].closed


@pytest.mark.parametrize("state,quiet", [
    (1, False),     # not present: away (held), never a refusal
    (2, True), (3, True), (4, True), (6, True), (7, True),   # busy, D3D, presentation, quiet time, app
    (5, False), (None, False)])
def test_card_quiet_probe_is_the_shell_state(monkeypatch, state, quiet):
    monkeypatch.undo()                                  # the autouse stub: the real probe
    from netspeedtray.utils import user_presence as up
    from netspeedtray.views.widget import conn_alert_card as cac
    monkeypatch.setattr(up, "notification_state", lambda: state)
    monkeypatch.setattr(TN, "windows_notification_mode", lambda: TN.MODE_UNRESTRICTED)
    assert cac.windows_quiet_mode() is quiet


@pytest.mark.parametrize("mode,quiet", [(0, False), (1, True), (2, True), (None, False)])
def test_card_quiet_probe_sees_do_not_disturb(monkeypatch, mode, quiet):
    """The shell's state says "accepts" (5) under Do not disturb (toast spike section 2): the one
    read-only NotificationMode query sees it (1 PriorityOnly; 2 AlarmsOnly). Unreadable fails open."""
    monkeypatch.undo()                                  # the autouse stub: the real probe
    from netspeedtray.utils import user_presence as up
    from netspeedtray.views.widget import conn_alert_card as cac
    monkeypatch.setattr(up, "notification_state", lambda: up.QUNS_ACCEPTS_NOTIFICATIONS)
    monkeypatch.setattr(TN, "windows_notification_mode", lambda: mode)
    assert cac.windows_quiet_mode() is quiet


class _FakeToastApi:
    """A fake Windows.UI.Notifications: get_default() and its notification_mode are the ONLY calls
    allowed on the card path; every object handed out is tracked by a weak reference."""

    def __init__(self, mode):
        import weakref
        api = self
        self.calls, self.handed_out, self.mode = [], [], mode

        class _ForUser:
            @property
            def notification_mode(self):
                api.calls.append("notification_mode")
                return api.mode

            def __getattr__(self, name):
                api.calls.append(name)
                raise AssertionError(f"toast API {name} called on the card path")

        class _Manager:
            @staticmethod
            def get_default():
                api.calls.append("get_default")
                obj = _ForUser()
                api.handed_out.append(weakref.ref(obj))
                return obj

            def __getattr__(self, name):
                raise AssertionError(name)

        for forbidden in ("create_toast_notifier", "create_toast_notifier_with_id", "history",
                          "get_for_user"):
            def _no(*a, _n=forbidden, **k):
                api.calls.append(_n)
                raise AssertionError(f"toast API {_n} called on the card path")
            setattr(_Manager, forbidden, staticmethod(_no))
        self.manager = _Manager

    def install(self, monkeypatch):
        import sys
        import types as _types
        fake = _types.ModuleType("winrt.windows.ui.notifications")
        fake.ToastNotificationManager = self.manager

        def _no_toast(*a, **k):
            self.calls.append("ToastNotification")
            raise AssertionError("a toast was built on the card path")
        fake.ToastNotification = _no_toast
        monkeypatch.setitem(sys.modules, "winrt.windows.ui.notifications", fake)


@pytest.mark.parametrize("mode", [0, 1])
def test_the_card_path_only_reads_the_notification_mode(monkeypatch, q_app, mode):
    """Portable builds never post a toast or create a notifier (no identity), and keep no winrt
    object (the frozen-exe exit crash): one read-only NotificationMode query, dropped at once."""
    import gc
    monkeypatch.undo()                                  # the autouse stubs: the REAL quiet probe here
    monkeypatch.setattr("netspeedtray.views.widget.conn_alert_card.user_away", lambda: False)
    api = _FakeToastApi(mode)
    api.install(monkeypatch)
    from netspeedtray.utils import user_presence as up
    monkeypatch.setattr(up, "notification_state", lambda: up.QUNS_ACCEPTS_NOTIFICATIONS)
    from netspeedtray.views.widget.conn_alert_card import CardDelivery
    made = []
    d = CardDelivery(Anchor(), lambda o: None, blocked=lambda: False,
                     card_factory=lambda t, b, a: made.append(FakeCard(t, b, a)) or made[-1])
    result = d.post("drop-1", "Lost", "x", 1, "a")
    d.tick()
    gc.collect()
    assert set(api.calls) <= {"get_default", "notification_mode"} and "notification_mode" in api.calls
    assert api.handed_out and all(r() is None for r in api.handed_out)    # nothing kept
    if mode == 0:
        assert result == POST_SHOWN and made
    else:                                                                   # Do not disturb
        assert result == POST_FAILED and made == []
    d.shutdown()


def test_a_held_repeated_notice_is_dropped_once_its_time_has_passed(q_app):
    """"No more alerts until 09:40" shown at 10:00 would be false."""
    from netspeedtray.views.widget.conn_alert_card import CardDelivery
    made = []
    clock, presence, wall = _Clock(), _Presence(True), _Clock(1_800_000_000.0)
    d = CardDelivery(Anchor(), lambda o: None, blocked=lambda: False, quiet_mode=lambda: False,
                     card_factory=lambda t, b, a: made.append(FakeCard(t, b, a)) or made[-1],
                     away=presence, clock=clock, wall=wall)
    d.post("repeat", "Keeps dropping", "until 09:40", None, "a", expires_at=wall.t + 1800)
    clock.t += 1700
    wall.t += 1700
    d.tick()
    clock.t += 200
    wall.t += 200
    d.tick()
    presence.away = False
    _run(d, clock, 2)
    assert made == []


def test_a_held_repeated_notice_still_valid_is_shown(q_app):
    from netspeedtray.views.widget.conn_alert_card import CardDelivery
    made = []
    clock, presence, wall = _Clock(), _Presence(True), _Clock(1_800_000_000.0)
    d = CardDelivery(Anchor(), lambda o: None, blocked=lambda: False, quiet_mode=lambda: False,
                     card_factory=lambda t, b, a: made.append(FakeCard(t, b, a)) or made[-1],
                     away=presence, clock=clock, wall=wall)
    d.post("repeat", "Keeps dropping", "until 09:40", None, "a", expires_at=wall.t + 1800)
    wall.t += 600
    presence.away = False
    _run(d, clock, 1)
    assert len(made) == 1


def test_connection_alerts_passes_the_until_time_only_to_a_holding_delivery(q_app):
    from netspeedtray.core import connection_alerts as CA
    from netspeedtray.constants.i18n import I18nStrings
    from PyQt6.QtCore import QObject as _QO, pyqtSignal as _sig

    class _State(_QO):
        changed = _sig(object)
        disrupted = _sig(str)
        state = None

    class _Rec:
        def __init__(self, holds):
            if holds:
                self.holds_cards = True
            self.native = not holds
            self.kw = None

        def post(self, tag, title, body, outage_id, action_text, popup=True, **kw):
            self.kw = kw
            return POST_SHOWN

        def remove(self, tag):
            pass

        def shutdown(self):
            pass
    for holds, expect in ((True, {"expires_at": 1_800_003_600.0}), (False, {})):
        rec = _Rec(holds)
        a = CA.ConnectionAlerts(_State(), lambda: {}, I18nStrings("en_US"), rec, policy=lambda: False)
        a.repeated(4, 1_800_003_600.0)
        assert rec.kw == expect
        a.shutdown()


def test_a_held_lost_card_says_how_long_it_has_really_been_down(q_app):
    """Held overnight, "hasn't answered for about 1m" at 08:00 would be false."""
    d, made, _, clock, presence = _waiting_card()
    presence.away = True
    d.post("drop-1", "Lost", "down 60 s", 1, "a", render=lambda later: ("Lost", f"down {60 + later:.0f} s"))
    _run(d, clock, 100)
    presence.away = False
    _run(d, clock, 1)
    assert made[0].body == "down 161 s"


def test_a_silent_rewrite_renders_from_its_own_post_time(q_app):
    d, made, _, clock, presence = _waiting_card()
    presence.away = True
    d.post("drop-1", "Lost", "router 60", 1, "a", render=lambda later: ("Lost", f"router {60 + later:.0f}"))
    _run(d, clock, 100)
    d.post("drop-1", "Lost", "internet 160", 1, "a", popup=False,
           render=lambda later: ("Lost", f"internet {160 + later:.0f}"))
    _run(d, clock, 40)
    presence.away = False
    _run(d, clock, 1)
    assert made[0].body == "internet 201"


def test_a_card_on_screen_is_refreshed_when_the_user_returns(q_app):
    d, made, _, clock, presence = _waiting_card()
    d.post("drop-1", "Lost", "down 60 s", 1, "a", render=lambda later: ("Lost", f"down {60 + later:.0f} s"))
    _run(d, clock, 2)
    presence.away = True
    _run(d, clock, 600)
    presence.away = False
    _run(d, clock, 1)
    assert made[-1].visible and made[-1].body == "down 663 s"


def test_connection_alerts_passes_a_lost_renderer_to_a_holding_delivery(q_app):
    from netspeedtray.core import connection_alerts as CA
    from netspeedtray.core.connection_state import ConnKind, ConnState
    from netspeedtray.constants.i18n import I18nStrings
    from PyQt6.QtCore import QObject as _QO, pyqtSignal as _sig

    class _State(_QO):
        changed = _sig(object)
        disrupted = _sig(str)
        state = None

    class _Rec:
        holds_cards, native = True, False

        def post(self, tag, title, body, outage_id, action_text, popup=True, **kw):
            self.body, self.kw = body, kw
            return POST_SHOWN

        def remove(self, tag):
            pass

        def shutdown(self):
            pass
    rec = _Rec()
    a = CA.ConnectionAlerts(_State(), lambda: {}, I18nStrings("en_US"), rec, policy=lambda: False)
    st = ConnState(kind=ConnKind.ROUTER_LOST)
    a.lost("drop-1", 1, st, 60.0, True)
    assert "1m" in rec.body
    title, body = rec.kw["render"](3 * 3600.0)
    assert "3h" in body and title == "Lost contact with your router"
    a.shutdown()


def test_a_pointer_parked_where_the_card_opens_does_not_freeze_it(q_app):
    d, made, _, clock, _p = _waiting_card()

    def factory_hover(t, b, a):
        card = FakeCard(t, b, a)
        card.hover = True                                         # the pointer was already there
        made.append(card)
        return card
    d._card_factory = factory_hover
    d.post("drop-1", "Lost", "x", 1, "a")
    _run(d, clock, _DISMISS_S + 1)
    assert made[0].closed


def test_a_parked_pointer_is_seen_by_the_cursor_before_qt_flags_it(q_app):
    """Right after the show Qt may not have flagged the card under the mouse yet: the cursor
    position inside its frame counts as "already there" too."""
    from netspeedtray.views.widget.conn_alert_card import CardDelivery
    made = []

    class _Framed(FakeCard):
        def frameGeometry(self):
            return QRect(100, 60, 200, 40)
    clock = _Clock()
    d = CardDelivery(Anchor(), lambda o: None, blocked=lambda: False, quiet_mode=lambda: False,
                     card_factory=lambda t, b, a: made.append(_Framed(t, b, a)) or made[-1],
                     away=lambda: False, clock=clock, cursor=lambda: QPoint(150, 80))
    d.post("drop-1", "Lost", "x", 1, "a")
    made[0].hover = True                                          # Qt catches up on the next move
    _run(d, clock, _DISMISS_S + 1)
    assert made[0].closed


def test_hover_pauses_for_at_most_a_minute(q_app):
    d, made, _, clock, _p = _waiting_card()
    d.post("drop-1", "Lost", "x", 1, "a")
    _run(d, clock, 5)
    made[0].hover = True                                          # the pointer rests on it for good
    limit = constants.network.alerts.CARD_HOVER_PAUSE_MAX_S
    _run(d, clock, limit + _DISMISS_S - 5 - 2)
    assert made[0].visible
    _run(d, clock, 3)
    assert made[0].closed
