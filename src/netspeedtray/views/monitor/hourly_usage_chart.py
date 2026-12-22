"""A single-day volume chart, using Qt's painter and the same buckets as the table."""
from PyQt6.QtCore import QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import QWidget

from netspeedtray.constants.graph import graph as G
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
        self.setMinimumHeight(G.HOURLY_CHART_MIN_HEIGHT)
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
        left, top, right, bottom = G.HOURLY_CHART_MARGINS
        return QRectF(self.rect()).adjusted(left, top, -right, -bottom)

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
        # A contrast theme (the Monitor's rule, as app_list's activity bar): bars in Highlight and the
        # selected hour OUTLINED in the text color - a slot filled with the text color behind Highlight
        # bars read as one solid block. Otherwise the selected slot is filled in the card stroke.
        high_contrast = bool(self._colors.get("high_contrast"))
        selected_slot = None
        for index, (timestamp, label, volume) in enumerate(self._hours):
            x = plot.left() + index * step
            if timestamp == self._selected:
                selected_slot = QRectF(x, plot.top(), step, plot.height())
                if not high_contrast:
                    painter.fillRect(selected_slot, stroke)
            if volume is not None:
                height = max(G.HOURLY_CHART_MIN_BAR_HEIGHT,
                             (plot.height() - G.HOURLY_CHART_TOP_HEADROOM) * volume / self._maximum)
                gap = G.HOURLY_CHART_BAR_GAP
                bar = QRectF(x + gap, plot.bottom() - height, max(G.HOURLY_CHART_MIN_BAR_WIDTH, step - 2 * gap),
                             height)
                painter.fillRect(bar, accent)
            # Show clock labels at intervals so a 25-hour day still fits a narrow sheet.
            every = G.HOURLY_CHART_LABEL_EVERY
            if index % every == 0 and index + G.HOURLY_CHART_LABEL_TAIL_SLOTS < len(self._hours):
                label_rect = QRectF(x, plot.bottom() + G.HOURLY_CHART_LABEL_GAP,
                                    min(every * step, plot.right() - x), G.HOURLY_CHART_LABEL_HEIGHT)
                painter.setPen(QColor(self._colors["text_secondary"]))
                painter.drawText(label_rect, Qt.AlignmentFlag.AlignLeft, label)
        if high_contrast and selected_slot is not None:
            pen = QPen(stroke)
            pen.setWidthF(G.HOURLY_CHART_HC_SELECTION_PEN)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            inset = G.HOURLY_CHART_HC_SELECTION_PEN / 2
            painter.drawRect(selected_slot.adjusted(inset, inset, -inset, -inset))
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
