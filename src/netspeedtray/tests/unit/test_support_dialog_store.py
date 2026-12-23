"""
2.3: Microsoft Store installs can rate the app from the Support dialog, and the Store payload actually
records a Store install.

- The "Rate it in the Store" row exists only on a Store install (support_prompt.installed_from_store),
  opens the Store's own review page, and falls back to the Store's web page when there is no Store
  app or the protocol launch fails (the same path as the one-time card's Rate button).
- store-submit.yml's installerParameters carry /STORE (the switch setup.iss records), fit the
  submission API's 40-character cap, and stay silent; /STORE took /NORESTART's place, which is safe
  only while Setup never asks for a restart - pinned here.

The registry and the URL opener are faked: a test never reads the machine's registry, never opens a
browser and never touches the network.
"""
import re
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QPushButton

from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.core import support_prompt as logic
from netspeedtray.utils import helpers
from netspeedtray.views import support_dialog as sd

ROOT = Path(__file__).resolve().parents[4]
RATE = "Rate it in the Store"


@pytest.fixture
def fake(monkeypatch):
    state = {"store_install": False, "protocol": True, "open_result": True, "opened": []}
    monkeypatch.setattr(logic, "installed_from_store", lambda: state["store_install"])
    monkeypatch.setattr(logic, "store_protocol_registered", lambda: state["protocol"])

    def opener(url):
        state["opened"].append(url)
        return state["open_result"]
    monkeypatch.setattr(helpers, "open_external", opener)   # open_store_review imports it per call
    monkeypatch.setattr(sd, "open_external", opener)        # the dialog's other rows
    return state


def _rows(dialog):
    return {b.text().strip(): b for b in dialog.findChildren(QPushButton)}


@pytest.mark.parametrize("store_install", [False, True])
def test_rate_row_only_on_a_store_install(qtbot, fake, store_install):
    fake["store_install"] = store_install
    dlg = sd.SupportDialog(I18nStrings("en_US"))
    qtbot.addWidget(dlg)
    rows = _rows(dlg)
    assert (RATE in rows) is store_install
    assert "Star it on GitHub" in rows                          # everyone keeps the free GitHub star


def test_rate_row_opens_the_store_review_page(qtbot, fake):
    fake["store_install"] = True
    dlg = sd.SupportDialog(I18nStrings("en_US"))
    qtbot.addWidget(dlg)
    _rows(dlg)[RATE].click()
    assert fake["opened"] == ["ms-windows-store://review/?ProductId=XP9MHWQZJPLQM8"]


@pytest.mark.parametrize("protocol, open_result", [(False, True), (True, False)])
def test_rate_row_falls_back_to_the_web_listing(qtbot, fake, protocol, open_result):
    """No Store app (LTSC, Server, removed): straight to the web page. The protocol launch failing:
    the web page after it."""
    fake.update(store_install=True, protocol=protocol, open_result=open_result)
    dlg = sd.SupportDialog(I18nStrings("en_US"))
    qtbot.addWidget(dlg)
    _rows(dlg)[RATE].click()
    assert fake["opened"][-1] == "https://apps.microsoft.com/detail/XP9MHWQZJPLQM8"
    assert len(fake["opened"]) == (2 if protocol else 1)


def test_other_rows_still_open_their_links(qtbot, fake):
    fake["store_install"] = True
    dlg = sd.SupportDialog(I18nStrings("en_US"))
    qtbot.addWidget(dlg)
    _rows(dlg)["Star it on GitHub"].click()
    assert fake["opened"] == ["https://github.com/erez-c137/NetSpeedTray"]


def test_store_payload_records_a_store_install():
    payload = (ROOT / ".github" / "workflows" / "store-submit.yml").read_text(encoding="utf-8")
    params = re.search(r'"installerParameters": "([^"]*)"', payload).group(1)
    switches = params.split()
    assert len(params) <= 40                                    # the submission API's cap
    assert "/STORE" in switches                                 # setup.iss IsStoreInstall
    assert "/VERYSILENT" in switches and "/SUPPRESSMSGBOXES" in switches
    assert "installerParameters is %d characters" in payload    # the run fails before Partner Center


def test_setup_never_asks_for_a_restart():
    """/STORE replaced /NORESTART in the Store payload. That is a no-op only while nothing in Setup can
    ask for a restart - under /VERYSILENT without /NORESTART, Inno would reboot the machine itself."""
    iss = (ROOT / "build" / "setup.iss").read_text(encoding="utf-8")
    code = "\n".join(l for l in iss.splitlines() if not l.lstrip().startswith((";", "//")))
    assert not re.search(r"restartreplace", code, re.I)
    assert not re.search(r"^\s*AlwaysRestart\s*=\s*(yes|true|1)", code, re.I | re.M)
    assert re.search(r"^\s*RestartIfNeededByRun\s*=\s*no\b", code, re.I | re.M)
    assert not re.search(r"function\s+NeedRestart\b", code, re.I)
    assert not re.search(r"NeedsRestart\s*:=\s*True", code, re.I)
