"""
F3 (2.2.3, #638): the hover card's "From Windows' counter - can read low while hardware-accelerated GPU
scheduling is on." note.

With HAGS on, PDH's busiest engine (Task Manager's number) read 16 % on bungyblue's RTX 3070 while
nvidia-smi read 100 %. C8 reads the maker's library (or LHM) first, so PDH is only the fallback - and
when a discrete NVIDIA / AMD card still lands on it with HAGS on, the hover card says so, under that
GPU's row. Never for an integrated GPU (PDH is its usual source), an Intel card, a vendor or LHM reading,
or HAGS off / unknown; never on the taskbar; and the row is only built when it shows.
"""
import types
from unittest.mock import MagicMock

import pytest

from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.core import gpu_vendor
from netspeedtray.core import monitor_thread as mt
from netspeedtray.core.gpu_adapters import AdapterInfo
from netspeedtray.core.gpu_vendor import ProviderUnavailable, Sample
from netspeedtray.core.gpu_vendor.base import windows_counter_caveat
from netspeedtray.core.lhm_http import LhmGpu, LhmSnapshot
from netspeedtray.core.monitor_thread import GpuCard, StatsMonitorThread
from netspeedtray.tests.unit.test_gpu_idle_tag_221 import _one_run_tick
from netspeedtray.tests.unit.test_gpu_vendor_c8 import (
    FURMARK_PDH, NV_DEVICE, FakeProvider, RTXd, UHDd, _with_vendor)
from netspeedtray.tests.unit.test_hover_all_gpus_236 import ALL, _hover_fake
from netspeedtray.tests.unit.test_optimus_nvidia_smi_wake import (  # noqa: F401  (clock is a fixture)
    BRD, DGPU_BUSY, IG_LUID, IGPU_BUSY, NV_LUID, RTX, _eng, _thread, _tick, clock)

EN = I18nStrings("en_US")
NVIDIA, AMD, INTEL = 0x10DE, 0x1002, 0x8086
GIB = 2 ** 30
RX_LUID = 0x7800
RX = AdapterInfo("AMD Radeon RX 7800 XT", AMD, (0, RX_LUID), 16 * GIB, int(7.8 * GIB), False)
# "Integrated": gpu_adapters.is_integrated (dedicated memory under 512 MiB); for AMD, F3 also counts an APU
# by ADL's ASIC family or LHM's name rule (review 2.2.3 S2 - see the APU tests at the end).
APU = AdapterInfo("AMD Radeon(TM) Graphics", AMD, (0, IG_LUID), 256 * 2 ** 20, int(15 * GIB), False)
ARC = AdapterInfo("Intel(R) Arc(TM) A770 Graphics", INTEL, (0, 0xA770), 16 * GIB, 8 * GIB, False)


# --- the gate ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("vendor, integrated, source, hags, shown", [
    (NVIDIA, False, "pdh", 2, True),      # #638: a discrete NVIDIA card on the Windows counter, HAGS on
    (AMD, False, "pdh", 2, True),         # the same for a discrete Radeon
    (NVIDIA, False, "nvidia", 2, False),  # its maker's library reads it: no note
    (AMD, False, "amd", 2, False),
    (NVIDIA, False, "lhm", 2, False),     # LibreHardwareMonitor reads it: no note
    (INTEL, False, "pdh", 2, False),      # Intel (Arc): not the #638 case
    (INTEL, True, "pdh", 2, False),       # an integrated GPU: the Windows counter is its usual source
    (AMD, True, "pdh", 2, False),         # an APU's Radeon graphics
    (NVIDIA, False, "pdh", 1, False),     # HAGS off
    (NVIDIA, False, "pdh", 0, False),
    (NVIDIA, False, "pdh", None, False),  # HAGS unknown / not set
    (NVIDIA, False, None, 2, False),      # no reading
])
def test_the_gate(vendor, integrated, source, hags, shown):
    assert windows_counter_caveat(vendor, integrated, source, hags) is shown


def test_the_gate_never_notes_a_reading_taken_from_windows_on_purpose():
    """Review 2.2.3 S1: a hybrid's sleeping dGPU reads Windows' counter on purpose - no note."""
    assert windows_counter_caveat(NVIDIA, False, "pdh", 2, deliberate=False) is True
    assert windows_counter_caveat(NVIDIA, False, "pdh", 2, deliberate=True) is False


# --- the monitor thread: the single row (GpuPollResult) and the list (GpuCard) --------------------------

def _nvml_missing(t, clock):
    return _with_vendor(t, clock, nvidia=FakeProvider(
        "nvidia", [], open_exc=ProviderUnavailable("no nvml.dll", permanent=True)))


@pytest.mark.parametrize("hags, shown", [(2, True), (1, False), (None, False)])
def test_discrete_nvidia_on_the_windows_counter_carries_it_only_with_hags_on(q_app, monkeypatch, clock,
                                                                             hags, shown):
    t = _nvml_missing(_thread([RTXd, BRD], False, monkeypatch), clock)
    t._hags_mode = hags
    r = _tick(t, clock, FURMARK_PDH)
    assert (r.util, r.util_source) == (34.0, "pdh")
    assert r.windows_note is shown


def test_a_vendor_reading_never_carries_it(q_app, monkeypatch, clock):
    t = _thread([RTXd, BRD], False, monkeypatch)
    _with_vendor(t, clock, nvidia=FakeProvider("nvidia", [NV_DEVICE], {0: Sample(util=99.0)}))
    t._hags_mode = 2
    r = _tick(t, clock, FURMARK_PDH)
    assert (r.util, r.util_source, r.windows_note) == (99.0, "nvidia", False)


def test_an_lhm_reading_never_carries_it(q_app, monkeypatch, clock):
    t = _nvml_missing(_thread([RTXd, BRD], False, monkeypatch), clock)
    t._hags_mode = 2
    t._lhm_http.get_snapshot.return_value = LhmSnapshot(gpus=(LhmGpu("/gpu-nvidia/0", RTX.name, load=55.0),))
    _tick(t, clock, FURMARK_PDH)
    r = _tick(t, clock, FURMARK_PDH)
    assert (r.util, r.util_source, r.windows_note) == (55.0, "lhm", False)


def test_discrete_amd_carries_it_an_apu_and_an_intel_card_never(q_app, monkeypatch, clock):
    t = _thread([APU, RX, ARC, BRD], False, monkeypatch, mobile=False)
    t._hags_mode = 2
    pdh = {_eng(IG_LUID, 10): 30.0, _eng(RX_LUID, 11): 20.0, _eng(0xA770, 12): 10.0}
    r = _tick(t, clock, pdh)
    # Automatic: the busiest GPU is the APU (30 %) - integrated, so no note on the single row.
    assert (r.util, r.util_source, r.windows_note) == (30.0, "pdh", False)
    cards = {c.luid[1]: c for c in t._gpu_cards(True, True)}
    assert {k: c.windows_note for k, c in cards.items()} == {RX_LUID: True, IG_LUID: False, 0xA770: False}
    t.config["gpu_adapter"] = RX.name       # the Radeon picked: the single row carries it
    assert _tick(t, clock, pdh).windows_note is True
    t.config["gpu_adapter"] = ARC.name      # the Arc picked: Intel, never
    assert _tick(t, clock, pdh).windows_note is False
    t.config.pop("gpu_adapter")
    busy_rx = {_eng(IG_LUID, 10): 5.0, _eng(RX_LUID, 11): 60.0}
    assert _tick(t, clock, busy_rx).windows_note is True   # Automatic, the Radeon busiest


def test_an_intel_igpu_beside_a_discrete_nvidia_on_pdh(q_app, monkeypatch, clock):
    t = _nvml_missing(_thread([UHDd._replace(outputs=1), RTXd._replace(outputs=1), BRD], False, monkeypatch),
                      clock)
    t._hags_mode = 2
    _tick(t, clock, FURMARK_PDH)
    rtx, uhd = t._gpu_cards(True, True)
    assert (rtx.util_source, rtx.windows_note) == ("pdh", True)
    assert (uhd.util_source, uhd.windows_note) == ("pdh", False)


def test_the_poll_sends_it_and_the_controller_hands_it_to_the_view(q_app):
    t = StatsMonitorThread(interval=0.1)
    t.logger = MagicMock()
    got = _one_run_tick(t, mt.GpuPollResult(40.0, None, None, None, None, present=True, windows_note=True))
    assert got["gpu_windows_note"] is True
    held = _one_run_tick(t, mt.GpuPollResult(None, None, None, None, None, present=True, windows_note=True))
    assert "gpu_windows_note" not in held       # a held tick keeps what the card shows
    from netspeedtray.core.controller import StatsController
    view = types.SimpleNamespace(gpu_windows_note=False)
    ctl = types.SimpleNamespace(view=view, _handle_network_counters=MagicMock(), config={},
                                widget_state=None, network_identity_updated=MagicMock())
    for name in ("cpu_usage_updated", "gpu_usage_updated", "cpu_temp_updated", "gpu_temp_updated",
                 "cpu_power_updated", "gpu_power_updated", "ram_info_updated", "vram_info_updated"):
        setattr(ctl, name, MagicMock())
    StatsController.handle_stats(ctl, {"gpu_windows_note": True, "gpu_present": True})
    assert view.gpu_windows_note is True
    StatsController.handle_stats(ctl, {"gpu_windows_note": False, "gpu_present": True})
    assert view.gpu_windows_note is False


# --- the widget's snapshot and the card ---------------------------------------------------------------

TWO = (GpuCard((0, NV_LUID), "NVIDIA GeForce RTX 3070 Laptop GPU", False, 16.0, util_source="pdh"),
       GpuCard((0, IG_LUID), "Intel UHD Graphics", True, 4.0, util_source="pdh"))
NOTED = (TWO[0]._replace(windows_note=True), TWO[1])


def _note_labels(card):
    from PyQt6.QtWidgets import QLabel
    return [lbl for lbl in card.findChildren(QLabel) if lbl.objectName() == "gpuWindowsNote"]


def test_rows_carry_it_only_for_a_noted_card():
    from netspeedtray.views.widget.main import hover_gpu_rows
    rows = hover_gpu_rows({}, NOTED)
    assert rows[0]["windows_note"] is True and "windows_note" not in rows[1]
    assert all("windows_note" not in r for r in hover_gpu_rows({}, TWO))


def test_listed_card_shows_the_note_under_that_gpu_only(q_app):
    from netspeedtray.views.usage_flyout import UsageFlyout
    card = UsageFlyout(EN, None, None, hardware=_hover_fake(NOTED, **ALL)._hover_hardware_snapshot())
    try:
        notes = _note_labels(card)
        assert len(notes) == 1
        note = notes[0]
        assert note.text() == EN.GPU_SOURCE_WINDOWS_NOTE == (
            "From Windows' counter - can read low while hardware-accelerated GPU scheduling is on.")
        assert note.accessibleName() == note.text()            # Narrator reads it
        assert note.wordWrap() and note.maximumWidth() == 300   # wraps, never widens the card
        from PyQt6.QtCore import Qt
        assert note.alignment() & Qt.AlignmentFlag.AlignLeading  # start-aligned: mirrors under RTL
        # The note going away (a vendor library took over) rebuilds the rows; staying updates in place.
        assert card.update_hardware(_hover_fake(NOTED, **ALL)._hover_hardware_snapshot()) is True
        assert card.update_hardware(_hover_fake(TWO, **ALL)._hover_hardware_snapshot()) is False
    finally:
        card.deleteLater()


def test_no_note_no_row(q_app):
    from netspeedtray.views.usage_flyout import UsageFlyout
    card = UsageFlyout(EN, None, None, hardware=_hover_fake(TWO, **ALL)._hover_hardware_snapshot())
    try:
        assert _note_labels(card) == []
        assert card.update_hardware(_hover_fake(NOTED, **ALL)._hover_hardware_snapshot()) is False
    finally:
        card.deleteLater()


def _single_snapshot(note):
    cfg = dict(monitor_gpu_enabled=True, hardware_in_hover_card=True, widget_display_mode="side_by_side")
    fake = _hover_fake((), **cfg)
    fake.gpu_windows_note = note
    return fake._hover_hardware_snapshot()


def test_single_gpu_row_shows_it_only_when_the_poll_says_so(q_app):
    from netspeedtray.views.usage_flyout import UsageFlyout
    assert _single_snapshot(True)["gpu"]["windows_note"] is True
    assert "windows_note" not in _single_snapshot(False)["gpu"]
    card = UsageFlyout(EN, None, None, hardware=_single_snapshot(True))
    try:
        assert [n.text() for n in _note_labels(card)] == [EN.GPU_SOURCE_WINDOWS_NOTE]
        assert card.update_hardware(_single_snapshot(True)) is True
        assert card.update_hardware(_single_snapshot(False)) is False   # gone: rebuilt without it
    finally:
        card.deleteLater()
    card = UsageFlyout(EN, None, None, hardware=_single_snapshot(False))
    try:
        assert _note_labels(card) == []
        assert card.update_hardware(_single_snapshot(True)) is False
    finally:
        card.deleteLater()


@pytest.mark.parametrize("locale", sorted(I18nStrings.LANGUAGE_MAP))
def test_every_locale_has_its_own_note_and_the_card_shows_it(q_app, locale):
    from netspeedtray.views.usage_flyout import UsageFlyout
    i18n = I18nStrings(locale)
    text = i18n.GPU_SOURCE_WINDOWS_NOTE
    assert text.strip() and "{" not in text
    if locale != "en_US":
        assert text != EN.GPU_SOURCE_WINDOWS_NOTE   # translated, not the English fallback
    card = UsageFlyout(i18n, None, None, hardware=_hover_fake(NOTED, **ALL)._hover_hardware_snapshot())
    try:
        assert [n.text() for n in _note_labels(card)] == [text]
    finally:
        card.deleteLater()


def test_the_monitor_thread_reads_hags_through_the_package_function(monkeypatch):
    """The conftest pins gpu_vendor.hags_mode for every test; this is the one the thread calls."""
    assert StatsMonitorThread(interval=0.1).hags_mode is None
    monkeypatch.setattr(gpu_vendor, "hags_mode", lambda: 2)
    assert StatsMonitorThread(interval=0.1).hags_mode == 2


# --- review 2.2.3 S1: the Windows counter read ON PURPOSE (a hybrid's sleeping dGPU) ----------------------

def _hybrid(monkeypatch, clock, provider):
    t = _thread([UHDd, RTXd, BRD], True, monkeypatch)        # Optimus laptop with a battery
    _with_vendor(t, clock, nvidia=provider)
    t._hags_mode = 2                                          # Win11's default on most RTX laptops
    return t


def _notes(t, clock, util):
    t.config["gpu_adapter"] = RTXd.name
    r = _tick(t, clock, util)
    rtx = next(c for c in t._gpu_cards(True, True) if c.luid == RTXd.luid)
    t.config.pop("gpu_adapter")
    return (r.util_source, r.windows_note), (rtx.util_source, rtx.windows_note)


def test_a_sleeping_hybrid_dgpu_never_carries_it_before_nvml_ever_opened(q_app, monkeypatch, clock):
    """The dGPU has slept since the start: NVML is there but kept closed by the Optimus gate (never
    listed yet), so its PDH ~0 % is right - no note on the single row or in the list."""
    nv = FakeProvider("nvidia", [NV_DEVICE], {0: Sample(util=0.0)})
    t = _hybrid(monkeypatch, clock, nv)
    for _ in range(5):
        _tick(t, clock, IGPU_BUSY)
    assert _notes(t, clock, IGPU_BUSY) == (("pdh", False), ("pdh", False))
    assert nv.opens == 0


def test_a_hybrid_dgpu_gone_back_to_sleep_never_carries_it(q_app, monkeypatch, clock):
    """Awake, NVML reads it (no note); asleep again, NVML is closed on purpose and the note stays off."""
    nv = FakeProvider("nvidia", [NV_DEVICE], {0: Sample(util=97.0)})
    t = _hybrid(monkeypatch, clock, nv)
    for _ in range(10):
        _tick(t, clock, DGPU_BUSY)
    assert _notes(t, clock, DGPU_BUSY) == (("nvidia", False), ("nvidia", False))
    for _ in range(40):
        _tick(t, clock, IGPU_BUSY)
    assert nv.opens >= 1 and nv.closes >= 1 and t._vendor_nv_verdict is False
    assert _notes(t, clock, IGPU_BUSY) == (("pdh", False), ("pdh", False))


def test_an_awake_hybrid_dgpu_without_nvml_still_carries_it(q_app, monkeypatch, clock):
    """Awake with no NVML (no nvml.dll): Windows' counter is all there is - the note shows."""
    t = _hybrid(monkeypatch, clock, FakeProvider(
        "nvidia", [], open_exc=ProviderUnavailable("no nvml.dll", permanent=True)))
    for _ in range(10):
        _tick(t, clock, DGPU_BUSY)
    assert _notes(t, clock, DGPU_BUSY) == (("pdh", True), ("pdh", True))


def test_an_nvidia_card_nvml_cannot_match_carries_it_even_asleep(q_app, monkeypatch, clock):
    """NVML listed its devices and matched none of them: the gate's verdict is not "asleep on purpose"
    for NVML, so the note keeps the plain F3 rule."""
    t = _hybrid(monkeypatch, clock, FakeProvider("nvidia", [NV_DEVICE._replace(device_id=0x1234)],
                                                 {0: Sample(util=0.0)}))
    for _ in range(10):
        _tick(t, clock, DGPU_BUSY)
    assert _notes(t, clock, DGPU_BUSY)[0] == ("pdh", True)


# --- review 2.2.3 S2: AMD APUs whose BIOS carve-out is 512 MiB or more ------------------------------------

MIB = 2 ** 20
DECK_DEV, DECK_SUB = 0x163F, 0x01231002


def _amd(name, dedicated_mib, luid=IG_LUID, **kw):
    return AdapterInfo(name, AMD, (0, luid), dedicated_mib * MIB, int(15 * GIB), False, **kw)


@pytest.mark.parametrize("uma_mib", [256, 512, 2048, 4096])
def test_a_ryzen_apu_never_carries_it_whatever_its_carve_out(q_app, monkeypatch, clock, uma_mib):
    """A Radeon 780M with 512 MiB (the common laptop default) to 4 GiB (handhelds, mini PCs) of UMA
    frame buffer is integrated for F3 - by LHM's AMD iGPU name rule - so its PDH reading has no note."""
    apu = _amd("AMD Radeon(TM) 780M Graphics", uma_mib)
    t = _thread([apu, BRD], False, monkeypatch, mobile=True)
    t._hags_mode = 2
    r = _tick(t, clock, {_eng(IG_LUID, 10): 30.0})
    assert (r.util_source, r.windows_note) == ("pdh", False)


def test_a_laptop_radeon_dgpu_still_carries_it(q_app, monkeypatch, clock):
    rx = _amd("AMD Radeon RX 7600M XT", 8192, luid=RX_LUID, outputs=1)
    t = _thread([rx, BRD], False, monkeypatch, mobile=True)
    t._hags_mode = 2
    r = _tick(t, clock, {_eng(RX_LUID, 11): 40.0})
    assert (r.util_source, r.windows_note) == ("pdh", True)


@pytest.mark.parametrize("adl_says, shown", [(True, False), (None, True)], ids=["adl_apu", "no_adl_verdict"])
def test_a_steam_deck_apu_is_integrated_by_adls_asic_family(q_app, monkeypatch, clock, adl_says, shown):
    """"AMD Custom GPU 0405" (Steam Deck on Windows) escapes the name rule; ADL's ASIC family, once ADL
    has listed and matched the device, says APU - with ADL's utilization missing, its PDH reading has no
    note. Without ADL's word, the 512 MiB rule and the name rule decide (discrete: the note shows)."""
    deck = _amd("AMD Custom GPU 0405", 1024, device_id=DECK_DEV, subsys_id=DECK_SUB)
    t = _thread([deck, BRD], True, monkeypatch, mobile=True)
    _with_vendor(t, clock, amd=FakeProvider("amd", [gpu_vendor.DeviceInfo(
        AMD, DECK_DEV, DECK_SUB, "AMD Custom GPU 0405", integrated=adl_says)], {0: Sample(util=None)}))
    t._hags_mode = 2
    _tick(t, clock, {_eng(IG_LUID, 10): 30.0})
    r = _tick(t, clock, {_eng(IG_LUID, 10): 30.0})
    assert (r.util_source, r.windows_note) == ("pdh", shown)
    assert t._vendor_gpu.integrated(deck.luid) is adl_says


def test_a_large_carve_out_apu_without_a_display_is_not_a_hybrids_sleeping_dgpu(q_app, monkeypatch, clock):
    """C8's AMD hybrid block (an AMD dGPU with no display beside another GPU on a laptop) no longer
    mistakes a 2 GiB-carve-out APU behind a MUX (the panel on the NVIDIA card) for a dGPU."""
    apu = _amd("AMD Radeon(TM) 780M Graphics", 2048, outputs=0)
    rtx = RTXd._replace(outputs=1)
    t = _thread([apu, rtx, BRD], True, monkeypatch)
    assert t._vendor_blocked([apu, rtx]) == ()
    rx = _amd("AMD Radeon RX 7600M XT", 8192, luid=RX_LUID, outputs=0)
    assert t._vendor_blocked([apu, rx]) == ("amd",)
