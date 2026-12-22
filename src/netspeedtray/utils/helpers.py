"""
Helper utilities for NetSpeedTray.

This module provides foundational functions for directory management, logging setup,
and data formatting used across the application.
"""

import math
import os
import sys
import logging
from typing import Optional, Tuple, List
from pathlib import Path
from datetime import datetime

# No numpy here: calculate_monotone_cubic_interpolation runs on the widget's paint path, and
# the widget must never load numpy (~9 MB USS, ~40 MB commit, a thread per CPU for OpenBLAS).

from netspeedtray import constants


def line_spacing_px(value) -> int:
    """The ``line_spacing`` config value as the px gap between the two speed rows.

    Anything but a plain int (None, a bool, a string from a hand-edited config) is the default,
    so the renderer that paints the rows and the layout that sizes them always agree.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return constants.config.defaults.DEFAULT_LINE_SPACING


def get_app_asset_path(asset_name: str) -> Path:
    """
    Get the path to an application asset in the assets directory.
    This function is robust for both development and PyInstaller-packaged modes.
    """
    # Check if the application is running in a PyInstaller bundle
    if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
        # In a bundle, assets are located in the _MEIPASS temporary directory
        base_path = Path(sys._MEIPASS)
    else:
        current_path = Path(__file__).resolve()
        project_root = current_path
        while project_root.name != 'src':
            project_root = project_root.parent
            if project_root == project_root.parent: # Reached the filesystem root
                raise FileNotFoundError("Could not find the 'src' directory to determine project root.")
        base_path = project_root.parent # The project root is one level above 'src'

    return base_path / "assets" / asset_name

_app_data_path_cache: Optional[Path] = None


def get_app_data_path() -> Path:
    """
    Retrieve the application data directory path on Windows. Memoized: APPDATA is stable for the life
    of a process and this is called from many constructors, so the mkdir + write-and-delete writability
    probe only runs once instead of on every call.
    """
    global _app_data_path_cache
    if _app_data_path_cache is not None:
        return _app_data_path_cache
    logger: logging.Logger = logging.getLogger(__name__) # Use __name__ for module-specific logger
    appdata: Optional[str] = os.getenv("APPDATA")
    if not appdata:
        appdata = os.path.expanduser("~")
        logger.warning("APPDATA environment variable not set, using home directory: %s", appdata)
    path: Path = Path(appdata) / constants.app.APP_NAME
    try:
        path.mkdir(parents=True, exist_ok=True)
        # Test writability more robustly
        test_file_name = f".nst_write_test_{os.getpid()}" # Unique name to avoid race conditions
        test_file = path / test_file_name
        with open(test_file, 'w') as f:
            f.write("test")
        test_file.unlink()
        logger.debug("App data path ensured and writable: %s", path)
        _app_data_path_cache = path
        return path
    except PermissionError as e:
        logger.error("Permission denied creating/writing to app data directory %s: %s", path, e)
        raise PermissionError(f"Cannot access app data directory: {path}. Please check permissions.") from e
    except OSError as e:
        logger.error("Failed to create or verify app data directory %s: %s", path, e)
        raise OSError(f"Error with app data directory: {path}. Check disk space or path validity.") from e


# An integrated GPU has no dedicated video memory, and the PDH counter dutifully reports 0.0 GB for
# it. Rendering that as "0.0G" spends widget width to tell the user nothing - worse, it reads as a
# measurement rather than an absence. Treat a reading this small as "there is nothing here".
VRAM_READING_FLOOR_GB: float = 0.05


def has_dedicated_vram(used: Optional[float]) -> bool:
    """True when a GPU reports dedicated video memory worth displaying.

    Kept in one place because three call sites need the same answer and had drifted: the Monitor's
    Overview tile already hid itself on an iGPU, while the widget and the Hardware telemetry strip
    both showed a flat "0.0 GB".
    """
    try:
        return used is not None and float(used) >= VRAM_READING_FLOOR_GB
    except (TypeError, ValueError):
        return False


def hardware_slots(config) -> Tuple[bool, bool]:
    """(CPU slot, GPU slot): whether the widget has a CPU-side / GPU-side readout at all.

    RAM shows without CPU monitoring and VRAM without GPU monitoring (2.2.1; this reversed the 2.2
    rule "RAM rides on CPU, VRAM rides on GPU"), so the CPU slot is CPU OR RAM and the GPU slot GPU
    OR VRAM. A slot whose usage monitor is off paints a memory-only row ("RAM 9.2/16.0G", no
    percent). Takes a config dict or a RenderConfig (same key / attribute names)."""
    def on(key: str) -> bool:
        try:
            if isinstance(config, dict):
                return bool(config.get(key, False))
            return bool(getattr(config, key, False))
        except Exception:
            return False
    return (on("monitor_cpu_enabled") or on("monitor_ram_enabled"),
            on("monitor_gpu_enabled") or on("monitor_vram_enabled"))


def hardware_in_hover_card_active(config) -> bool:
    """The "Show hardware in the hover card" switch is on AND there is hardware to move there.

    Any hardware readout counts - CPU, GPU, or RAM / VRAM on their own (hardware_slots). With
    nothing enabled the switch is inert: the widget keeps its Display Mode and the card gets no
    hardware section."""
    try:
        return bool(config.get("hardware_in_hover_card", False)) and any(hardware_slots(config))
    except AttributeError:
        return False


def effective_display_mode(config) -> str:
    """The display mode the taskbar widget actually SIZES and PAINTS with.

    The one place the hover-card switch touches the widget: while it is active
    (``hardware_in_hover_card_active``) every Display Mode collapses to ``network_only`` - the
    clean network readout + mini graph (split graphs included) - and the hardware moves to the
    hover card. The user's ``widget_display_mode`` is left alone on disk, so turning the switch
    off brings their layout back unchanged. RenderConfig (paint, Settings preview), the layout
    manager (sizing) and the Auto-Cycle timer all read the mode through here, so they can't
    disagree."""
    try:
        mode = str(config.get("widget_display_mode", "network_only") or "network_only")
    except AttributeError:
        return "network_only"
    return "network_only" if hardware_in_hover_card_active(config) else mode


def is_portable_install() -> bool:
    """
    True when the app is running as the portable ZIP build.

    The portable ZIP ships a ``portable.marker`` file next to the executable (added at package time -
    see build.bat); the Inno installer build never contains it. A non-frozen (development) run is not
    "portable". Used by the updater to pick the guided folder-copy update flow instead of launching the
    installer, which can't update a portable folder in place (#195).
    """
    import sys
    if not getattr(sys, "frozen", False):
        return False
    try:
        app_dir = os.path.dirname(os.path.abspath(sys.executable))
        return os.path.isfile(os.path.join(app_dir, constants.app.PORTABLE_MARKER_FILENAME))
    except Exception:
        return False


def get_machine_id() -> str:
    """
    A stable per-install identifier for exported stats (so an MSP can tell two machines' CSVs apart).
    A random UUID generated once and cached at %APPDATA%/NetSpeedTray/machine_id - NOT a hardware
    fingerprint (no MAC/serial), so it identifies the install, not the person. Falls back to a
    volatile UUID if the file can't be written (export still works, just not stable across runs).
    """
    import uuid
    logger = logging.getLogger(__name__)
    try:
        path = get_app_data_path() / "machine_id"
        if path.exists():
            mid = path.read_text(encoding="utf-8").strip()
            if mid:
                return mid
        mid = uuid.uuid4().hex
        path.write_text(mid, encoding="utf-8")
        return mid
    except (OSError, PermissionError) as e:
        logger.warning("Could not persist machine_id (%s); using a volatile id this run.", e)
        return uuid.uuid4().hex


def threshold_units_per_mbps(unit_type: str) -> float:
    """How many of the user's mega-position units (Mbps, MB/s, Mibps, MiB/s) make one decimal Mbps.

    The speed thresholds are STORED in decimal Mbps - the unit _speed_band compares in, always - and the
    Settings boxes show them in the user's own unit (rc.2: they used to show the Mbps number under a
    MB/s label, so "5 MB/s" banded at 5 Mbps = 0.625 MB/s). Display = stored * this; stored = shown / this.
    """
    units = constants.network.units
    per_unit_bits = units.MEBI_DIVISOR if str(unit_type).endswith("_binary") else units.MEGA_DIVISOR
    if str(unit_type).startswith("bytes"):
        per_unit_bits *= units.BITS_PER_BYTE
    return units.MEGA_DIVISOR / per_unit_bits


def get_unit_labels_for_type(i18n, unit_type: str, short_labels: bool = False) -> List[str]:
    """
    Returns a list of translated unit labels [base, kilo, mega, giga] for the given unit type.
    """
    units = constants.network.units
    is_binary = unit_type.endswith("_binary")
    is_bytes = unit_type.startswith("bytes")
    
    if is_bytes:
        if is_binary:
            keys = (units.BIBPS_SHORT_LABEL, units.KIBPS_SHORT_LABEL, units.MIBPS_SHORT_LABEL, units.GIBPS_SHORT_LABEL) if short_labels else \
                   (units.BIBPS_LABEL, units.KIBPS_LABEL, units.MIBPS_LABEL, units.GIBPS_LABEL)
        else:
            keys = (units.BPS_SHORT_LABEL, units.KBPS_SHORT_LABEL, units.MBPS_SHORT_LABEL, units.GBPS_SHORT_LABEL) if short_labels else \
                   (units.BPS_LABEL, units.KBPS_LABEL, units.MBPS_LABEL, units.GBPS_LABEL)
    else:  # bits
        if is_binary:
            keys = (units.BITS_SHORT_LABEL, units.KIBITS_SHORT_LABEL, units.MIBITS_SHORT_LABEL, units.GIBITS_SHORT_LABEL) if short_labels else \
                   (units.BITS_LABEL, units.KIBITS_LABEL, units.MIBITS_LABEL, units.GIBITS_LABEL)
        else:
            keys = (units.BITS_SHORT_LABEL, units.KBITS_SHORT_LABEL, units.MBITS_SHORT_LABEL, units.GBITS_SHORT_LABEL) if short_labels else \
                   (units.BITS_LABEL, units.KBITS_LABEL, units.MBITS_LABEL, units.GBITS_LABEL)
    
    return [getattr(i18n, key) for key in keys]


from typing import Optional, Tuple, List

def get_all_possible_unit_labels(i18n, short_labels: Optional[bool] = None) -> List[str]:
    """
    Returns all unique translated unit labels across all unit types and formats.
    Used for calculating reference widths in the UI.
    """
    all_labels = set()
    for ut in ["bits_decimal", "bits_binary", "bytes_decimal", "bytes_binary"]:
        if short_labels is None:
            all_labels.update(get_unit_labels_for_type(i18n, ut, False))
            all_labels.update(get_unit_labels_for_type(i18n, ut, True))
        else:
            all_labels.update(get_unit_labels_for_type(i18n, ut, short_labels))
    return sorted(list(all_labels))


def get_reference_value_string(force_mega_unit: bool, decimal_places: int, unit_type: str = "bits_decimal", min_digits: int = 3) -> str:
    """
    Returns a reference number string (e.g., '888.8' or '8888.88') used to 
    calculate the maximum width needed for speed values in the UI.
    """
    # Base integer part depends on min_digits requested
    integer_part = "8" * min_digits

    # In always_mbps mode the value is shown in the mega unit, which reaches four
    # integer digits at multi-gig speeds (e.g. 1250 MB/s or ~1192 MiB/s at 10GbE,
    # 10000 Mbps). Reserve 4 digits for BOTH bits and bytes so the widget is sized
    # wide enough and the renderer doesn't clip the text (issue #106). `is_bytes` is
    # intentionally not excluded here - that exclusion was the truncation bug.
    if min_digits < 4 and force_mega_unit:
        integer_part = "8888"

    if decimal_places > 0:
        return f"{integer_part}.{'8' * decimal_places}"
    return integer_part


def memory_label_width(metrics, style: str = "text") -> int:
    """Width of the RAM/VRAM label cell (#250) in front of a memory value. Text style: the widest
    label plus a space. Icon style (any style but "text", like the renderer's CPU/GPU check): the
    memory icon's cell, as wide as the CPU/GPU icon column. The renderer paints into it and the layout
    reserves it, so both call this - the reserved and the painted width cannot drift apart."""
    if style != "text":
        return constants.renderer.HW_ICON_LABEL_COL_PX
    return metrics.horizontalAdvance(constants.renderer.MEMORY_LABEL_VRAM + " ")


def memory_below_label_width(metrics, style: str, show_labels: bool) -> int:
    """The label cell of a memory row painted BELOW its CPU/GPU row (the row is alone in its segment).
    Text style: the "RAM"/"VRAM" word's cell when the labels are on, else nothing. Icon style: always
    0 - the memory icon sits in the icon column the CPU/GPU row above already reserves, so it costs no
    width (and shows whether or not the labels are on)."""
    if style != "text":
        return 0
    return memory_label_width(metrics) if show_labels else 0


def _speed_tier_value(speed: float, force_mega_unit: bool, decimal_places: int,
                      unit_type: str) -> Tuple[int, float, float, Tuple[float, float, float, float]]:
    """``format_speed``'s unit choice: (tier 1 kilo .. 3 giga - never the base unit, #693 - value in
    that unit, the rate in bits or bytes per second, the four tier divisors). ``decimal_places`` is
    already clamped."""
    current_speed = max(0.0, float(speed))
    if not math.isfinite(current_speed):
        current_speed = 0.0   # reject NaN/inf so we never render the literal "inf"/"nan" (#14)
    val: float
    network_consts = constants.network.units

    # Select divisors based on binary vs decimal
    is_binary = unit_type.endswith("_binary")
    is_bytes = unit_type.startswith("bytes")
    
    if is_binary:
        kilo_div = network_consts.KIBI_DIVISOR
        mega_div = network_consts.MEBI_DIVISOR
        giga_div = network_consts.GIBI_DIVISOR
    else:
        kilo_div = network_consts.KILO_DIVISOR
        mega_div = network_consts.MEGA_DIVISOR
        giga_div = network_consts.GIGA_DIVISOR
    
    # Select numeric value based on bytes vs bits
    speed_value = current_speed if is_bytes else current_speed * network_consts.BITS_PER_BYTE

    # Determine scale and unit. The unit is chosen from the value as it will be DISPLAYED
    # (i.e. after rounding), not from the raw value: 999.95..999.999 in a unit used to round
    # up to "1000.0" and render four integer digits in a slot sized for three (2.1.5 item 11a).
    # The tier-to-tier ratio is uniform within a family: 1000 decimal, 1024 binary.
    step_ratio = float(kilo_div)
    divisors = (1.0, float(kilo_div), float(mega_div), float(giga_div))
    tier: int

    # Automatic units never go below the kilo unit (#693): the Speed units picker reads
    # "KB/s · MB/s · GB/s", so 300 B/s is "0.3 KB/s" and idle is "0.0 KB/s", never "300 B/s".
    min_tier = network_consts.MIN_SPEED_UNIT_TIER

    if current_speed < network_consts.MINIMUM_DISPLAY_SPEED:
        tier = 2 if force_mega_unit else min_tier
        val = 0.0
    elif force_mega_unit:
        tier = 2
        val = speed_value / mega_div
        # Owner decision D4 (no widget widening): once the ROUNDED mega value reaches the
        # mega->giga ratio, promote to the giga unit ("10000.0 Mbps" -> "10.0 Gbps", which
        # fits the existing '8888.8' reservation). Applies to the bytes modes too
        # (1250 MB/s -> GB/s). The reference string is deliberately unchanged.
        if round(val, decimal_places) >= step_ratio:
            tier = 3
            val = speed_value / giga_div
    else:
        if speed_value >= giga_div:
            tier = 3
        elif speed_value >= mega_div:
            tier = 2
        elif speed_value >= kilo_div:
            tier = 1
        else:
            tier = 0
        tier = max(tier, min_tier)
        val = speed_value / divisors[tier]
        # Round-first promotion: a value that ROUNDS to the next divisor at its display
        # precision (the base unit renders %.0f) shows as "1.0" of the next unit, never as
        # "1000.0" of this one. A loop, not a single check, because the base tier's %.0f
        # verdict feeds the kilo tier's decimal_places verdict. Giga is the top unit, so
        # ~1000 Gbps still (honestly) renders "1000.0".
        while tier < 3:
            display_dp = 0 if tier == 0 else decimal_places
            if round(val, display_dp) < step_ratio:
                break
            tier += 1
            val = speed_value / divisors[tier]

    return tier, val, speed_value, divisors


def _speed_number_text(val: float, tier: int, decimal_places: int) -> str:
    """``format_speed``'s number before the locale separator: whole in the base unit, else
    ``decimal_places`` decimals."""
    return f"{val:.0f}" if tier == 0 else f"{val:.{decimal_places}f}"


def _has_nonzero_digit(text: str) -> bool:
    return any(ch in "123456789" for ch in text)


def speed_reads_nonzero_at(speed: float, tier: int, *, decimal_places: int = 1,
                           unit_type: str = "bits_decimal") -> bool:
    """Would ``speed`` (bytes/sec), shown in unit ``tier``, read as something other than zero ("0.3",
    not "0.0")? The live widget's unit hold keeps a larger unit only while it does (#633)."""
    try:
        speed = float(speed)
    except (TypeError, ValueError):
        speed = 0.0
    dp = max(0, min(2, int(decimal_places)))
    tier = max(0, min(3, int(tier)))
    _tier, _val, speed_value, divisors = _speed_tier_value(speed, False, dp, unit_type)
    return _has_nonzero_digit(_speed_number_text(speed_value / divisors[tier], tier, dp))


def speed_unit_tier(speed: float, *, force_mega_unit: bool = False, decimal_places: int = 1,
                    unit_type: str = "bits_decimal") -> int:
    """The unit tier (0 base, 1 kilo, 2 mega, 3 giga) ``format_speed`` picks for ``speed`` (bytes/sec)
    with these settings - what the live widget's unit hold compares (#633)."""
    try:
        speed = float(speed)
    except (TypeError, ValueError):
        speed = 0.0
    dp = max(0, min(2, int(decimal_places)))
    return _speed_tier_value(speed, force_mega_unit, dp, unit_type)[0]


def format_speed(
    speed: float,
    i18n,
    use_megabytes: bool = False,  # Deprecated
    *,
    force_mega_unit: bool = False,
    decimal_places: int = 1,
    unit_type: str = "bits_decimal",
    fixed_width: bool = False,
    short_labels: bool = False,
    split_unit: bool = False,
    min_tier: Optional[int] = None
) -> str | Tuple[str, str]:
    """
    Format a speed value (in bytes/sec) into human-readable components.

    ``min_tier`` (0 base, 1 kilo, 2 mega, 3 giga): render in at least that unit - the live widget's
    held unit (core/unit_hold, #633). A value whose own unit is larger keeps it, so nothing ever shows
    wider than it would without the hold. None (every other caller) changes nothing.
    
    Returns:
        If split_unit is True: Tuple[str, str] (formatted_value, unit)
        If split_unit is False: str "formatted_value unit"
    """
    if not isinstance(speed, (int, float)):
        raise TypeError(f"Speed must be a number (int or float), got {type(speed)}")

    # Self-clamp decimal_places: production config already constrains it, but this is a public
    # helper and a negative value would make the f-string ".{-1}f" raise ValueError.
    decimal_places = max(0, min(2, int(decimal_places)))

    tier, val, speed_value, divisors = _speed_tier_value(speed, force_mega_unit, decimal_places, unit_type)
    # Get translated labels [base, kilo, mega, giga]
    labels = get_unit_labels_for_type(i18n, unit_type, short_labels)
    unit = labels[tier]

    if min_tier is not None and int(min_tier) > tier:
        tier = min(3, int(min_tier))
        val = speed_value / divisors[tier]
        unit = labels[tier]

    # Format numeric part
    formatted_val = _speed_number_text(val, tier, decimal_places)

    if fixed_width:
        # Use reference string to match logic in layout/renderer
        ref_val = get_reference_value_string(force_mega_unit, decimal_places, unit_type=unit_type)
        formatted_val = formatted_val.rjust(len(ref_val))

    # Apply locale-specific decimal separator (e.g. ',' for de_DE, fr_FR, ru_RU, etc.)
    decimal_sep = getattr(i18n, 'DECIMAL_SEPARATOR', '.')
    if decimal_sep != '.':
        formatted_val = formatted_val.replace('.', decimal_sep)

    if split_unit:
        return formatted_val, unit

    return f"{formatted_val} {unit}"


def _compact_number(val: float, decimal_places: int, whole_from_ten: bool) -> str:
    """One value in the compact readout's shared unit: at most three digits. Below 10 it keeps the
    decimals (capped at one); 10-99 keeps them unless ``whole_from_ten``; 100 and up is whole. The
    bracket is chosen from the ROUNDED value, so 9.96 reads "10.0" (or "10"), never "9.96"-wide."""
    if decimal_places > 0:
        r = round(val, decimal_places)
        if r < 10 or (r < 100 and not whole_from_ten):
            return f"{val:.{decimal_places}f}"
    return f"{val:.0f}"


def compact_speed_reference_strings(decimal_places: int, whole_from_ten: bool,
                                    decimal_sep: str = ".") -> List[str]:
    """The widest strings ``format_speed_compact`` can return for these settings (digits are tabular
    in the widget fonts; '8' stands for any digit, as in ``get_reference_value_string``) - what the
    side-bar ladder sizes from, never a live value."""
    dp = max(0, min(1, int(decimal_places)))
    refs = ["888"]
    if dp:
        refs.append(f"8{decimal_sep}8" if whole_from_ten else f"88{decimal_sep}8")
    return refs


def _compact_tier_values(upload: float, download: float, force_mega_unit: bool,
                         unit_type: str) -> Tuple[int, float, float, Tuple[float, float, float, float]]:
    """``format_speed_compact``'s shared unit: (tier, kilo at the least (#693), upload and download in
    bits or bytes per second, the four tier divisors)."""
    units = constants.network.units
    is_binary = unit_type.endswith("_binary")
    is_bytes = unit_type.startswith("bytes")
    step = float(units.KIBI_DIVISOR if is_binary else units.KILO_DIVISOR)
    divisors = (1.0, step, step ** 2, step ** 3)

    def _clean(v: object) -> float:
        try:
            v = float(v)
        except (TypeError, ValueError):
            return 0.0
        return v if math.isfinite(v) and v > 0 else 0.0

    up, dw = _clean(upload), _clean(download)
    if not is_bytes:
        up, dw = up * units.BITS_PER_BYTE, dw * units.BITS_PER_BYTE
    peak = max(up, dw)
    # Never below the kilo unit in the automatic modes (#693), as format_speed.
    floor_tier = 2 if force_mega_unit else units.MIN_SPEED_UNIT_TIER
    if max(_clean(upload), _clean(download)) < units.MINIMUM_DISPLAY_SPEED:
        tier = floor_tier                      # idle reads "0.0 Kbps", as format_speed does
        up = dw = 0.0
    else:
        tier = floor_tier
        while tier < 3 and peak / divisors[tier] >= 999.5:
            tier += 1
    return tier, up, dw, divisors


def compact_reads_nonzero_at(upload: float, download: float, tier: int, *, decimal_places: int = 1,
                             unit_type: str = "bits_decimal") -> bool:
    """``speed_reads_nonzero_at`` for the side-taskbar readout's shared unit: does the larger of the two
    values read as something other than zero in unit ``tier``?"""
    dp = max(0, min(1, int(decimal_places)))
    tier = max(0, min(3, int(tier)))
    _tier, up, dw, divisors = _compact_tier_values(upload, download, False, unit_type)
    tier_dp = 0 if tier == 0 else dp
    return _has_nonzero_digit(_compact_number(max(up, dw) / divisors[tier], tier_dp, False))


def compact_speed_unit_tier(upload: float, download: float, *, force_mega_unit: bool = False,
                            unit_type: str = "bits_decimal") -> int:
    """The shared unit tier ``format_speed_compact`` picks for these rates (bytes/sec) - what the live
    widget's unit hold compares for the side-taskbar readout (#633)."""
    return _compact_tier_values(upload, download, force_mega_unit, unit_type)[0]


def format_speed_compact(
    upload: float,
    download: float,
    i18n,
    *,
    force_mega_unit: bool = False,
    decimal_places: int = 1,
    unit_type: str = "bits_decimal",
    short_labels: bool = False,
    whole_from_ten: bool = False,
    min_tier: Optional[int] = None,
) -> Tuple[str, str, str]:
    """``(upload_text, download_text, unit)`` for the side-taskbar compact readout - the sibling of
    ``format_speed`` for a widget too narrow for a unit on every row.

    - ONE shared unit for both values: the smallest whose larger value stays below 999.5 (rounds to at
      most three digits). ``force_mega_unit`` keeps the mega floor and still promotes to giga.
    - At most three digits per value (``99.9``, ``999``); ``whole_from_ten`` drops the decimal from 10
      up (the Small 32 px bar). ``decimal_places`` 0 is honoured, 2 is capped to 1.
    - The locale's decimal separator, as ``format_speed`` uses.
    - ``min_tier``: the live widget's held shared unit (#633), as in ``format_speed``; None changes nothing.
    """
    dp = max(0, min(1, int(decimal_places)))
    tier, up, dw, divisors = _compact_tier_values(upload, download, force_mega_unit, unit_type)
    if min_tier is not None and int(min_tier) > tier:
        tier = min(3, int(min_tier))
    labels = get_unit_labels_for_type(i18n, unit_type, short_labels)
    tier_dp = 0 if tier == 0 else dp          # whole bits/bytes, like format_speed's base unit
    up_txt = _compact_number(up / divisors[tier], tier_dp, whole_from_ten)
    dw_txt = _compact_number(dw / divisors[tier], tier_dp, whole_from_ten)
    sep = getattr(i18n, "DECIMAL_SEPARATOR", ".")
    if isinstance(sep, str) and sep != ".":
        up_txt, dw_txt = up_txt.replace(".", sep), dw_txt.replace(".", sep)
    return up_txt, dw_txt, labels[tier]


def format_duration_short(secs: float, i18n) -> str:
    """A compact, localized duration: '2h 30m', '45m', or '30s'. Units come from i18n (DURATION_*_SHORT)
    so a locale can use 'min'/'std'/etc. Consolidates the duplicate _fmt_dur helpers in the Monitor."""
    h_u = str(getattr(i18n, "DURATION_HOURS_SHORT", "h")) if i18n is not None else "h"
    m_u = str(getattr(i18n, "DURATION_MINUTES_SHORT", "m")) if i18n is not None else "m"
    s_u = str(getattr(i18n, "DURATION_SECONDS_SHORT", "s")) if i18n is not None else "s"
    secs = max(0, int(secs))
    h, m = secs // 3600, (secs % 3600) // 60
    if h:
        return f"{h}{h_u} {m}{m_u}"
    if m:
        return f"{m}{m_u}"
    return f"{secs}{s_u}"


def format_outage_duration(secs: float, i18n) -> str:
    """How long a connection outage lasted: the ONE rule for the "Back online" / "lost" notifications
    (core/connection_alerts.py) and the Connection history rows, summary and Copy
    (views/monitor/connection_history_sheet.py), so one outage never reads "about 3m" on a toast and
    "2m" in the history.

    Whole seconds below a minute (at least 1s), then whole minutes rounded half up ("1h 5m" from an
    hour). Nearest, not truncated: the notification says "about", and the history row also prints
    minute-resolution start/end clocks - a nearest-minute length matches their difference about 3 times
    in 4, a truncated one only half the time (163 s from 2:19:20 is "2:19 - 2:22 · 3m", not "2m")."""
    secs = max(0.0, float(secs))
    if secs >= 59.5:
        return format_duration_short(math.floor(secs / 60.0 + 0.5) * 60, i18n)
    return format_duration_short(max(1, math.floor(secs + 0.5)), i18n)


def format_decimal(value: float, i18n, places: int = 1) -> str:
    """Format a number with the locale's decimal separator (de/fr/ru/… use ',' not '.').

    Use this for any decimal shown next to format_speed/format_data_size output so a single window never
    mixes separators (e.g. the Hardware list / telemetry RAM was '12.0 GB' beside the Overview's '12,0')."""
    s = f"{value:.{places}f}"
    sep = getattr(i18n, "DECIMAL_SEPARATOR", ".")
    return s.replace(".", sep) if sep and sep != "." else s


def temperature_unit(config) -> str:
    """The configured display unit ("celsius" / "fahrenheit"); anything unexpected reads as Celsius."""
    t = constants.hardware.temperature
    raw = (config.get("temperature_unit", t.CELSIUS) if hasattr(config, "get")
           else getattr(config, "temperature_unit", t.CELSIUS))
    return t.FAHRENHEIT if raw == t.FAHRENHEIT else t.CELSIUS


def celsius_to_unit(celsius: float, unit: str) -> float:
    """A Celsius reading in ``unit`` (only the display converts - every stored value is Celsius)."""
    c = float(celsius)
    return c * 9.0 / 5.0 + 32.0 if unit == constants.hardware.temperature.FAHRENHEIT else c


def unit_to_celsius(value: float, unit: str) -> float:
    """The inverse of celsius_to_unit (Settings' throttle slider shows the user's unit)."""
    v = float(value)
    return (v - 32.0) * 5.0 / 9.0 if unit == constants.hardware.temperature.FAHRENHEIT else v


def temperature_symbol(unit: str) -> str:
    t = constants.hardware.temperature
    return t.SYMBOLS.get(unit, t.SYMBOLS[t.CELSIUS])


def format_temperature(celsius: float, unit: str) -> str:
    """A Celsius reading as the user's unit, rounded to a whole degree: "62°C" / "144°F". Rounded,
    never truncated (#237: the taskbar's int() once disagreed with the Monitor's :.0f)."""
    return f"{celsius_to_unit(celsius, unit):.0f}{temperature_symbol(unit)}"


def temperature_reference(unit: str, hover: bool = False) -> str:
    """The widest temperature the readout reserves room for in ``unit`` ("99°C" / "999°F"); see
    constants.hardware.temperature."""
    t = constants.hardware.temperature
    table = t.HOVER_REFERENCE_NUMBER if hover else t.WIDGET_REFERENCE_NUMBER
    return table.get(unit, table[t.CELSIUS]) + temperature_symbol(unit)


def hw_suffix_reference(show_temps: bool, show_power: bool, unit: str,
                        source_available: Optional[bool] = None) -> str:
    """The widest "(temp, power)" suffix of a CPU/GPU row - the one string the renderer, the
    side-bar fit and the layout all size from, so they cannot drift apart.

    ``source_available`` is the monitor thread's verdict for the device (#609): ``False`` - nothing
    can supply its temperature / power - means no suffix and no column; ``None`` (not known yet) and
    ``True`` reserve as before."""
    if source_available is False:
        return ""
    if show_temps and show_power:
        return f"({temperature_reference(unit)}, 250.0W)"
    if show_power:
        return "(250.0W)"
    if show_temps:
        return f"({temperature_reference(unit)})"
    return ""


def format_percent(value, i18n) -> str:
    """``value`` as a percentage in the locale's form (PERCENT_TEMPLATE): "10%", "10 %" (fr/de, a
    non-breaking space), "%10" (tr). ``value`` is shown as given - pass an int or a formatted string."""
    template = str(getattr(i18n, "PERCENT_TEMPLATE", "") or "") if i18n is not None else ""
    if "{value}" not in template:
        template = "{value}%"
    return template.format(value=value)


def format_data_size(data_bytes: int | float, i18n, precision: int = 2) -> Tuple[float, str]:
    """
    Formats a byte count into a human-readable string with units (B, KB, MB, GB, etc.).

    Uses base 1000 (decimal KB/MB/GB) - NOT 1024 - to match the data-cap accounting, which is
    decimal GB (1000**3, the ISP convention). The usage card and the cap must agree, so both go
    through this function. (See the BASE_DATA_SIZE comment below.)
    """
    logger_instance: logging.Logger = logging.getLogger(__name__)

    if not isinstance(data_bytes, (int, float)):
        raise TypeError(f"Data_bytes must be a number (int or float), got {type(data_bytes)}")

    if data_bytes < 0:
        data_bytes = 0.0

    # Get translated units from the i18n object
    UNITS_DATA_SIZE = [
        i18n.BYTES_UNIT, i18n.KB_UNIT, i18n.MB_UNIT, i18n.GB_UNIT,
        i18n.TB_UNIT, i18n.PB_UNIT
    ]

    if data_bytes == 0:
        return 0.0, UNITS_DATA_SIZE[0] # Return "B" or its translation

    # DECIMAL base (1000), not binary (1024): the labels are KB/MB/GB (decimal), and this must
    # match the data-cap accounting which is in decimal GB (1000**3, the ISP convention). Using
    # 1024 here made the "data used" glance read ~7%/tier off from the cap it's compared against.
    BASE_DATA_SIZE = 1000.0

    unit_index = 0
    value = float(data_bytes)

    while value >= BASE_DATA_SIZE and unit_index < len(UNITS_DATA_SIZE) - 1:
        value /= BASE_DATA_SIZE
        unit_index += 1
    
    try:
        formatted_value = round(value, precision)
    except TypeError:
        logger_instance.error("TypeError during rounding in format_data_size. Value: %s, Precision: %s", value, precision, exc_info=True)
        return round(value, 0), UNITS_DATA_SIZE[unit_index]

    # Rounding can push a just-under-boundary value up to the base: e.g. 999_999 B
    # scales to 999.999 KB, which rounds to 1000.0 - so without this we'd show
    # "1000.0 KB" instead of "1.0 MB" (and "1000.0 MB" instead of "1.0 GB", etc.).
    # Promote one more tier. A single re-check suffices: after promotion the value
    # is < 1 and can't reach the base again. Guard against the top unit (PB).
    if formatted_value >= BASE_DATA_SIZE and unit_index < len(UNITS_DATA_SIZE) - 1:
        value /= BASE_DATA_SIZE
        unit_index += 1
        formatted_value = round(value, precision)

    return formatted_value, UNITS_DATA_SIZE[unit_index]


def format_retention_label(days: int, i18n) -> str:
    """
    Human label for a data-retention value, shared by the Settings page and the graph slider so
    the two can never drift. Renders the curated ladder: '1 month', '3 months', '6 months',
    '1 year', '2 years', '5 years', and 'Keep everything' for the unlimited sentinel.
    """
    from netspeedtray import constants
    if days >= constants.data.retention.UNLIMITED_DAYS:
        return i18n.RETENTION_KEEP_EVERYTHING
    plural = getattr(i18n, "PLURAL_SUFFIX", "s")
    if days >= 365:
        years = max(1, round(days / 365))
        return (i18n.RETENTION_YEAR_SINGULAR if years == 1
                else i18n.RETENTION_YEARS_TEMPLATE.format(years=fixed_digits(years, i18n)))
    months = max(1, round(days / 30))
    return i18n.RETENTION_MONTHS_TEMPLATE.format(months=fixed_digits(months, i18n),
                                                 plural=(plural if months > 1 else ""))


def fixed_digits(value, i18n) -> str:
    """``value`` (a number, or text) with its digits in the UI language's own digits, for a number that
    is part of FIXED text - "২ বছর" (2 years) in Bengali - never for a live value (a speed, an amount,
    a percentage, a clock), which stays Western in every language (I18nStrings.FIXED_TEXT_DIGITS).
    Languages that write Western digits get ``str(value)`` unchanged."""
    from netspeedtray.constants.i18n import I18nStrings
    text = str(value)
    digits = I18nStrings.FIXED_TEXT_DIGITS.get(str(getattr(i18n, "language", "") or ""))
    return text.translate(str.maketrans("0123456789", digits)) if digits else text


# --- Data Processing Utilities ---

def _float_list(values) -> List[float]:
    """values as floats, None read as NaN (what numpy's array(..., dtype=float) did)."""
    try:
        return list(map(float, values))
    except TypeError:
        return [math.nan if v is None else float(v) for v in values]


def calculate_monotone_cubic_interpolation(x_coords: List[float], y_coords: List[float], density: int = 10) -> Tuple[List[float], List[float]]:
    """
    Computes a Monotone Cubic Spline for smooth, non-overshooting interpolation.

    Args:
        x_coords: List of X values (must be strictly increasing).
        y_coords: List of Y values.
        density: Number of interpolated points to generate *between* each pair of original points.

    Returns:
        tuple(interp_x, interp_y): Dense lists of smoothed points.

    Pure Python: the widget's mini graph calls this every paint, and loading numpy for it cost the
    widget ~9 MB USS and ~40 MB commit. The arithmetic is the numpy version's, operation for
    operation (same order, IEEE doubles), so the points are bit-identical to it.
    """
    x = _float_list(x_coords)
    y = _float_list(y_coords)
    n = len(x)

    if n < 2:
        return x, y

    # 1. Linear slopes (secants); a zero step becomes 1e-9 to avoid dividing by zero.
    secants = [dyi / (dxi if dxi != 0 else 1e-9)
               for dxi, dyi in zip([b - a for a, b in zip(x, x[1:])], [b - a for a, b in zip(y, y[1:])])]

    # 2-3. Inner tangents (Fritsch-Carlson): 0 at a local extremum (secants of different signs),
    # else the harmonic-style mean that keeps the curve from overshooting. A NaN secant (a NaN sample)
    # counts as an extremum too: `<= 0` is False for NaN, and the mean's denominator could then be
    # max(0, nan) + 2 * min(0, nan) = 0 - numpy returned NaN there, plain floats raise
    # ZeroDivisionError and the whole graph vanished (#488). With the product > 0 both secants share
    # a sign and are non-zero, so the denominator cannot be 0.
    tangents = [0.0] * n
    for i in range(1, n - 1):
        m_prev = secants[i - 1]
        m_next = secants[i]
        if not (m_prev * m_next > 0):
            tangents[i] = 0.0
        else:
            tangents[i] = (3 * m_prev * m_next) / (max(m_next, m_prev) + 2 * min(m_next, m_prev))

    # 4. Boundary conditions (one-sided differences).
    tangents[0] = secants[0]
    tangents[-1] = secants[-1]

    # 5. 'density' points per segment at t = 0, 1/d, ..., (d-1)/d (numpy.linspace's i * (1/d)),
    # with the Hermite basis evaluated once per t.
    step = 1.0 / density if density > 0 else 0.0
    t = [i * step for i in range(max(0, density))]
    basis = []
    for tk in t:
        t2 = tk * tk
        t3 = tk * tk * tk
        basis.append((2 * t3 - 3 * t2 + 1, t3 - 2 * t2 + tk, -2 * t3 + 3 * t2, t3 - t2))

    interp_x: List[float] = []
    interp_y: List[float] = []
    for x0, x1, y0, y1, m0, m1 in zip(x, x[1:], y, y[1:], tangents, tangents[1:]):
        seg_dx = x1 - x0
        a, c = seg_dx * m0, seg_dx * m1
        interp_y.extend([(y0 * h00) + (a * h10) + (y1 * h01) + (c * h11) for h00, h10, h01, h11 in basis])
        interp_x.extend([x0 + tk * seg_dx for tk in t])

    interp_x.append(x[-1])
    interp_y.append(y[-1])

    return interp_x, interp_y


def neutral_cwd() -> Optional[str]:
    """A working directory for processes the app starts: the Windows system folder.

    The app chdir's into its own folder at startup (monitor.py), and a child inherits that CWD -
    which Windows holds open for the child's whole life, so the portable updater cannot rename the
    folder while any child is alive, even after the app itself has exited (2.1.7's PowerShell probe
    did exactly that in the 2.2.0-rc.7 rehearsal). A browser or Explorer window the app opens can
    live for hours. Starting them in the system folder keeps the install folder free.

    %SystemRoot%, then %windir% (an empty variable counts as missing), then GetSystemDirectoryW.
    None (inherit, the old behaviour) only if none of them names an existing folder."""
    for var in ("SystemRoot", "windir"):
        root = (os.environ.get(var) or "").strip()
        if root:
            sys_dir = os.path.join(root, "System32")
            if os.path.isdir(sys_dir):
                return sys_dir
    if sys.platform == "win32":
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(260)
            n = ctypes.windll.kernel32.GetSystemDirectoryW(buf, len(buf))
            if 0 < n < len(buf) and os.path.isdir(buf.value):
                return buf.value
        except Exception:
            pass
    return None


def open_external(target: str) -> bool:
    """Open a URL or folder with its default handler, in ``neutral_cwd()`` rather than the app's
    folder. Never raises. True when the handler was started (False: it failed and was logged - a
    caller with a second choice, like the Store link's web page, can try that).

    On Windows this is ``os.startfile(target, cwd=...)`` and nothing else. There is deliberately no
    ``webbrowser.open`` fallback there: its Windows default IS ``os.startfile`` (no cwd), so it
    could only fail the same way, and its other candidates are browsers started as plain children
    in the inherited CWD - the very process that holds the install folder (review L3). A failure
    is logged; the user can still open the link by hand. Off Windows (dev boxes), webbrowser."""
    log = logging.getLogger("NetSpeedTray.helpers")
    if sys.platform == "win32":
        try:
            cwd = neutral_cwd()
            if cwd:
                os.startfile(target, cwd=cwd)          # type: ignore[attr-defined, call-arg]
            else:
                os.startfile(target)                   # type: ignore[attr-defined]
        except Exception as e:
            log.warning("Could not open %r: %s", target, e)
            return False
        return True
    try:
        import webbrowser
        return bool(webbrowser.open(target))
    except Exception as e:
        log.debug("webbrowser.open(%r) failed: %s", target, e)
        return False


def reveal_in_explorer(path: str) -> None:
    """Open File Explorer on the folder holding ``path``, with the file selected. Never raises.

    Explorer is launched by ABSOLUTE path (it lives in the Windows dir, not System32). A bare
    "explorer" lets CreateProcess search the current directory first, and the portable build chdir's
    into its own - user/attacker-writable - folder, so a planted explorer.exe could run. Same
    CWD-hijack hardening the codebase already applies to nvidia-smi (monitor_thread.py).

    The command line is built by hand: Explorer splits /select, on commas, and list2cmdline quotes
    only paths with spaces, so a path like ``C:\\a,b\\x.zip`` would open the wrong place. The path is
    always quoted (a Windows path cannot contain '"'; any is stripped)."""
    try:
        import subprocess
        explorer = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "explorer.exe")
        target = os.path.normpath(str(path)).replace('"', "")
        subprocess.Popen(f'"{explorer}" /select,"{target}"', cwd=neutral_cwd())
    except Exception as e:
        logging.getLogger("NetSpeedTray.helpers").debug("reveal_in_explorer failed: %s", e)


def known_downloads_dir() -> "Optional[str]":
    """Ask Windows where the user's Downloads folder actually is (FOLDERID_Downloads), or None.

    Guessing `~/Downloads` is wrong for anyone who has **moved** their Downloads folder - right-click
    -> Properties -> Location, which people do routinely to keep it off the system drive. The guess
    then silently misses, and the caller falls back to dumping a folder in the user's home directory
    instead, where they will not think to look. Windows knows the real path; ask it. (One
    implementation for both update paths; callers keep their own thin module-level wrappers, which
    the tests monkeypatch.)
    """
    try:
        import ctypes
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                        ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

        guid = _GUID(0x374DE290, 0x123F, 0x4565,
                     (ctypes.c_ubyte * 8)(0x91, 0x64, 0x39, 0xC4, 0x92, 0x5E, 0x46, 0x7B))
        out = ctypes.c_wchar_p()
        # 0 = current user, no default-path fallback, no forced creation.
        if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None,
                                                      ctypes.byref(out)) != 0:
            return None
        try:
            path = out.value
        finally:
            ctypes.windll.ole32.CoTaskMemFree(out)
        return path if path and os.path.isdir(path) else None
    except Exception:
        return None


def tr(i18n, key: str, default: str) -> str:
    """One shared i18n lookup: the translated string for `key`, or `default` when the key is
    missing or no i18n instance is available. The per-class ``_tr`` helpers across the UI
    modules are thin delegates to this (their lowercase placeholder call shape is pinned by
    test_i18n_keys' translation scan)."""
    if i18n is None:
        return default
    return str(getattr(i18n, key, default))


def clock_label(when: datetime, language: Optional[str]) -> str:
    """A clock time in the UI language's own short time format - 12 h ("3:05 PM", "오후 3:05") or 24 h
    ("15:05", "15.05") as that language writes it (QLocale's short time format) - with Western digits,
    as every clock in the app keeps (helpers.fixed_digits). The AM/PM marker is the language's own.
    Falls back to "HH:MM" if Qt cannot say."""
    import re
    try:
        from PyQt6.QtCore import QLocale, QTime
        loc = QLocale(str(language or "en_US"))
        fmt = loc.timeFormat(QLocale.FormatType.ShortFormat)
        fmt = re.sub(r"[^\S\n]*:?s+", "", fmt)   # never seconds
        twelve = bool(re.search(r"a|A", fmt))
        text = QLocale.c().toString(QTime(when.hour, when.minute), fmt)
        if twelve:
            c_am, c_pm = QLocale.c().amText(), QLocale.c().pmText()
            marker = loc.pmText() if when.hour >= 12 else loc.amText()
            for c_mark in (c_pm, c_am, c_pm.lower(), c_am.lower()):
                if c_mark in text:
                    text = text.replace(c_mark, marker, 1)
                    break
        text = text.replace("\u202f", " ").strip()
        if text and any(ch.isdigit() for ch in text):
            return text
    except Exception:
        pass
    return when.strftime("%H:%M")


def drop_time_label(last: datetime, now: datetime, language: Optional[str]) -> str:
    """The "last" drop's time: the clock today, else the locale's numeric short date without the year
    plus the clock ("10/11 4:48 PM", "11.10 16:48") - an old drop must not read as this morning's.
    The clock is ``clock_label`` (the language's own 12 h / 24 h), the same as the drop
    notifications', so the widget, the Monitor and a notification always agree. The locale gives the
    day/month ORDER only: digits stay Western in every language, as every clock and value does
    (helpers.fixed_digits) - formatted under QLocale "C", never "১১/১০"."""
    import re
    hm = clock_label(last, language)
    if last.date() == now.date():
        return hm
    fallback = constants.network.latency.OUTAGE_LAST_DATE_FALLBACK_FORMAT
    try:
        from PyQt6.QtCore import QDate, QLocale
        fmt = QLocale(str(language or "en_US")).dateFormat(QLocale.FormatType.ShortFormat)
        fmt = re.sub(r"^y+[^dMy]*|[^dMy]*y+", "", fmt).strip() or fallback
        if "MMM" in fmt:   # a month NAME would be in C (English) - keep it numeric
            fmt = fmt.replace("MMMM", "M").replace("MMM", "M")
        day = QLocale.c().toString(QDate(last.year, last.month, last.day), fmt)
    except Exception:
        day = f"{last.month}/{last.day}"
    return f"{day} {hm}"
