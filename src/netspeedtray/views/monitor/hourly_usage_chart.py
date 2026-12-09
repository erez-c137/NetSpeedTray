"""A single-day volume chart, using Qt's painter and the same buckets as the table."""
from PyQt6.QtCore import QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPainter
from PyQt6.QtWidgets import QWidget

from netspeedtray.constants.styles import styles as tokens
from netspeedtray.utils import styles as su


class HourlyUsageChart(QWidget):
    hour_clicked = pyqtSignal(object)

    def __init__(self, colors, parent=None) -> None:
        super().__init__(parent)
        self._colors = colors
        self._hours = []
        self._selected = None
        self._maximum = 1
        self.setMinimumHeight(112)
        self.setFont(su.font(tokens.TYPE_CAPTION))
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_hours(self, hours) -> None:
        """Each slot is (epoch seconds, clock label, bytes or None when no row was recorded)."""
        self._hours = hours
        self._selected = None
        self._maximum = max(1, max((volume or 0 for _, _, volume in hours), default=0))
        self.update()

    def select_hour(self, timestamp) -> None:
        if self._selected != timestamp:
            self._selected = timestamp
            self.update()

    def _plot(self) -> QRectF:
        return QRectF(self.rect()).adjusted(8, 6, -8, -22)

    def paintEvent(self, event) -> None:
        if not self._hours:
            return
        plot = self._plot()
        step = plot.width() / len(self._hours)
        painter = QPainter(self)
        painter.setFont(self.font())
        accent = QColor(self._colors["accent"])
        stroke = QColor(self._colors["card_stroke"])
        painter.setPen(stroke)
        painter.drawLine(plot.bottomLeft(), plot.bottomRight())
        for index, (timestamp, label, volume) in enumerate(self._hours):
            x = plot.left() + index * step
            if timestamp == self._selected:
                painter.fillRect(QRectF(x, plot.top(), step, plot.height()), stroke)
            if volume is not None:
                height = max(2.0, (plot.height() - 2) * volume / self._maximum)
                bar = QRectF(x + 2, plot.bottom() - height, max(1, step - 4), height)
                painter.fillRect(bar, accent)
            # Show clock labels at intervals so a 25-hour day still fits a narrow sheet.
            if index % 6 == 0 and index + 2 < len(self._hours):
                label_rect = QRectF(x, plot.bottom() + 4, min(6 * step, plot.right() - x), 18)
                painter.setPen(QColor(self._colors["text_secondary"]))
                painter.drawText(label_rect, Qt.AlignmentFlag.AlignLeft, label)
        painter.end()

    def mousePressEvent(self, event) -> None:
        plot = self._plot()
        if (event.button() == Qt.MouseButton.LeftButton and self._hours
                and plot.contains(event.position()) and plot.width() > 0):
            index = min(len(self._hours) - 1, int((event.position().x() - plot.left())
                                                 * len(self._hours) / plot.width()))
            timestamp, _, volume = self._hours[index]
            if volume is not None:
                self.hour_clicked.emit(timestamp)
        super().mousePressEvent(event)
