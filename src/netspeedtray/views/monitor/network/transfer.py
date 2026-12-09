"""The Network tab's stopwatch, driven by the same polls as the taskbar widget."""
from time import monotonic

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QDialog, QGridLayout, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from netspeedtray.constants.styles import styles as tokens
from netspeedtray.core.transfer_measurement import TransferMeasurement
from netspeedtray.utils import styles as su
from netspeedtray.utils.helpers import format_data_size, format_decimal, format_duration_short, format_speed, tr


class TransferDialog(QDialog):
    def __init__(self, controller, interface, config, i18n, parent=None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._controller = controller
        self._config = config
        self._i18n = i18n
        self._measurement = TransferMeasurement(interface)
        self._running = False

        self.setWindowTitle(self._tr("TRANSFER_MEASURE_TITLE", "Measure transfer"))
        self.setStyleSheet(su.dialog_style())
        self.setMinimumWidth(390)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)
        self._scope = QLabel()
        self._scope.setTextFormat(Qt.TextFormat.PlainText)
        self._scope.setWordWrap(True)
        self._scope.setFont(su.font(tokens.TYPE_SUBTITLE))
        layout.addWidget(self._scope)

        self._duration_label = self._tr("TRANSFER_MEASURE_DURATION", "Duration")
        self._duration = QLabel()
        layout.addWidget(self._duration)
        self._directions = (self._tr("DOWNLOAD_LABEL", "Download"), self._tr("UPLOAD_LABEL", "Upload"))
        self._metrics = (self._tr("USAGE_HISTORY_COL_TOTAL", "Total"), self._tr("STAT_CELL_AVG", "Average"),
                         self._tr("STAT_CELL_PEAK", "Peak"))
        values = QGridLayout()
        values.setColumnStretch(1, 1)
        values.setColumnStretch(2, 1)
        self._values = [(QLabel(), QLabel()) for _ in self._metrics]
        for col, heading in enumerate(self._directions, 1):
            values.addWidget(QLabel(heading), 0, col)
        for row, (heading, labels) in enumerate(zip(self._metrics, self._values), 1):
            values.addWidget(QLabel(heading), row, 0)
            for col, label in enumerate(labels, 1):
                values.addWidget(label, row, col)
        layout.addLayout(values)

        self._status = QLabel()
        self._status.setWordWrap(True)
        layout.addWidget(self._status)
        self._gap = QLabel(self._tr("TRANSFER_MEASURE_GAP", "Some intervals could not be measured."))
        self._gap.setWordWrap(True)
        layout.addWidget(self._gap)

        buttons = QHBoxLayout()
        self._start_button = QPushButton(self._tr("TRANSFER_MEASURE_START", "Start"))
        self._start_button.setStyleSheet(su.button_style(accent=True))
        self._start_button.clicked.connect(self._start)
        self._stop_button = QPushButton(self._tr("CHECK_CONN_STOP", "Stop"))
        self._stop_button.clicked.connect(self._stop)
        self._copy_button = QPushButton(self._tr("STATS_DETAIL_COPY", "Copy figures"))
        self._copy_button.clicked.connect(self._copy)
        for button in (self._stop_button, self._copy_button):
            button.setStyleSheet(su.button_style())
        for button in (self._start_button, self._stop_button, self._copy_button):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self._render()

    def _start(self) -> None:
        if self._running:
            return
        self._measurement.reset(monotonic())
        self._running = True
        self._controller.transfer_sampled.connect(self._on_sample)
        self._render()

    def _stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._controller.transfer_sampled.disconnect(self._on_sample)
        self._render()

    def _on_sample(self, sampled_at, seconds, deltas, monitored) -> None:
        if self._running:
            self._measurement.add_sample(sampled_at, seconds, deltas, monitored)
            self._render()

    def _render(self) -> None:
        m = self._measurement
        scope = ", ".join(sorted(m.adapters)) or m.interface or self._tr(
            "TRANSFER_MEASURE_ADAPTERS", "Monitored adapters")
        self._scope.setText(scope)
        duration = format_duration_short(m.duration, self._i18n) if m.started_at is not None else "—"
        self._duration.setText(f"{self._duration_label} · {duration}")
        table = (("—", "—"),) * len(self._metrics)
        if m.measured_seconds:
            table = ((self._size(m.down_bytes), self._size(m.up_bytes)),
                     (self._rate(m.down_bytes / m.measured_seconds), self._rate(m.up_bytes / m.measured_seconds)),
                     (self._rate(m.down_peak), self._rate(m.up_peak)))
        for labels, figures in zip(self._values, table):
            for label, figure in zip(labels, figures):
                label.setText(figure)

        if self._running:
            status = (self._tr("TRANSFER_MEASURE_WAITING", "Waiting for a network sample…")
                      if m.started_at is None else self._tr("TRANSFER_MEASURE_RUNNING", "Measuring…"))
        else:
            status = self._tr("CHECK_CONN_STOPPED", "Stopped") if m.started_at is not None else ""
        self._status.setText(status)
        self._status.setVisible(bool(status))
        self._gap.setVisible(m.incomplete)
        self._start_button.setEnabled(not self._running)
        self._stop_button.setEnabled(self._running)
        self._copy_button.setEnabled(bool(m.measured_seconds))

    def _size(self, byte_count: float) -> str:
        value, unit = format_data_size(byte_count, self._i18n)
        return f"{format_decimal(value, self._i18n, 2)} {unit}"

    def _rate(self, bytes_per_second: float) -> str:
        return format_speed(bytes_per_second, self._i18n,
                            unit_type=self._config.get("unit_type", "bits_decimal"),
                            force_mega_unit=self._config.get("speed_display_mode") == "always_mbps")

    def _copy(self) -> None:
        lines = [self.windowTitle(), self._scope.text(), self._duration.text()]
        for col, name in enumerate(self._directions):
            lines.append(name)
            lines.extend(f"{heading} · {labels[col].text()}" for heading, labels in zip(self._metrics, self._values))
        if self._measurement.incomplete:
            lines.append(self._gap.text())
        QApplication.clipboard().setText("\n".join(lines))

    def done(self, result: int) -> None:  # Qt override: close, Escape or accept.
        self._stop()
        super().done(result)

    def _tr(self, key: str, fallback: str) -> str:
        return tr(self._i18n, key, fallback)
