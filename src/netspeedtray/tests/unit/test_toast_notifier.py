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
from PyQt6.QtCore import QObject, QRect, pyqtSignal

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


def _card(blocked=False, quiet=False):
    from netspeedtray.views.widget.conn_alert_card import CardDelivery
    made, opened = [], []

    def factory(t, b, a):
        made.append(FakeCard(t, b, a))
        return made[-1]
    d = CardDelivery(Anchor(), opened.append, blocked=lambda: blocked, quiet_mode=lambda: quiet,
                     card_factory=factory)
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
