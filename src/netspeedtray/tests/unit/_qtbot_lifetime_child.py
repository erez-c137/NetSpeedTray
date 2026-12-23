"""Child of test_qtbot_widget_lifetime.py, run in its own interpreter (a native crash must not take an
xdist worker down with it). Not collected by the normal run: no ``test_`` prefix on the file."""
import gc

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QVBoxLayout, QWidget

from netspeedtray import constants
from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.utils import widget_paint
from netspeedtray.views.widget.preview import PreviewWidget


def test_a_shown_dialog_survives_a_gc_inside_its_preview_paint(qtbot, monkeypatch):
    """A shown, Python-owned top-level window (the Settings dialog) that only reference cycles keep
    alive - signal lambdas, back-references - with the live preview inside it. The test registers it
    with qtbot and drops it. pytest-qt paints it in the events it processes after the call; a cyclic GC
    inside the preview's paint (any allocation can trigger one) must not delete the window, and with
    it the preview, under the preview's own QPainter."""
    window = QWidget()
    window._cycle = window
    cfg = dict(constants.config.defaults.DEFAULT_CONFIG, graph_enabled=True)
    QVBoxLayout(window).addWidget(PreviewWidget(cfg, I18nStrings("en_US"), parent=window))
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    qtbot.addWidget(window)
    window.show()
    real = widget_paint._composite_layers

    def collect_then_composite(painter, graph, text):
        gc.collect()
        return real(painter, graph, text)
    monkeypatch.setattr(widget_paint, "_composite_layers", collect_then_composite)
    window.update()
    del window
