
from PyQt6.QtCore import QObject, QTimer, Qt
import logging
from netspeedtray import constants
from netspeedtray.views.graph.logic import GraphLogic

class GraphCoordinator(QObject):
    """
    Coordinates high-level events (Timeline changes, Zooming, Updates) 
    between the UI, Worker, and Renderer.
    """
    
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.logger = logging.getLogger(__name__)
        
        # Debounce timer for graph data updates
        self.update_debounce_timer = QTimer(self)
        self.update_debounce_timer.setSingleShot(True)
        self.update_debounce_timer.setInterval(150)
        self.update_debounce_timer.timeout.connect(self._execute_debounced_update)
        self._pending_show_loading = True
        
        # Real-time periodic update timer
        self.realtime_timer = QTimer(self)
        self.realtime_timer.setInterval(constants.graph.REALTIME_UPDATE_INTERVAL_MS)
        self.realtime_timer.timeout.connect(self.window.update_realtime)
        
        # Internal State
        self.is_custom_zoom_active = False
        self.custom_zoom_start = None
        self.custom_zoom_end = None

    def handle_timeline_change(self, period_key: str):
        """Processes a change in the timeline pills."""
        self.logger.debug(f"Coordinator: Handling timeline change to {period_key}")
        
        # 1. Update window state (mapping key to legacy index for config compatibility)
        period_index = 2 
        for idx, key in constants.data.history_period.PERIOD_MAP.items():
            if key == period_key:
                period_index = idx
                break
        self.window._history_period_value = period_index
        
        # 2. Clear zoom
        self.reset_zoom_state(trigger_update=False)
        
        # 3. Reset Y-axis limits and clear graph (prevents "compressed" appearance)
        if hasattr(self.window, 'renderer') and self.window.renderer:
            self.window.renderer.reset_ylim()
            # Clear old data to prevent stale visuals while new data loads
            self.window.renderer.clear_plot()
        
        # 4. Show loading indicator for non-session views
        if period_key != "TIMELINE_SESSION" and hasattr(self.window, 'ui'):
            self.window.ui.set_status("COLLECTING")
        
        # 5. Queue update
        self._pending_show_loading = (period_key != "TIMELINE_SESSION")
        self.update_debounce_timer.start()
        
        # 4. Notify config handler
        if hasattr(self.window, 'config_handler'):
            self.window.config_handler.queue_config_update({'history_period_slider_value': period_index})

    def reset_zoom_state(self, trigger_update: bool = True):
        """Clears custom zoom and returns to timeline view."""
        self.is_custom_zoom_active = False
        self.custom_zoom_start = None
        self.custom_zoom_end = None
        
        if hasattr(self.window, 'interaction'):
            self.window.interaction.clear_selection()
            
        self.window.ui.reset_zoom_btn.hide()
        
        if trigger_update:
            self.trigger_refresh(show_loading=False)

    def trigger_refresh(self, show_loading: bool = True, use_custom_range: bool = False):
        """authoritative entry point for triggering a graph data refresh."""
        if use_custom_range and self.is_custom_zoom_active:
             self.window.update_graph_range(self.custom_zoom_start, self.custom_zoom_end)
        else:
             self.window.update_graph(show_loading=show_loading)

    def set_realtime_window(self, period_key, start, end) -> None:
        """Refresh coarse history less often than the Session and short live windows."""
        resolution = ("raw" if period_key == "TIMELINE_SESSION" else
                      constants.data.history_period.get_target_resolution(start, end))
        graph = constants.graph
        interval = {
            "raw": graph.REALTIME_UPDATE_INTERVAL_MS,
            "minute": graph.MINUTE_HISTORY_UPDATE_INTERVAL_MS,
        }.get(resolution, graph.LONG_HISTORY_UPDATE_INTERVAL_MS)
        if self.realtime_timer.interval() != interval:
            self.realtime_timer.setInterval(interval)

    def start_realtime(self):
        """Starts periodic updates if enabled."""
        if self.window._is_live_update_enabled:
            self.realtime_timer.start()

    def stop_realtime(self):
        """Stops periodic updates."""
        self.realtime_timer.stop()

    def _execute_debounced_update(self):
        """Callback for the debounce timer."""
        self.trigger_refresh(show_loading=self._pending_show_loading)
