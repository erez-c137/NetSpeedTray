"""
2.3 C9 - "Get beta versions": an opt-in update channel.

Off (the default) is exactly the old path - ``/releases/latest`` and the prerelease refusal - so a
beta (which may carry a one-way database migration) can never reach anyone who did not opt in. On,
the check lists ``/releases`` (first page), skips drafts and releases without our downloads, and
offers the highest version by ``_parse_version`` (a final outranks its own betas). Turning it off
never downgrades. IT's ``DisableBetaUpdates`` policy forces it off and greys the switch.

No network: the worker's ``https.urlopen`` is replaced by a fake GitHub that answers by URL, and the
worker runs on the test thread (``start`` -> ``run``), so its signals reach the checker directly.
"""
import json
import types
from unittest.mock import MagicMock, patch

import pytest

from netspeedtray import constants
from netspeedtray.core import update_checker as uc

_GH = f"https://github.com/{constants.app.GITHUB_OWNER}/{constants.app.GITHUB_REPO}/releases/tag/"


def _assets(version):
    return [{"name": f"NetSpeedTray-{version}-x64-Setup.exe", "browser_download_url": f"https://dl/{version}/setup"},
            {"name": f"NetSpeedTray-Portable-{version}.zip", "browser_download_url": f"https://dl/{version}/zip"}]


def _rel(tag, *, draft=False, prerelease=None, assets=True):
    v = tag.lstrip("v")
    return {"tag_name": tag, "html_url": _GH + tag, "body": f"notes {tag}", "draft": draft,
            "prerelease": ("-" in v) if prerelease is None else prerelease,
            "assets": _assets(v) if assets else []}


class _FakeGitHub:
    """Answers the two endpoints the checker may call; records every URL asked for."""

    def __init__(self, latest=None, listing=None, error=None, raw=None):
        self.latest, self.listing, self.error, self.raw = latest, listing, error, raw
        self.urls = []

    def urlopen(self, req, timeout=None):
        url = req.full_url
        self.urls.append(url)
        if self.error is not None:
            raise self.error
        if self.raw is not None:
            payload = self.raw
        elif url == uc.RELEASES_URL:
            payload = json.dumps(self.latest).encode()
        elif url == uc.RELEASES_LIST_URL:
            payload = json.dumps(self.listing).encode()
        else:
            raise AssertionError(f"unexpected URL {url}")
        cm = MagicMock()
        cm.__enter__.return_value.read.return_value = payload
        cm.__exit__.return_value = False
        return cm


class _SyncWorker(uc._CheckWorker):
    def start(self):          # run on the test thread: the result signals fire directly
        self.run()


@pytest.fixture
def env(q_app, monkeypatch):
    """env(version=..., policy=set(), gh=_FakeGitHub(...), beta=bool) -> (checker, spies)."""
    monkeypatch.setattr(uc, "_CheckWorker", _SyncWorker)
    policies = set()
    monkeypatch.setattr(uc, "policy_value_set", lambda name: name in policies)

    def _make(*, version, gh, beta=False, policy=(), config=None):
        monkeypatch.setattr(constants.app, "VERSION", version)
        policies.clear()
        policies.update(policy)
        monkeypatch.setattr("netspeedtray.utils.https.urlopen", gh.urlopen)
        cfg = {"check_for_updates": True, "beta_updates": beta}
        cfg.update(config or {})
        checker = uc.UpdateChecker(cfg)
        spies = types.SimpleNamespace(avail=MagicMock(), uptodate=MagicMock(), failed=MagicMock())
        checker.update_available.connect(spies.avail)
        checker.up_to_date.connect(spies.uptodate)
        checker.check_failed.connect(spies.failed)
        return checker, spies
    return _make


def _offered(spies):
    spies.uptodate.assert_not_called()
    spies.failed.assert_not_called()
    spies.avail.assert_called_once()
    return spies.avail.call_args[0]


def _nothing(spies):
    spies.avail.assert_not_called()
    spies.failed.assert_not_called()
    spies.uptodate.assert_called_once()


# ------------------------------------------------------------------------------- OFF (default)

def test_the_switch_is_off_by_default_and_validated():
    assert constants.config.defaults.DEFAULT_CONFIG["beta_updates"] is False
    assert constants.config.defaults.VALIDATION_SCHEMA["beta_updates"] == {"type": bool, "default": False}
    assert uc.beta_channel_enabled({}) is False


@pytest.mark.parametrize("value", ["true", 1, "1", None, [True]])
def test_anything_but_a_real_true_is_off(monkeypatch, value):
    monkeypatch.setattr(uc, "policy_value_set", lambda name: False)
    assert uc.beta_channel_enabled({"beta_updates": value}) is False


def test_off_never_offers_a_prerelease_even_if_latest_returns_one(env):
    gh = _FakeGitHub(latest=_rel("v2.3.0-beta.1"), listing=[_rel("v2.3.0-beta.1")])
    checker, spies = env(version="2.2.2", gh=gh, beta=False)
    checker.check_now()
    _nothing(spies)
    assert gh.urls == [uc.RELEASES_URL], "off must never list /releases"


def test_off_still_offers_a_newer_final(env):
    gh = _FakeGitHub(latest=_rel("v2.3.0"))
    checker, spies = env(version="2.2.2", gh=gh, beta=False)
    checker.check_now()
    assert _offered(spies)[0] == "v2.3.0"
    assert gh.urls == [uc.RELEASES_URL]


def test_the_latest_path_can_never_unlock_a_prerelease(env):
    """Even with the switch ON, a result on the ordinary ``finished`` signal (the /releases/latest
    path) refuses a prerelease: only the beta list fetch carries the permission."""
    checker, spies = env(version="2.2.2", gh=_FakeGitHub(), beta=True)
    checker._on_result("v2.3.0-beta.1", _GH + "v2.3.0-beta.1")
    _nothing(spies)


# ------------------------------------------------------------------------------------------ ON

@pytest.mark.parametrize("current, listing, expected", [
    # the newest beta, above the current final
    ("2.2.2", ["v2.3.0-beta.2", "v2.3.0-beta.1", "v2.2.2"], "v2.3.0-beta.2"),
    # a final outranks its own betas: a beta user lands on the final
    ("2.3.0-beta.1", ["v2.3.0-beta.2", "v2.3.0", "v2.3.0-rc.1"], "v2.3.0"),
    # a beta of a higher version outranks an older final, whatever the list order
    ("2.2.2", ["v2.2.2", "v2.3.0-beta.1", "v2.2.1"], "v2.3.0-beta.1"),
    # beta -> next beta
    ("2.3.0-beta.1", ["v2.3.0-beta.1", "v2.3.0-beta.2"], "v2.3.0-beta.2"),
])
def test_on_offers_the_highest_release(env, current, listing, expected):
    gh = _FakeGitHub(listing=[_rel(t) for t in listing])
    checker, spies = env(version=current, gh=gh, beta=True)
    checker.check_now()
    version, url, body, installer, portable, prerelease = _offered(spies)
    assert prerelease is ("-" in expected)
    assert version == expected
    assert url == _GH + expected and body == f"notes {expected}"
    v = expected.lstrip("v")
    assert (installer, portable) == (f"https://dl/{v}/setup", f"https://dl/{v}/zip")
    assert gh.urls == [uc.RELEASES_LIST_URL]


def test_on_when_already_on_the_highest_is_up_to_date(env):
    gh = _FakeGitHub(listing=[_rel("v2.3.0-beta.2"), _rel("v2.3.0-beta.1")])
    checker, spies = env(version="2.3.0-beta.2", gh=gh, beta=True)
    checker.check_now()
    _nothing(spies)


def test_on_skips_drafts_and_releases_without_our_downloads(env):
    listing = [_rel("v2.4.0", draft=True), _rel("v2.3.5", assets=False),
               {"tag_name": "v2.3.4", "html_url": _GH, "assets": [{"name": "checksums.txt",
                                                                   "browser_download_url": "x"}]},
               {"tag_name": "nonsense"}, "junk", _rel("v2.3.0-beta.1")]
    gh = _FakeGitHub(listing=listing)
    checker, spies = env(version="2.2.2", gh=gh, beta=True)
    checker.check_now()
    assert _offered(spies)[0] == "v2.3.0-beta.1"


def test_on_still_honours_skip_this_version(env):
    gh = _FakeGitHub(listing=[_rel("v2.3.0-beta.1")])
    checker, spies = env(version="2.2.2", gh=gh, beta=True, config={"skipped_version": "2.3.0-beta.1"})
    checker.check_now()
    _nothing(spies)


def test_switch_turned_off_while_the_check_ran_refuses_the_beta(env):
    """The channel is re-read when the result arrives: a check started opted-in, the user turned the
    switch off before it returned - the beta found is not offered."""
    checker, spies = env(version="2.2.2", gh=_FakeGitHub(), beta=False)
    checker._on_beta_result([("v2.3.0-beta.1", _GH + "v2.3.0-beta.1", "", "https://dl/s", "", True)])
    _nothing(spies)


# -------------------------------------------------------------------------- turning it off

@pytest.mark.parametrize("latest, offered", [
    ("v2.2.2", None),               # older stable: stay on the beta, no downgrade
    ("v2.3.0-beta.3", None),        # a newer beta: not any more
    ("v2.3.0", "v2.3.0"),           # the stable release that overtakes the beta
])
def test_turned_off_on_a_beta_offers_nothing_until_a_stable_overtakes_it(env, latest, offered):
    gh = _FakeGitHub(latest=_rel(latest))
    checker, spies = env(version="2.3.0-beta.2", gh=gh, beta=False)
    checker.check_now()
    if offered is None:
        _nothing(spies)
    else:
        assert _offered(spies)[0] == offered


# ------------------------------------------------------------------------------------- policy

def test_policy_name_is_the_documented_one():
    assert constants.app.POLICY_DISABLE_BETA_UPDATES_VALUE == "DisableBetaUpdates"


def test_policy_wins_over_the_switch(env):
    gh = _FakeGitHub(latest=_rel("v2.3.0-beta.1"), listing=[_rel("v2.3.0-beta.1")])
    checker, spies = env(version="2.2.2", gh=gh, beta=True, policy={"DisableBetaUpdates"})
    checker.check_now()
    _nothing(spies)
    assert gh.urls == [uc.RELEASES_URL], "under the policy the check is the stable path"
    checker._on_beta_result([("v2.3.0-beta.1", _GH, "", "https://dl/s", "", True)])   # a late one: refused
    spies.avail.assert_not_called()


def test_policy_is_re_read_on_every_check(env, monkeypatch):
    gh = _FakeGitHub(latest=_rel("v2.2.2"), listing=[_rel("v2.3.0-beta.1")])
    checker, spies = env(version="2.2.2", gh=gh, beta=True, policy={"DisableBetaUpdates"})
    checker.check_now()
    monkeypatch.setattr(uc, "policy_value_set", lambda name: False)   # IT lifts it
    checker.check_now()
    assert gh.urls == [uc.RELEASES_URL, uc.RELEASES_LIST_URL]
    assert spies.avail.call_args[0][0] == "v2.3.0-beta.1"


def test_policy_reads_the_registry_value(monkeypatch):
    import winreg
    seen = []

    class _Key:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(winreg, "OpenKey", lambda hive, path, r=0, access=winreg.KEY_READ: _Key())

    def query(_key, name):
        seen.append(name)
        if name == "DisableBetaUpdates":
            return 1, winreg.REG_DWORD
        raise FileNotFoundError(2, "no value")
    monkeypatch.setattr(winreg, "QueryValueEx", query)
    assert uc.beta_updates_disabled_by_policy() is True
    assert uc.beta_channel_enabled({"beta_updates": True}) is False
    assert "DisableBetaUpdates" in seen


# -------------------------------------------------------------------------------- failures

@pytest.mark.parametrize("gh", [
    _FakeGitHub(error=OSError("offline")),
    _FakeGitHub(raw=b"{not json"),
    _FakeGitHub(raw=json.dumps({"message": "API rate limit exceeded"}).encode()),
    _FakeGitHub(listing=[]),
    _FakeGitHub(listing=[_rel("v9.0.0", draft=True), _rel("v8.0.0", assets=False)]),
], ids=["network", "bad-json", "not-a-list", "empty", "nothing-usable"])
def test_on_api_failures_fail_like_today(env, gh):
    checker, spies = env(version="2.2.2", gh=gh, beta=True)
    checker.check_now()
    spies.avail.assert_not_called()
    spies.uptodate.assert_not_called()
    spies.failed.assert_called_once()
    assert "last_update_check" not in checker.config, "a failed check is retried, as today"


def test_off_api_failure_unchanged(env):
    checker, spies = env(version="2.2.2", gh=_FakeGitHub(error=OSError("offline")), beta=False)
    checker.check_now()
    spies.failed.assert_called_once()
    spies.avail.assert_not_called()


def test_the_list_read_is_capped():
    resp = MagicMock()
    resp.__enter__.return_value.read.return_value = b"[]"
    worker = uc._CheckWorker(beta=True)
    with patch("netspeedtray.utils.https.urlopen", return_value=resp):
        worker.run()
    resp.__enter__.return_value.read.assert_called_once_with(uc.RELEASES_LIST_MAX_BYTES)


# ------------------------------------------------------------------- the widget's backstops

from netspeedtray.views.widget.main import NetworkSpeedWidget as W  # noqa: E402


def _widget_fake(config, **extra):
    fake = types.SimpleNamespace(
        logger=MagicMock(), config=config, _will_quit_app=False, _update_dialog_open=False,
        _manual_update_check=False, _update_auto_source="periodic", _pending_update_offer=None,
        _show_update_dialog=MagicMock(), _show_pending_update_offer=MagicMock(),
        _on_up_to_date_manual=MagicMock(), i18n=MagicMock(), update_config=MagicMock())
    for n in ("_app_is_quitting", "_take_update_check_context", "_update_recently_dismissed"):
        setattr(fake, n, types.MethodType(getattr(W, n), fake))
    for k, v in extra.items():
        setattr(fake, k, v)
    return fake


@pytest.fixture
def no_policy(monkeypatch):
    monkeypatch.setattr(uc, "policy_value_set", lambda name: False)


def test_widget_never_offers_a_prerelease_with_the_switch_off(no_policy):
    fake = _widget_fake({"update_snooze": "", "beta_updates": False})
    W._on_update_available(fake, "v2.3.0-beta.1", _GH, "", "", "")
    fake._show_pending_update_offer.assert_not_called()
    fake._show_update_dialog.assert_not_called()
    assert fake._pending_update_offer is None


def test_widget_offers_a_prerelease_with_the_switch_on(no_policy):
    fake = _widget_fake({"update_snooze": "", "beta_updates": True})
    W._on_update_available(fake, "v2.3.0-beta.1", _GH, "", "", "")
    fake._show_pending_update_offer.assert_called_once()


def test_a_waiting_beta_offer_is_dropped_once_the_switch_is_off(q_app, no_policy):
    fake = _widget_fake({"update_snooze": "", "beta_updates": True, "check_for_updates": True},
                        _update_offer_retry_timer=MagicMock(), _update_flyout=None,
                        _pending_update_offer=("v2.3.0-beta.1", _GH, "", "", ""),
                        _update_offer_blocked=MagicMock(return_value=True),
                        frameGeometry=MagicMock())
    with patch("netspeedtray.views.flyout.Flyout") as flyout_cls:
        W._show_pending_update_offer(fake)                      # blocked: kept
        assert fake._pending_update_offer is not None
        fake.config["beta_updates"] = False
        fake._update_offer_blocked.return_value = False
        W._show_pending_update_offer(fake)                      # the retry: switch now off
        flyout_cls.assert_not_called()
    assert fake._pending_update_offer is None


def test_the_flyout_says_beta_for_a_prerelease_only(q_app, no_policy):
    from netspeedtray.constants.i18n import I18nStrings
    i18n = I18nStrings("en_US")
    titles = []
    for version in ("v2.3.0-beta.1", "v2.3.0"):
        fake = _widget_fake({"update_snooze": "", "beta_updates": True, "check_for_updates": True},
                            i18n=i18n, _update_offer_retry_timer=MagicMock(), _update_flyout=None,
                            _pending_update_offer=(version, _GH, "", "", ""),
                            _update_offer_blocked=MagicMock(return_value=False),
                            frameGeometry=MagicMock())
        with patch("netspeedtray.views.flyout.Flyout") as flyout_cls:
            W._show_pending_update_offer(fake)
        titles.append(flyout_cls.call_args[0][0])
    assert titles == [f"{i18n.UPDATE_AVAILABLE_TITLE} · {i18n.RUNNING_PANEL_BETA}", i18n.UPDATE_AVAILABLE_TITLE]


def test_the_dialog_is_never_shown_for_a_prerelease_with_the_switch_off(no_policy, monkeypatch):
    from netspeedtray.views import update_dialog
    dlg_cls = MagicMock()
    monkeypatch.setattr(update_dialog, "UpdateDialog", dlg_cls)
    fake = _widget_fake({"update_snooze": "", "beta_updates": False})
    W._show_update_dialog(fake, "v2.3.0-beta.1", _GH, "", "https://dl/setup", "")
    dlg_cls.assert_not_called()
    fake.config["beta_updates"] = True
    dlg_cls.return_value.action = "dismiss"
    W._show_update_dialog(fake, "v2.3.0-beta.1", _GH + "v2.3.0-beta.1", "", "https://dl/setup", "")
    assert dlg_cls.call_args.kwargs["prerelease"] is True
    assert dlg_cls.call_args.kwargs["release_url"] == _GH + "v2.3.0-beta.1"


# --------------------------------------------------------------------------- update dialog

def test_dialog_shows_beta_and_links_the_release_page(q_app, monkeypatch):
    from netspeedtray.constants.i18n import I18nStrings
    from netspeedtray.views.update_dialog import UpdateDialog
    opened = []
    monkeypatch.setattr("netspeedtray.utils.helpers.open_external", lambda u: opened.append(u) or True)
    i18n = I18nStrings("en_US")
    dlg = UpdateDialog(i18n, "2.2.2", "2.3.0-beta.1", "notes", prerelease=True,
                       release_url=_GH + "v2.3.0-beta.1")
    text = dlg.beta_label.text()
    assert "Beta" in text and i18n.UPDATE_BETA_NOTE in text and i18n.UPDATE_RELEASE_PAGE_LINK in text
    assert f'href="{_GH}v2.3.0-beta.1"' in text
    dlg.beta_label.linkActivated.emit("ignored")
    assert opened == [_GH + "v2.3.0-beta.1"]


def test_dialog_for_a_final_has_no_beta_line(q_app):
    from netspeedtray.constants.i18n import I18nStrings
    from netspeedtray.views.update_dialog import UpdateDialog
    dlg = UpdateDialog(I18nStrings("en_US"), "2.2.2", "2.3.0", "notes", release_url=_GH + "v2.3.0")
    assert dlg.beta_label is None


@pytest.mark.parametrize("url", ["https://evil.example/releases/", "javascript:alert(1)",
                                 _GH + 'v1" onclick="x', ""])
def test_dialog_links_only_this_repos_release_pages(q_app, url):
    from netspeedtray.constants.i18n import I18nStrings
    from netspeedtray.views.update_dialog import UpdateDialog
    dlg = UpdateDialog(I18nStrings("en_US"), "2.2.2", "2.3.0-beta.1", "", prerelease=True, release_url=url)
    assert dlg.beta_label is not None and "href" not in dlg.beta_label.text()


# ------------------------------------------------------------------------------- Settings

@pytest.fixture
def general_page(q_app, monkeypatch):
    from netspeedtray.constants.i18n import I18nStrings
    from netspeedtray.views.settings.pages.general import GeneralPage
    policies = set()
    monkeypatch.setattr(uc, "policy_value_set", lambda name: name in policies)

    def _build():
        return GeneralPage(I18nStrings("en_US"), MagicMock())
    return _build, policies


def _shown_labels(widget):
    from PyQt6.QtWidgets import QLabel
    return [lbl.text() for lbl in widget.findChildren(QLabel) if not lbl.isHidden()]


def test_settings_switch_loads_and_saves(general_page):
    build, _ = general_page
    page = build()
    page.load_settings({"beta_updates": False}, is_startup_enabled=False)
    assert page.beta_updates.isEnabled() and not page.beta_updates.isChecked()
    assert page.get_settings()["beta_updates"] is False
    assert "Get beta versions" in _shown_labels(page)
    assert any(t.startswith("Try new features early.") for t in _shown_labels(page))
    page.beta_updates.setChecked(True)
    assert page.get_settings()["beta_updates"] is True
    page.load_settings({"beta_updates": True}, is_startup_enabled=False)
    assert page.beta_updates.isChecked()


def test_settings_switch_is_greyed_and_off_under_the_policy(general_page):
    build, policies = general_page
    policies.add("DisableBetaUpdates")
    page = build()
    page.load_settings({"beta_updates": True}, is_startup_enabled=False)
    assert not page.beta_updates.isEnabled()
    assert not page.beta_updates.isChecked(), "a locked switch shows what happens: off"
    assert page.beta_updates.graphicsEffect() is not None
    assert "Managed by your organization" in _shown_labels(page)
    assert not any(t.startswith("Try new features early.") for t in _shown_labels(page))
    assert page.get_settings()["beta_updates"] is True, "the user's own choice is kept"
    # The update-check switch is untouched by this policy.
    assert page.check_for_updates.isEnabled()

    policies.clear()                                            # IT lifts it: the cached page follows
    page.load_settings({"beta_updates": True}, is_startup_enabled=False)
    assert page.beta_updates.isEnabled() and page.beta_updates.isChecked()
    assert page.beta_updates.graphicsEffect() is None
    assert any(t.startswith("Try new features early.") for t in _shown_labels(page))


@pytest.fixture
def settings_dialog(qtbot, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox
    from netspeedtray.constants.i18n import I18nStrings
    from netspeedtray.views.settings.dialog import SettingsDialog
    monkeypatch.setattr(uc, "policy_value_set", lambda name: False)
    for name in ("critical", "information", "warning"):
        monkeypatch.setattr(QMessageBox, name, lambda *a, **k: None)
    parent = MagicMock()
    parent.config = {}
    parent.config_manager = MagicMock()
    dlg = SettingsDialog(main_widget=parent, config=dict(constants.config.defaults.DEFAULT_CONFIG),
                         version="2.3.0", i18n=I18nStrings("en_US"),
                         available_interfaces=["Ethernet"], is_startup_enabled=False)
    qtbot.addWidget(dlg)
    return dlg, parent


def test_settings_save_writes_the_switch(qtbot, settings_dialog):
    from PyQt6.QtCore import Qt
    dlg, parent = settings_dialog
    assert not dlg.general_page.beta_updates.isChecked()
    dlg.general_page.beta_updates.setChecked(True)
    qtbot.mouseClick(dlg.save_button, Qt.MouseButton.LeftButton)
    assert parent.handle_settings_changed.call_args[0][0]["beta_updates"] is True


def test_settings_cancel_keeps_the_switch_off(qtbot, settings_dialog):
    from PyQt6.QtCore import Qt
    dlg, parent = settings_dialog
    dlg.general_page.beta_updates.setChecked(True)
    qtbot.mouseClick(dlg.cancel_button, Qt.MouseButton.LeftButton)
    for call in parent.handle_settings_changed.call_args_list:
        if call.kwargs.get("save_to_disk", call.args[1] if len(call.args) > 1 else None) is False:
            assert call.args[0].get("beta_updates", False) is False
    last = parent.handle_settings_changed.call_args
    assert last.kwargs.get("save_to_disk", last.args[1] if len(last.args) > 1 else None) is False
    assert last.args[0].get("beta_updates", False) is False


# ------------------------------------------------- review round 1 (prerelease = tag OR API flag)

_TAGS_WITHOUT_A_SEMVER_DASH = ["v2.3.0b1", "v2.3.0rc1", "v2.3.0.beta1", "2.3.0-"]


@pytest.mark.parametrize("tag", _TAGS_WITHOUT_A_SEMVER_DASH)
def test_prerelease_shaped_tags_are_never_final(tag):
    assert uc.is_final_version(tag) is False
    assert uc.offer_allowed({"beta_updates": False}, tag) is False


@pytest.mark.parametrize("tag", ["2.2.2", "v2.2.1.0", "99.0.0+build7", "V3.0"])
def test_plain_tags_are_final(tag):
    assert uc.is_final_version(tag) is True


@pytest.mark.parametrize("tag", _TAGS_WITHOUT_A_SEMVER_DASH)
def test_off_refuses_prerelease_shaped_tags_from_latest(env, tag):
    latest = _rel(tag, prerelease=False)
    checker, spies = env(version="2.2.2", gh=_FakeGitHub(latest=latest), beta=False)
    checker.check_now()
    _nothing(spies)


@pytest.mark.parametrize("tag", _TAGS_WITHOUT_A_SEMVER_DASH)
def test_on_skips_tags_the_ordering_cannot_place(env, tag):
    gh = _FakeGitHub(listing=[_rel(tag, prerelease=True), _rel("v2.2.3")])
    checker, spies = env(version="2.2.2", gh=gh, beta=True)
    checker.check_now()
    assert _offered(spies)[0] == "v2.2.3"


def test_off_refuses_a_final_looking_tag_flagged_prerelease_on_latest(env):
    gh = _FakeGitHub(latest=_rel("v2.3.0", prerelease=True))
    checker, spies = env(version="2.2.2", gh=gh, beta=False)
    checker.check_now()
    _nothing(spies)


def test_on_offers_a_flagged_release_as_a_prerelease(env):
    gh = _FakeGitHub(listing=[_rel("v2.3.0", prerelease=True), _rel("v2.2.3")])
    checker, spies = env(version="2.2.2", gh=gh, beta=True)
    checker.check_now()
    offer = _offered(spies)
    assert offer[0] == "v2.3.0" and offer[5] is True, "the flag travels with the offer"


def test_a_flag_only_prerelease_offer_dies_when_the_switch_goes_off(q_app, no_policy, monkeypatch):
    offer = ("v2.3.0", _GH + "v2.3.0", "", "https://dl/s", "", True)
    assert uc.offer_allowed({"beta_updates": True}, "v2.3.0", True) is True
    assert uc.offer_allowed({"beta_updates": False}, "v2.3.0", True) is False
    assert uc.offer_is_prerelease(offer) is True
    # entry
    fake = _widget_fake({"update_snooze": "", "beta_updates": False})
    W._on_update_available(fake, *offer)
    fake._show_pending_update_offer.assert_not_called()
    # a waiting offer
    fake = _widget_fake({"update_snooze": "", "beta_updates": False, "check_for_updates": True},
                        _update_offer_retry_timer=MagicMock(), _update_flyout=None,
                        _pending_update_offer=offer, _update_offer_blocked=MagicMock(return_value=False),
                        frameGeometry=MagicMock())
    with patch("netspeedtray.views.flyout.Flyout") as flyout_cls:
        W._show_pending_update_offer(fake)
    flyout_cls.assert_not_called()
    # the dialog
    from netspeedtray.views import update_dialog
    dlg_cls = MagicMock()
    monkeypatch.setattr(update_dialog, "UpdateDialog", dlg_cls)
    fake = _widget_fake({"update_snooze": "", "beta_updates": False})
    W._show_update_dialog(fake, *offer)
    dlg_cls.assert_not_called()


def test_a_flag_only_prerelease_is_labelled_beta(q_app, no_policy, monkeypatch):
    offer = ("v2.3.0", _GH + "v2.3.0", "", "https://dl/s", "", True)
    from netspeedtray.constants.i18n import I18nStrings
    i18n = I18nStrings("en_US")
    fake = _widget_fake({"update_snooze": "", "beta_updates": True, "check_for_updates": True},
                        i18n=i18n, _update_offer_retry_timer=MagicMock(), _update_flyout=None,
                        _pending_update_offer=offer, _update_offer_blocked=MagicMock(return_value=False),
                        frameGeometry=MagicMock())
    with patch("netspeedtray.views.flyout.Flyout") as flyout_cls:
        W._show_pending_update_offer(fake)
    assert flyout_cls.call_args[0][0].endswith(i18n.RUNNING_PANEL_BETA)
    from netspeedtray.views import update_dialog
    dlg_cls = MagicMock()
    dlg_cls.return_value.action = "dismiss"
    monkeypatch.setattr(update_dialog, "UpdateDialog", dlg_cls)
    W._show_update_dialog(_widget_fake({"update_snooze": "", "beta_updates": True}), *offer)
    assert dlg_cls.call_args.kwargs["prerelease"] is True


# ------------------------------------- review round 1 (a held beta must not hide a newer stable)

def test_a_skipped_beta_does_not_hide_a_newer_stable(env):
    gh = _FakeGitHub(listing=[_rel("v2.3.0-beta.1"), _rel("v2.2.3")])
    checker, spies = env(version="2.2.2", gh=gh, beta=True, config={"skipped_version": "2.3.0-beta.1"})
    checker.check_now()
    assert _offered(spies)[0] == "v2.2.3"


def test_a_snoozed_beta_does_not_hide_a_newer_stable(env):
    snooze = uc.format_snooze("2.3.0-beta.1", constants.app.UPDATE_NOT_NOW_SNOOZE_S)
    gh = _FakeGitHub(listing=[_rel("v2.3.0-beta.1"), _rel("v2.2.3")])
    checker, spies = env(version="2.2.2", gh=gh, beta=True, config={"update_snooze": snooze})
    checker.check_now()
    assert _offered(spies)[0] == "v2.2.3"
    # ...and the widget's own snooze does not hold the stable back either
    fake = _widget_fake({"update_snooze": snooze, "beta_updates": True})
    assert fake._update_recently_dismissed("2.2.3") is False
    assert fake._update_recently_dismissed("2.3.0-beta.1") is True


def test_a_snoozed_beta_is_still_the_result_when_nothing_else_is_newer(env):
    """The widget's snooze holds it from an automatic offer; a manual check shows it, as today."""
    snooze = uc.format_snooze("2.3.0-beta.1", constants.app.UPDATE_NOT_NOW_SNOOZE_S)
    gh = _FakeGitHub(listing=[_rel("v2.3.0-beta.1"), _rel("v2.2.2")])
    checker, spies = env(version="2.2.2", gh=gh, beta=True, config={"update_snooze": snooze})
    checker.check_now()
    assert _offered(spies)[0] == "v2.3.0-beta.1"


def test_a_snoozed_final_still_holds_older_finals():
    snooze = uc.format_snooze("2.2.4", constants.app.UPDATE_NOT_NOW_SNOOZE_S)
    assert uc.snooze_suppresses(snooze, "2.2.3", constants.app.UPDATE_NOT_NOW_SNOOZE_S) is True


# ------------------------------------------------- review round 1 (only alpha / beta / rc stages)

def test_on_never_offers_an_unknown_stage(env):
    gh = _FakeGitHub(listing=[_rel("v2.3.0-test.1"), _rel("v2.3.0-beta.1")])
    checker, spies = env(version="2.2.2", gh=gh, beta=True)
    checker.check_now()
    assert _offered(spies)[0] == "v2.3.0-beta.1"


def test_on_with_only_a_throwaway_test_tag_offers_nothing(env):
    gh = _FakeGitHub(listing=[_rel("v0.0.1-test"), _rel("v9.0.0-dev")])
    checker, spies = env(version="0.0.0", gh=gh, beta=True)
    checker.check_now()
    spies.avail.assert_not_called()


# --------------------------------------------------------------------- review round 1 (nits)

def test_settings_load_treats_a_non_bool_as_off(general_page):
    build, _ = general_page
    page = build()
    page.load_settings({"beta_updates": "true"}, is_startup_enabled=False)
    assert not page.beta_updates.isChecked()
    assert page.get_settings()["beta_updates"] is False


@pytest.mark.parametrize("beta_now, downloads", [(False, False), (True, True)])
def test_download_rechecks_the_switch_after_the_dialog(no_policy, monkeypatch, beta_now, downloads):
    """The switch went off (or the policy landed) while the dialog was open: no download."""
    from netspeedtray.views import update_dialog
    fake = _widget_fake({"update_snooze": "", "beta_updates": True}, _start_secure_update=MagicMock())

    class _Dlg:
        ACTION_DISMISS, ACTION_DOWNLOAD, ACTION_SKIP = "dismiss", "download", "skip"

        def __init__(self, *a, **k):
            self.action = self.ACTION_DOWNLOAD

        def exec(self):
            fake.config["beta_updates"] = beta_now
    monkeypatch.setattr(update_dialog, "UpdateDialog", _Dlg)
    W._show_update_dialog(fake, "v2.3.0-beta.1", _GH, "", "https://dl/setup", "")
    assert fake._start_secure_update.called is downloads


def test_stop_disconnects_the_beta_result_too(q_app, monkeypatch):
    """At quit a beta check in flight must not deliver its result to a widget being torn down."""
    checker = uc.UpdateChecker({})
    worker = uc._CheckWorker(checker, beta=True)
    spy = MagicMock()
    worker.beta_finished.connect(spy)
    checker._worker = worker
    monkeypatch.setattr(worker, "isRunning", lambda: True)
    monkeypatch.setattr(worker, "wait", lambda ms: True)
    monkeypatch.setattr("netspeedtray.core.thread_reaper.outlived", MagicMock())
    checker.stop()
    worker.beta_finished.emit([])
    spy.assert_not_called()


def test_the_flag_survives_from_the_result_into_the_waiting_offer(q_app, no_policy):
    """Found while opted in (a final-looking tag GitHub flags as prerelease), shown later: the
    switch went off meanwhile - the waiting offer must still know it is a prerelease."""
    fake = _widget_fake({"update_snooze": "", "beta_updates": True, "check_for_updates": True},
                        _update_offer_retry_timer=MagicMock(), _update_flyout=None,
                        _update_offer_blocked=MagicMock(return_value=False), frameGeometry=MagicMock())
    W._on_update_available(fake, "v2.3.0", _GH + "v2.3.0", "", "https://dl/s", "", True)
    assert fake._pending_update_offer is not None
    fake.config["beta_updates"] = False
    with patch("netspeedtray.views.flyout.Flyout") as flyout_cls:
        W._show_pending_update_offer(fake)
    flyout_cls.assert_not_called()
    assert fake._pending_update_offer is None


# ----------------------------------------- review round 2 (skip holds what is below it, too)

@pytest.mark.parametrize("skipped, listing", [
    ("2.3.0-beta.2", ["v2.3.0-beta.2", "v2.3.0-beta.1"]),      # skipping the newest beta
    ("2.3.0", ["v2.3.0", "v2.3.0-rc.1", "v2.3.0-beta.2"]),      # skipping a final holds its own betas
])
def test_skipping_the_highest_means_up_to_date(env, skipped, listing):
    gh = _FakeGitHub(listing=[_rel(t) for t in listing])
    checker, spies = env(version="2.2.2", gh=gh, beta=True, config={"skipped_version": skipped})
    checker.check_now()
    _nothing(spies)


def test_skipping_a_beta_never_hides_a_newer_stable_below_it(env):
    gh = _FakeGitHub(listing=[_rel("v2.3.0-beta.2"), _rel("v2.3.0-beta.1"), _rel("v2.2.3")])
    checker, spies = env(version="2.2.2", gh=gh, beta=True, config={"skipped_version": "2.3.0-beta.2"})
    checker.check_now()
    assert _offered(spies)[0] == "v2.2.3"


def test_a_release_newer_than_the_skipped_one_is_offered(env):
    gh = _FakeGitHub(listing=[_rel("v2.3.0-beta.3"), _rel("v2.3.0-beta.2")])
    checker, spies = env(version="2.2.2", gh=gh, beta=True, config={"skipped_version": "2.3.0-beta.2"})
    checker.check_now()
    assert _offered(spies)[0] == "v2.3.0-beta.3"


@pytest.mark.parametrize("skipped, version, prerelease, held", [
    (None, "2.3.0-beta.1", False, False),
    ("2.3.0-beta.2", "2.3.0-beta.2", False, True),
    ("2.3.0-beta.2", "v2.3.0-beta.1", False, True),
    ("2.3.0-beta.2", "2.3.0-beta.3", False, False),
    ("2.3.0-beta.2", "2.2.3", False, False),      # a stable release below a skipped beta
    ("2.3.0-beta.2", "2.2.3", True, True),        # ...unless GitHub flags it a prerelease
    ("2.3.0", "2.3.0-rc.1", False, True),
    ("2.3.0", "2.2.9", False, True),
])
def test_skip_holds(skipped, version, prerelease, held):
    assert uc.skip_holds(skipped, version, prerelease) is held


# ------------------------------------------ review round 2 (each "Not now" keeps its own window)

def _dismiss(fake, monkeypatch, version):
    from netspeedtray.views import update_dialog

    class _Dlg:
        ACTION_DISMISS, ACTION_DOWNLOAD, ACTION_SKIP = "dismiss", "download", "skip"

        def __init__(self, *a, **k):
            self.action = self.ACTION_DISMISS

        def exec(self):
            pass
    monkeypatch.setattr(update_dialog, "UpdateDialog", _Dlg)
    W._show_update_dialog(fake, version, _GH, "", "https://dl/s", "")


def test_not_now_to_a_stable_does_not_release_an_earlier_not_now_to_a_beta(no_policy, monkeypatch):
    fake = _widget_fake({"update_snooze": "", "beta_updates": True})
    _dismiss(fake, monkeypatch, "v2.3.0-beta.1")
    _dismiss(fake, monkeypatch, "v2.2.3")
    assert fake._update_recently_dismissed("2.3.0-beta.1") is True, "the beta's own window still holds"
    assert fake._update_recently_dismissed("2.2.3") is True
    assert fake._update_recently_dismissed("2.3.0-beta.2") is False, "a newer one is offered at once"
    saved = fake.update_config.call_args[0][0]["update_snooze"]
    assert saved == fake.config["update_snooze"] and saved.count(";") == 1


def test_merge_snooze_keeps_live_entries_replaces_its_own_and_is_bounded():
    from datetime import datetime, timedelta, timezone
    import re
    s = constants.app.UPDATE_NOT_NOW_SNOOZE_S
    now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    expired = uc.format_snooze("2.2.0", s, now - timedelta(seconds=s + 1))
    value = uc.merge_snooze(expired, uc.format_snooze("2.2.1", s, now), s, now)
    assert value == uc.format_snooze("2.2.1", s, now), "an expired entry is dropped"
    value = uc.merge_snooze(value, uc.format_snooze("2.2.1", s, now - timedelta(hours=1)), s, now)
    assert value.count("2.2.1@") == 1 and value.endswith(
        (now - timedelta(hours=1) + timedelta(seconds=s)).strftime(uc.SNOOZE_TIME_FORMAT)), "its own entry is replaced"
    for v in ("2.2.2", "2.2.3", "2.2.4", "2.2.5"):
        value = uc.merge_snooze(value, uc.format_snooze(v, s, now), s, now)
    assert value.split(";")[0].startswith("2.2.2@") and "2.2.1@" not in value and len(value.split(";")) == uc.SNOOZE_MAX_ENTRIES
    assert re.fullmatch(uc.SNOOZE_REGEX, value)
    assert constants.config.defaults.VALIDATION_SCHEMA["update_snooze"]["regex"] == uc.SNOOZE_REGEX


def test_a_multi_entry_snooze_survives_the_config_and_the_old_format_still_loads(tmp_path):
    from netspeedtray.utils.config import ConfigManager
    cm = ConfigManager(tmp_path / "NetSpeedTray_Config.json")
    cfg = cm.load()
    two = "2.3.0-beta.1@2026-12-04T15:00:00Z;2.2.3@2026-12-04T16:00:00Z"
    cfg["update_snooze"] = two
    cm.save(cfg)
    assert ConfigManager(tmp_path / "NetSpeedTray_Config.json").load()["update_snooze"] == two
    cfg["update_snooze"] = "2.2.1@2026-11-14T15:00:00Z"                 # the 2.2 single-entry form
    cm.save(cfg)
    assert ConfigManager(tmp_path / "NetSpeedTray_Config.json").load()["update_snooze"] == \
        "2.2.1@2026-11-14T15:00:00Z"
    cfg["update_snooze"] = ";".join(["2.2.1@2026-11-14T15:00:00Z"] * 5)   # over the bound
    cm.save(cfg)
    assert ConfigManager(tmp_path / "NetSpeedTray_Config.json").load()["update_snooze"] == ""


# ------------------------------------------- review 2.2.3 S4: turning the switch on checks right away

@pytest.mark.parametrize("before, after, fires", [(False, True, True), (True, True, False),
                                                  (False, False, False), (True, False, False)],
                         ids=["off_to_on", "stays_on", "stays_off", "on_to_off"])
def test_settings_save_checks_now_only_when_the_switch_turns_on(qtbot, settings_dialog, before, after, fires):
    from PyQt6.QtCore import Qt
    dlg, parent = settings_dialog
    cfg = dict(constants.config.defaults.DEFAULT_CONFIG, beta_updates=before)
    dlg.reset_with_config(cfg, is_startup_enabled=False)
    dlg.general_page.beta_updates.setChecked(after)
    qtbot.mouseClick(dlg.save_button, Qt.MouseButton.LeftButton)
    assert parent.beta_updates_turned_on.call_count == (1 if fires else 0)


def test_settings_cancel_never_checks(qtbot, settings_dialog):
    from PyQt6.QtCore import Qt
    dlg, parent = settings_dialog
    dlg.general_page.beta_updates.setChecked(True)
    qtbot.mouseClick(dlg.cancel_button, Qt.MouseButton.LeftButton)
    parent.beta_updates_turned_on.assert_not_called()


def _switch_fake(config):
    checker = MagicMock()
    checker.should_check.return_value = False          # checked an hour ago: not due for ~23 h
    fake = _widget_fake(config, update_checker=checker, _secure_updater=None, _update_auto_source=None)
    fake._run_automatic_update_check = types.MethodType(W._run_automatic_update_check, fake)
    return fake, checker


def test_turning_the_switch_on_checks_now_despite_the_24h_interval(no_policy):
    fake, checker = _switch_fake({"update_snooze": "", "beta_updates": True, "check_for_updates": True})
    W.beta_updates_turned_on(fake)
    checker.check_now.assert_called_once_with()
    assert fake._update_auto_source == "beta versions turned on"   # automatic: an offer is a flyout
    # The ordinary automatic checks still wait for the interval.
    W._run_automatic_update_check(fake, "periodic")
    checker.check_now.assert_called_once_with()


@pytest.mark.parametrize("config, policy", [
    ({"check_for_updates": False, "beta_updates": True}, None),                  # the user's toggle off
    ({"check_for_updates": True, "beta_updates": True}, "DisableUpdateCheck"),   # IT: no checks
    ({"check_for_updates": True, "beta_updates": True}, "DisableBetaUpdates"),   # IT: no betas
], ids=["checks_off", "update_policy", "beta_policy"])
def test_turning_the_switch_on_respects_the_toggle_and_policies(monkeypatch, config, policy):
    monkeypatch.setattr(uc, "policy_value_set", lambda name: name == policy)
    fake, checker = _switch_fake(dict(config, update_snooze=""))
    W.beta_updates_turned_on(fake)
    checker.check_now.assert_not_called()
