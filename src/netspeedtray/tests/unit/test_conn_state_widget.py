"""
2.3 C10 - what the widget says about the connection, apart from the pixels (test_conn_state_mark):
the state -> mark mapping for every kind, the setting and the checks gating it, the hover card's row per
kind (wording, "since", Windows' detail, the "Also check your internet" link and its gating, the teach
line behind its switch), the accessible name and when it changes, and the Settings switch.
"""
import types
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from netspeedtray import constants
from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.core.connection_state import (ConnKind, ConnState, EV_INTERNET_OK, EV_NO_ROUTE,
                                                EV_ROUTER_OK, EV_ROUTER_SILENT)
from netspeedtray.views.widget import conn_state_ui as ui
from netspeedtray.views.widget.main import NetworkSpeedWidget as NSW

R = constants.renderer
EN = I18nStrings("en_US")
HE = I18nStrings("he_IL")
RLM_CHAR = chr(0x200F)
ON = {"show_connection_state": True, "latency_enabled": True}
SINCE = datetime(2026, 12, 8, 14, 2).timestamp()
NOW = datetime(2026, 12, 8, 14, 30)
ALL_KINDS = [v for k, v in vars(ConnKind).items() if k.isupper()]

EXPECTED_MARK = {
    ConnKind.NOT_CHECKED: None, ConnKind.STARTING: None, ConnKind.OK: None, ConnKind.CANT_CHECK: None,
    ConnKind.DISCONNECTED: R.CONN_MARK_LOST, ConnKind.ROUTER_LOST: R.CONN_MARK_LOST,
    ConnKind.INTERNET_LOST: R.CONN_MARK_LOST,
    ConnKind.WINDOWS_NO_INTERNET: R.CONN_MARK_WINDOWS, ConnKind.WINDOWS_LIMITED: R.CONN_MARK_WINDOWS,
    ConnKind.WINDOWS_NO_INTERNET_JOIN: None,
}
EXPECTED_LABEL = {
    ConnKind.NOT_CHECKED: "Connection checks are off", ConnKind.STARTING: "Checking connection…",
    ConnKind.OK: "Router: OK", ConnKind.CANT_CHECK: "Can't check - your router doesn't answer pings",
    ConnKind.DISCONNECTED: "Disconnected", ConnKind.ROUTER_LOST: "Can't reach your router",
    ConnKind.INTERNET_LOST: "Router OK - internet not responding",
    ConnKind.WINDOWS_NO_INTERNET: "Windows reports no internet",
    ConnKind.WINDOWS_NO_INTERNET_JOIN: "Windows reports no internet",
    ConnKind.WINDOWS_LIMITED: "Windows reports limited internet (sign-in may be needed)",
}


DETAIL_ROUTER = ("Your router answers. Windows' own check can't reach the internet - it can take a few "
                 "minutes to notice, and some networks block it. NetSpeedTray sends nothing for this.")
DETAIL_NO_ROUTER = ("Windows' own check can't reach the internet - it can take a few minutes to notice, "
                    "and some networks block it. NetSpeedTray sends nothing for this.")
DETAIL_LIMITED = ("This network may need you to sign in - Windows usually opens the sign-in page. "
                  "NetSpeedTray sends nothing for this.")


def _st(kind, **kw):
    kw.setdefault("since_ts", SINCE)
    if kind == ConnKind.CANT_CHECK:
        kw.setdefault("evidence", (EV_ROUTER_SILENT,))   # the reason the real state gives
    return ConnState(kind, **kw)


def test_the_tables_cover_every_kind():
    assert set(ALL_KINDS) == set(EXPECTED_MARK) == set(EXPECTED_LABEL)


@pytest.mark.parametrize("kind", ALL_KINDS)
def test_state_to_mark_for_every_kind(kind):
    assert ui.widget_mark(_st(kind), ON) == EXPECTED_MARK[kind]


@pytest.mark.parametrize("kind", [k for k, m in EXPECTED_MARK.items() if m])
def test_setting_off_or_checks_off_means_no_mark(kind):
    assert ui.widget_mark(_st(kind), dict(ON, show_connection_state=False)) is None
    assert ui.widget_mark(_st(kind), dict(ON, latency_enabled=False)) is None
    assert ui.widget_mark(None, ON) is None


@pytest.mark.parametrize("kind", ALL_KINDS)
def test_hover_row_wording_per_kind(kind):
    row = ui.hover_row(_st(kind), ON, EN, now=NOW)
    assert row.text == EXPECTED_LABEL[kind]
    assert row.problem is (kind in ui.PROBLEM_KINDS)
    assert row.since == ("since 2:02 PM" if row.problem else None)
    assert row.detail == {ConnKind.WINDOWS_NO_INTERNET: DETAIL_NO_ROUTER,
                          ConnKind.WINDOWS_LIMITED: DETAIL_LIMITED}.get(kind)
    assert row.offer is False and row.teach is False


def test_cant_check_names_the_router_only_with_a_reason():
    """A router that never answers (or no route) says so; can't check with no reason yet - the one
    lost cycle with no reply before it, right after a start or a wake - is still "Checking"."""
    silent = _st(ConnKind.CANT_CHECK, evidence=(EV_ROUTER_SILENT,))
    no_route = _st(ConnKind.CANT_CHECK, evidence=(EV_NO_ROUTE,))
    settling = _st(ConnKind.CANT_CHECK, evidence=())
    assert ui.hover_row(silent, ON, EN).text == EXPECTED_LABEL[ConnKind.CANT_CHECK]
    assert ui.hover_row(no_route, ON, EN).text == EXPECTED_LABEL[ConnKind.CANT_CHECK]
    assert ui.hover_row(settling, ON, EN).text == EXPECTED_LABEL[ConnKind.STARTING]


def test_ok_names_what_was_measured():
    assert ui.hover_row(_st(ConnKind.OK, evidence=(EV_ROUTER_OK,)), ON, EN).text == "Router: OK"
    both = _st(ConnKind.OK, evidence=(EV_ROUTER_OK, EV_INTERNET_OK))
    assert ui.hover_row(both, ON, EN).text == "Router and internet: OK"


def test_an_older_start_names_its_day():
    row = ui.hover_row(_st(ConnKind.ROUTER_LOST, since_ts=datetime(2026, 12, 7, 23, 50).timestamp()),
                       ON, EN, now=NOW)
    assert row.since == "since 12/7 11:50 PM"


def test_hebrew_time_is_embedded_left_to_right():
    row = ui.hover_row(_st(ConnKind.ROUTER_LOST), ON, HE, now=NOW)
    assert "‪14:02‬" in row.since
    assert "⁦" not in row.since and "⁨" not in row.since     # never the isolates


@pytest.mark.parametrize("kind", ALL_KINDS)
def test_internet_offer_only_for_windows_no_internet_and_only_when_available(kind):
    asked = []

    def available():
        asked.append(1)
        return True
    row = ui.hover_row(_st(kind), ON, EN, offer_available=available)
    windows_no = kind in (ConnKind.WINDOWS_NO_INTERNET, ConnKind.WINDOWS_NO_INTERNET_JOIN)
    assert row.offer is windows_no
    assert bool(asked) is windows_no          # the policy read happens only where the link could show
    assert ui.hover_row(_st(kind), ON, EN, offer_available=lambda: False).offer is False


def test_setting_off_hides_the_hover_row():
    assert ui.hover_row(_st(ConnKind.ROUTER_LOST), dict(ON, show_connection_state=False), EN) is None


@pytest.mark.parametrize("kind", ALL_KINDS)
def test_teach_line_only_beside_a_mark(kind):
    row = ui.hover_row(_st(kind), ON, EN, teach=True)
    assert row.teach is (EXPECTED_MARK[kind] is not None)


@pytest.mark.parametrize("kind", ALL_KINDS)
def test_accessible_name_per_kind(kind):
    """The state alone - never the speeds, which change every tick."""
    name = ui.accessible_name(_st(kind), ON, EN)
    assert name == (EXPECTED_LABEL[kind] if EXPECTED_MARK[kind] else "")
    assert ui.accessible_name(_st(kind), dict(ON, show_connection_state=False), EN) == ""


def test_windows_detail_says_the_router_answers_only_when_it_did():
    """Windows' verdict also counts while the router has never answered a ping: then the caption must
    not claim "Your router answers". Limited internet gets the sign-in caption."""
    answered = _st(ConnKind.WINDOWS_NO_INTERNET, evidence=(EV_ROUTER_OK,))
    silent = _st(ConnKind.WINDOWS_NO_INTERNET, evidence=("router_silent",))
    assert ui.hover_row(answered, ON, EN).detail == DETAIL_ROUTER
    assert ui.hover_row(silent, ON, EN).detail == DETAIL_NO_ROUTER
    for ev in ((EV_ROUTER_OK,), ("router_silent",)):
        assert ui.hover_row(_st(ConnKind.WINDOWS_LIMITED, evidence=ev), ON, EN).detail == DETAIL_LIMITED
    assert "router" not in DETAIL_LIMITED.lower()


def test_join_time_no_internet_is_a_quiet_line():
    """Windows' "no internet" since this network was joined (Pi-hole / blocked-probe networks): a quiet
    secondary line - no "since", no caption, not a problem, not in the accessible name - but the
    gated "Also check your internet" link stays."""
    st = _st(ConnKind.WINDOWS_NO_INTERNET_JOIN, evidence=(EV_ROUTER_OK,))
    row = ui.hover_row(st, ON, EN, offer_available=lambda: True, now=NOW)
    assert row.problem is False and row.since is None and row.detail is None
    assert row.offer is True
    assert ConnKind.WINDOWS_NO_INTERNET_JOIN not in ui.PROBLEM_KINDS
    assert ui.accessible_name(st, ON, EN) == ""


@pytest.mark.parametrize("kind", ALL_KINDS)
def test_rtl_lines_are_right_to_left_paragraphs(kind):
    """A Hebrew line that starts with "Windows" lays out left-to-right (its first strong character is
    Latin) and reads in the wrong order: every connection line in an RTL UI starts with RLM."""
    import unicodedata
    st = _st(kind, evidence=(EV_ROUTER_OK,))
    row = ui.hover_row(st, ON, HE, offer_available=lambda: True, now=NOW)
    for text in (row.text, row.since, row.detail):
        if text:
            first = next(c for c in text if unicodedata.bidirectional(c) in ("L", "R", "AL"))
            assert unicodedata.bidirectional(first) in ("R", "AL"), (kind, text)
            assert text.startswith(RLM_CHAR)
    en = ui.hover_row(st, ON, EN, now=NOW)
    assert not en.text.startswith(RLM_CHAR)


def test_starting_reads_checking_connection():
    """STARTING is the first check on a network, not a reconnect."""
    assert ui.hover_row(_st(ConnKind.STARTING), ON, EN).text == "Checking connection…"


# --- the widget's own wiring (unbound methods on a stand-in) --------------------------------------------

def _fake(kind=ConnKind.OK, **config):
    cfg = dict(ON, **config)
    cs = types.SimpleNamespace(state=_st(kind))
    fake = types.SimpleNamespace(config=cfg, i18n=EN, connection_state=cs, logger=MagicMock(),
                                 upload_speed=1.4, download_speed=48.7, setAccessibleName=MagicMock())
    for name in ("_conn_state", "_conn_mark", "_sync_conn_accessible_name",
                 "_conn_teach_due", "_hover_conn_row", "_hover_internet_offer"):
        setattr(fake, name, types.MethodType(getattr(NSW, name), fake))
    fake.config_controller = types.SimpleNamespace(
        update_config=lambda updates, apply_and_repaint=True: cfg.update(updates))
    return fake


def test_build_metrics_carries_the_mark():
    """Mirrors paint main._build_metrics() (views/widget/mirror.py): the mark rides in it."""
    import inspect
    src = inspect.getsource(NSW._build_metrics)
    assert "conn_mark=self._conn_mark()" in src
    fake = _fake(ConnKind.ROUTER_LOST)
    assert fake._conn_mark() == R.CONN_MARK_LOST
    fake.config["show_connection_state"] = False
    assert fake._conn_mark() is None
    fake.config.update(show_connection_state=True, latency_enabled=False)
    assert fake._conn_mark() is None


def test_accessible_name_updates_only_when_the_state_changes():
    fake = _fake(ConnKind.OK)
    fake._sync_conn_accessible_name()
    assert fake.setAccessibleName.call_args_list[-1].args == ("",)
    n = fake.setAccessibleName.call_count
    fake.upload_speed = 9.9                       # a new tick: speeds change, the state does not
    fake._sync_conn_accessible_name()
    assert fake.setAccessibleName.call_count == n
    fake.connection_state.state = _st(ConnKind.ROUTER_LOST)
    fake._sync_conn_accessible_name()
    assert fake.setAccessibleName.call_count == n + 1
    assert fake.setAccessibleName.call_args.args == ("Can't reach your router",)
    fake.upload_speed = 0.0
    fake._sync_conn_accessible_name()             # still router lost: no re-announce
    assert fake.setAccessibleName.call_count == n + 1
    fake.config["show_connection_state"] = False  # the setting turned off: plain again
    fake._sync_conn_accessible_name()
    assert fake.setAccessibleName.call_args.args == ("",)


def test_teach_line_is_on_now_the_history_exists(monkeypatch):
    """C5 built the history the line points to: the switch is on, so a problem's card teaches it."""
    from netspeedtray.core import startup_notices
    monkeypatch.setattr(startup_notices, "tips_disabled_by_policy", lambda: False)
    assert constants.network.connection.TEACH_LINE_ENABLED is True
    fake = _fake(ConnKind.ROUTER_LOST)
    fake._hover_internet_offer = lambda: None
    assert fake._hover_conn_row().teach is True


def test_teach_line_once_and_never_under_disable_tips(monkeypatch):
    from netspeedtray.core import startup_notices
    monkeypatch.setattr(constants.network.connection, "TEACH_LINE_ENABLED", True, raising=False)
    monkeypatch.setattr(startup_notices, "tips_disabled_by_policy", lambda: True)
    fake = _fake(ConnKind.ROUTER_LOST)
    fake._hover_internet_offer = lambda: None
    assert fake._hover_conn_row().teach is False
    monkeypatch.setattr(startup_notices, "tips_disabled_by_policy", lambda: False)
    assert fake._hover_conn_row().teach is True
    assert fake.config["conn_state_taught"] is True
    assert fake._hover_conn_row().teach is False


@pytest.mark.parametrize("action", sorted(constants.config.defaults.CLICK_ACTION_CHOICES))
def test_teach_line_only_when_double_click_opens_the_history(monkeypatch, action):
    """The line says "Double-click for your connection history": only true for the "Open Monitor"
    double-click (input_handler routes only that one to the history while a mark shows)."""
    from netspeedtray.core import startup_notices
    monkeypatch.setattr(startup_notices, "tips_disabled_by_policy", lambda: False)
    fake = _fake(ConnKind.ROUTER_LOST, double_click_action=action)
    fake._hover_internet_offer = lambda: None
    want = action == constants.config.defaults.CLICK_ACTION_OPEN_MONITOR
    assert fake._hover_conn_row().teach is want
    assert bool(fake.config.get("conn_state_taught", False)) is want   # not used up while untrue


def test_hover_offer_follows_internet_offer_available(monkeypatch):
    from netspeedtray.views.monitor import internet_offer as IO
    monkeypatch.setattr(IO, "offers_disabled_by_policy", lambda: False)
    fake = _fake(ConnKind.WINDOWS_NO_INTERNET, latency_public_enabled=False, internet_offer_declines=0)
    fake.turn_on_internet_check = lambda: None
    assert fake._hover_conn_row().offer is True
    fake.config["internet_offer_declines"] = constants.network.latency.INTERNET_OFFER_MAX_DECLINES
    assert fake._hover_conn_row().offer is False
    fake.config["internet_offer_declines"] = 0
    monkeypatch.setattr(IO, "offers_disabled_by_policy", lambda: True)     # DisableTips
    assert fake._hover_conn_row().offer is False


# --- the hover card itself ------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", ALL_KINDS)
def test_hover_card_row_per_kind(q_app, kind):
    from netspeedtray.views.usage_flyout import UsageFlyout
    row = ui.hover_row(_st(kind), ON, EN, offer_available=lambda: True, now=NOW)
    card = UsageFlyout(EN, hint="hint", connection=row)
    try:
        got = card.connection_row()
        assert got["text"] == EXPECTED_LABEL[kind]
        assert got["since"] == row.since
        assert got["problem"] is row.problem
        assert got["detail"] == row.detail
        assert got["offer"] is row.offer
        assert got["teach"] is False
    finally:
        card.deleteLater()


def test_hover_card_without_a_row_and_updates_in_place(q_app):
    from netspeedtray.views.usage_flyout import UsageFlyout
    card = UsageFlyout(EN, hint="hint")
    assert card.connection_row() is None
    card.deleteLater()
    card = UsageFlyout(EN, hint="hint", connection=ui.hover_row(_st(ConnKind.OK), ON, EN))
    try:
        assert card.connection_row()["text"] == "Router: OK" and card.connection_row()["problem"] is False
        card.set_connection_row(ui.hover_row(_st(ConnKind.WINDOWS_NO_INTERNET), ON, EN,
                                             offer_available=lambda: True, now=NOW))
        got = card.connection_row()
        assert got["text"] == "Windows reports no internet" and got["offer"] and got["detail"]
        card.set_connection_row(None)
        assert card.connection_row() is None
    finally:
        card.deleteLater()


def test_offer_link_click_calls_the_widget(q_app):
    from netspeedtray.views.usage_flyout import UsageFlyout
    clicked = []
    row = ui.hover_row(_st(ConnKind.WINDOWS_NO_INTERNET), ON, EN, offer_available=lambda: True)
    card = UsageFlyout(EN, hint="hint", connection=row, on_internet_offer=clicked.append)
    try:
        card._internet_offer_clicked()
        assert len(clicked) == 1 and clicked[0] is not None
    finally:
        card.deleteLater()


def test_a_problem_row_alone_is_worth_a_card_but_router_ok_is_not():
    """With every other section off, 'Router: OK' never opens a card by itself; a drop does."""
    from unittest.mock import patch
    from PyQt6.QtCore import QRect
    shown = []
    for kind in (ConnKind.OK, ConnKind.ROUTER_LOST):
        fake = _fake(kind, show_usage_on_hover=False, show_hover_tips=False)
        fake._hover_internet_offer = lambda: None
        fake.__dict__.update(_is_context_menu_visible=False, _dragging=False, system_event_handler=None,
                             _hover_card=None, _hover_card_pinned=False, isVisible=lambda: True,
                             screen=lambda: None, frameGeometry=lambda: QRect(0, 0, 80, 40),
                             _hover_hint_text=lambda: None, _hover_hardware_wanted=lambda: False,
                             _hover_card_edge=lambda: None, _pin_hint_text=lambda: None)
        with patch("netspeedtray.views.usage_flyout.UsageFlyout") as card_cls, \
                patch("netspeedtray.views.widget.main.QApplication.primaryScreen", return_value=None):
            NSW._show_usage_hover_card(fake)
        shown.append(card_cls.called)
    assert shown == [False, True]


# --- Settings ------------------------------------------------------------------------------------------

def test_settings_switch_round_trips(q_app):
    from netspeedtray.views.settings.pages.connection_section import ConnectionSettings
    page = ConnectionSettings(lambda: None, EN)
    try:
        page.load_settings({"show_connection_state": False})
        assert page.get_settings()["show_connection_state"] is False
        page.load_settings({})
        assert page.get_settings()["show_connection_state"] is True       # default on
        assert page.anchor_widgets("show_connection_state")
    finally:
        page.deleteLater()


def test_config_default_and_schema():
    d = constants.config.defaults
    assert d.DEFAULT_CONFIG["show_connection_state"] is True
    assert d.DEFAULT_CONFIG["conn_state_taught"] is False
    schema = d.VALIDATION_SCHEMA
    assert schema["show_connection_state"] == {"type": bool, "default": True}
    assert schema["conn_state_taught"] == {"type": bool, "default": False}


def test_mirrors_repaint_when_the_state_changes():
    from netspeedtray.views.widget import mirror
    import inspect
    assert "connection_state" in inspect.getsource(mirror.MirrorManager.start)


# --- a card opened for a problem settles when the problem clears ----------------------------------------

def _card_fake(kind, card):
    fake = _fake(kind)
    fake._hover_internet_offer = lambda: None
    fake._hover_card = card
    fake.update = lambda: None
    fake.hidden = []
    fake._hide_usage_hover_card = lambda: fake.hidden.append(True)
    fake._on_connection_state_changed = types.MethodType(NSW._on_connection_state_changed, fake)
    return fake


def test_a_card_opened_for_a_problem_closes_when_it_clears(q_app):
    """No lone "Router: OK" card: the card held nothing but the problem, and the problem is gone."""
    from netspeedtray.views.usage_flyout import UsageFlyout
    card = UsageFlyout(EN, connection=ui.hover_row(_st(ConnKind.ROUTER_LOST), ON, EN, now=NOW))
    try:
        assert card.connection_only() is True
        fake = _card_fake(ConnKind.ROUTER_LOST, card)
        fake.connection_state.state = _st(ConnKind.INTERNET_LOST)      # still a problem: updates in place
        fake._on_connection_state_changed(fake.connection_state.state)
        assert fake.hidden == [] and card.connection_row()["text"] == "Router OK - internet not responding"
        fake.connection_state.state = _st(ConnKind.OK, evidence=(EV_ROUTER_OK,))
        fake._on_connection_state_changed(fake.connection_state.state)
        assert fake.hidden == [True]
    finally:
        card.deleteLater()


def test_a_card_with_other_content_keeps_it_and_drops_the_divider_with_the_row(q_app):
    from netspeedtray.views.usage_flyout import UsageFlyout
    card = UsageFlyout(EN, hint="hint", connection=ui.hover_row(_st(ConnKind.ROUTER_LOST), ON, EN, now=NOW))
    try:
        assert card.connection_only() is False
        assert card._conn_sep.isVisibleTo(card)
        fake = _card_fake(ConnKind.ROUTER_LOST, card)
        fake.connection_state.state = _st(ConnKind.OK, evidence=(EV_ROUTER_OK,))
        fake._on_connection_state_changed(fake.connection_state.state)
        assert fake.hidden == [] and card.connection_row()["text"] == "Router: OK"
        fake.config["show_connection_state"] = False                    # the row goes: so does its divider
        fake._on_connection_state_changed(fake.connection_state.state)
        assert card.connection_row() is None
        assert not card._conn_sep.isVisibleTo(card), "a stray divider at the top of the card"
    finally:
        card.deleteLater()
