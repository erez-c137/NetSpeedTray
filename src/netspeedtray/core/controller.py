"""
Controller module for NetSpeedTray.

This module defines the StatsController, which manages system data acquisition,
including network speeds, CPU utilization, and GPU utilization.
"""

import logging
import math
import time
from typing import Dict, Any, List, Optional, TYPE_CHECKING, Tuple

from PyQt6.QtCore import pyqtSignal, QObject
import psutil

from netspeedtray import constants
from netspeedtray.core import usage_snapshot
from netspeedtray.utils.config import stable_pseudonym
from netspeedtray.utils.network_utils import get_primary_interface_name
from netspeedtray.utils.interface_classifier import InterfaceClassifier, get_classifier
from netspeedtray.utils.timer_utils import resolve_poll_interval_seconds

if TYPE_CHECKING:
    from netspeedtray.views.widget import NetworkSpeedWidget
    from netspeedtray.core.widget_state import WidgetState

logger = logging.getLogger("NetSpeedTray.StatsController")


# Which monitoring switches a persisted hardware stat_type depends on. A stat is written to the history
# DB only when the user's "Record hardware history" toggle is on AND every switch listed here is on -
# i.e. only for metrics the user actually chose to monitor. The Monitor window forces collection of
# everything while it is open (live tiles); that is display, not consent to record. RAM has its own
# switch and shows without CPU monitoring (2.2.1), so it is recorded on that switch alone (before 2.2.1
# it also needed CPU monitoring). VRAM is not recorded today (see handle_stats); its entry keeps any
# future write behind its switch. Stats not listed here (the latency series) are not hardware and have
# their own switch, latency_enabled.
_HW_PERSIST_REQUIRES: Dict[str, Tuple[str, ...]] = {
    "cpu": ("monitor_cpu_enabled",),
    "gpu": ("monitor_gpu_enabled",),
    "ram": ("monitor_ram_enabled",),
    "vram": ("monitor_vram_enabled",),
    "cpu_temp": ("monitor_cpu_enabled", "show_hardware_temps"),
    "gpu_temp": ("monitor_gpu_enabled", "show_hardware_temps"),
    "cpu_power": ("monitor_cpu_enabled", "show_hardware_power"),
    "gpu_power": ("monitor_gpu_enabled", "show_hardware_power"),
    # The hover's "Today avg" source (#323): the power-display switch is what the user
    # turned on to get this stat, so it is the consent gate - not CPU/GPU monitoring.
    "battery_drain": ("power_display_enabled",),
}
_HW_POWER_TOTALS = ("system_power", "total_power")


def hardware_persist_allowed(stat_type: str, config: Dict[str, Any]) -> bool:
    """Whether a hardware sample of ``stat_type`` may be written to the history DB (2.2 item C).

    ``system_power`` / ``total_power`` need the power switch and at least one of CPU/GPU on; the
    caller additionally checks ``total_power``'s contributors (see handle_stats). ``battery_drain``
    is the hover card's own stat (the "Today avg" source, #323): it follows the power-display
    switch, NOT system_power's - it must fill under the PR's own defaults (CPU/GPU/power-stats
    off) or the hover never has history to average, and it must fill via the write outside the
    CPU/GPU gate below."""
    if stat_type not in _HW_PERSIST_REQUIRES and stat_type not in _HW_POWER_TOTALS:
        return True
    if not config.get("record_hardware_history", True):
        return False
    if stat_type in _HW_POWER_TOTALS:
        return bool(config.get("show_hardware_power", False)) and bool(
            config.get("monitor_cpu_enabled", False) or config.get("monitor_gpu_enabled", False))
    return all(bool(config.get(k, False)) for k in _HW_PERSIST_REQUIRES[stat_type])


class StatsController(QObject):
    """
    Manages hardware data processing and UI dispatching.
    """
    # Signal for network speeds (aggregated upload/download in Mbps)
    display_speed_updated = pyqtSignal(float, float)
    # For the transfer stopwatch: monotonic sample time, valid rate span (0 across gaps),
    # per-interface byte deltas, and the interfaces currently selected for monitoring.
    transfer_sampled = pyqtSignal(float, float, object, object)
    
    # New signals for hardware utilization (%)
    cpu_usage_updated = pyqtSignal(float)
    gpu_usage_updated = pyqtSignal(float)
    # object (not float) so None can be forwarded when a sensor drops, letting the
    # widget clear a stale reading to "(N/A)" instead of freezing the last value.
    cpu_temp_updated = pyqtSignal(object)
    gpu_temp_updated = pyqtSignal(object)
    cpu_power_updated = pyqtSignal(object)
    gpu_power_updated = pyqtSignal(object)
    ram_info_updated = pyqtSignal(float, float) # (used, total) in GB
    vram_info_updated = pyqtSignal(float, float) # (used, total) in GB
    # Network identity (Wi-Fi band / SSID). The worker sends a cached NetworkIdentity (or None),
    # refreshed on network changes or by its safety interval, to the widget.
    network_identity_updated = pyqtSignal(object)
    # The routing (primary) interface changed - a network switch. The latency probe re-resolves its
    # cached default gateway on it.
    primary_interface_changed = pyqtSignal()


    def __init__(self, config: Dict[str, Any], widget_state: 'WidgetState',
                 interface_classifier: Optional[InterfaceClassifier] = None) -> None:
        super().__init__()
        self.logger = logger
        self.config = config
        self.widget_state = widget_state
        # The ONE physical-vs-virtual answer, shared with the Settings picker (2.2 scope C).
        self.interface_classifier = interface_classifier or get_classifier()
        self.view: Optional['NetworkSpeedWidget'] = None
        
        # Network specific state
        self.last_check_time: float = 0.0
        self.last_interface_counters: Dict[str, Any] = {}
        self.current_speed_data: Dict[str, Tuple[float, float]] = {}
        # The last poll's rates as ONE immutable value (the metrics endpoint's source, read on the GUI
        # thread): (display per-interface, measured per-interface, display aggregate (up, down),
        # measured aggregate (up, down)), bytes/s. Replaced whole, never mutated; None before the first
        # rate. Zeroed whenever the widget is shown 0 (re-prime / gap), so it never outlives the display.
        self.live_rates: Optional[Tuple[Dict[str, Tuple[float, float]], Dict[str, Tuple[float, float]],
                                        Tuple[float, float], Tuple[float, float]]] = None
        self.primary_interface: Optional[str] = None
        self.last_primary_check_time: float = 0.0
        self.repriming_needed: int = 0
        # (monotonic, wall) at which last_interface_counters were SAMPLED - the odometer cap's clock.
        self._last_sample_time: Optional[Tuple[float, float]] = None
        self._odometer_cap_warned: bool = False
        # Launch reconciliation (once per session): the first counters seen, until reconciled.
        self._launch_counters: Optional[Tuple[Dict[str, Any], float]] = None
        self._launch_reconciled: bool = False
        # Auto mode: the last primary the routing lookup actually found (see _aggregate_for_odometer).
        self._last_known_primary: Optional[str] = None
        self._primary_logged = False   # the first resolution logs "Primary network interface: X"
        # Auto mode before ANY primary was found this session (an autostart at sign-in, Wi-Fi still
        # connecting): every interface's exact deltas, summed, plus the wall time the first of those
        # windows began. Charged to the primary once it first resolves (_flush_unrouted_backlog).
        self._unrouted_deltas: Dict[str, List[float]] = {}
        self._unrouted_since: Optional[float] = None
        self._launch_wait_logged: bool = False
        
        from collections import deque
        self.recent_speeds: Dict[str, deque] = {}
        # Per-interface [up, down] count of consecutive over-threshold polls. A SUSTAINED legitimate
        # ramp is then capped at most once (the first poll) instead of being held at 2x baseline for
        # many polls while the rolling average catches up (#5); a one-off counter glitch is still capped.
        self._spike_streak: Dict[str, list] = {}

        mode = self.config.get("interface_mode", "auto")
        self.logger.info("StatsController initialized (interface_mode=%s).", mode)


    def set_view(self, view: 'NetworkSpeedWidget') -> None:
        """Connects the controller to the main widget view."""
        self.view = view
        self.display_speed_updated.connect(self.view.update_display_speeds)
        
        # Connect new signals to view if methods exist
        # (We will add these methods to the widget later)
        if hasattr(self.view, 'update_cpu_usage'):
            self.cpu_usage_updated.connect(self.view.update_cpu_usage)
        if hasattr(self.view, 'update_gpu_usage'):
            self.gpu_usage_updated.connect(self.view.update_gpu_usage)
        if hasattr(self.view, 'update_cpu_temp'):
            self.cpu_temp_updated.connect(self.view.update_cpu_temp)
        if hasattr(self.view, 'update_gpu_temp'):
            self.gpu_temp_updated.connect(self.view.update_gpu_temp)
        if hasattr(self.view, 'update_cpu_power'):
            self.cpu_power_updated.connect(self.view.update_cpu_power)
        if hasattr(self.view, 'update_gpu_power'):
            self.gpu_power_updated.connect(self.view.update_gpu_power)
        if hasattr(self.view, 'update_ram_info'):
            self.ram_info_updated.connect(self.view.update_ram_info)
        if hasattr(self.view, 'update_vram_info'):
            self.vram_info_updated.connect(self.view.update_vram_info)
        if hasattr(self.view, 'update_network_identity'):
            self.network_identity_updated.connect(self.view.update_network_identity)
        if hasattr(self.view, 'invalidate_latency_gateway'):
            self.primary_interface_changed.connect(self.view.invalidate_latency_gateway)

        self.logger.debug("View set and signals connected.")


    def handle_stats(self, stats: Dict[str, Any]) -> None:
        """
        Unified handler for all hardware statistics.
        """
        # 1. Handle Network
        if 'network' in stats:
            self._handle_network_counters(stats['network'], stats.get('network_sampled_at'),
                                          stats.get('network_if_stats'))

        # Every GPU of a multi-GPU PC for the hover card's list (#236): live display only, never
        # persisted. The thread sends () to clear it (one GPU, GPU collection or the list off) and no
        # key at all on a failed GPU poll - which keeps the list the card shows instead of blinking it.
        if 'gpu_cards' in stats and self.view is not None:
            try:
                self.view.gpu_cards = tuple(stats['gpu_cards'] or ())
            except Exception:
                pass
        # A picked hybrid dGPU's "Idle" verdict (2.2.1) for the hover card's single GPU row: True / False
        # / None (not judged). Live display only, like the list.
        if 'gpu_idle' in stats and self.view is not None:
            try:
                self.view.gpu_idle = stats['gpu_idle']
            except Exception:
                pass
        # F3 (2.2.3): the single GPU row's "From Windows' counter" note - True only for a discrete
        # NVIDIA/AMD card read by PDH with HAGS on. Live display only.
        if 'gpu_windows_note' in stats and self.view is not None:
            try:
                self.view.gpu_windows_note = bool(stats['gpu_windows_note'])
            except Exception:
                pass

        # Forward the network identity (band/SSID) whenever the thread sub-polled it (present-key
        # emits, like temp/power). The payload is a NetworkIdentity or None.
        if 'network_identity' in stats:
            self.network_identity_updated.emit(stats['network_identity'])

        # A whole-system reading (RAPL PSYS etc.) is battery drain only while the machine is
        # actually discharging (#323 review): resolved ONCE per poll, only when such a reading
        # exists, for the battery_drain mirror below. DISCHARGE specifically - "not on AC" would
        # also count a desktop whose PSYS sensor reports with no battery in the box. And only
        # with the battery switch on: battery_drain exists for the hover's battery section
        # alone, so with that switch off there is nothing to decide (and no syscall).
        system_power_discharging = False
        if stats.get('system_power') is not None and self.config.get('power_display_enabled', False):
            try:
                from netspeedtray.utils import power_utils
                system_power_discharging = (
                    power_utils.read_power_state().mode == power_utils.MODE_DISCHARGE)
            except Exception:
                system_power_discharging = False

        # The one persist-policy lookup, shared by every history write below (moved out
        # of the CPU/GPU gate: battery-only polls need it too).
        def _keep(stat_type: str) -> bool:
            return hardware_persist_allowed(stat_type, self.config)

        # RAM / VRAM can arrive without a CPU / GPU reading (their own switches, rc.2 G5), and so
        # can the GPU-presence latch from a VRAM-only poll.
        if any(k in stats for k in ('cpu', 'gpu', 'ram_used', 'vram_used', 'gpu_present')):
            cpu = stats.get('cpu')
            gpu = stats.get('gpu')
            ram_used = stats.get('ram_used')
            ram_total = stats.get('ram_total')
            vram_used = stats.get('vram_used')
            vram_total = stats.get('vram_total')

            if cpu is not None:
                self.cpu_usage_updated.emit(cpu)
                if self.widget_state:
                    self.widget_state.add_hardware_stat('cpu', cpu, persist=_keep('cpu'))
            if gpu is not None:
                self.gpu_usage_updated.emit(gpu)
                if self.widget_state:
                    self.widget_state.add_hardware_stat('gpu', gpu, persist=_keep('gpu'))
            # GPU presence (no-GPU boxes enumerate zero Engine counters): let the Monitor's at-a-glance
            # tiles hide the GPU rather than show a permanent 0%. LATCH it - only ever set True, never
            # back to False - so a transient empty-counter poll (re-init, driver hiccup) can't flicker
            # the tile on/off. A genuinely GPU-less box never sets it, so it stays hidden (default False).
            if stats.get('gpu_present') and self.view is not None:
                try:
                    self.view.gpu_present = True
                except Exception:
                    pass
            # Whether anything can supply each device's temperature / power (#609) - BEFORE the
            # readings below, so the repaint they trigger already knows to drop a "(N/A)" that no
            # source could ever fill. No key this poll: the widget keeps its last verdict.
            if self.view is not None and hasattr(self.view, 'update_sensor_source'):
                for device in ('cpu', 'gpu'):
                    key = f'{device}_sensor_source'
                    if key in stats:
                        try:
                            self.view.update_sensor_source(device, bool(stats[key]))
                        except Exception as e:
                            self.logger.debug("update_sensor_source(%s) failed: %s", device, e)
            # Forward temp/power whenever the thread reported the key, even if the
            # value is None (sensor unavailable this poll). Emitting None lets the
            # widget clear a stale reading to "(N/A)" rather than freezing the last
            # good value forever. An absent key (feature disabled) emits nothing.
            if 'cpu_temp' in stats:
                self.cpu_temp_updated.emit(stats['cpu_temp'])
            if 'gpu_temp' in stats:
                self.gpu_temp_updated.emit(stats['gpu_temp'])
            if 'cpu_power' in stats:
                self.cpu_power_updated.emit(stats['cpu_power'])
            if 'gpu_power' in stats:
                self.gpu_power_updated.emit(stats['gpu_power'])

            # Persist temperature + power as their own (unclamped) hardware stat_types so the Monitor's
            # pro-stats (avg/max/p95, the Stats-detail sheet, export, throttle-time) have real history.
            # Total power = CPU + GPU watts (a "CPU+GPU power" figure, not whole-system draw).
            if self.widget_state:
                for key in ('cpu_temp', 'gpu_temp', 'cpu_power', 'gpu_power'):
                    v = stats.get(key)
                    if v is not None and v > 0:
                        self.widget_state.add_hardware_stat(key, float(v), persist=_keep(key))

                cp, gp = stats.get('cpu_power'), stats.get('gpu_power')
                cp_on, gp_on = cp is not None and cp > 0, gp is not None and gp > 0
                if cp_on or gp_on:
                    # The sum may only be recorded when every reading IN it may be - otherwise a
                    # Monitor-forced GPU watt reading would leak into history through the total.
                    keep_total = (_keep('total_power') and (not cp_on or _keep('cpu_power'))
                                  and (not gp_on or _keep('gpu_power')))
                    self.widget_state.add_hardware_stat('total_power', float(cp or 0.0) + float(gp or 0.0),
                                                        persist=keep_total)

            # 4. Handle RAM / VRAM Info
            if stats.get('ram_used') is not None and stats.get('ram_total') is not None:
                self.ram_info_updated.emit(stats['ram_used'], stats['ram_total'])
                # Persist RAM% to the same 3-tier history as cpu/gpu (the pipeline is stat_type-generic)
                # so the Monitor can graph RAM over time and the Overview RAM sparkline is DB-backed.
                if self.widget_state and ram_total and ram_total > 0:
                    self.widget_state.add_hardware_stat('ram', (ram_used / ram_total) * 100.0,
                                                        persist=_keep('ram'))
                
            if stats.get('vram_used') is not None:
                v_total = stats.get('vram_total')
                v_total_val = float(v_total) if v_total is not None else -1.0
                # Set BEFORE the emit so the repaint it triggers already knows: an integrated GPU's
                # "VRAM" is the shared system memory it uses (monitor_thread._poll_gpu_hybrid). The
                # taskbar keeps its "VRAM" label; the hover card and the Monitor say "shared".
                if self.view is not None:
                    try:
                        self.view.vram_is_shared = bool(stats.get('vram_is_shared', False))
                    except Exception:
                        pass
                self.vram_info_updated.emit(stats['vram_used'], v_total_val)
                # No VRAM history (2.2.1 decision): nothing reads it yet, so a row per second would only
                # cost battery and disk I/O. Per-GPU history belongs to the 2.3 per-GPU Monitor work.

        # Power history, OUTSIDE the CPU/GPU gate above (#323 review 3): with the PR's own
        # defaults (CPU/GPU/power-stats off) a battery-only poll reaches this block alone,
        # and it is the only history the hover has to average.
        if self.widget_state and stats.get('system_power') is not None:
            v = float(stats['system_power'])
            if v > 0:
                # system_power keeps the stat history it has always had - every real sensor
                # reading lands there, on AC included, so the Stats-export "System power"
                # column and any pro-stats consumer stay meaningful on desktops with RAPL.
                self.widget_state.add_hardware_stat('system_power', v, persist=_keep('system_power'))
                # The hover's "Today avg" needs discharge-only samples though: a whole-system
                # reading is battery drain only while the machine is ACTUALLY discharging -
                # "not on AC" above also counts MODE_NONE (e.g. a desktop whose RAPL PSYS
                # sensor reports with no battery in the box), so a plain not-on-AC gate would
                # write battery_drain rows that can never be shown. Discharge-only mirrors
                # exactly what the hover can display; the mirror follows battery_drain's own
                # policy (the power-display switch) rather than system_power's.
                if system_power_discharging:
                    self.widget_state.add_hardware_stat(
                        'battery_drain', v, persist=_keep('battery_drain'))

        # Whole-system / battery power, mirrored from THIS poll (#323 review). The hover card
        # treats both slots as current truth, so each is set from the current stats and cleared
        # when its key is absent: a stale "discharging 12 W" on AC, or a lingering "+38 W" after
        # charging to full, is worse than no value. Charge and discharge are mutually exclusive,
        # so a new value for one leaves the other cleared. Kept outside the cpu/gpu gate above:
        # battery-only polls must reach the view even when CPU history recording is off.
        if self.view is not None:
            try:
                # The slot carries the CURRENT whole-system reading, on AC included - the
                # Monitor's "System N W" strip needs it even on AC (a laptop with a RAPL
                # PSYS counter reports there, and clearing it blanked the strip). The hover
                # card decides what to SHOW: it only reads system_power while the machine
                # is discharging, so a PSYS reading on AC is never shown as battery drain
                # (#323 review). Absent key -> clear the slot, so a stale "discharging
                # 12 W" cannot outlive the reading.
                if 'system_power' in stats:
                    self.view.system_power = stats['system_power']
                else:
                    self.view.system_power = None

                self.view.battery_power = (
                    stats['battery_power'] if 'battery_power' in stats else None)
                # An open hover card's battery rows are live, like its hardware rows (#399);
                # the view throttles this and it is a no-op without a battery card up.
                refresh = getattr(self.view, "refresh_hover_power", None)
                if callable(refresh):
                    refresh()
            except Exception:
                pass


    def _handle_network_counters(self, current_counters: Dict[str, Any],
                                 sample_time: Optional[Tuple[float, float]] = None,
                                 if_stats: Optional[Dict[str, Any]] = None) -> None:
        """Processes raw network counters: the data-usage odometer and the v8 history first, then
        the rate display.

        `sample_time` is (time.monotonic(), time.time()) taken by the monitor thread right after it
        read the counters; it falls back to the handling time (direct callers, tests). `if_stats` is
        psutil.net_if_stats() when the monitor thread sampled it this poll (a slow sub-cadence).

        History (schema v8) stores the SAME exact byte deltas the odometer counts, per interface, over
        the measured sampling span - never a rate, so neither the spike filter nor the poll rate can
        reach it, and a gap's bytes are kept (the writer flags the row FLAG_GAP).

        Order matters. The odometer counts the exact counter delta of EVERY poll, BEFORE the gap /
        re-prime gate: a long gap (Modern Standby, the app suspended) used to discard the whole gap
        plus two more polls (data-usage accuracy audit, finding 1). Only the rate display re-primes -
        a rate averaged over a gap is meaningless, the bytes are not.
        """
        current_time = time.monotonic()
        sample_mono, sample_wall = sample_time if sample_time else (current_time, time.time())

        if not current_counters:
            self._set_live_rates_zero()
            self.display_speed_updated.emit(0.0, 0.0)
            return

        if not self.last_interface_counters:
            self.last_check_time = current_time
            self.last_interface_counters = current_counters
            self._last_sample_time = (sample_mono, sample_wall)
            if self.widget_state:
                # No interval yet: this only primes the history writer's counter baselines.
                self.widget_state.add_net_sample(sample_wall, 1, {}, counters=current_counters,
                                                 if_stats=if_stats)
            if self._launch_counters is None and not self._launch_reconciled:
                self._launch_counters = (current_counters, sample_wall)
                self._maybe_reconcile_launch()
            return

        time_diff = current_time - self.last_check_time
        update_interval = self.config.get("update_rate", 1.0)

        if time_diff < (update_interval * 0.5):
            return

        # Resolve the primary (auto mode; cached, at most every 15 s) once for both aggregations.
        if self.config.get("interface_mode", "auto") == "auto":
            self._update_primary_interface_name()

        # --- 1. The odometer: exact bytes, every poll, gap or not -------------------------------
        self._maybe_reconcile_launch()   # no-op unless launch had to wait for the odometer to load
        last_mono, last_wall = self._last_sample_time or (self.last_check_time, sample_wall)
        # The cap's elapsed is the SAMPLING span, and the longer of the two clocks: the monotonic
        # clock need not advance across sleep, the wall clock can jump - either alone could clip
        # real bytes. A too-generous span only loosens the cap for that one poll.
        sample_elapsed = max(sample_mono - last_mono, sample_wall - last_wall, 0.0)
        # The rate's span is the SAMPLING span too (monotonic only - a wall-clock jump must not move
        # a rate). The previous sample is always the rate baseline here: every path past the
        # half-interval gate re-baselines both. Dividing by the HANDLING span instead turned any stall
        # on the monitor thread between sampling and emitting (a WMI query, an LHM connect attempt)
        # into one tick shown too high and the next too low (PR #276 review). Without a sample time
        # (direct callers) this equals time_diff.
        rate_span = (sample_mono - last_mono) if self._last_sample_time else time_diff
        prev_counters = self.last_interface_counters
        # From here on this poll's counters ARE the next baseline, whatever fails: the sample time,
        # the handling time and the counters move on together, in the one finally below. Never
        # double-count - a sink that fails loses this one poll's bytes (logged), it does not count
        # them again next poll. They used to be re-baselined in two places (the time after the
        # odometer, the counters at the very end), so an exception in between left them out of
        # step and the next poll double-counted and showed a 2x rate (PR #276 re-review).
        try:
            byte_deltas = self._odometer_byte_deltas(current_counters, sample_elapsed)
            if self.receivers(self.transfer_sampled):
                speed = constants.network.speed
                limit = max(speed.RATE_VALIDITY_MIN_SECONDS, update_interval * speed.RATE_VALIDITY_POLL_MULTIPLE)
                span = rate_span if 0 < rate_span and sample_elapsed <= limit else 0.0
                self.transfer_sampled.emit(sample_mono, span, byte_deltas,
                                           self.monitored_interface_names(current_counters))
            if self.widget_state:
                # Same interface selection as the display, but raw deltas, not rates. Gated on
                # byte_deltas, NOT on the display data: a rate over the ceiling is display-dropped,
                # its bytes are real (#13). The window began at the previous sample: bytes are
                # charged to the period it began in.
                if byte_deltas:
                    holding = self._awaiting_first_primary()
                    if holding:
                        # No primary yet, so auto mode cannot tell which adapter it meters: hold the
                        # deltas and charge the primary's share once it resolves (D1). counters=None:
                        # handing the odometer this poll's counters would let its 30 s persist replace
                        # the PREVIOUS session's snapshot - a quit or crash before a route appears would
                        # then lose that closed window, the held bytes and the next launch's recovery.
                        # Kept as it was, the snapshot still pairs the stored total (nothing added).
                        self._hold_unrouted(byte_deltas, last_wall)
                        charge = (0.0, 0.0)
                    else:
                        self._flush_unrouted_backlog()
                        charge = self._aggregate_for_odometer(byte_deltas)
                    self._write_byte_sink(
                        "data-usage odometer", self.widget_state.add_usage_bytes,
                        *charge, counters=None if holding else current_counters,
                        sampled_at=sample_wall, window_start=last_wall,
                        primary=self._odometer_primary())
                # v8 history: every interface's exact delta over the measured span (ending at this
                # sample), gap or not - the writer flags a long interval rather than dropping bytes.
                self._write_byte_sink(
                    "network history", self.widget_state.add_net_sample,
                    sample_wall, sample_elapsed * 1000.0, byte_deltas,
                    counters=current_counters, if_stats=if_stats)

            # --- 2. The rate display ---------------------------------------------------------
            self._update_rate_display(current_counters, prev_counters, time_diff, rate_span,
                                      update_interval)
        finally:
            self._last_sample_time = (sample_mono, sample_wall)
            self.last_check_time = current_time
            self.last_interface_counters = current_counters

    def _write_byte_sink(self, sink: str, write: Any, *args: Any, **kwargs: Any) -> None:
        """Hand one poll's bytes to one sink. A failure costs that sink this poll only - the
        baselines still advance - and is logged, naming the sink, every time it happens."""
        try:
            write(*args, **kwargs)
        except Exception as e:
            self.logger.warning("Network bytes for this poll were not recorded in the %s: %s",
                                sink, e, exc_info=True)

    @staticmethod
    def _spike_baseline_len(update_interval: Any) -> int:
        """Polls in the spike filter's rolling baseline at this update rate: SPIKE_BASELINE_SAMPLES,
        or enough polls to span SPIKE_BASELINE_MIN_SECONDS when the rate is faster than 1 s (0.5 s,
        #456 -> 40) - the baseline is a time window, not a poll count, at sub-second rates."""
        spd = constants.network.speed
        poll = resolve_poll_interval_seconds(update_interval)
        return max(spd.SPIKE_BASELINE_SAMPLES, int(math.ceil(spd.SPIKE_BASELINE_MIN_SECONDS / poll)))

    def _update_rate_display(self, current_counters: Dict[str, Any], prev_counters: Dict[str, Any],
                             time_diff: float, rate_span: float, update_interval: float) -> None:
        """The rate display for one poll: re-prime across gaps, else per-interface rates over
        ``rate_span`` (the sampling span) against ``prev_counters``. Never re-baselines - the
        caller does, in one place, even if this raises."""
        _spd = constants.network.speed
        validity_threshold = max(_spd.RATE_VALIDITY_MIN_SECONDS, update_interval * _spd.RATE_VALIDITY_POLL_MULTIPLE)

        if time_diff > validity_threshold:
            self.repriming_needed = 2
            self._set_live_rates_zero()
            self.display_speed_updated.emit(0.0, 0.0)
            return

        if self.repriming_needed > 0:
            self._set_live_rates_zero()
            self.display_speed_updated.emit(0.0, 0.0)
            self.repriming_needed -= 1
            return

        self.current_speed_data.clear()
        # The MEASURED per-interface rates, before the spike filter. History stores these: the
        # filter's substitute (2x the rolling baseline) is a number nobody measured, and it fires
        # on exactly the bursts a user would later dispute (database-v8-final.md 0.1). The display
        # (current_speed_data -> widget text, mini graph, in-memory session deques) stays smoothed.
        measured_speed_data: Dict[str, Tuple[float, float]] = {}

        baseline_len = self._spike_baseline_len(update_interval)
        for name, current in current_counters.items():
            last = prev_counters.get(name)
            if last:
                # Per-direction counter-reset/wrap guard: a reset in ONE direction must not
                # discard the OTHER direction's real bytes - they're independent counters.
                up_diff = max(0, current.bytes_sent - last.bytes_sent)
                down_diff = max(0, current.bytes_recv - last.bytes_recv)

                safe_time_diff = max(rate_span, constants.network.speed.MIN_TIME_DIFF)
                up_speed_bps = int(up_diff / safe_time_diff)
                down_speed_bps = int(down_diff / safe_time_diff)

                max_speed_bps = constants.network.interface.MAX_REASONABLE_SPEED_BPS

                # NOTE: rely ONLY on this absolute ceiling; do not cap by
                # psutil.net_if_stats()[name].speed. On Windows that per-interface
                # link speed is unreliable for multi-gigabit / 10GbE adapters (often a
                # wrong or half rate), which silently dropped every real sample above it
                # and displayed a constant 0 (issue #154). Real counter glitches are
                # still caught here and by the rolling-average spike filter below.
                if up_speed_bps > max_speed_bps or down_speed_bps > max_speed_bps:
                    continue

                final_up_speed_bps = up_speed_bps
                final_down_speed_bps = down_speed_bps

                if name not in self.recent_speeds:
                    from collections import deque
                    self.recent_speeds[name] = deque(maxlen=baseline_len)
                elif self.recent_speeds[name].maxlen != baseline_len:
                    # The update rate changed: keep the newest samples, resize to the new rate's window.
                    from collections import deque
                    self.recent_speeds[name] = deque(self.recent_speeds[name], maxlen=baseline_len)

                recent_history = self.recent_speeds[name]
                if recent_history and len(recent_history) >= 5:
                    recent_ups = [s[0] for s in recent_history]
                    recent_downs = [s[1] for s in recent_history]

                    recent_up_avg = sum(sorted(recent_ups)[1:-1]) / max(1, len(recent_ups) - 2) if len(recent_ups) > 2 else sum(recent_ups) / len(recent_ups)
                    recent_down_avg = sum(sorted(recent_downs)[1:-1]) / max(1, len(recent_downs) - 2) if len(recent_downs) > 2 else sum(recent_downs) / len(recent_downs)

                    # Cap an ISOLATED over-threshold sample (a likely counter glitch), but let a
                    # SUSTAINED jump through after one poll - a 2nd consecutive over-threshold sample is
                    # a real ramp, not a glitch, and must not stay pinned at 2x baseline (#5).
                    streak = self._spike_streak.setdefault(name, [0, 0])
                    if recent_up_avg > 1000 and final_up_speed_bps > recent_up_avg * 5.0:
                        if streak[0] == 0:
                            final_up_speed_bps = int(recent_up_avg * 2.0)
                        streak[0] += 1
                    else:
                        streak[0] = 0

                    if recent_down_avg > 1000 and final_down_speed_bps > recent_down_avg * 5.0:
                        if streak[1] == 0:
                            final_down_speed_bps = int(recent_down_avg * 2.0)
                        streak[1] += 1
                    else:
                        streak[1] = 0

                self.current_speed_data[name] = (final_up_speed_bps, final_down_speed_bps)
                measured_speed_data[name] = (up_speed_bps, down_speed_bps)
                self.recent_speeds[name].append((up_speed_bps, down_speed_bps))

        agg_upload, agg_download = self._aggregate_for_display(self.current_speed_data, resolve_primary=False)
        self.live_rates = (dict(self.current_speed_data), measured_speed_data, (agg_upload, agg_download),
                           self._aggregate_for_display(measured_speed_data, resolve_primary=False))

        if self.current_speed_data and self.widget_state:
            self.widget_state.add_speed_data(self.current_speed_data, aggregated_up=agg_upload,
                                             aggregated_down=agg_download, persist_data=measured_speed_data)

        upload_mbps = (agg_upload * 8) / 1_000_000
        download_mbps = (agg_download * 8) / 1_000_000

        self.display_speed_updated.emit(upload_mbps, download_mbps)


    def _set_live_rates_zero(self) -> None:
        """The widget is about to show 0 (re-prime / gap / no counters): so does the endpoint."""
        self.live_rates = ({}, {}, (0.0, 0.0), (0.0, 0.0))


    def monitored_interface_names(self, per_interface: Dict[str, Any]) -> set:
        """The interfaces of ``per_interface`` the current mode aggregates - the same selection as
        _aggregate_for_display, as names (the metrics endpoint's per-interface series)."""
        mode = self.config.get("interface_mode", "auto")
        names = set(per_interface)
        if mode == "selected":
            return names & set(self.config.get("selected_interfaces", []))
        if mode == "auto":
            return names & {self.primary_interface} if self.primary_interface else set()
        if mode == "all_physical":
            return names & self._physical_names(per_interface)
        return names


    def _odometer_byte_deltas(self, current_counters: Dict[str, Any],
                              elapsed_s: float) -> Dict[str, Tuple[float, float]]:
        """Exact per-interface byte deltas since the previous sample, for the usage odometer.

        Pre-spike-filter (the filter caps bursts for DISPLAY; a data cap must count them), with two
        guards: the per-direction negative-diff clamp (NICs restart their counters without a
        reboot - finding 6) and a ceiling of MAX_REASONABLE_SPEED_BPS x elapsed per direction, so
        one garbage counter jump cannot add unbounded phantom gigabytes (finding 4).
        """
        elapsed = max(elapsed_s, constants.network.speed.MIN_TIME_DIFF)
        deltas: Dict[str, Tuple[float, float]] = {}
        clipped = False
        for name, current in current_counters.items():
            last = self.last_interface_counters.get(name)
            if not last:
                continue
            up, c1 = usage_snapshot.cap_delta(float(max(0, current.bytes_sent - last.bytes_sent)), elapsed)
            down, c2 = usage_snapshot.cap_delta(float(max(0, current.bytes_recv - last.bytes_recv)), elapsed)
            clipped = clipped or c1 or c2
            deltas[name] = (up, down)
        if clipped:
            if not self._odometer_cap_warned:
                self._odometer_cap_warned = True
                self.logger.warning(
                    "Odometer sanity cap: a counter jump implied more than %.0f Gbps over %.1f s and "
                    "was clipped (a driver counter glitch). Logged once per session.",
                    constants.network.interface.MAX_REASONABLE_SPEED_BPS * 8 / 1e9, elapsed)
            else:
                self.logger.debug("Odometer sanity cap clipped another counter jump (%.1f s).", elapsed)
        return deltas


    def _odometer_primary(self) -> Optional[str]:
        """Auto mode: the interface the odometer meters this poll (persisted in the launch snapshot,
        so the next launch only recovers a window metered on the same adapter). None otherwise."""
        if self.config.get("interface_mode", "auto") != "auto":
            return None
        return self.primary_interface or self._last_known_primary


    def _aggregate_for_odometer(self, byte_deltas: Dict[str, Tuple[float, float]]) -> Tuple[float, float]:
        """The display's interface selection, with one difference in auto mode: when the routing
        lookup currently finds NO primary, fall back to the last one it did find. Waking from
        standby is exactly when the lookup fails (the route is not back yet) and exactly when the
        poll carries the whole standby window's bytes; attributing them to nothing would discard
        what the count-across-gaps fix just recovered. With truly no route, that adapter's delta is
        whatever it really moved - still this PC's traffic on the interface auto mode meters."""
        if (self.config.get("interface_mode", "auto") == "auto" and self.primary_interface is None
                and self._last_known_primary):
            return byte_deltas.get(self._last_known_primary, (0.0, 0.0))
        return self._aggregate_for_display(byte_deltas, resolve_primary=False)


    def _awaiting_first_primary(self) -> bool:
        """Auto mode, and the routing lookup has not found a primary even once this session."""
        return self.config.get("interface_mode", "auto") == "auto" and self._odometer_primary() is None


    def _hold_unrouted(self, byte_deltas: Dict[str, Tuple[float, float]], window_start: float) -> None:
        if self._unrouted_since is None:
            self._unrouted_since = window_start
        for name, (up, down) in byte_deltas.items():
            acc = self._unrouted_deltas.setdefault(name, [0.0, 0.0])
            acc[0] += up
            acc[1] += down


    def _flush_unrouted_backlog(self) -> None:
        """Charge the bytes held while no primary existed (D1), once, now that one does. Only what
        the current mode meters is charged - in auto mode the newly found primary, i.e. the adapter
        that was coming up while it had no route yet. Before this, those polls aggregated to
        nothing, and an autostart at sign-in with Wi-Fi still connecting lost them."""
        if not self._unrouted_deltas:
            return
        held = {name: (v[0], v[1]) for name, v in self._unrouted_deltas.items()}
        since, self._unrouted_deltas, self._unrouted_since = self._unrouted_since, {}, None
        up, down = self._aggregate_for_odometer(held)
        if up or down:
            # counters=None: the odometer is already paired with the latest polled counters.
            self._write_byte_sink("data-usage odometer", self.widget_state.add_usage_bytes,
                                  up, down, counters=None, window_start=since,
                                  primary=self._odometer_primary())
            self.logger.info("Primary interface found: counted %.1f MB up / %.1f MB down that moved "
                             "before it had a route.", up / 1e6, down / 1e6)


    def _maybe_reconcile_launch(self) -> None:
        """Same-boot launch reconciliation (audit item 2), at most once per session.

        Adds the bytes that moved between the persisted counter snapshot and this session's FIRST
        counters - the traffic that happened while the app was not running. If the odometer has not
        loaded yet it keeps the launch counters and retries next poll: the live polls count from the
        launch counters onward, so reconciling against them later neither gaps nor double-counts.
        """
        if self._launch_reconciled or self._launch_counters is None or not self.widget_state:
            return
        snapshot = self.widget_state.get_usage_launch_snapshot()
        if snapshot is None:
            return  # odometer not loaded yet - retry next poll
        auto = self.config.get("interface_mode", "auto") == "auto"
        if auto and isinstance(snapshot, dict) and snapshot:
            self._update_primary_interface_name()
            if self._odometer_primary() is None:
                # No route yet (autostart at sign-in, Wi-Fi still connecting): which adapter auto
                # meters is unknown, and comparing the snapshot's primary with None skipped the
                # recovery outright (D1). Keep the launch counters and retry every poll until the
                # primary first resolves; the live polls hold their bytes meanwhile, so nothing
                # between the launch counters and that moment is lost or counted twice.
                if not self._launch_wait_logged:
                    self._launch_wait_logged = True
                    self.logger.info("Launch reconciliation waits for the primary interface (no route yet).")
                return
        counters, sampled_at = self._launch_counters
        self._launch_reconciled = True
        self._launch_counters = None
        # Live polls already handed the odometer newer counters (the reconcile waited above, or for
        # the odometer to load): pairing its total with the launch counters now would be stale.
        stale_counters = self.last_interface_counters is not counters
        if not isinstance(snapshot, dict):
            return
        deltas, reason = usage_snapshot.reconcile_deltas(
            snapshot, counters, usage_snapshot.current_boot_time(), sampled_at)
        # Scope: only what the CURRENT interface mode meters, aggregated exactly like a live poll.
        if auto:
            self._update_primary_interface_name()
            current_primary = self._odometer_primary()
            if deltas and snapshot.get("primary") != current_primary:
                # Auto meters ONE interface. If it is not the one the snapshot was metered on, the
                # closed window's traffic may have gone over the old one - charging this adapter's
                # whole counter delta could overcount (traffic auto would never have metered).
                self.logger.info("Launch reconciliation skipped: the primary interface changed while "
                                 "the app was not running (%s -> %s).",
                                 stable_pseudonym(snapshot.get("primary")), stable_pseudonym(current_primary))
                deltas, reason = {}, "primary interface changed"
        up, down = self._aggregate_for_odometer(deltas) if deltas else (0.0, 0.0)
        # Always hand over the launch counters, even when nothing is recovered, so the snapshot the
        # odometer persists next matches the total it holds. The window began at the snapshot.
        if not stale_counters:
            self.widget_state.add_usage_bytes(up, down, counters=counters, sampled_at=sampled_at,
                                              window_start=snapshot.get("ts"),
                                              primary=self._odometer_primary())
        elif up or down:
            self.widget_state.add_usage_bytes(up, down, counters=None, window_start=snapshot.get("ts"),
                                              primary=self._odometer_primary())
        if up or down:
            self.logger.info("Launch reconciliation (%s): recovered %.1f MB up / %.1f MB down that "
                             "moved while the app was not running.", reason, up / 1e6, down / 1e6)
        elif snapshot:
            self.logger.info("Launch reconciliation: nothing recovered (%s).", reason)


    def get_active_interfaces(self) -> List[str]:
        """Returns active interface names."""
        if not self.current_speed_data:
            return []
        return [name for name, (up_speed, down_speed) in self.current_speed_data.items() if up_speed > 1.0 or down_speed > 1.0]


    def _aggregate_for_display(self, per_interface_speeds: Dict[str, Tuple[float, float]],
                               resolve_primary: bool = True) -> Tuple[float, float]:
        """Aggregates speeds based on mode. `resolve_primary=False` reuses the already-
        resolved primary interface (auto mode) without re-running the blocking routing
        lookup - used for the second (byte-delta) aggregation in the same poll."""
        mode = self.config.get("interface_mode", "auto")

        if mode == "selected":
            selected = self.config.get("selected_interfaces", [])
            total_up = sum(up for name, (up, down) in per_interface_speeds.items() if name in selected)
            total_down = sum(down for name, (up, down) in per_interface_speeds.items() if name in selected)
            return total_up, total_down

        elif mode == "auto":
            if resolve_primary:
                self._update_primary_interface_name()
            return per_interface_speeds.get(self.primary_interface, (0.0, 0.0)) if self.primary_interface else (0.0, 0.0)

        elif mode == "all_physical":
            names = self._physical_names(per_interface_speeds)
            total_up = sum(up for name, (up, down) in per_interface_speeds.items() if name in names)
            total_down = sum(down for name, (up, down) in per_interface_speeds.items() if name in names)
            return total_up, total_down

        elif mode in ("all_virtual", "virtual"):
            # Sum every interface (physical + virtual). Both names are accepted: the settings
            # page persists "all_virtual"; "virtual" is the legacy/docs alias.
            return self._sum_all(per_interface_speeds)

        else:
            self.logger.warning("Unknown interface_mode %r; summing all interfaces as a fallback.", mode)
            return self._sum_all(per_interface_speeds)


    def _interface_kind(self, name: str) -> str:
        exclusions = self.config.get("excluded_interfaces", constants.network.interface.DEFAULT_EXCLUSIONS)
        return self.interface_classifier.kind(name, exclusions)

    def _physical_names(self, per_interface: Dict[str, Any]) -> set:
        """The interfaces all_physical sums. Classified by the shared adapter classifier (OS
        hardware flag + ifType, then names) - so a VPN / vEthernet / host-only adapter whose bytes
        already ride the real NIC is no longer counted twice. If NOTHING on the machine is physical
        (a VM guest NIC the OS doesn't flag as hardware) it falls back to every non-pseudo adapter,
        so the mode never reads zero forever - but never one KNOWN to be a VPN or tunnel (keyword,
        or tunnel/PPP/virtual ifType), so the fallback can't bring the double count back. The
        fallback looks at all live counters, so the display and the odometer aggregation of the
        same poll pick the same set."""
        iface = constants.network.interface
        live = set(per_interface) | set(self.last_interface_counters)
        physical = {n for n in live if self._interface_kind(n) == iface.KIND_PHYSICAL}
        if physical:
            return physical
        exclusions = self.config.get("excluded_interfaces", iface.DEFAULT_EXCLUSIONS)
        return {n for n in live if self.interface_classifier.fallback_eligible(n, exclusions)}

    def _sum_all(self, per_interface_speeds: Dict[str, Tuple[float, float]]) -> Tuple[float, float]:
        """Sums all speeds."""
        total_up = sum(up for up, down in per_interface_speeds.values())
        total_down = sum(down for up, down in per_interface_speeds.values())
        return total_up, total_down


    _PRIMARY_REFRESH_SEC: float = 15.0  # how often the routing lookup may actually run

    def _update_primary_interface_name(self) -> None:
        """Resolve the primary (routing) interface, CACHED so the blocking lookup
        (`get_primary_interface_name()` does a UDP connect + `net_if_addrs`) runs at most
        every _PRIMARY_REFRESH_SEC instead of every poll - keeping the GUI thread
        responsive in the default 'auto' mode (H1). A NIC change is picked up within the
        refresh window (the speed briefly attributes to the old primary)."""
        now = time.monotonic()
        # Throttle on ELAPSED TIME ALONE. This used to also require `primary_interface is not None`,
        # which meant the cache stopped applying in exactly the case it was built for: with no route
        # (offline, VPN dropping, waking up), the lookup returns None, so the guard fell through and
        # the blocking UDP connect + net_if_addrs ran on EVERY poll instead of every 15s - and logged
        # a warning each time. One reporter's bundle was 137,497 of 139,638 lines from that single
        # call (#260). `last_primary_check_time` starts at 0.0, so the first lookup still runs at once.
        if (now - self.last_primary_check_time) < self._PRIMARY_REFRESH_SEC:
            return
        self.last_primary_check_time = now
        previous = self.primary_interface
        try:
            self.primary_interface = get_primary_interface_name()
        except Exception:
            self.primary_interface = None
        if self.primary_interface is not None:
            self._last_known_primary = self.primary_interface
        if previous != self.primary_interface:
            # Log a STABLE pseudonym, never the raw friendly name: users rename
            # adapters to personal/site labels and this INFO line ships in support
            # bundles (v2.1.5 item 7). Same hash ObfuscatingFormatter uses to scrub
            # historical lines, so old and new lines still correlate (#263).
            if previous is None and not getattr(self, "_primary_logged", False):
                # The first resolution at startup is not a change: no "None -> X". Only the FIRST
                # one - a later None -> X (link back up) is a real change and keeps its wording.
                self.logger.info("Primary network interface: %s", stable_pseudonym(self.primary_interface))
            else:
                self.logger.info(
                    "Primary network interface changed: %s -> %s",
                    stable_pseudonym(previous), stable_pseudonym(self.primary_interface),
                )
            self._primary_logged = True
            try:
                self.primary_interface_changed.emit()
            except Exception:
                pass


    def current_primary_interface(self) -> Optional[str]:
        """The routing (internet-facing) interface, through the same 15 s cache auto mode uses.
        Resolves on first call in any mode, so the Settings picker can mark it."""
        self._update_primary_interface_name()
        return self.primary_interface

    def get_available_interfaces(self) -> List[str]:
        """Returns available interfaces for UI."""
        try:
            # Every live adapter except loopback / the IPv6 shims. VPNs and virtual adapters are
            # listed (the picker groups them under their own header) so selected mode can pick them.
            all_if = psutil.net_io_counters(pernic=True).keys()
            pseudo = constants.network.interface.KIND_PSEUDO
            return sorted([n for n in all_if if self._interface_kind(n) != pseudo])
        except Exception:
            return []


    def apply_config(self, config: Dict[str, Any]) -> None:
        """Applies configuration."""
        self.config = config.copy()


    def cleanup(self) -> None:
        """Cleanup resources: disconnect every signal wired in set_view()."""
        if self.view:
            try:
                self.display_speed_updated.disconnect(self.view.update_display_speeds)
                for sig, slot in (
                    (self.cpu_usage_updated, 'update_cpu_usage'),
                    (self.gpu_usage_updated, 'update_gpu_usage'),
                    (self.cpu_temp_updated, 'update_cpu_temp'),
                    (self.gpu_temp_updated, 'update_gpu_temp'),
                    (self.cpu_power_updated, 'update_cpu_power'),
                    (self.gpu_power_updated, 'update_gpu_power'),
                    (self.ram_info_updated, 'update_ram_info'),
                    (self.vram_info_updated, 'update_vram_info'),
                    (self.network_identity_updated, 'update_network_identity'),
                    (self.primary_interface_changed, 'invalidate_latency_gateway'),
                ):
                    if hasattr(self.view, slot):
                        sig.disconnect(getattr(self.view, slot))
            except (TypeError, RuntimeError):
                pass
            self.view = None
        # REBIND, never clear in place: the odometer holds the last poll's counters dict as its
        # launch-recovery snapshot, and the final persist runs AFTER this (widget_state.cleanup).
        # Clearing the shared dict persisted `"counters": {}`, so every launch after a clean exit
        # recovered nothing for the closed-app window.
        self.last_interface_counters = {}
