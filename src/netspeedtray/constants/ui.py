"""
General and component-specific UI constants.
"""
from typing import Final, Tuple

class UIConstants:
    """General UI constants for elements like menus."""
    MENU_PADDING_ABOVE: Final[int] = 5
    MENU_PADDING_BELOW: Final[int] = 5
    ESTIMATED_MENU_WIDTH: Final[int] = 150

class ComponentVisualConstants:
    """Constants defining visual dimensions for custom UI components."""
    TOGGLE_TRACK_WIDTH: Final[int] = 40
    TOGGLE_TRACK_HEIGHT: Final[int] = 20
    TOGGLE_THUMB_DIAMETER: Final[int] = 14

class DialogConstants:
    """Constants for dialog sizing and behavior."""
    THROTTLE_INTERVAL_MS: Final[int] = 250
    COLOR_BUTTON_WIDTH: Final[int] = 40
    COLOR_BUTTON_HEIGHT: Final[int] = 18
    GRAPH_COMBO_MIN_WIDTH: Final[int] = 90 # ADDED for graph settings panel
    # Settings > Widget > Preferred monitor (relu616, rc.4 on #373): the closed box is as wide as its
    # longest entry ("Monitor 1: 1920 x 1080, 150% (Hauptbildschirm)") within these bounds - past the
    # cap the card stacks the box under its title and the box elides; the open list is never capped.
    MONITOR_COMBO_MIN_WIDTH: Final[int] = 220
    MONITOR_COMBO_MAX_WIDTH: Final[int] = 420
    # The arrow, the QSS padding and the frame on top of the text width.
    MONITOR_COMBO_CHROME_PX: Final[int] = 48

class SliderConstants:
    """Constants for configuring QSlider widgets."""
    # Values are multiplied by 10 for finer control (e.g., 5.0 -> 50)
    SPEED_THRESHOLD_MIN_HIGH: Final[int] = 1 * 10
    SPEED_THRESHOLD_MAX_HIGH: Final[int] = 10000 * 10
    SPEED_THRESHOLD_MIN_LOW: Final[int] = 0 * 10
    SPEED_THRESHOLD_MAX_LOW: Final[int] = 9999 * 10
    OPACITY_MIN: Final[int] = 10
    OPACITY_MAX: Final[int] = 100

class HistoryConstants:
    """Constants for managing historical data ranges."""
    HISTORY_MINUTES_RANGE: Final[Tuple[int, int]] = (1, 120)

class InterfaceGroupConstants:
    """Constants for the Network Interfaces group in settings."""
    # MAX_VISIBLE_INTERFACES is now correctly in constants/layout.py
    SCROLL_MIN_HEIGHT: Final[int] = 80
    SCROLL_MAX_HEIGHT_EMPTY: Final[int] = 60

class ConnectionHistoryChartConstants:
    """The connection history sheet's chart (2.3 C5, views/monitor/connection_history_sheet.py):
    lanes, then the ping / loss graph, all drawn with QPainter (logical px)."""
    SHEET_MIN_WIDTH: Final[int] = 640
    SHEET_MIN_HEIGHT: Final[int] = 600
    LANE_CAPTION_GAP: Final[int] = 2       # caption text -> its strip
    LANE_HEIGHT: Final[int] = 14           # one lane's strip
    LANE_GAP: Final[int] = 10              # between lanes
    CONNECTED_LINE_PX: Final[int] = 2      # "Connected": a thin neutral line, never green
    MIN_BLOCK_PX: Final[int] = 3           # a 6 s drop in a month is still visible
    HATCH_STEP_PX: Final[int] = 6          # diagonal hatch spacing (not checked / not running)
    GRAPH_HEIGHT: Final[int] = 132
    GRAPH_TOP_GAP: Final[int] = 18
    LOSS_BAND_RATIO: Final[float] = 0.32   # loss bars use the bottom third of the graph
    AXIS_HEIGHT: Final[int] = 20
    LEGEND_GAP: Final[int] = 14
    LEGEND_SWATCH_PX: Final[int] = 12
    SELECTED_OUTLINE_PX: Final[int] = 2
    # Fills on the sheet's dialog surface, (dark, light): the widget mark's calm palette
    # (renderer.CONN_MARK_COLORS) - rose for a measured drop, amber for Windows' verdict - and the two
    # ping lines. High Contrast uses the system colours instead.
    DROP_COLORS: Final[Tuple[str, str]] = ("#F2A0A6", "#B4262A")
    WINDOWS_COLORS: Final[Tuple[str, str]] = ("#E8C36A", "#8A5A00")
    ROUTER_LINE_COLORS: Final[Tuple[str, str]] = ("#9CC9F5", "#1F5F9E")
    INTERNET_LINE_COLORS: Final[Tuple[str, str]] = ("#B9A7F0", "#5B3FB0")
    DROP_BAND_ALPHA: Final[int] = 46       # a drop's shaded band across the graph (0-255)
    HATCH_ALPHA: Final[int] = 110          # the neutral hatch over the secondary text colour


class UIGroup:
    """Container for various UI-related constant groups."""
    def __init__(self) -> None:
        self.general = UIConstants()
        self.visuals = ComponentVisualConstants()
        self.dialogs = DialogConstants()
        self.sliders = SliderConstants()
        self.history = HistoryConstants()
        self.interfaces = InterfaceGroupConstants()
        self.conn_history = ConnectionHistoryChartConstants()
        # Widget sizing & layout constraints
        class WidgetConstraints:
            """Constraints for widget sizing to ensure visibility and usability."""
            # Absolute maximum widget size (prevents off-screen positioning bugs)
            MAX_WIDGET_WIDTH_PX: int = 500
            MAX_WIDGET_HEIGHT_PX: int = 100

            # Minimum widget size (ensures readability)
            MIN_WIDGET_WIDTH_PX: int = 40
            MIN_WIDGET_HEIGHT_PX: int = 16

            # Safety margins for positioning
            SCREEN_EDGE_MARGIN_PX: int = 10

        self.widget = WidgetConstraints()

# Singleton instance for easy access
ui = UIGroup()