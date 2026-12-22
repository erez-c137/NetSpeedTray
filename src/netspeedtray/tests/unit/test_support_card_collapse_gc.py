"""The support card's collapse animation must not call back into Python objects the GC has freed.

The animation is owned by Qt (its parent is the card's host), and its ``finished`` signal went to a
lambda capturing the ``SupportPrompt``, a plain Python object. When a test ended mid-collapse,
pytest-qt closed the window and called deleteLater (which plain processEvents never runs) and kept
only weak references, so the cyclic GC freed the prompt and the lambda while Qt's side - window,
host, animation - lived on. ~150 ms later Qt called the freed lambda: an access violation in
PyEval_EvalFrameDefault that killed whichever pytest worker it landed in ("node down: Not properly
terminated", the suite hangs at 99% of 2026-12-07..10). The real app holds its Monitor window, so it
was not reachable there; the fix connects Qt's own slots instead. Runs in a child process: the
failure is a crash (0xC0000005), not an exception.
"""
import subprocess
import sys
import textwrap
from pathlib import Path

SRC = Path(__file__).resolve().parents[3]

CHILD = textwrap.dedent(r"""
    import gc, os, sys, time
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    sys.path.insert(0, sys.argv[1])
    from PyQt6.QtWidgets import QApplication, QVBoxLayout, QWidget
    app = QApplication([])
    from netspeedtray.views.monitor import support_card as ui
    from netspeedtray.utils import styles as su
    su.prefers_reduced_motion = lambda: False
    from netspeedtray.constants.i18n import I18nStrings

    import types
    from datetime import datetime, timedelta, timezone
    from netspeedtray.core import support_prompt as logic
    from netspeedtray import constants
    ui._policy_allows = lambda: True
    ui._seconds_since_sign_in = lambda: 3600.0
    logic.installed_from_store = lambda: False
    logic.store_protocol_registered = lambda: True

    def main_widget():
        cfg = dict(constants.config.defaults.DEFAULT_CONFIG)
        cfg["first_seen_at"] = logic.format_ts(datetime.now(timezone.utc) - timedelta(days=60))
        cfg["support_prompt_shown"] = False
        w = types.SimpleNamespace(config=cfg, saved=[], _fs_latch=None, _startup_notices=None,
                                  settings_dialog=None, _update_flyout=None, _notice_flyout=None,
                                  _usage_alert_flyout=None, _running_panel=None)
        w.update_config = lambda updates, save_to_disk=True: w.saved.append(dict(updates))
        w.session_start_time = datetime.now() - timedelta(hours=2)
        w.system_event_handler = types.SimpleNamespace(is_fullscreen_active=lambda: False)
        return w

    collapsed = 0
    for _ in range(10):
        win = QWidget()             # never shown - as in test_links_go_through_the_apps_url_opener
        lay = QVBoxLayout(win)
        lay.addWidget(QWidget(win))
        prompt = ui.SupportPrompt(win, main_widget(), I18nStrings("en_US"), opener=lambda url: True)
        card = prompt.attach(lay, 0)
        assert card is not None, "the card was not offered - the child's setup is stale"
        card.buttons[ui.ACTION_STAR].click()   # an action: the collapse animation starts
        collapsed += prompt._anim is not None
        # pytest-qt's teardown: close + deleteLater (which plain processEvents never runs) and only
        # weak references - so the window lives on in C++ while its Python side is collected.
        win.close()
        win.deleteLater()
        del prompt, card, win, lay
        gc.collect()
    assert collapsed == 10, collapsed
    deadline = time.monotonic() + 0.6   # well past SUPPORT_PROMPT_COLLAPSE_MS
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    print("OK")
""")


def test_collapse_survives_the_prompt_being_collected():
    r = subprocess.run([sys.executable, "-c", CHILD, str(SRC)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout.startswith("OK"), (r.returncode, r.stdout[-500:], r.stderr[-1500:])
