"""Widgets registered with ``qtbot.addWidget`` live until pytest-qt has closed them (tests/conftest.py).

pytest-qt keeps only a WEAK reference to them, and paints them in the events it processes after each
test's call phase. A test that drops its last reference (``assert _shown_notes(_dialog(qtbot, cfg))``)
left a shown SettingsDialog alive only through reference cycles, so whenever a cyclic GC ran inside
that paint, sip deleted the dialog - and its live preview - under the preview's own QPainter: an
access violation in _composite_layers that took the xdist worker down. Which test it hit depended on
where the GC's allocation counter happened to cross its threshold, so any change in how much the
paint path allocates moved it (#691 made it deterministic in test_accent_colors_note).
"""
import gc
import os
import subprocess
import sys
import weakref
from pathlib import Path

from PyQt6.QtWidgets import QWidget

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]


def test_an_added_widget_outlives_its_last_reference_until_teardown(qtbot):
    w = QWidget()
    w._cycle = w                    # only a cycle holds it, like any real dialog
    qtbot.addWidget(w)
    ref = weakref.ref(w)
    del w
    gc.collect()
    assert ref() is not None, "qtbot.addWidget kept only a weak reference: the GC deleted the widget"


def test_a_gc_inside_the_post_test_paint_does_not_crash():
    """The crash itself, in a child interpreter: the GC runs inside the preview's paint."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO / "src") + os.pathsep + env.get("PYTHONPATH", "")
    r = subprocess.run([sys.executable, "-m", "pytest", str(HERE / "_qtbot_lifetime_child.py"), "-q",
                        "-p", "no:cacheprovider", "-p", "no:xdist", "-o", "python_files=_qtbot_lifetime_child.py"],
                       cwd=REPO, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, (r.returncode, r.stdout[-2000:], r.stderr[-2000:])


def test_a_widget_qt_deletes_first_reads_as_gone(qtbot, request):
    """A self-deleting window (a dismissed Flyout) must read as gone to pytest-qt, as a dead weakref
    would, or its close() at teardown raises on the deleted wrapper."""
    from PyQt6.QtCore import QCoreApplication, QEvent, Qt
    w = QWidget()
    w.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    qtbot.addWidget(w)
    w.close()
    del w
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    assert [entry() for entry, *_ in request.node.qt_widgets] == [None], \
        "pytest-qt would call close() on a widget Qt already destroyed"
