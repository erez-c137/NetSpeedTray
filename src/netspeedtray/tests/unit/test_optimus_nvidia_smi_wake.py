"""
Optimus wake (2.2.1): nvidia-smi goes through NVML, and asking a sleeping hybrid-laptop dGPU anything
powers it up - so the Automatic readout's 5 s nvidia-smi poll kept the dGPU awake for good (battery).

On a hybrid laptop (battery + NVIDIA + a GPU of another maker) nvidia-smi is asked for temperature /
power only while the dGPU is already awake by its own PDH engine utilization (PDH never wakes a GPU);
asleep, they read "—". The VRAM total is never a reason to call there (owner decision 2026-11-11:
zero wakes at app start) - DXGI's until an awake-time query brings nvidia-smi's. Desktops are
unchanged. A failing nvidia-smi backs off exponentially instead of retrying every 5 s forever.
"""
import subprocess
import time as _time
import types
from unittest.mock import MagicMock, patch

import pytest

# C8 review #5: each test runs without a vendor library AND with a fake NVML present (conftest).
pytestmark = pytest.mark.usefixtures("vendor_nvml_present")

from netspeedtray import constants
from netspeedtray.core import gpu_adapters
from netspeedtray.core import monitor_thread as mt
from netspeedtray.core.gpu_adapters import AdapterInfo
from netspeedtray.core.monitor_thread import StatsMonitorThread
from netspeedtray.utils import power_utils

MIB = 1024.0 * 1024.0
GIB = 1024 ** 3
IG_LUID, NV_LUID, BR_LUID = 0xD9C1, 0xAB01, 0xDD11
UHD = AdapterInfo("Intel(R) UHD Graphics", 0x8086, (0, IG_LUID), 128 * 2 ** 20, int(7.8 * GIB), False)
APU = AdapterInfo("AMD Radeon(TM) Graphics", 0x1002, (0, IG_LUID), 512 * 2 ** 20, int(15 * GIB), False)
RTX = AdapterInfo("NVIDIA GeForce RTX 4060 Laptop GPU", 0x10DE, (0, NV_LUID), 8 * GIB, int(7.8 * GIB), False)
BRD = AdapterInfo("Microsoft Basic Render Driver", 0x1414, (0, BR_LUID), 0, int(7.8 * GIB), True)
SMI = "52, 8188, 21.5\n"
DXGI_TOTAL_MIB = 8 * 1024.0


def _eng(luid_low, pid, eng=0):
    return f"pid_{pid}_luid_0x00000000_0x{luid_low:08X}_phys_0_eng_{eng}_engtype_3D"


def _inst(luid_low):
    return f"luid_0x00000000_0x{luid_low:08X}_phys_0"


IGPU_BUSY = {_eng(IG_LUID, 10): 25.0, _eng(NV_LUID, 11): 0.0}   # dGPU idle (asleep)
DGPU_BUSY = {_eng(IG_LUID, 10): 5.0, _eng(NV_LUID, 11): 40.0}   # a game on the dGPU


class Clock:
    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(mt, "time", types.SimpleNamespace(monotonic=c.monotonic, sleep=_time.sleep,
                                                          time=_time.time))
    return c


def _thread(adapters, battery, monkeypatch, smi=SMI, mobile=True, ac=1):
    monkeypatch.setattr(gpu_adapters, "enumerate_adapters", lambda: list(adapters))
    monkeypatch.setattr(power_utils, "ac_line_status", lambda: ac)
    monkeypatch.setattr(power_utils, "battery_presence", lambda: battery)
    monkeypatch.setattr(power_utils, "platform_is_mobile", lambda: mobile)
    t = StatsMonitorThread(interval=1.0)
    t.logger = MagicMock()
    t._gpu_query = 123
    t._gpu_util_counter, t._gpu_vram_counter, t._gpu_shared_counter = 1, 2, 3
    t._nvidia_smi_path = "C:/fake/nvidia-smi.exe"
    t._run_child = MagicMock(return_value=smi)
    t._wmi_ohm = False
    t._lhm_http = MagicMock()
    t._lhm_http.get_snapshot.return_value = None
    t._init_power_query = MagicMock()
    t._power_query = None
    t._gpu_adapters = list(adapters)
    t.config = dict(t.config or {}, gpu_adapter="")
    return t


def _tick(t, clock, util, temp=True, power=True):
    luids = sorted({gpu_adapters.pdh_instance_luid(k) for k in util} - {None})
    dedicated = {_inst(l[1]): 100 * MIB for l in luids}
    with patch("win32pdh.CollectQueryData"), \
         patch("win32pdh.GetFormattedCounterArray", side_effect=[util, dedicated, {}]), \
         patch.object(mt.psutil, "virtual_memory", return_value=types.SimpleNamespace(total=32 * GIB)), \
         patch.object(StatsMonitorThread, "_init_ohm_wmi"):
        r = t._poll_gpu_hybrid(include_temp=temp, include_power=power)
    clock.t += 1.0
    return r


def _spawn_times(t, clock, utils):
    """Drive one tick per second over ``utils``; the tick indexes at which nvidia-smi ran."""
    out = []
    for i, util in enumerate(utils):
        before = t._run_child.call_count
        _tick(t, clock, util)
        if t._run_child.call_count > before:
            out.append(i)
    return out


# --- hybrid, dGPU asleep: nvidia-smi never wakes it --------------------------------------------

@pytest.mark.parametrize("igpu", [UHD, APU], ids=["intel", "amd_apu"])
def test_hybrid_idle_dgpu_no_nvidia_smi_spawns(q_app, monkeypatch, clock, igpu):
    t = _thread([igpu, RTX, BRD], True, monkeypatch)
    spawns = _spawn_times(t, clock, [IGPU_BUSY] * 120)
    # Owner decision 2026-11-11: ZERO wakes - not even one at app start for the VRAM total.
    assert spawns == []
    r = _tick(t, clock, IGPU_BUSY)
    assert (r.temp, r.power) == (None, None)        # asleep: "—", not a frozen reading
    assert r.vram_total == DXGI_TOTAL_MIB            # DXGI's total until nvidia-smi runs anyway
    # The dGPU wakes on its own: the awake-time query brings nvidia-smi's own total, and it stays.
    _spawn_times(t, clock, [DGPU_BUSY] * 2 + [IGPU_BUSY] * 30)
    assert _tick(t, clock, IGPU_BUSY).vram_total == 8188.0


def test_hybrid_idle_with_failing_nvidia_smi_takes_the_total_from_dxgi(q_app, monkeypatch, clock):
    t = _thread([UHD, RTX, BRD], True, monkeypatch)
    t._run_child.side_effect = subprocess.CalledProcessError(9, "nvidia-smi")
    spawns = _spawn_times(t, clock, [IGPU_BUSY] * 600)
    assert spawns == []                              # the total is never its own reason to wake it
    r = _tick(t, clock, IGPU_BUSY)
    assert r.vram_total == DXGI_TOTAL_MIB


# --- hybrid, dGPU busy: normal cadence, real readings -----------------------------------------

def test_hybrid_busy_dgpu_spawns_at_the_normal_cadence(q_app, monkeypatch, clock):
    t = _thread([UHD, RTX, BRD], True, monkeypatch)
    spawns = _spawn_times(t, clock, [DGPU_BUSY] * 30)
    assert spawns == [0, 5, 10, 15, 20, 25]
    r = _tick(t, clock, DGPU_BUSY)
    assert (r.temp, r.power) == (52.0, 21.5)


def test_hybrid_stops_querying_once_the_dgpu_goes_idle(q_app, monkeypatch, clock):
    t = _thread([UHD, RTX, BRD], True, monkeypatch)
    spawns = _spawn_times(t, clock, [DGPU_BUSY] * 10 + [IGPU_BUSY] * 120)
    hold = constants.gpu.HYBRID_DGPU_AWAKE_HOLD_SEC
    assert spawns and spawns[-1] <= 10 + hold        # within the hold, then quiet for good
    assert len(spawns) <= 2 + (10 + hold) / 5


@pytest.mark.parametrize("interval", [1.0, 2.0, 5.0, 10.0])
def test_our_own_wake_never_keeps_the_gate_open_at_any_update_rate(q_app, monkeypatch, clock, interval):
    """If querying a sleeping dGPU registered as engine activity, it would show in the PDH sample
    whose window holds the call - the next tick's, taken a full update interval later (10 s in Power
    Saver). That sample must not count (review of #500: a 2 s grace let it through at 2/5/10 s)."""
    t = _thread([UHD, RTX, BRD], True, monkeypatch)
    calls = []

    def run_child(*a, **k):
        calls.append(clock.t)
        return SMI
    t._run_child = MagicMock(side_effect=run_child)
    prev = None
    for _ in range(3):                     # a short job on the dGPU: the only real reason to call
        _tick(t, clock, DGPU_BUSY)
        clock.t += interval - 1.0
    calls_from_the_job = len(calls)
    assert calls_from_the_job >= 1
    for _ in range(int(600 / interval)):
        blip = bool(calls) and prev is not None and prev <= calls[-1] < clock.t
        prev = clock.t
        _tick(t, clock, DGPU_BUSY if blip else IGPU_BUSY)
        clock.t += interval - 1.0          # _tick advances 1 s
    # After the job: at most the calls the hold allows, then none - our own call never re-opens it.
    hold = max(constants.gpu.HYBRID_DGPU_AWAKE_HOLD_SEC, constants.gpu.HYBRID_DGPU_AWAKE_HOLD_WINDOWS * interval)
    assert len(calls) <= calls_from_the_job + hold / 5.0 + 1
    late = [c for c in calls if c > calls[0] + 3 * interval + hold + interval]
    assert late == []


@pytest.mark.parametrize("interval", [1.0, 2.0, 5.0, 10.0])
def test_a_busy_dgpu_keeps_its_readings_at_any_update_rate(q_app, monkeypatch, clock, interval):
    """Every sample after a call is ambiguous, so a busy dGPU is read at worst every other sample -
    and the readout never blinks to "—" while it stays busy."""
    t = _thread([UHD, RTX, BRD], True, monkeypatch)
    n = int(120 / interval)
    temps, spawns = [], 0
    for _ in range(n):
        before = t._run_child.call_count
        r = _tick(t, clock, DGPU_BUSY)
        clock.t += interval - 1.0
        spawns += t._run_child.call_count - before
        temps.append(r.temp)
    assert all(x == 52.0 for x in temps)
    # The 5 s cadence, plus at most one skipped (ambiguous) sample per call.
    assert spawns >= 120 / max(5.0 + interval, 2 * interval) - 1


def test_picked_dgpu_on_a_hybrid_is_left_asleep_too(q_app, monkeypatch, clock):
    t = _thread([UHD, RTX, BRD], True, monkeypatch)
    t.config = dict(t.config, gpu_adapter=RTX.name)
    assert _spawn_times(t, clock, [IGPU_BUSY] * 60) == []
    r = _tick(t, clock, IGPU_BUSY)
    assert (r.temp, r.power, r.vram_total) == (None, None, DXGI_TOTAL_MIB)
    t._run_child.return_value = f"{RTX.name}, 52, 8188, 21.5\n"
    spawns = _spawn_times(t, clock, [DGPU_BUSY] * 11)
    assert spawns == [0, 5, 10]


# --- desktops / NVIDIA-only laptops: unchanged ----------------------------------------------------

@pytest.mark.parametrize("adapters,battery", [
    ([RTX, BRD], False),          # desktop, NVIDIA only
    ([UHD, RTX, BRD], False),     # desktop with the iGPU enabled: its dGPU never sleeps
    ([RTX, BRD], True),           # NVIDIA-only (MUX / dGPU mode) laptop
], ids=["desktop", "desktop_igpu_enabled", "nvidia_only_laptop"])
def test_non_hybrid_keeps_the_5s_cadence_even_when_idle(q_app, monkeypatch, clock, adapters, battery):
    t = _thread(adapters, battery, monkeypatch)
    spawns = _spawn_times(t, clock, [IGPU_BUSY] * 30)
    assert spawns == [0, 5, 10, 15, 20, 25]
    r = _tick(t, clock, IGPU_BUSY)
    assert (r.temp, r.power) == (52.0, 21.5)


# --- failure backoff ---------------------------------------------------------------------------

def test_failing_nvidia_smi_backs_off_and_logs_once(q_app, monkeypatch, clock):
    t = _thread([RTX, BRD], False, monkeypatch)
    t._run_child.side_effect = subprocess.TimeoutExpired("nvidia-smi", 1.5)
    spawns = _spawn_times(t, clock, [IGPU_BUSY] * 900)
    # 10, 20, 40, 80, 160, then 300 s apart - not every 5 s (180 calls) forever.
    assert spawns == [0, 10, 30, 70, 150, 310, 610]
    infos = [c for c in t.logger.info.call_args_list if "nvidia-smi failed" in c.args[0]]
    assert len(infos) == 1
    r = _tick(t, clock, IGPU_BUSY)
    assert (r.temp, r.power, r.vram_total) == (None, None, DXGI_TOTAL_MIB)   # DXGI's total, not N/A

    # It answers again: the streak ends, the normal cadence and the readings are back.
    t._run_child.side_effect = None
    t._run_child.return_value = SMI
    clock.t += 400
    spawns = _spawn_times(t, clock, [IGPU_BUSY] * 11)
    assert spawns == [0, 5, 10]
    assert t._nvidia_fail_streak == 0


def test_picked_card_failure_backs_off_too(q_app, monkeypatch, clock):
    t = _thread([RTX, BRD], False, monkeypatch)
    t.config = dict(t.config, gpu_adapter=RTX.name)
    t._run_child.side_effect = subprocess.CalledProcessError(9, "nvidia-smi")
    assert _spawn_times(t, clock, [IGPU_BUSY] * 100) == [0, 10, 30, 70]


# --- the hover list still never spawns -----------------------------------------------------------

def test_the_gpu_list_never_spawns_on_a_hybrid(q_app, monkeypatch, clock):
    t = _thread([UHD, RTX, BRD], True, monkeypatch)
    _tick(t, clock, DGPU_BUSY)
    t._run_child.reset_mock()
    t._run_child.side_effect = AssertionError("the GPU list started nvidia-smi")
    for _ in range(10):
        t._gpu_cards(include_temp=True, include_power=True)
        clock.t += 1.0
    t._run_child.assert_not_called()


# --- review of #500: what is (not) a hybrid ------------------------------------------------------

def test_a_desktop_ups_reported_as_a_battery_is_not_a_laptop(q_app, monkeypatch, clock):
    """GetSystemPowerStatus reports a USB-HID UPS as a system battery; the platform role says desktop."""
    t = _thread([UHD, RTX, BRD], True, monkeypatch, mobile=False)
    assert _spawn_times(t, clock, [IGPU_BUSY] * 11) == [0, 5, 10]


def test_an_unknown_battery_state_is_not_cached(q_app, monkeypatch, clock):
    t = _thread([UHD, RTX, BRD], None, monkeypatch)          # BatteryFlag 255: Windows cannot say yet
    assert _spawn_times(t, clock, [IGPU_BUSY] * 6) == [0, 5]  # as before meanwhile
    monkeypatch.setattr(power_utils, "battery_presence", lambda: True)
    clock.t += 10
    assert _spawn_times(t, clock, [IGPU_BUSY] * 30) == []     # now known: a hybrid, left asleep


def test_a_display_on_the_dgpu_outputs_keeps_the_old_cadence(q_app, monkeypatch, clock):
    """A monitor wired to the dGPU's own port keeps it awake anyway: nothing to save, keep readings."""
    t = _thread([UHD, RTX._replace(outputs=1), BRD], True, monkeypatch)
    assert _spawn_times(t, clock, [IGPU_BUSY] * 11) == [0, 5, 10]


@pytest.mark.parametrize("missing", ["counter", "read"])
def test_no_utilization_to_judge_by_fails_open_and_logs_once(q_app, monkeypatch, clock, missing):
    t = _thread([UHD, RTX, BRD], True, monkeypatch)
    if missing == "counter":
        t._gpu_util_counter = None       # the array read is skipped
        arrays = []
    else:
        arrays = [RuntimeError("PDH_CSTATUS_INVALID_DATA")]
    spawns = []
    for i in range(11):
        before = t._run_child.call_count
        with patch("win32pdh.CollectQueryData"), \
             patch("win32pdh.GetFormattedCounterArray",
                   side_effect=arrays + [{_inst(NV_LUID): 100 * MIB}, {}]), \
             patch.object(mt.psutil, "virtual_memory", return_value=types.SimpleNamespace(total=32 * GIB)), \
             patch.object(StatsMonitorThread, "_init_ohm_wmi"):
            r = t._poll_gpu_hybrid(include_temp=True, include_power=True)
        clock.t += 1.0
        if t._run_child.call_count > before:
            spawns.append(i)
    # A failed read (the counter exists) is a blip for its first poll - no verdict yet, so closed, like
    # the settling sample (R1, 2.2.1) - and fails open from the second in a row. No counter: at once.
    assert spawns == ([0, 5, 10] if missing == "counter" else [1, 6]) and r.temp == 52.0
    logs = [c for c in t.logger.info.call_args_list if "utilization unavailable" in c.args[0]]
    assert len(logs) == 1


def _blind_spawns(t, clock, seconds):
    t._gpu_util_counter = None           # no \GPU Engine counter: nothing to judge "awake" by
    spawns = []
    for i in range(seconds):
        before = t._run_child.call_count
        with patch("win32pdh.CollectQueryData"),              patch("win32pdh.GetFormattedCounterArray", side_effect=[{_inst(NV_LUID): 100 * MIB}, {}]),              patch.object(mt.psutil, "virtual_memory", return_value=types.SimpleNamespace(total=32 * GIB)),              patch.object(StatsMonitorThread, "_init_ohm_wmi"):
            r = t._poll_gpu_hybrid(include_temp=True, include_power=True)
        clock.t += 1.0
        if t._run_child.call_count > before:
            spawns.append(i)
    return spawns, r


@pytest.mark.parametrize("ac, expected", [
    (1, list(range(0, 91, 5))),           # on AC: every 5 s, as before
    (0, [0, 30, 60, 90]),                 # on battery: every 30 s (owner decision 2026-11-11)
    (255, list(range(0, 91, 5))),         # unknown power source: as on AC
    (None, list(range(0, 91, 5))),        # unreadable: as on AC
], ids=["ac", "battery", "unknown", "unreadable"])
def test_the_blind_fallback_polls_slower_on_battery(q_app, monkeypatch, clock, ac, expected):
    t = _thread([UHD, RTX, BRD], True, monkeypatch, ac=ac)
    spawns, r = _blind_spawns(t, clock, 91)
    assert spawns == expected
    assert r.temp == 52.0                 # readings never go blank in between
    nv = next(c for c in t._gpu_cards(True, True) if c.luid == RTX.luid)
    assert (nv.temp, nv.power) == (r.temp, r.power)   # the hover list keeps the slower cache too


def test_the_blind_fallback_follows_a_plug_in(q_app, monkeypatch, clock):
    t = _thread([UHD, RTX, BRD], True, monkeypatch, ac=0)
    assert _blind_spawns(t, clock, 31)[0] == [0, 30]
    monkeypatch.setattr(power_utils, "ac_line_status", lambda: 1)
    assert _blind_spawns(t, clock, 11)[0] == [4, 9]   # 5 s after the last call, then every 5 s


def _blind_logs(t):
    return [c for c in t.logger.info.call_args_list if "utilization unavailable" in c.args[0]]


def test_vram_alone_never_claims_nvidia_smi_is_polled_blind(q_app, monkeypatch, clock):
    # VRAM shown, GPU monitoring off (memory_only): the query has no utilization counter by design and
    # nvidia-smi never runs - "polled without the sleep check" would be false (2.2.1 review).
    t = _thread([UHD, RTX, BRD], True, monkeypatch, ac=0)
    t._gpu_util_counter = None
    for _ in range(10):
        with patch("win32pdh.CollectQueryData"), \
             patch("win32pdh.GetFormattedCounterArray", side_effect=[{_inst(NV_LUID): 100 * MIB}, {}]), \
             patch.object(mt.psutil, "virtual_memory", return_value=types.SimpleNamespace(total=32 * GIB)), \
             patch.object(StatsMonitorThread, "_init_ohm_wmi"):
            t._poll_gpu_hybrid(include_temp=False, include_power=False, memory_only=True)
        clock.t += 1.0
    assert t._run_child.call_count == 0
    assert _blind_logs(t) == []
    assert t._nvidia_gate_blind_logged is False      # the once-per-session line is not used up


def test_turning_gpu_monitoring_on_after_vram_alone_still_logs_the_blind_line_once(q_app, monkeypatch,
                                                                                   clock):
    t = _thread([UHD, RTX, BRD], True, monkeypatch)
    t._gpu_util_counter = None
    with patch("win32pdh.CollectQueryData"), \
         patch("win32pdh.GetFormattedCounterArray", side_effect=[{_inst(NV_LUID): 100 * MIB}, {}]), \
         patch.object(mt.psutil, "virtual_memory", return_value=types.SimpleNamespace(total=32 * GIB)), \
         patch.object(StatsMonitorThread, "_init_ohm_wmi"):
        t._poll_gpu_hybrid(include_temp=False, include_power=False, memory_only=True)
    clock.t += 1.0
    t.logger.info.reset_mock()                       # only what is logged once GPU monitoring is on
    spawns, r = _blind_spawns(t, clock, 6)          # GPU monitoring on, still no utilization counter
    assert spawns == [0, 5] and r.temp == 52.0
    assert len(_blind_logs(t)) == 1 and t._nvidia_gate_blind_logged is True   # now it is true


# --- review of #500: the hover list never shows what the taskbar does not -----------------------

def test_the_list_follows_the_taskbar_at_startup_and_after_the_gate_closes(q_app, monkeypatch, clock):
    t = _thread([UHD, RTX, BRD], True, monkeypatch)
    rows = []
    for util in [IGPU_BUSY] * 3 + [DGPU_BUSY] * 10 + [IGPU_BUSY] * 30:
        r = _tick(t, clock, util)
        nv = next(c for c in t._gpu_cards(True, True) if c.luid == RTX.luid)
        rows.append((r.temp, r.power, nv.temp, nv.power))
    assert all((a is None) == (c is None) and (b is None) == (d is None) for a, b, c, d in rows)
    assert rows[0][2] is None and t._run_child.call_count >= 1   # nothing before the dGPU woke
    assert any(row[0] == 52.0 for row in rows) and rows[-1] == (None, None, None, None)


# --- review of #500: the "turn on temperatures" notice ------------------------------------------

def _notice(t, clock, stats, polls=6):
    t.config = dict(t.config, show_hardware_temps=True, monitor_gpu_enabled=True)
    t.lhm_not_detected = MagicMock()
    for _ in range(polls):                # 1 s apart: the notice's grace is by the clock
        t._update_lhm_notice(stats, False)
        clock.t += 1.0
    return t.lhm_not_detected.emit.call_count


def test_a_sleeping_hybrid_dgpu_is_not_no_sensor(q_app, monkeypatch, clock):
    t = _thread([UHD, RTX, BRD], True, monkeypatch)
    for _ in range(6):
        r = _tick(t, clock, IGPU_BUSY)
    assert r.temp is None
    assert _notice(t, clock, {"gpu_temp": None}) == 0


def test_a_hybrid_whose_nvidia_smi_fails_still_gets_the_notice(q_app, monkeypatch, clock):
    t = _thread([UHD, RTX, BRD], True, monkeypatch)
    t._run_child.side_effect = subprocess.CalledProcessError(9, "nvidia-smi")
    for util in [DGPU_BUSY] * 2 + [IGPU_BUSY] * 30:   # it failed when the dGPU was awake
        _tick(t, clock, util)
    assert _notice(t, clock, {"gpu_temp": None}) == 1


# --- pre-existing: "[N/A]" from nvidia-smi clears the reading -----------------------------------

def test_nvidia_smi_na_clears_the_cached_reading(q_app, monkeypatch, clock):
    t = _thread([RTX, BRD], False, monkeypatch)
    assert (_tick(t, clock, IGPU_BUSY).temp, t._nvidia_cache_power) == (52.0, 21.5)
    t._run_child.return_value = "[N/A], 8188, [N/A]\n"
    clock.t += 5
    r = _tick(t, clock, IGPU_BUSY)
    assert (r.temp, r.power, r.vram_total) == (None, None, 8188.0)


# --- rebase review: the kept total never outlives its card -------------------------------------

def test_the_cached_total_goes_with_an_unplugged_nvidia_card(q_app, monkeypatch, clock):
    """A failed call now keeps the cached total (it is a card property) - so an NVIDIA eGPU unplugged
    mid-session must not leave its total on the remaining GPU's memory ("0.1 / 8.0 GB")."""
    t = _thread([UHD, RTX, BRD], False, monkeypatch)
    assert _tick(t, clock, DGPU_BUSY).vram_total == 8188.0
    t._gpu_adapters = [UHD, BRD]                         # the eGPU is gone (DXGI re-read)
    monkeypatch.setattr(gpu_adapters, "enumerate_adapters", lambda: [UHD, BRD])
    t._run_child.side_effect = subprocess.CalledProcessError(9, "nvidia-smi")
    clock.t += 5
    r = _tick(t, clock, {_eng(IG_LUID, 10): 25.0})
    assert r.vram_total != 8188.0


# --- R1 (2.2.1): one failed utilization read never wakes a sleeping dGPU ------------------------

def _blind_read_tick(t, clock, temp=True, power=True):
    """A poll whose GPU Engine counter exists but whose array read fails (a transient PDH error)."""
    dedicated = {_inst(IG_LUID): 100 * MIB, _inst(NV_LUID): 100 * MIB}
    arrays = [RuntimeError("PDH_CSTATUS_INVALID_DATA"), dedicated, {}]
    with patch("win32pdh.CollectQueryData"), \
         patch("win32pdh.GetFormattedCounterArray", side_effect=arrays), \
         patch.object(mt.psutil, "virtual_memory", return_value=types.SimpleNamespace(total=32 * GIB)), \
         patch.object(StatsMonitorThread, "_init_ohm_wmi"):
        r = t._poll_gpu_hybrid(include_temp=temp, include_power=power)
    clock.t += 1.0
    return r


def _asleep(t, clock, polls=20):
    """A hybrid whose dGPU is idle past any hold: the gate closed, nvidia-smi never run (so its 5 s
    cadence has long elapsed - a fail-open poll would call it at once)."""
    for _ in range(polls):
        _tick(t, clock, IGPU_BUSY)
    assert t._run_child.call_count == 0 and t._nvidia_gate_open is False


def test_one_blind_read_keeps_a_closed_gate_closed(q_app, monkeypatch, clock):
    t = _thread([UHD, RTX, BRD], True, monkeypatch)
    _asleep(t, clock)
    r = _blind_read_tick(t, clock)
    assert t._run_child.call_count == 0                 # no nvidia-smi: the dGPU is not woken
    assert (r.temp, r.power) == (None, None)            # still N/A, as on the polls before
    assert t._nvidia_gate_open is False
    assert t._gpu_sensor_asleep is True                 # still "asleep", not "no sensor" (LHM notice)
    nv = next(c for c in t._gpu_cards(True, True) if c.luid == RTX.luid)
    assert nv.idle is True and (nv.temp, nv.power) == (None, None)   # the Idle tag agrees with the gate
    assert _blind_logs(t) == []                         # not the fail-open path


def test_two_blind_reads_in_a_row_fail_open_as_before(q_app, monkeypatch, clock):
    t = _thread([UHD, RTX, BRD], True, monkeypatch, ac=0)
    _asleep(t, clock)
    _blind_read_tick(t, clock)
    assert t._run_child.call_count == 0
    r = _blind_read_tick(t, clock)                      # the second in a row: fail open
    assert t._run_child.call_count == 1 and r.temp == 52.0
    assert len(_blind_logs(t)) == 1
    nv = next(c for c in t._gpu_cards(True, True) if c.luid == RTX.luid)
    assert nv.idle is None                              # a lasting failure: no longer judged
    spawns = []
    for i in range(61):                                 # still blind, on battery: the 30 s cadence
        before = t._run_child.call_count
        _blind_read_tick(t, clock)
        if t._run_child.call_count > before:
            spawns.append(i)
    assert spawns == [29, 59]
    assert len(_blind_logs(t)) == 1                     # logged once per session


def test_a_good_read_resets_the_blind_streak(q_app, monkeypatch, clock):
    t = _thread([UHD, RTX, BRD], True, monkeypatch)
    _asleep(t, clock)
    for _ in range(30):                                 # a flaky counter: every other read fails
        _blind_read_tick(t, clock)
        assert t._run_child.call_count == 0             # never two in a row: never woken
        assert t._gpu_blind_streak == 1
        _tick(t, clock, IGPU_BUSY)
        assert t._gpu_blind_streak == 0
    assert t._run_child.call_count == 0


def test_one_blind_read_keeps_an_open_gate_open(q_app, monkeypatch, clock):
    """Open stays open at the normal cadence - not the fail-open battery cadence, no log line."""
    t = _thread([UHD, RTX, BRD], True, monkeypatch, ac=0)
    assert _spawn_times(t, clock, [DGPU_BUSY] * 10) == [0, 5]
    r = _blind_read_tick(t, clock)                      # 5 s after the last call
    assert t._nvidia_gate_open is True
    assert t._run_child.call_count == 2 and (r.temp, r.power) == (52.0, 21.5)   # cached, no new call
    assert _blind_logs(t) == []


def test_no_counter_at_all_still_fails_open_at_once(q_app, monkeypatch, clock):
    t = _thread([UHD, RTX, BRD], True, monkeypatch)
    _asleep(t, clock)
    spawns, r = _blind_spawns(t, clock, 1)              # \GPU Engine counter gone: no blip to ride out
    assert spawns == [0] and r.temp == 52.0


def test_a_blip_never_calls_nvidia_smi_even_with_an_open_verdict(q_app, monkeypatch, clock):
    """Review: a kept OPEN verdict may be stale - e.g. awake before a suspend. The blip poll reads the
    cache; it never starts nvidia-smi itself."""
    t = _thread([UHD, RTX, BRD], True, monkeypatch)
    _spawn_times(t, clock, [DGPU_BUSY] * 3)            # awake: verdict open, a call at 0
    clock.t += 3600                                     # the cadence (and any hold) long elapsed
    before = t._run_child.call_count
    r = _blind_read_tick(t, clock)
    assert t._run_child.call_count == before


def test_a_verdict_from_before_temp_and_power_were_off_is_not_reused(q_app, monkeypatch, clock):
    """Review (mutation 'no verdict reset' survived): open, then temperature + power off for a while,
    then on again with a blip as the first poll - closed (no verdict), never the stale open one."""
    t = _thread([UHD, RTX, BRD], True, monkeypatch)
    _spawn_times(t, clock, [DGPU_BUSY] * 3)
    for _ in range(10):
        _tick(t, clock, IGPU_BUSY, temp=False, power=False)
    clock.t += 3600
    r = _blind_read_tick(t, clock)
    assert t._nvidia_gate_open is False and (r.temp, r.power) == (None, None)



# --- C8: an NVML that MATCHES the hybrid dGPU (re-check #3) ------------------------------------------

def test_a_matching_nvml_never_initialises_while_the_dgpu_sleeps(q_app, monkeypatch, clock, vendor_nvml_present):
    """The dGPU carries the PCI identity the fake NVML (conftest) reports, so with NVML present it is
    matched: nvmlInit never runs while the dGPU sleeps - not at start, not over a long idle, not after a
    query rebuild on idle samples - and opens only on a clean sample of the dGPU's own activity, then
    shuts down when the gate closes. Without a vendor library: 2.2.1's nvidia-smi path, unchanged."""
    rtx = RTX._replace(device_id=0x2820, subsys_id=0x8A2C103C)
    t = _thread([UHD, rtx, BRD], True, monkeypatch)
    assert _spawn_times(t, clock, [IGPU_BUSY] * 60) == []        # asleep: no nvidia-smi either way
    calls = vendor_nvml_present
    if calls is None:
        assert _spawn_times(t, clock, [DGPU_BUSY] * 11) == [0, 5, 10]
        return
    assert calls["init"] == 0
    busy = [_tick(t, clock, DGPU_BUSY) for _ in range(4)]
    assert calls["init"] == 1 and busy[-1].util_source == "nvidia" and busy[-1].temp == 77.0
    for _ in range(30):
        _tick(t, clock, IGPU_BUSY)
    assert calls == {"init": 1, "shutdown": 1}
    # Busy again, then the PC sleeps mid-game (monotonic time stands still) and resume rebuilds the
    # query: the dGPU's 15 s hold is still "recent", but only idle samples follow - NVML stays closed.
    for _ in range(4):
        _tick(t, clock, DGPU_BUSY)
    assert calls == {"init": 2, "shutdown": 1}
    t._cleanup_gpu_query()
    assert calls == {"init": 2, "shutdown": 2}
    t._gpu_query, t._gpu_util_counter, t._gpu_vram_counter, t._gpu_shared_counter = 123, 1, 2, 3
    t._gpu_util_settling = True
    for _ in range(10):
        _tick(t, clock, IGPU_BUSY)
    assert calls == {"init": 2, "shutdown": 2}
    # nvidia-smi ran at most once - at the first wake, before NVML had listed its devices.
    assert t._run_child.call_count <= 1
