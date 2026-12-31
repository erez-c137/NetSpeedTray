"""
Constants for Windows Shell and API interactions.
"""
from typing import Final, Set


class ShellConstants:
    """Constants for identifying special Windows Shell UI elements."""
    # Class names of shell flyouts that can be potential obstructions.
    UI_CLASS_NAMES_TO_CHECK: Final[Set[str]] = {
        "Windows.UI.Core.CoreWindow",
        "ApplicationFrameWindow",
    }
    # Executable names of specific shell processes that ARE obstructions.
    UI_PROCESS_NAMES_TO_HIDE: Final[Set[str]] = {
        "startmenuexperiencehost.exe",
        "searchexperiencehost.exe",
        "shellexperiencehost.exe",
    }
    COMMON_BROWSER_PROCESSES: Final[Set[str]] = {
        "chrome.exe", "firefox.exe", "msedge.exe", "brave.exe", "opera.exe"
    }
    # Remote Desktop Connection's (mstsc.exe) top-level window. Full-screen with "Use all my monitors"
    # it is ONE window spanning every monitor, so the fullscreen test (window == its monitor) misses
    # it and the local widget showed through the remote desktop (#132). A caption-less one covering
    # the taskbar's whole monitor is treated as fullscreen; a windowed session keeps its caption.
    RDP_CLIENT_WINDOW_CLASSES: Final[Set[str]] = {"TscShellContainerClass"}
    # The desktop's own windows. One of them in the foreground (Win+D, Show desktop, a click on the
    # wallpaper) is a deliberate exit from a fullscreen app, so the widget returns without the
    # two-reading confirmation other exits need (#503).
    DESKTOP_WINDOW_CLASSES: Final[Set[str]] = {"Progman", "WorkerW"}
    # How far up a foreground window's owner chain the fullscreen test looks for the fullscreen
    # window it belongs to (#659): a player's on-screen controls are an owned window of the
    # fullscreen video, and Windows keeps the taskbar under the video while they are in front. A
    # bound, so a malformed (cyclic) owner chain can never spin.
    FULLSCREEN_OWNER_CHAIN_MAX_DEPTH: Final[int] = 8
    # How many windows the Z-order cover test (#716) walks upward from a taskbar before it gives up.
    # With the taskbar topmost only the topmost band is above it (a dozen windows); under a
    # fullscreen app Explorer drops it out of that band and ~100-150 sit above it (VM, 26300).
    FULLSCREEN_ZORDER_WALK_LIMIT: Final[int] = 1024
    # The property a window sets to tell the shell it is never a fullscreen ("rude") window - Alt+Tab
    # and Task View do. Explorer keeps the taskbar on top of it, so it never covers the taskbar.
    NON_RUDE_WINDOW_PROP: Final[str] = "NonRudeHWND"
    # A layered (WS_EX_LAYERED) window found by that walk covers the taskbar only when its
    # SetLayeredWindowAttributes alpha is at least this (half opaque) - or it is the cover the gate
    # already judged from the foreground. A color-keyed or per-pixel-alpha (UpdateLayeredWindow) one
    # can't be read and is usually see-through: desktop pets, crosshair and annotation tools, recorder
    # frames. Explorer drops the taskbar's topmost for those too, so Explorer's view is no guide here.
    FULLSCREEN_LAYERED_COVER_MIN_ALPHA: Final[int] = 128
    # Support bundle (#726): a window within this many px of the monitor on every side is listed, so one
    # that just misses fullscreen shows up too. Under a normal taskbar's height, so maximized apps don't.
    FULLSCREEN_NEAR_MISS_PX: Final[int] = 32


    def __init__(self) -> None:
        self.validate()
        
    def validate(self) -> None:
        if not self.UI_CLASS_NAMES_TO_CHECK:
            raise ValueError("UI_CLASS_NAMES_TO_CHECK must not be empty.")
        if not self.UI_PROCESS_NAMES_TO_HIDE:
            raise ValueError("UI_PROCESS_NAMES_TO_HIDE must not be empty.")


class WindowsAPIConstants:
    """Constants for Windows API calls."""
    ABM_GETTASKBARPOS: Final[int] = 0x00000005
    ABM_GETSTATE: Final[int] = 0x00000004
    ABS_AUTOHIDE: Final[int] = 0x00000001
    ABS_ALWAYSONTOP: Final[int] = 0x00000002
    ABE_LEFT: Final[int] = 0
    ABE_TOP: Final[int] = 1
    ABE_RIGHT: Final[int] = 2
    ABE_BOTTOM: Final[int] = 3
    
    def __init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        # Simple check for non-negative integers
        for attr_name in dir(self):
            if attr_name.isupper() and not attr_name.startswith('_'):
                value = getattr(self, attr_name)
                if not isinstance(value, int) or value < 0:
                    raise ValueError(f"{attr_name} must be a non-negative integer.")


class ShellInteractionConstants:
    """Container for Shell and API constants."""
    def __init__(self) -> None:
        self.shell = ShellConstants()
        self.api = WindowsAPIConstants()

# Singleton instance for easy access
shell = ShellInteractionConstants()