"""
Constants defining default margins and spacing for UI layouts.
"""
from typing import Final

class LayoutConstants:
    """Defines default margins and spacing for Qt layouts."""
    # --- General Purpose Spacing ---
    HORIZONTAL_SPACING_SMALL: Final[int] = 5
    HORIZONTAL_SPACING_MEDIUM: Final[int] = 8
    VERTICAL_SPACING: Final[int] = 5
    SPACING: Final[int] = 8
    DEFAULT_PADDING: Final[int] = 4

    # --- General Dialog Layout ---
    MAIN_MARGIN: Final[int] = 16
    MAIN_SPACING: Final[int] = 12
    GROUP_BOX_SPACING: Final[int] = 12
    SIDEBAR_WIDTH: Final[int] = 200
    # The Settings sidebar grows past SIDEBAR_WIDTH to fit its longest translated page name, up to this.
    SIDEBAR_MAX_WIDTH: Final[int] = 260
    # Horizontal breathing room around the Settings card column (Win11 Settings insets its content
    # generously from the sidebar + window edge; the bare 16px read edge-to-edge). The window width
    # formula and the content layout both use this so the cards keep their width as the inset grows.
    SETTINGS_CONTENT_MARGIN: Final[int] = 32
    # A SettingCard keeps its control beside the title only while the title still gets at least this
    # much width (or its whole one-line width, if shorter); below that the control drops under the
    # title - the Win11 Settings narrow-window reflow - so no card ever forces the page to scroll sideways.
    SETTING_CARD_MIN_TITLE_WIDTH: Final[int] = 120
    # The same floor for a card's description (or its whole one-line width, if shorter): a long
    # description never wraps into a thin column beside the control - the control drops under it.
    SETTING_CARD_MIN_DESC_WIDTH: Final[int] = 200

    # --- Interface Page Specific ---
    INTERFACE_SCROLL_MAX_ITEMS: Final[int] = 7
    INTERFACE_SCROLL_MIN_HEIGHT: Final[int] = 80
    
    # --- Monitor Window ---
    # One fixed-height command band sits at the very top of every Monitor tab (directly under the
    # pivot strip). Identical height + top origin on all tabs is what stops the timeline/NIC controls
    # from jumping vertically when the user switches tabs. Tab body content gets this side inset so it
    # lines up under the band's controls.
    MONITOR_HEADER_BAND_HEIGHT: Final[int] = 56
    # The Network header's "From recorded history" note (D5): a wrapped caption beside the totals.
    # It wraps to at most MAX_LINES inside the fixed band; anything longer ends in "…" (tooltip: all).
    MONITOR_HISTORY_NOTE_MIN_WIDTH: Final[int] = 160
    MONITOR_HISTORY_NOTE_MAX_WIDTH: Final[int] = 340
    # Near the Monitor's 660 px minimum the note gives way instead of the controls: it narrows down to
    # this floor (two clamped lines still read as a phrase), and below it hides - its text moves to the
    # totals' tooltips. Holding 160 px there squeezed the timeline and Live pill to "Mu…" / "tempo r"
    # in every locale (rc.2 S7).
    MONITOR_HISTORY_NOTE_COMPACT_MIN_WIDTH: Final[int] = 96
    MONITOR_HISTORY_NOTE_MAX_LINES: Final[int] = 2
    MONITOR_BODY_MARGIN: Final[int] = 16
    # Gap between the right-cluster command-band controls (NIC / timeline / Live). Shared by every tab
    # so the spacing around the Live pill is identical on Network and Hardware.
    MONITOR_CONTROL_SPACING: Final[int] = 10
    # The Network header's interface dropdown: as wide as its name up to MAX, eliding down to MIN when
    # the window is narrow (it used to be pinned at 190 px and slid under the timeline below ~800 px).
    MONITOR_IFACE_BUTTON_MIN_WIDTH: Final[int] = 96
    MONITOR_IFACE_BUTTON_MAX_WIDTH: Final[int] = 240

    # --- Main Widget Specific ---
    WIDGET_DEFAULT_RIGHT_PADDING_PX: Final[int] = 10
    SMALL_TASKBAR_HEIGHT_THRESHOLD: Final[int] = 34
    HORIZONTAL_LAYOUT_SEPARATOR: Final[str] = " | "
    MINI_GRAPH_HORIZONTAL_WIDTH: Final[int] = 40
    # Segment gaps for Side-by-Side mode (Network | CPU/GPU). Kept compact so the network readout sits
    # close to the hardware rather than floating far from it.
    WIDGET_SEGMENT_GAP_AFTER_NETWORK_PX: Final[int] = 10
    WIDGET_SEGMENT_GAP_BETWEEN_HARDWARE_PX: Final[int] = 5
    # A side (LEFT/RIGHT) taskbar is too narrow for the segments in a row, so they stack top-to-bottom
    # with this gap between them instead.
    WIDGET_SEGMENT_GAP_STACKED_PX: Final[int] = 4
    # Minimum gap (logical px) kept between the widget's tray-side edge and the tray boundary /
    # the "^" show-hidden-icons chevron, so the widget never abuts it and steals its clicks (#161 pt1).
    TRAY_EDGE_MIN_GAP_PX: Final[int] = 8
    # Left-anchor pin (Settings > Widget): the widget is anchored to the FIRST shell thing on the
    # LEFT of a top/bottom taskbar - the Widgets/weather button's right edge when one is there,
    # else the bar's left edge - and kept this many logical px off it (so DPI scaling keeps the
    # same visual gap on every display; the PositionManager re-derives the anchor from the CURRENT
    # bar layout on every re-placement). Same rule as TRAY_EDGE_MIN_GAP_PX - never abut a shell
    # button and steal its clicks - but a separate constant, so tuning the tray side does not
    # move this one.
    LEFT_ANCHOR_GAP_PX: Final[int] = 8
    # Minimum gap (logical px) kept between the widget and the Win11 Widgets/weather button when that
    # button sits between the widget's default spot and the tray (a LEFT-aligned bar puts it right
    # beside the tray). The same rule as the tray gap: never abut a shell button and steal its clicks
    # (rc.3 VM 2026-10-29: the default spot covered the button's right half, arrows touching "Windy").
    WIDGETS_BUTTON_MIN_GAP_PX: Final[int] = 8
    # The #24 yield's full-bar fallback (rc.3) holds the widget at the rc.2 tray spot while the app
    # buttons reach the spot left of the Widgets button; it returns only once they are this much MORE
    # than the usual gap clear of it (logical px, so DPI-scaled; half a button slot). Spatial
    # hysteresis: a group end hovering at the threshold must not swing the widget a whole Widgets
    # button left and right on every probe.
    WIDGETS_FALLBACK_RETURN_MARGIN_PX: Final[int] = 22
    # The #24 yield for a PINNED (left-anchored) widget: pixel-jitter hysteresis at the threshold. A
    # widget hidden by a BORDERLINE reading - the app buttons never came more than this far inside the
    # usual gap while it was hidden - shows again only once they are this much MORE than the gap clear
    # (logical px, so DPI-scaled). A Start edge hovering a few px either side of the gap (VM pass 2.3.1
    # bug B: 2 px off a mirror's spot) no longer blinks it. A widget hidden by a clear reach comes
    # back at the usual gap: one app opening moves a centred bar's Start edge half a slot (22 px) and
    # closing it moves it back, so that widget must return at the gap it was showing with (VM pass #3
    # review: the 22 px margin this replaces kept a widget 8-29 px clear hidden after one app came and
    # went - the rc.5 #373 dead zone). Must stay below APP_BUTTON_SLOT_PX / 4 (11): a borderline hide
    # caused by one app is then always >= the gap + this once that app closes.
    PINNED_YIELD_RETURN_JITTER_PX: Final[int] = 6
    # A Win11 SECONDARY side (left/right) taskbar has no TrayNotifyWnd, so before (or without) a UIA
    # probe of its clock, this many logical px at the bar's bottom are kept for it - the vertical twin
    # of DEFAULT_SECONDARY_CLOCK_RESERVE_PX. Probed live (VM, Win11 26300, 100 %, 2026-10-23): the
    # clock button spans 1036..1072 on a 1080 px bar, so 44 = its top; equal to the probe, the widget
    # does not move when the real clock rect lands.
    SECONDARY_SIDE_CLOCK_RESERVE_PX: Final[int] = 44
    # Classic (Win10) taskbar toolbars (#324, find_toolbar_bands_rect): a ReBar band counts as "after
    # the task list" when it starts no more than this many physical px before the task band's end
    # (adjacent bands share the edge; slack for a gripper), and at most this many ReBar children are
    # looked at (a real taskbar has a handful).
    TOOLBAR_BAND_ADJACENCY_TOLERANCE_PX: Final[int] = 2
    TOOLBAR_BAND_SCAN_LIMIT: Final[int] = 32
    # The task band fills the ReBar to its end unless toolbar bands follow it: more than this many
    # physical px between the two ends counts as toolbars even when no band child is visible (a band
    # collapsed to its title and chevron). Less than any band's gripper + title or chevron.
    TOOLBAR_BAND_MIN_GAP_PX: Final[int] = 8
    # That gap is only believed when the ReBar reports more than one band: RB_GETBANDCOUNT
    # (WM_USER + 12; no pointers, so safe across processes), sent with SMTO_ABORTIFHUNG and this
    # timeout. Win11's bar answers 1 (probed on 26200, 2026-11-15); a timeout or failure infers nothing,
    # so a task band shrunk by something else (a third-party tool, an Explorer restart) never reads
    # as toolbars mid-bar.
    REBAR_GETBANDCOUNT_MSG: Final[int] = 0x0400 + 12
    REBAR_BAND_COUNT_TIMEOUT_MS: Final[int] = 200
    # One Win11 taskbar button slot along a horizontal bar, logical px (44 physical px at 96 DPI,
    # scaled with the DPI; owner's probe 2026-10-22). Only an ESTIMATE for the #24 yield's "is the app
    # group near the widget" poll gating - the collision itself always uses UIA's real rects.
    APP_BUTTON_SLOT_PX: Final[int] = 44
    # The #24 yield only trusts a UIA app group that lies inside the taskbar's own window rect (read
    # just before and after the probe), within this many physical px. Right after a live display-scale
    # change Explorer can report the buttons in a stale scale's coordinates for seconds (rc.2 final VM
    # run, 150 -> 100 % with an auto-hide bar: a centred group read as 1007..1873 = 1.5 x its real
    # 671..1249, a 10 s false step-aside); such a rect no longer fits the bar. Real buttons sit well
    # inside it; the slack only absorbs rounding.
    APP_GROUP_BAR_FIT_TOLERANCE_PX: Final[int] = 4

    def __init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validate that all layout constants are valid non-negative numbers or strings."""
        for attr_name in dir(self):
            if not attr_name.startswith('_') and attr_name.isupper():
                value = getattr(self, attr_name)
                if isinstance(value, int) and value < 0:
                    raise ValueError(f"{attr_name} must be a non-negative integer.")
                elif not isinstance(value, (int, str)):
                    raise ValueError(f"{attr_name} must be an integer or a string.")

# Singleton instance for easy access
layout = LayoutConstants()
