"""
AppBarList + AppActivityFeed - the Monitor Network tab's per-app connection list. Verifies the bar
list builds/reuses/removes rows in place, summarises honestly, handles empty + RDP-unavailable
states, and that the feed degrades to an 'unavailable' signal under RDP without spawning a thread.
"""
import pytest

from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.views.monitor.network.app_list import AppBarList, AppRow, _ActivityBar
from netspeedtray.views.monitor.network.app_feed import AppActivityFeed


def _row(name, conn, est=0, hosts=0):
    return {"identity_key": name.casefold(), "display_name": name,
            "conn_count": conn, "established_count": est, "host_count": hosts}


def _payload(rows, **kw):
    p = {"rows": rows, "app_count": len(rows),
         "active_app_count": sum(1 for r in rows if r.get("established_count", 0) > 0),
         "total_conn_count": sum(r.get("conn_count", 0) for r in rows),
         "updated_at": "12:00:00", "access_limited": False}
    p.update(kw)
    return p


def test_rows_built_and_summarised(q_app):
    lst = AppBarList(I18nStrings("en_US"))
    lst.set_payload(_payload([_row("chrome.exe", 18, est=5, hosts=7), _row("svchost", 2, est=0)]))
    assert set(lst._rows.keys()) == {"chrome.exe", "svchost"}
    assert "2" in lst._summary.text()  # 2 apps


def test_rows_updated_in_place_and_pruned(q_app):
    lst = AppBarList(I18nStrings("en_US"))
    lst.set_payload(_payload([_row("a", 4, est=1), _row("b", 2)]))
    row_a = lst._rows["a"]
    lst.set_payload(_payload([_row("a", 9, est=2)]))   # b gone, a updated
    assert lst._rows["a"] is row_a                      # reused, not recreated
    assert "b" not in lst._rows
    assert row_a._count.text() == "9"


def test_empty_and_rdp_states(q_app):
    lst = AppBarList(I18nStrings("en_US"))
    lst.set_payload(_payload([]))
    assert lst._summary.text() == getattr(I18nStrings("en_US"), "NO_APP_DATA_MESSAGE", "No application activity.")
    lst.set_unavailable("rdp")
    assert "Remote Desktop" in lst._summary.text() or "RDP" in lst._summary.text()


def test_stable_active_first_then_name_sort(q_app):
    """Order is active-first then by name (stable), so rows don't jump as conn counts jitter."""
    lst = AppBarList(I18nStrings("en_US"))
    lst.set_payload(_payload([
        _row("zeta.exe", 50, est=0, hosts=0),    # idle (no established, no host)
        _row("alpha.exe", 2, est=1),             # active (TCP established)
        _row("mid.exe", 30, est=0, hosts=2),     # active via UDP/host, despite 0 established
    ]))
    L = lst._list_layout
    assert L.itemAt(0).widget() is lst._rows["alpha.exe"]
    assert L.itemAt(1).widget() is lst._rows["mid.exe"]
    assert L.itemAt(2).widget() is lst._rows["zeta.exe"]
    assert "2 active" in lst._summary.text()     # UDP/host app counts as active


def test_bar_uses_log_scale_not_linear(q_app):
    """A dominant process must not squash small apps to nothing - log scale keeps them visible."""
    lst = AppBarList(I18nStrings("en_US"))
    lst.set_payload(_payload([_row("big", 100, est=1), _row("small", 1, est=1)]))
    big = lst._rows["big"]._bar._frac
    small = lst._rows["small"]._bar._frac
    assert big == 1.0 and small < big
    assert small > 0.1               # linear would be 0.01 (a stub); log keeps it legible


def test_no_spacer_or_widget_leak_across_ticks(q_app):
    """Repeated refreshes keep exactly len(rows)+1 layout items (rows + the single stretch)."""
    lst = AppBarList(I18nStrings("en_US"))
    for _ in range(5):
        lst.set_payload(_payload([_row("a", 3, est=1), _row("b", 2, est=1)]))
    assert lst._list_layout.count() == 3   # 2 rows + 1 trailing stretch, not growing


def test_refresh_keeps_layout_items_and_styles_until_they_change(qt_owned, mocker, monkeypatch):
    from netspeedtray.utils import styles

    lst = qt_owned(AppBarList(I18nStrings("en_US")))
    payload = _payload([_row("a", 4, est=1), _row("b", 2)])
    lst.set_payload(payload)
    layout = lst._list_layout
    item_a, item_b = layout.itemAt(0), layout.itemAt(1)
    row_a = lst._rows["a"]
    frame_style = mocker.spy(row_a, "setStyleSheet")
    name_style = mocker.spy(row_a._name, "setStyleSheet")

    lst.set_payload(_payload([_row("a", 5, est=2), _row("b", 2)]))
    assert layout.itemAt(0) is item_a and layout.itemAt(1) is item_b
    frame_style.assert_not_called()
    name_style.assert_not_called()
    assert row_a._count.text() == "5" and "2 active" in row_a.accessibleName()

    changed = {**styles.semantic_colors(), "subtle_fill": "#112233", "text_primary": "#223344"}
    monkeypatch.setattr(styles, "semantic_colors", lambda: changed)
    lst.set_payload(_payload([_row("a", 4), _row("b", 2, est=1)]))
    assert layout.itemAt(0).widget() is lst._rows["b"]
    assert layout.itemAt(1).widget() is row_a
    assert "#112233" in row_a.styleSheet()
    assert "#223344" in lst._rows["b"]._name.styleSheet()


def test_activity_bar_paints(q_app):
    bar = _ActivityBar()
    bar.resize(120, 8)
    bar.set_value(0.6, active=True)
    bar.repaint()       # must not raise
    bar.set_value(0.0, active=False)
    bar.repaint()


def test_feed_rdp_degrades_without_thread(q_app, monkeypatch):
    import netspeedtray.utils.rdp_utils as rdp
    monkeypatch.setattr(rdp, "is_rdp_session", lambda: True)
    seen = []
    feed = AppActivityFeed()
    feed.unavailable.connect(seen.append)
    feed.start()
    assert seen == ["rdp"]
    assert feed._worker is None and feed._thread is None
    feed.teardown()     # idempotent / safe even though nothing started


def test_feed_teardown_before_start_is_safe(q_app):
    AppActivityFeed().teardown()   # must not raise
