"""install_wheel_guard: the wheel scrolls the page instead of changing an unfocused control, and leaves
scroll bars alone. A guarded scroll bar had the event sent back to itself until the stack overflowed, which
closed the app from Settings > Interfaces (#731)."""
import pytest
from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QWheelEvent
from PyQt6.QtWidgets import QApplication, QComboBox, QLabel, QScrollArea, QSlider, QVBoxLayout, QWidget

from netspeedtray.utils import components


def _wheel(target: QWidget) -> None:
    at = QPointF(target.rect().center())
    QApplication.sendEvent(target, QWheelEvent(
        at, QPointF(target.mapToGlobal(at.toPoint())), QPoint(0, 0), QPoint(0, -120),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False))


@pytest.fixture
def page(qt_owned, monkeypatch):
    """A scrolling page holding a slider, a combo box and a scrolling list, as Interfaces does."""
    sends = []
    real = QApplication.sendEvent

    class _Counted:
        @staticmethod
        def sendEvent(obj, event):
            sends.append(obj)
            assert len(sends) < 5, "the wheel guard is forwarding to itself"
            return real(obj, event)
    monkeypatch.setattr(components, "QApplication", _Counted)

    outer = qt_owned(QScrollArea())
    body = QWidget()
    lay = QVBoxLayout(body)
    outer.slider, outer.combo, outer.inner = QSlider(Qt.Orientation.Horizontal), QComboBox(), QScrollArea()
    outer.slider.setValue(50)
    outer.combo.addItems(["a", "b", "c"])
    tall = QLabel("adapters")
    tall.setFixedHeight(2000)
    outer.inner.setWidget(tall)
    outer.inner.setFixedHeight(200)
    for w in (outer.slider, outer.combo, outer.inner):
        lay.addWidget(w)
    lay.addSpacing(2000)
    outer.setWidget(body)
    outer.resize(300, 300)
    outer.show()
    outer.setFocus()   # or the first control gets it, and a focused control keeps the wheel
    QApplication.processEvents()
    components.install_wheel_guard(body)
    return outer


def test_wheel_over_a_nested_scroll_bar_scrolls_that_list(page):
    bar = page.inner.verticalScrollBar()
    assert not bar.hasFocus() and bar.maximum() > 0
    for _ in range(20):
        _wheel(bar)
    assert bar.value() > 0


def test_wheel_over_an_unfocused_control_scrolls_the_page_and_keeps_its_value(page):
    for control in (page.slider, page.combo):
        start = page.verticalScrollBar().value()
        _wheel(control)
        assert page.verticalScrollBar().value() > start
    assert page.slider.value() == 50 and page.combo.currentIndex() == 0
