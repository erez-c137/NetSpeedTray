"""
HardwareTab - the Monitor's Hardware tab: a CPU+GPU history graph over a live per-process
CPU / RAM / GPU list (vertical splitter, mirroring the Network tab).

The graph is hosted by the shared GraphHost. Its layout follows the ``monitor_hw_graph_mode`` setting:
  • combined - CPU + GPU on one 0-100% axis (CPU solid, GPU dashed), vendor-colored.  [default]
  • separate - CPU and GPU on two stacked axes, each vendor-colored solid.
  • toggle   - one stat at a time (CPU **or** GPU), chosen by an in-header CPU|GPU switch.
Smoothing and the fixed/auto y-axis are read from config by the host's ``_hw_styles``. The per-process
list is fed by HardwareFeed. The tab imports nothing from views.graph - the graph engine enters only
via the shared host on showEvent.
"""
from __future__ import annotations

from typing import Any, Dict

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QSplitter, QLabel

from netspeedtray import constants
from netspeedtray.utils import styles as su
from netspeedtray.constants.styles import styles as tokens
from netspeedtray.utils.components import Win11Segmented
from netspeedtray.views.monitor.hardware.list import HardwareBarList
from netspeedtray.views.monitor.hardware.feed import HardwareFeed
from netspeedtray.views.monitor.hardware.telemetry import TelemetryStrip
from netspeedtray.views.monitor.timeline_selector import TimelineSelector
from netspeedtray.views.monitor.network.header import _period_value

_TELEMETRY_MS = 1000
_FIRST_READING_MS = 100   # the process list starts this long after the tab shows


class HardwareTab(QWidget):
    """CPU+GPU graph (mode-configurable) + per-process CPU/RAM/GPU list. Activates on show, idles on hide."""

    stat_type = "hwcombined"   # default; the live stat is resolved from monitor_hw_graph_mode

    def __init__(self, graph_host, main_widget, config: Dict[str, Any], i18n, parent: QWidget = None) -> None:
        super().__init__(parent)
        self._host = graph_host
        self._main_widget = main_widget
        self._config = config
        self._i18n = i18n
        # Which single stat the "toggle" mode shows (sticky for the window's lifetime).
        self._toggle_role = "cpu"

        _m = constants.layout.MONITOR_BODY_MARGIN
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Header band (control row) - FIRST, at the very top of the tab so its timeline/Live sit at the
        # exact same height + right edge as the Overview/Network bands (no jump on tab switch). The band
        # is a fixed-height shell with the shared side inset; controls are right-docked + vertically
        # centered. It used to sit *below* the telemetry strip, which pushed it far lower than the other
        # tabs' controls - the visible inconsistency the owner flagged.
        self._period_key = constants.data.history_period.PERIOD_MAP.get(
            int(config.get("history_period_slider_value", 2)), "TIMELINE_24_HOURS")
        c = su.monitor_colors()
        band = QWidget()
        band.setFixedHeight(constants.layout.MONITOR_HEADER_BAND_HEIGHT)
        top = QHBoxLayout(band)
        top.setContentsMargins(_m, 0, _m, 0)
        top.setSpacing(constants.layout.MONITOR_CONTROL_SPACING)   # shared with Network for a matching Live gap
        top.addStretch(1)
        # CPU|GPU switch - only meaningful (and only shown) in "toggle" mode.
        self._cpu_gpu = Win11Segmented([
            (str(getattr(i18n, "ORDER_TYPE_CPU", "CPU")), "cpu"),
            (str(getattr(i18n, "ORDER_TYPE_GPU", "GPU")), "gpu"),
        ])
        self._cpu_gpu.setValue(self._toggle_role)
        self._cpu_gpu.valueChanged.connect(self._on_cpu_gpu_toggle)
        self._cpu_gpu.setVisible(False)
        top.addWidget(self._cpu_gpu, 0, Qt.AlignmentFlag.AlignVCenter)
        # The SAME timeline dropdown the Overview + Network use (one consistent window control; the
        # dropdown self-labels the period, so no separate caption is needed).
        self._timeline = TimelineSelector(self._i18n, current_index=_period_value(self._period_key))
        self._timeline.period_changed.connect(self._host.set_period)
        self._timeline.period_changed.connect(self._on_period)
        top.addWidget(self._timeline, 0, Qt.AlignmentFlag.AlignVCenter)
        # Live/Pause pill - RIGHTMOST (owner preference), after the timeline; shared state with the
        # Network tab via the host (freeze to read a point).
        from netspeedtray.views.monitor.live_toggle import LiveToggle
        self._live = LiveToggle(self._host, i18n)
        top.addWidget(self._live, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addWidget(band)

        # Body - the telemetry strip then the graph/list splitter, with the shared side inset.
        body = QVBoxLayout()
        body.setContentsMargins(_m, 4, _m, _m)
        body.setSpacing(8)

        # Live telemetry band (temps/power/RAM/VRAM). The Monitor forces hardware collection while
        # open, so this always has data; polls the main widget's live attributes on a 1 s timer while
        # the tab is visible.
        self._telemetry = TelemetryStrip(config, i18n)
        body.addWidget(self._telemetry)
        self._tele_timer = QTimer(self)
        self._tele_timer.setInterval(_TELEMETRY_MS)
        self._tele_timer.timeout.connect(self._update_telemetry)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setChildrenCollapsible(False)
        self._splitter = splitter
        self._plot_slot = QWidget()           # the shared canvas mounts here on show
        QVBoxLayout(self._plot_slot).setContentsMargins(0, 0, 0, 0)
        splitter.addWidget(self._plot_slot)
        self._list = HardwareBarList(i18n)
        splitter.addWidget(self._list)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([360, 235])         # graph-favored, fits the default 620px window
        body.addWidget(splitter, 1)
        root.addLayout(body, 1)

        # The first reading builds ~100 rows. Wait for the window to draw itself, or it stays white.
        self._feed_timer = QTimer(self)
        self._feed_timer.setSingleShot(True)
        self._feed_timer.setInterval(_FIRST_READING_MS)
        self._feed_timer.timeout.connect(self._start_feed)
        self._feed = HardwareFeed(self)
        self._feed.payload_ready.connect(self._list.set_payload)
        self._feed.unavailable.connect(self._list.set_unavailable)

    def _on_period(self, value: int) -> None:
        self._period_key = constants.data.history_period.PERIOD_MAP.get(int(value), "TIMELINE_24_HOURS")

    # --- graph mode (combined / separate / toggle) ----------------------------

    def _resolve_stat(self) -> str:
        """Map the configured graph mode to the host stat type."""
        mode = str(self._config.get("monitor_hw_graph_mode", "combined"))
        if mode == "separate":
            return "hwseparate"
        if mode == "toggle":
            return self._toggle_role   # "cpu" or "gpu"
        return "hwcombined"

    def _apply_graph(self, *, first_mount: bool = False) -> None:
        """Show the right stat for the current mode. On first mount we attach (reparent the shared
        canvas); afterwards we switch in place (set_stat) or just re-render (colors/legend/smoothing)."""
        stat = self._resolve_stat()
        self._cpu_gpu.setVisible(str(self._config.get("monitor_hw_graph_mode", "combined")) == "toggle")
        try:
            if first_mount:
                self._host.attach_to(self._plot_slot.layout(), stat)
                self._host.start_realtime()
            elif stat != getattr(self._host, "_current_stat", None):
                self._host.set_stat(stat)
            else:
                self._host.update_graph(show_loading=False)
        except Exception:
            pass

    # --- view state carried across a live theme change (MonitorWindow._rebuild_pages) ---------
    def view_state(self) -> Dict[str, Any]:
        return {"toggle_role": self._toggle_role, "split": self._splitter.sizes()}

    def restore_view_state(self, state: Dict[str, Any]) -> None:
        role = state.get("toggle_role")
        if role in ("cpu", "gpu"):
            self._toggle_role = role
            self._cpu_gpu.blockSignals(True)
            self._cpu_gpu.setValue(role)
            self._cpu_gpu.blockSignals(False)
        if state.get("split"):
            self._splitter.setSizes(list(state["split"]))

    def _on_cpu_gpu_toggle(self, role) -> None:
        self._toggle_role = str(role)
        self._apply_graph()

    def on_settings_changed(self) -> None:
        """Called by the Monitor window when the display-settings flyout changes anything (mode,
        colors, legend, smoothing, axis). Re-resolve the mode + re-render."""
        self._apply_graph()

    def _update_telemetry(self) -> None:
        try:
            self._telemetry.update_from(self._main_widget)
        except Exception:
            pass

    def showEvent(self, event) -> None:
        super().showEvent(event)
        # The period is shared with Network - re-sync our timeline dropdown to the host's current value
        # so a change made on the Network tab is reflected here.
        try:
            self._host.sync_period_from_config()   # a period picked on the Overview (M1)
            pv = getattr(self._host, "_history_period_value", None)
            if pv is not None:
                key = constants.data.history_period.PERIOD_MAP.get(int(pv), self._period_key)
                self._period_key = key
                self._timeline.set_period_index(_period_value(key), emit=False)
        except Exception:
            pass
        self._apply_graph(first_mount=True)
        self._update_telemetry()       # paint once immediately, then tick
        self._tele_timer.start()
        self._feed_timer.start()

    def _start_feed(self) -> None:
        try:
            self._feed.start()
        except Exception:
            pass

    def hideEvent(self, event) -> None:
        self._tele_timer.stop()
        self._feed_timer.stop()
        try:
            self._host.stop_realtime()
        except Exception:
            pass
        try:
            self._feed.stop()
        except Exception:
            pass
        super().hideEvent(event)

    def teardown(self) -> None:
        # GraphHost is owned + torn down by the MonitorWindow; we stop our loops + tear down the feed.
        self._tele_timer.stop()
        self._feed_timer.stop()
        try:
            self._host.stop_realtime()
        except Exception:
            pass
        try:
            self._feed.teardown()
        except Exception:
            pass
