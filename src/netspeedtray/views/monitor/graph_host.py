"""
GraphHost - reuse the existing graph engine (GraphRenderer / GraphDataWorker / GraphCoordinator)
behind ONE lazily-imported, reparented matplotlib canvas.

The Monitor's chart tabs (Network now, Hardware later) share a single GraphHost: one renderer, one
worker thread, one coordinator, one canvas that gets reparented into whichever tab is active. The
heavy graph package (and matplotlib) is imported only inside ensure_loaded(), so a glance at the
matplotlib-free Overview tab never pays for it.

GraphHost presents the exact host surface GraphCoordinator drives (renderer / ui / interaction /
config_handler / _is_live_update_enabled / update_graph / update_graph_range), so coordinator.py,
worker.py and renderer.py are reused **byte-for-byte**. The window-specific glue (overlay stat
cards, zoom, tooltips) is intentionally NOT reused - the Monitor shows stats in its tab header, so
GraphHost writes its own clean, render-only data callback.

IMPORT FIREWALL: this module imports nothing from netspeedtray.views.graph at module scope. Every
graph import is lazy (inside ensure_loaded / the refresh methods).

The first import takes seconds on a slow PC (matplotlib also lists the installed fonts), so the first
attach_to() of a session runs it on a background thread and mounts the chart when it is done (#732).
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

from PyQt6.QtCore import QEvent, QObject, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtWidgets import QWidget, QVBoxLayout

from netspeedtray.utils import styles as su   # matplotlib-free; OK at module scope under the firewall


# Let the window draw itself before the import starts: both need Python's lock, and a Monitor opened on
# a chart tab stayed white meanwhile.
_IMPORT_DELAY_MS = 100
_IMPORT_POLL_MS = 25   # then, how often a waiting host checks the background import


class _EngineImport:
    """The process-wide import of the graph engine (and matplotlib), run once on its own thread."""
    _thread: Optional[threading.Thread] = None
    _ready = False

    @staticmethod
    def _load() -> None:
        import netspeedtray.views.graph.coordinator  # noqa: F401
        import netspeedtray.views.graph.renderer  # noqa: F401
        import netspeedtray.views.graph.worker  # noqa: F401
        import netspeedtray.views.monitor.graph_hover  # noqa: F401

    @classmethod
    def _run(cls) -> None:
        try:
            cls._load()
            cls._ready = True
        except Exception as e:   # the waiting host imports again on the UI thread, which reports it
            logging.getLogger("NetSpeedTray.GraphHost").warning("Graph engine import failed: %s", e)

    @classmethod
    def ready(cls) -> bool:
        """True once the engine can be used without blocking. Never judged by sys.modules: a module
        is listed there while it is still being imported."""
        return cls._ready

    @classmethod
    def mark_ready(cls) -> None:
        cls._ready = True

    @classmethod
    def start(cls) -> None:
        if cls._ready or cls.running():
            return
        # Not a daemon: quitting mid-import waits for it instead of ending Python under it.
        cls._thread = threading.Thread(target=cls._run, name="GraphEngineImport", daemon=False)
        cls._thread.start()

    @classmethod
    def running(cls) -> bool:
        return cls._thread is not None and cls._thread.is_alive()


def bind_reader_thread(thread: QThread, widget_state, on_ident=None) -> None:
    """Tie a history-reading worker thread's read connection to the thread's own lifetime.

    ``finished`` is emitted ON the worker thread just before it exits; with a DirectConnection the
    slot runs there too, so the connection is closed by the thread that used it - never from the UI
    thread while it might be mid-query (2.2.0-beta.1 lifecycle review). ``on_ident`` receives the
    thread's ``threading.get_ident()`` (from ``started``, also on that thread) so a caller can target
    ``WidgetState.interrupt_reads`` at it."""
    direct = Qt.ConnectionType.DirectConnection
    if on_ident is not None:
        # Hold the owner WEAKLY: a detached thread (stop_reader_thread) can outlive the window, and a
        # lambda closing over a bound method would keep the whole tab / host alive with it (M7).
        import weakref
        ref = weakref.WeakMethod(on_ident) if hasattr(on_ident, "__self__") else (lambda: on_ident)

        def _started() -> None:
            fn = ref()
            if fn is not None:
                fn(threading.get_ident())
        thread.started.connect(_started, direct)
    release = getattr(widget_state, "release_read_conn", None)
    if release is not None:
        thread.finished.connect(release, direct)


def stop_reader_thread(thread: QThread, worker, widget_state, thread_ident: Optional[int],
                       logger: logging.Logger) -> bool:
    """Quit + join a history-reading worker thread, bounded. True when it stopped.

    First the thread gets GRAPH_THREAD_QUIT_WAIT_MS to finish its current request; then the SQLite
    statement it is running is interrupted (thread-safe) and it gets GRAPH_THREAD_STOP_WAIT_MS more.
    If it is STILL running, it is detached: kept referenced so nothing destroys a running QThread (Qt
    aborts the process), and monitor.py exits hard at quit while a detached thread runs. The caller
    must then not deleteLater() it; it frees itself when it finally finishes."""
    from netspeedtray import constants
    t = constants.timeouts
    thread.quit()
    if thread.wait(int(t.GRAPH_THREAD_QUIT_WAIT_MS)):
        return True
    interrupt = getattr(widget_state, "interrupt_reads", None)
    if interrupt is not None and thread_ident is not None:
        interrupt(thread_id=thread_ident)
    if thread.wait(int(t.GRAPH_THREAD_STOP_WAIT_MS)):
        return True
    logger.warning("Graph worker thread still busy %d ms after close; detaching it instead of "
                   "blocking the UI.", int(t.GRAPH_THREAD_QUIT_WAIT_MS + t.GRAPH_THREAD_STOP_WAIT_MS))
    from netspeedtray.core.database import detach_running_worker
    try:
        thread._nst_worker = worker            # the worker must outlive its running slot too
    except Exception:
        pass
    try:
        if worker is not None:
            thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
    except Exception:
        pass
    detach_running_worker(thread)
    return False


# --- Minimal stand-ins for the host surface GraphCoordinator pokes at -------------------------
# The Monitor surfaces status/stats in its own tab header and disables graph zoom, so these are
# inert. They exist only so coordinator.py can stay unchanged.

class _BtnShim:
    def show(self) -> None: ...
    def hide(self) -> None: ...


class _UiShim:
    """Stands in for GraphWindowUI: the coordinator calls a few status/overlay methods on .ui."""
    def __init__(self) -> None:
        self.reset_zoom_btn = _BtnShim()

    def set_status(self, *_a, **_k) -> None: ...
    def show_zoom_hint(self, *_a, **_k) -> None: ...
    def reposition_overlay_elements(self, *_a, **_k) -> None: ...


class _InteractionShim:
    """Stands in for GraphInteractionHandler. Zoom/tooltips are off in the Monitor graph (for now)."""
    def clear_selection(self) -> None: ...


class _ConfigHandlerShim:
    """Persists the coordinator's config updates (e.g. the chosen timeline period)."""
    def __init__(self, host: "GraphHost") -> None:
        self._host = host

    def queue_config_update(self, updates: Dict[str, Any]) -> None:
        if "history_period_slider_value" in updates:
            updates = {**updates, "history_period_chosen": True}   # a deliberate pick (M2)
        try:
            mw = self._host._main_widget
            mw.config.update(updates)
            mw.config_manager.save(mw.config)
        except Exception:
            pass



def hardware_history_off_reasons(config: Dict[str, Any]) -> Dict[str, Optional[str]]:
    """Per hardware graph role: None when its history is recorded (controller.hardware_persist_allowed,
    the writer's own rule), "monitor" when its CPU/GPU monitoring is off (2.2 default; fix it in
    Settings > Hardware), "record" when monitoring is on but Record hardware history is off
    (Settings > Advanced). RAM is a role of its own: since 2.2.1 it is recorded on its own switch,
    so a RAM-only setup's graph is "collecting", not "history is off"."""
    from netspeedtray.core.controller import hardware_persist_allowed
    out: Dict[str, Optional[str]] = {}
    for role, switch in (("cpu", "monitor_cpu_enabled"), ("gpu", "monitor_gpu_enabled"),
                         ("ram", "monitor_ram_enabled")):
        if hardware_persist_allowed(role, config):
            out[role] = None
        elif not config.get(switch, False):
            out[role] = "monitor"
        else:
            out[role] = "record"
    return out

class HistoryOffNotice(QObject):
    """The Hardware chart's "history is off" note as a real NoticeLink over the canvas (2.2.2 D4).

    It used to be text drawn into the chart ("Turn on CPU or GPU monitoring in Settings → Hardware");
    now the renderer only reports WHICH note applies - GraphRenderer.history_off_notice, a
    (reason, role) pair - and this puts a notice with a "Turn on in Settings" button centred on the
    canvas, landing on the switch that fills THIS view:
      - ("monitor", None): the combined views - CPU, GPU and RAM monitoring (Hardware page);
      - ("monitor", "cpu" / "gpu"): the toggle layout's single-stat view - that one switch;
      - ("record", any): Advanced > Record hardware history.
    Qt-only (no matplotlib)."""

    _MONITOR_TEXT = {
        # Named after the Hardware page's switches ("Show CPU usage", 2.2.2 D7).
        None: ("HW_HISTORY_MONITOR_OFF_NOTICE", "CPU, GPU and RAM usage are off."),
        "cpu": ("HW_HISTORY_CPU_OFF_NOTICE", "CPU usage is off."),
        "gpu": ("HW_HISTORY_GPU_OFF_NOTICE", "GPU usage is off."),
    }
    _MONITOR_ANCHOR = {None: "hardware_monitoring", "cpu": "monitor_cpu_enabled", "gpu": "monitor_gpu_enabled"}
    _RECORD_TEXT = ("HW_HISTORY_RECORD_OFF_NOTICE", "Record hardware history is off.")

    def __init__(self, i18n, open_settings, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._i18n = i18n
        self._open_settings = open_settings   # (page, anchor_key) -> None; the widget's router
        self._widget = None
        self._canvas: Optional[QWidget] = None
        self._kind: Optional[Tuple[str, Optional[str]]] = None
        self._area = None   # () -> (left, top, right, bottom) canvas fractions: the plot area

    @classmethod
    def normalize(cls, notice) -> Optional[Tuple[str, Optional[str]]]:
        """``history_off_notice`` as (reason, role), or None when there is no note to show."""
        if isinstance(notice, str):
            notice = (notice, None)
        if not isinstance(notice, tuple) or len(notice) != 2:
            return None
        reason, role = notice
        if reason == "record":
            return reason, role
        if reason == "monitor":
            return reason, role if role in cls._MONITOR_TEXT else None
        return None

    @classmethod
    def target(cls, kind) -> Optional[Tuple[str, str]]:
        """(page, anchor_key) the note's button opens Settings at."""
        kind = cls.normalize(kind)
        if kind is None:
            return None
        if kind[0] == "record":
            return "advanced", "record_hardware_history"
        return "hardware", cls._MONITOR_ANCHOR[kind[1]]

    @property
    def kind(self) -> Optional[Tuple[str, Optional[str]]]:
        return self._kind

    @property
    def widget(self):
        return self._widget

    @staticmethod
    def _alive(obj) -> bool:
        from PyQt6 import sip
        return obj is not None and not sip.isdeleted(obj)

    def reset(self) -> None:
        """Drop the note's widget (built in the old theme); the next render's sync builds it anew."""
        if self._alive(self._widget):
            self._widget.hide()
            self._widget.deleteLater()
        self._widget = None
        self._kind = None
        self._detach()

    def _detach(self) -> None:
        if self._alive(self._canvas):
            self._canvas.removeEventFilter(self)
        self._canvas = None

    def sync(self, canvas: Optional[QWidget], notice, area=None) -> None:
        """Show the note for ``notice`` over ``canvas``, or hide it (None). The text and the action are
        re-applied only when the note changes - this runs after every render, live updates included.
        ``area`` (GraphRenderer.plot_area_fraction) is where it is centred: the plot, not the canvas
        with its axis margins."""
        self._area = area
        kind = self.normalize(notice)
        if kind is None or not self._alive(canvas):
            self._kind = None
            if self._alive(self._widget):
                self._widget.hide()
            self._detach()
            return
        from netspeedtray.utils.components import NoticeLink
        from netspeedtray.constants.styles import styles as tokens
        created = not self._alive(self._widget)
        if created:
            self._widget = NoticeLink("", "", None, stacked=True, centered=True,
                                      font_token=tokens.TYPE_BODY, surface=_graph_surface, parent=canvas)
            self._canvas = None
        moved = self._canvas is not canvas
        if moved:
            self._detach()
            if self._widget.parentWidget() is not canvas:
                self._widget.setParent(canvas)
            canvas.installEventFilter(self)
            self._canvas = canvas
            # A child created now would sit at the END of the window's Tab chain; put the button right
            # after the chart, where it is on screen.
            self._order_after(canvas)
        if created or moved or kind != self._kind:
            self._apply(kind)
        self._kind = kind
        if self._widget.isHidden():
            self._place()
            self._widget.show()
            self._widget.raise_()

    def _order_after(self, canvas: QWidget) -> None:
        """Tab order: the button right after the chart - after the canvas when it takes focus, else
        after the last Tab stop before it (the embedded matplotlib canvas takes none, and Qt ignores
        setTabOrder from a widget that isn't a Tab stop)."""
        button = self._widget.button()
        tab = Qt.FocusPolicy.TabFocus.value
        anchor = canvas
        while anchor is not None and not (anchor.focusPolicy().value & tab):
            anchor = anchor.previousInFocusChain()   # the chain is a ring: it comes back round
            if anchor is canvas or anchor is button:
                return   # no Tab stop before the chart: the natural order is the only one
        if anchor is not None:
            QWidget.setTabOrder(anchor, button)

    def _apply(self, kind) -> None:
        from netspeedtray.utils.helpers import tr
        key, default = self._RECORD_TEXT if kind[0] == "record" else self._MONITOR_TEXT[kind[1]]
        self._widget.set_text(tr(self._i18n, key, default))
        self._widget.set_action_text(tr(self._i18n, "NOTICE_TURN_ON_IN_SETTINGS", "Turn on in Settings"))
        page, anchor = self.target(kind)
        router = self._open_settings
        self._widget.set_on_click(lambda: router(page, anchor) if router is not None else None)
        self._place()

    def _place(self) -> None:
        w, canvas = self._widget, self._canvas
        if not (self._alive(w) and self._alive(canvas)):
            return
        from netspeedtray.constants.styles import styles as tokens
        cw, ch = canvas.width(), canvas.height()
        left, top, right, bottom = 0, 0, cw, ch
        try:
            frac = self._area() if callable(self._area) else None
        except Exception:
            frac = None
        if frac:
            left, top, right, bottom = (round(frac[0] * cw), round(frac[1] * ch),
                                        round(frac[2] * cw), round(frac[3] * ch))
        width = max(tokens.NOTICE_OVERLAY_MIN_WIDTH,
                    min(right - left - 2 * tokens.SPACE_L, tokens.NOTICE_OVERLAY_MAX_WIDTH))
        w.setFixedWidth(width)
        height = w.heightForWidth(width) if w.hasHeightForWidth() else -1
        if height <= 0:
            height = w.sizeHint().height()
        w.setFixedSize(width, height)
        cx, cy = (left + right) // 2, (top + bottom) // 2
        w.move(max(0, cx - width // 2), max(0, cy - height // 2))

    def eventFilter(self, obj, event) -> bool:
        if obj is self._canvas and event.type() == QEvent.Type.Resize and self._kind is not None:
            self._place()
        return False


def _graph_surface() -> str:
    """The chart background the history-off notice sits on (contrast is measured against it)."""
    from netspeedtray.constants.styles import styles as tokens
    c = su.monitor_colors()
    if c["high_contrast"]:
        return c["card_bg"]   # the renderer's contrast-theme surface (renderer.apply_theme)
    return tokens.GRAPH_BG_DARK if su.is_dark_mode() else tokens.GRAPH_BG_LIGHT


class GraphHost(QObject):
    """One shared, lazily-loaded graph engine + canvas for the Monitor's chart tabs."""

    # MUST stay pyqtSignal(object), NOT pyqtSignal(DataRequest): importing DataRequest at class
    # scope would run views.graph.__init__ (which eagerly imports GraphWindow -> matplotlib) and
    # break the lazy firewall. Every graph import in this module is method-scoped for the same reason.
    request_data_processing = pyqtSignal(object)

    #: machine-wide totals for the active period, emitted after a network render: (up_bytes,
    #: down_bytes, period_key, reconstructed). The Network header band subscribes to show period
    #: totals; ``reconstructed`` (D5) = part of them was estimated from speeds saved before 2.2.
    network_totals_ready = pyqtSignal(float, float, str, bool)

    #: live updates were turned on/off. Both tab headers' Live/Pause pills bind to this so the shared
    #: engine's one canonical state stays in sync no matter which tab toggled it.
    live_changed = pyqtSignal(bool)

    def __init__(self, main_widget, config: Dict[str, Any], i18n,
                 session_start_time: Optional[datetime] = None, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._main_widget = main_widget
        self.config = config
        self.i18n = i18n
        self.session_start_time = session_start_time or datetime.now()
        self.logger = logging.getLogger("NetSpeedTray.GraphHost")
        self._loaded = False
        self._is_closing = False

        # --- the exact state surface GraphCoordinator reads/writes on its host ---
        self._is_live_update_enabled = True   # pause is transient view state - always open live (M11)
        self._history_period_value = int(config.get("history_period_slider_value", 2))
        self._current_request_id = 0
        self._last_processed_id = -1
        self._active_request_id: Optional[int] = None
        self._refresh_pending = False
        self._totals_reconstructed: Dict[int, bool] = {}   # sequence_id -> D5 flag (worker provenance)
        self._graph_coverage: Dict[int, Dict[str, Any]] = {}   # sequence_id -> resolution + measured spans
        self.interface_filter = None          # None / "all" -> every interface
        self._show_loading_status = bool(config.get("show_loading", False))
        self._current_stat = "network"        # set per active tab via attach_to()
        self._accept_from_seq = 0             # drop in-flight results from a previous stat (cross-tab)
        self._cached_boot_time = None         # fetched once for the uptime range (mirrors GraphWindow)
        self._cached_earliest_db = None
        self._earliest_db_fetched = False

        # shims the coordinator drives (matplotlib-free)
        self.ui = _UiShim()
        self.interaction = _InteractionShim()
        self.config_handler = _ConfigHandlerShim(self)

        # The first attach_to() of a session waits here while the engine is imported (see _EngineImport).
        self._pending_slot = None             # the plot-slot layout to mount the canvas in
        self._realtime_wanted = False         # start_realtime() was asked for meanwhile
        self._import_started = False
        self._import_timer = QTimer(self)
        self._import_timer.timeout.connect(self._check_import)

        # built on first ensure_loaded()
        self.renderer = None
        self.worker = None
        self.coordinator = None
        self._hover = None
        self._thread: Optional[QThread] = None
        self._thread_ident: Optional[int] = None   # the worker thread's get_ident(), set as it starts
        self._canvas_container: Optional[QWidget] = None
        self._history_notice: Optional[HistoryOffNotice] = None   # D4, built with the renderer

    # ------------------------------------------------------------------ lazy load

    def ensure_loaded(self) -> None:
        """THE lazy-import point: matplotlib + the graph engine enter here, once per session."""
        if self._loaded:
            return
        from netspeedtray.views.graph.renderer import GraphRenderer
        from netspeedtray.views.graph.worker import GraphDataWorker
        from netspeedtray.views.graph.coordinator import GraphCoordinator
        _EngineImport.mark_ready()

        # The renderer builds the canvas inside a container; we reparent renderer.canvas per tab.
        self._canvas_container = QWidget()
        _cl = QVBoxLayout(self._canvas_container)
        _cl.setContentsMargins(0, 0, 0, 0)
        self.renderer = GraphRenderer(self._canvas_container, self.i18n, self.logger)
        # Theme from the OS apps theme (su.is_dark_mode), NOT config['dark_mode'] - every other Monitor
        # surface themes that way, and config['dark_mode'] is never synced to the OS (it stays at its
        # default), so reading it rendered a dark graph inside a light Monitor on a light-mode PC.
        self.renderer.apply_theme(su.is_dark_mode())
        # "Hardware history is off" is a notice with a Settings button over the canvas, not chart text.
        self._history_notice = HistoryOffNotice(self.i18n, self._route_settings, parent=self)

        # Worker on its own QThread.
        self._thread = QThread()
        self.worker = GraphDataWorker(self._main_widget.widget_state)
        self.worker.moveToThread(self._thread)
        self.worker.totals_provenance.connect(self._on_totals_provenance)
        self.worker.graph_coverage.connect(self._on_graph_coverage)
        self.worker.data_ready.connect(self._on_data_ready)
        # A bound method, never a lambda capturing self: PyQt keeps a lambda slot alive with the
        # worker, and through it this host + its coordinator - one leaked pair per Monitor open (M7).
        self.worker.error.connect(self._on_worker_error)
        self.request_data_processing.connect(self.worker.process_data)
        # The worker's read connection is opened, and closed, on its own thread.
        bind_reader_thread(self._thread, self._main_widget.widget_state, self._set_thread_ident)
        self._thread.start()

        # Coordinator drives THIS object as its host (unchanged coordinator.py).
        self.coordinator = GraphCoordinator(self)

        # Lightweight, stat-agnostic hover readout (the one real thing the old graph window had that the
        # Monitor lacked). Reads the live plotted lines, so it works for both the network and hardware
        # graphs and survives a re-render without managing any matplotlib artists.
        from netspeedtray.views.monitor.graph_hover import GraphHoverTooltip
        self._hover = GraphHoverTooltip(self)
        self._hover.attach()

        self._loaded = True

    def _must_wait(self) -> bool:
        """The engine is not imported yet: using it now would freeze the window for the import."""
        return not self._loaded and not _EngineImport.ready()

    def _check_import(self) -> None:
        """Start the background import, then mount the chart in the waiting tab once it ended."""
        if not self._import_started:
            self._import_started = True
            _EngineImport.start()
            self._import_timer.start(_IMPORT_POLL_MS)
            return
        if _EngineImport.running():
            return
        self._import_timer.stop()
        slot, self._pending_slot = self._pending_slot, None
        if self._is_closing or slot is None:
            return
        try:
            self._mount(slot, self._current_stat)
            if self._realtime_wanted:
                self.start_realtime()
        except Exception as e:
            self.logger.error("The graph could not be shown: %s", e, exc_info=True)

    def _route_settings(self, page, anchor_key=None) -> None:
        """The widget's settings router (NetworkSpeedWidget.open_settings)."""
        router = getattr(self._main_widget, "open_settings", None)
        if callable(router):
            router(page, anchor_key)

    def _sync_history_notice(self) -> None:
        """Show / hide the history-off notice after a render (none on the network graph)."""
        notice = self._history_notice
        if notice is None or self.renderer is None:
            return
        kind = None if self._current_stat == "network" else getattr(self.renderer, "history_off_notice", None)
        notice.sync(getattr(self.renderer, "canvas", None), kind,
                    area=getattr(self.renderer, "plot_area_fraction", None))

    def _set_thread_ident(self, ident: int) -> None:
        self._thread_ident = ident   # runs on the worker thread (started, DirectConnection)

    def _on_worker_error(self, msg: str) -> None:
        self.logger.debug("graph worker error: %s", msg)
        self._finish_request()

    # ------------------------------------------------------------------ theme

    def retheme(self) -> None:
        """A live Windows theme change: the chart, its history-off note and the hardware line hues
        (_hw_styles reads the theme per render) in the current theme. The engine itself - worker
        thread, period, interface filter, Live/Paused - is kept."""
        if not self._loaded or self.renderer is None or self._is_closing:
            return
        self.renderer.apply_theme(su.is_dark_mode())
        if self._history_notice is not None:
            self._history_notice.reset()
        if self._hover is not None:
            self._hover.restyle()
        canvas = getattr(self.renderer, "canvas", None)
        if canvas is not None and canvas.parentWidget() is not self._canvas_container:
            self.update_graph(show_loading=False)   # parked (no chart tab shown): the next attach renders

    def park_canvas(self) -> None:
        """Move the shared canvas out of the tab that holds it (back into its own hidden container),
        so a tab can be retired without taking the canvas down with it."""
        self._pending_slot = None   # the retired tab's; the rebuilt tab attaches again when shown
        canvas = getattr(self.renderer, "canvas", None) if self.renderer is not None else None
        if canvas is not None and self._canvas_container is not None:
            canvas.setParent(self._canvas_container)

    # ------------------------------------------------------------------ canvas hosting

    def attach_to(self, plot_slot_layout, stat_type: str) -> None:
        """Reparent the single canvas into ``plot_slot_layout`` and refresh for ``stat_type``. The
        first time in a session the engine is imported in the background first, so the tab shows at
        once and the chart follows."""
        if self._is_closing:
            return
        if self._must_wait():
            self._current_stat = stat_type
            self._pending_slot = plot_slot_layout
            if not self._import_timer.isActive():
                self._import_started = False
                self._import_timer.start(_IMPORT_DELAY_MS)
            return
        self._mount(plot_slot_layout, stat_type)

    def _mount(self, plot_slot_layout, stat_type: str) -> None:
        self._pending_slot = None   # a tab that was waiting for the import must not take it back
        self.ensure_loaded()
        self._current_stat = stat_type
        canvas = self.renderer.canvas
        canvas.setParent(None)
        plot_slot_layout.addWidget(canvas)
        canvas.show()
        if stat_type == "network" and self._history_notice is not None:
            self._history_notice.sync(canvas, None)   # never a hardware note over the network graph
        # Anchor the dedup floor: ignore any in-flight result requested before this (maybe-different)
        # stat, so an old single-stat reply can't paint the newly-activated tab.
        self._accept_from_seq = self._current_request_id + 1
        self.update_graph(show_loading=True)

    def set_stat(self, stat_type: str) -> None:
        """Switch the active stat on the already-mounted canvas (no reparent) - used by the Hardware
        tab's graph-mode / CPU-GPU toggle. Race-safe: raises the dedup floor like set_period so an
        in-flight reply for the previous stat can't paint the new one."""
        if self._is_closing or stat_type == self._current_stat:
            return
        if self._must_wait():
            self._current_stat = stat_type   # drawn when the chart is mounted
            return
        self.ensure_loaded()
        self._current_stat = stat_type
        self._accept_from_seq = self._current_request_id + 1
        self.update_graph(show_loading=True)

    def start_realtime(self) -> None:
        self._realtime_wanted = True
        if self._must_wait():
            return
        self.ensure_loaded()
        try:
            self.coordinator.start_realtime()   # itself a no-op while _is_live_update_enabled is False
        except Exception as e:
            self.logger.debug("start_realtime failed: %s", e)

    def stop_realtime(self) -> None:
        self._realtime_wanted = False
        try:
            if self.coordinator is not None:
                self.coordinator.stop_realtime()
        except Exception:
            pass

    # ------------------------------------------------------------------ live/pause
    @property
    def is_live(self) -> bool:
        """Whether the graph auto-refreshes as new samples land (the canonical, tab-shared state)."""
        return bool(self._is_live_update_enabled)

    def set_live(self, enabled: bool) -> None:
        """Freeze (False) or resume (True) realtime updates. Starts/stops the coordinator's timer and -
        on resume - refreshes once so the frozen view catches up immediately. No-op (and silent) if
        already in the requested state. Emits ``live_changed`` so every Live/Pause pill across the tabs
        reflects the new state.

        Pause is TRANSIENT per-session view state (NOT persisted): a "pause to inspect, then close" must
        not reopen the Monitor frozen on a stale graph next session - every open starts live."""
        enabled = bool(enabled)
        if enabled == self._is_live_update_enabled or self._is_closing:
            return
        self._is_live_update_enabled = enabled
        if enabled:
            self.start_realtime()
            self.update_graph(show_loading=False)   # jump to "now" instead of waiting a tick
        else:
            self.stop_realtime()
        self.live_changed.emit(enabled)

    def set_period(self, period_value: int) -> None:
        """Change the timeline window (driven by the Network header's period control). Routes
        through coordinator.handle_timeline_change, which persists config, debounces rapid clicks,
        resets the renderer's sticky y-limits, and clears stale visuals - so switching periods on
        the shared canvas behaves exactly like the standalone graph window."""
        if self._is_closing:
            return
        if self._must_wait():
            self._history_period_value = int(period_value)
            self.config_handler.queue_config_update(
                {"history_period_slider_value": self._history_period_value})
            return
        self.ensure_loaded()
        self._history_period_value = int(period_value)
        # Raise the dedup floor SYNCHRONOUSLY: handle_timeline_change only debounces (it doesn't issue
        # a request now), so an already-in-flight previous-period reply is still the newest sequence_id
        # and would otherwise pass the guards in _on_data_ready and paint/emit stale totals under the
        # new period. Anything requested before this change is now dropped.
        self._accept_from_seq = self._current_request_id + 1
        from netspeedtray.views.graph.logic import GraphLogic
        period_key = GraphLogic.get_period_key(self._history_period_value)
        try:
            self.coordinator.handle_timeline_change(period_key)
        except Exception as e:
            self.logger.debug("set_period via coordinator failed (%s); direct refresh", e)
            self.config_handler.queue_config_update(
                {"history_period_slider_value": self._history_period_value})
            self.update_graph(show_loading=False)

    # ------------------------------------------------------------------ host surface: refresh

    def update_realtime(self) -> None:
        """Skip a timer tick while its previous read is still in flight."""
        if self._is_live_update_enabled and self._active_request_id is None:
            self.update_graph(show_loading=False)

    def sync_period_from_config(self) -> None:
        """Adopt the period chosen on ANOTHER tab (the Overview writes config, not the host) before a
        chart tab shows (M1: picking Week on the Overview left Network/Hardware on 24 h). Only once
        a period was ever chosen: a fresh install keeps each tab's own opening view."""
        if self._is_closing or not self.config.get("history_period_chosen", False):
            return
        try:
            value = int(self.config.get("history_period_slider_value", self._history_period_value))
        except (TypeError, ValueError):
            return
        if value == self._history_period_value:
            return
        self._history_period_value = value
        self._accept_from_seq = self._current_request_id + 1   # an older-period reply must not paint
        try:
            if self.renderer is not None:
                self.renderer.reset_ylim()   # sticky y-limits belong to the old period
        except Exception:
            pass

    def update_graph(self, show_loading: bool = True) -> None:
        """Build a DataRequest for the active stat_type + dispatch to the worker thread."""
        if self._is_closing or not self._loaded:
            return
        if self._active_request_id is not None:
            # A user change beats a timer tick. Retain one refresh of the latest view, not
            # a queue of queries for tabs, periods, or interfaces the user already left.
            self._refresh_pending = True
            return
        from netspeedtray.views.graph.request import DataRequest
        from netspeedtray.views.graph.logic import GraphLogic
        start, end = self._time_range()
        period_key = GraphLogic.get_period_key(self._history_period_value)
        if self.coordinator is not None:
            self.coordinator.set_realtime_window(period_key, start, end)
        self._current_request_id += 1
        request = DataRequest(
            start_time=start,
            end_time=end,
            interface_name=None if self.interface_filter in (None, "all") else self.interface_filter,
            is_session_view=(period_key == "TIMELINE_SESSION"),
            sequence_id=self._current_request_id,
            stat_type=self._current_stat,
        )
        self._active_request_id = request.sequence_id
        self.request_data_processing.emit(request)

    def _finish_request(self) -> None:
        self._active_request_id = None
        if self._refresh_pending:
            self._refresh_pending = False
            self.update_graph(show_loading=False)

    def update_graph_range(self, start, end) -> None:
        # Zoom is disabled in the Monitor graph for now; a range request just refreshes the view.
        self.update_graph(show_loading=False)

    def set_interface_filter(self, name: Optional[str]) -> None:
        """Scope the network graph + its totals to one NIC ('all'/None = every interface). Raises the
        dedup floor so an in-flight all-interface reply can't paint the newly-filtered view."""
        if self._is_closing:
            return
        if self._must_wait():
            self.interface_filter = None if name in (None, "all") else name
            return
        self.ensure_loaded()
        self.interface_filter = None if name in (None, "all") else name
        self._accept_from_seq = self._current_request_id + 1
        self.update_graph(show_loading=False)

    def _hw_styles(self) -> Dict[str, Any]:
        """Vendor-aware (color, linestyle) per role for the combined CPU+GPU graph; Monitor-settings
        color overrides (when set) win over the auto vendor default."""
        from netspeedtray.utils import hardware_vendors as hv
        cpu_c = self.config.get("monitor_cpu_graph_color") or None
        gpu_c = self.config.get("monitor_gpu_graph_color") or None
        is_dark = su.is_dark_mode()   # OS apps theme (matches apply_theme + the rest of the Monitor)
        ram_c = self.config.get("monitor_ram_graph_color") or ("#4CAF50" if is_dark else "#388E3C")
        return {"cpu": hv.graph_line_style("cpu", cpu_c, is_dark),
                "gpu": hv.graph_line_style("gpu", gpu_c, is_dark),
                "ram": (ram_c, "-"),   # RAM% as a green solid line (matches the Overview RAM tile)
                "legend": bool(self.config.get("monitor_graph_legend", True)),
                "smoothing": bool(self.config.get("monitor_graph_smoothing", False)),
                "fixed_axis": bool(self.config.get("monitor_graph_fixed_axis", True)),
                # Why each role's history isn't being recorded (None = it is), so an empty ranged view
                # that will never fill says so instead of "Collecting data" forever.
                "history_off": hardware_history_off_reasons(self.config),
                # The first stored record, so an empty range can say why it is empty (renderer).
                "earliest": self._earliest_record()}

    def _net_styles(self, sequence_id: Optional[int] = None) -> Dict[str, Any]:
        """The network graph's styles: what ``_hw_styles`` carries (the renderer reads "earliest" from
        it for the empty state) plus the user's speed unit (S2: the y axes follow unit_type like the
        widget does) and the worker's coverage for reply ``sequence_id`` (S3: the stored resolution,
        which names the statistic; S4: the measured spans, which tell idle from unmeasured time).
        No coverage (the in-memory Session) leaves both None: the renderer then claims nothing."""
        styles = self._hw_styles()
        styles.update({
            "unit_type": self.config.get("unit_type", "bits_decimal"),
            "force_mega": self.config.get("speed_display_mode") == "always_mbps",
            "resolution": None,
            "measured": None,
        })
        if sequence_id is not None:
            styles.update(self._graph_coverage.pop(int(sequence_id), None) or {})
        return styles

    def _earliest_record(self):
        """The first stored record (cached). Re-read only while there is none yet - a fresh install's
        first rows arrive while the Monitor is open - so this is one UI-thread read in steady state."""
        if self._cached_earliest_db is None:
            try:
                self._cached_earliest_db = self._main_widget.widget_state.get_earliest_data_timestamp()
            except Exception:
                self._cached_earliest_db = None
        return self._cached_earliest_db

    def _time_range(self):
        from netspeedtray.views.graph.logic import GraphLogic
        period_key = GraphLogic.get_period_key(self._history_period_value)
        # Fetch boot/earliest ONCE for the uptime range. These are UI-thread DB calls and _time_range
        # runs on every refresh + realtime tick - GraphWindow caches them the same way (and the cache
        # is naturally fresh each session, since GraphHost is recreated per Monitor window).
        # ALL needs the earliest row too, not just SYSTEM UPTIME. Without it, get_start_time() falls
        # back to `now - 10 years`, so "All" drew an axis from ~2016 with every real sample crushed
        # into a sliver at the right edge - the one period whose whole job is to show everything was
        # the one that showed nothing. The Overview tab already asked for both; this path had drifted.
        if period_key in ("TIMELINE_SYSTEM_UPTIME", "TIMELINE_ALL") and not self._earliest_db_fetched:
            # Latch on the ATTEMPT, not on the result: an empty database legitimately returns None,
            # and this runs on every refresh and realtime tick - retrying would be a UI-thread DB
            # call per tick, forever.
            self._earliest_db_fetched = True
            try:
                self._cached_earliest_db = self._main_widget.widget_state.get_earliest_data_timestamp()
            except Exception:
                self._cached_earliest_db = None
        # The boot time is fetched on its own (psutil, no DB). It used to ride the earliest-row latch,
        # so "All" first and then "Since boot" never fetched it and drew the whole history (M4).
        if period_key == "TIMELINE_SYSTEM_UPTIME" and self._cached_boot_time is None:
            try:
                self._cached_boot_time = GraphLogic.get_boot_time()
            except Exception:
                self._cached_boot_time = None
        return GraphLogic.get_time_range(self._history_period_value, self.session_start_time,
                                         self._cached_boot_time, self._cached_earliest_db)

    def _on_data_ready(self, data, total_up, total_down, sequence_id) -> None:
        """Render-only callback (no overlay stat cards / tooltips - those live in the tab header)."""
        if sequence_id == self._active_request_id:
            self._finish_request()
        # Drop closing, out-of-order, and pre-stat-switch results. _accept_from_seq is the key
        # cross-tab guard: the shared canvas is reparented across tabs, so a reply requested for a
        # previously-active single-stat tab (also a list payload) must not paint the new tab.
        if (self._is_closing
                or sequence_id < self._last_processed_id
                or sequence_id < self._accept_from_seq):
            return
        self._last_processed_id = sequence_id
        try:
            from netspeedtray.views.graph.logic import GraphLogic
            start, end = self._time_range()
            period_key = GraphLogic.get_period_key(self._history_period_value)
            # Race guard: dict payload is for the multi-series stats (overview + hwcombined);
            # single-stat tabs (network/cpu/gpu) want a list.
            dict_stats = ("overview", "hwcombined", "hwseparate")
            if self._current_stat in dict_stats and not isinstance(data, dict):
                return
            if self._current_stat not in dict_stats and isinstance(data, dict):
                return
            styles = (self._net_styles(sequence_id) if self._current_stat == "network"
                      else self._hw_styles())
            self.renderer.render(data, start, end, period_key,
                                 boot_time=self._cached_boot_time, stat_type=self._current_stat,
                                 hw_styles=styles)
            self._sync_history_notice()
            # Surface the worker's period totals to the Network header. For ranged periods these are
            # machine-wide (interface filter None sums every NIC); for SESSION they reflect the active
            # interface mode (auto/selected/...), mirroring the standalone graph's session aggregation.
            if self._current_stat == "network":
                recon = bool(self._totals_reconstructed.pop(sequence_id, False))
                self.network_totals_ready.emit(float(total_up or 0.0), float(total_down or 0.0),
                                               period_key, recon)
        except Exception as e:
            self.logger.error("GraphHost render error: %s", e, exc_info=True)

    def _on_graph_coverage(self, sequence_id: int, coverage) -> None:
        """Keep the worker's coverage for reply ``sequence_id`` until its data_ready arrives (emitted
        first, from the same thread - delivered in order)."""
        store = self._graph_coverage
        if isinstance(coverage, dict):
            store[int(sequence_id)] = {"resolution": coverage.get("resolution"),
                                       "measured": coverage.get("measured")}
        for old in [k for k in store if k < sequence_id - 16]:   # replies that were dropped
            store.pop(old, None)

    def _on_totals_provenance(self, sequence_id: int, reconstructed: bool) -> None:
        """Remember whether the totals of reply ``sequence_id`` are partly estimated (D5) until its
        data_ready arrives (the worker emits this first, from the same thread)."""
        store = self._totals_reconstructed
        store[int(sequence_id)] = bool(reconstructed)
        for old in [k for k in store if k < sequence_id - 16]:   # replies that were dropped
            store.pop(old, None)

    # ------------------------------------------------------------------ teardown

    def teardown(self) -> None:
        """Stop the realtime loop, fully stop the worker thread, then free the figure + canvas.
        Honest caveat: matplotlib's module code stays resident once imported - this frees the heavy
        objects, not the module. (Overview never imports it, so a glance-only session stays at
        baseline.) Idempotent: safe if called more than once or before ensure_loaded()."""
        self._is_closing = True
        self._import_timer.stop()
        self._pending_slot = None
        self.stop_realtime()

        try:
            if getattr(self, "_hover", None) is not None:
                self._hover.detach()
        except Exception:
            pass

        # Stop the coordinator's debounce timer too (latent today - set_period bypasses it - but it
        # would otherwise fire a refresh into a dead thread once a period control is wired).
        try:
            if self.coordinator is not None:
                self.coordinator.update_debounce_timer.stop()
        except Exception:
            pass

        # Disconnect cross-thread signals so no further work is queued and data_ready can't fire
        # into _on_data_ready mid-teardown.
        try:
            if self.worker is not None:
                for sig, slot in ((self.worker.data_ready, self._on_data_ready),
                                  (self.worker.totals_provenance, self._on_totals_provenance),
                                  (self.worker.graph_coverage, self._on_graph_coverage),
                                  (self.worker.error, self._on_worker_error),
                                  (self.request_data_processing, self.worker.process_data)):
                    try:
                        sig.disconnect(slot)
                    except (TypeError, RuntimeError):
                        pass
        except Exception:
            pass

        # A process_data() can be mid-SQLite-query for well over 700 ms on a big DB. Bounded: past the
        # quit wait its query is interrupted, and past that the thread is detached rather than blocking
        # the UI (this wait used to be unbounded). The figure/canvas below are GUI-thread objects the
        # worker never touches (its signals are disconnected above), so freeing them is safe either way.
        stopped = True
        try:
            if self._thread is not None:
                stopped = stop_reader_thread(self._thread, self.worker,
                                             getattr(self._main_widget, "widget_state", None),
                                             getattr(self, "_thread_ident", None), self.logger)
        except Exception:
            pass

        try:
            if self.renderer is not None:
                fig = getattr(self.renderer, "figure", None)
                if fig is not None:
                    import matplotlib.pyplot as plt
                    fig.clear()
                    plt.close(fig)
                canvas = getattr(self.renderer, "canvas", None)
                if canvas is not None:
                    canvas.setParent(None)
                    canvas.deleteLater()
        except Exception:
            pass

        # Release the worker + thread - only once wait() confirmed the thread stopped. A detached one
        # deletes itself on finished (stop_reader_thread).
        try:
            if stopped:
                if self.worker is not None:
                    self.worker.deleteLater()
                if self._thread is not None:
                    self._thread.deleteLater()
        except Exception:
            pass
        self.worker = None
        self._thread = None

        # Drop the heavy references so the figure / Line2D arrays / canvas and the host↔coordinator
        # reference cycle can be reclaimed promptly instead of lingering until a later GC pass - the
        # "Monitor RAM grew and didn't drop on close" symptom. (matplotlib's MODULE stays imported for
        # the session by design; an Overview-only session never loads it. This frees the per-window
        # objects, not the module.)
        self.renderer = None
        self.coordinator = None
        self._hover = None
        self._history_notice = None   # its widget was a child of the canvas, deleted with it
        self._canvas_container = None
