from types import SimpleNamespace
from unittest.mock import MagicMock

from PyQt6.QtWidgets import QApplication, QPushButton

from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.core.controller import StatsController
from netspeedtray.core.transfer_measurement import TransferMeasurement
from netspeedtray.views.monitor.network.tab import NetworkTab


def test_measurement_starts_on_the_next_sample_and_holds_its_adapter_selection():
    measurement = TransferMeasurement(None)
    measurement.reset(10)
    measurement.add_sample(9.9, 1, {"Ethernet": (1000, 1000)}, {"Ethernet"})
    assert measurement.started_at is None
    measurement.add_sample(10.5, 1, {"Ethernet": (1000, 1000)}, {"Ethernet"})
    assert measurement.started_at == 10.5
    assert measurement.up_bytes == measurement.down_bytes == 0

    measurement.add_sample(11, 0.5, {"Ethernet": (50, 150), "VPN": (1000, 1000)}, {"VPN"})
    measurement.add_sample(12.5, 1.5, {"Ethernet": (75, 150), "VPN": (1000, 1000)}, {"VPN"})
    assert measurement.adapters == {"Ethernet"}
    assert measurement.duration == measurement.measured_seconds == 2
    assert (measurement.up_bytes, measurement.down_bytes) == (125, 300)
    assert (measurement.up_peak, measurement.down_peak) == (100, 300)


def test_selected_adapter_requires_a_baseline_and_skips_gaps():
    measurement = TransferMeasurement("Ethernet")
    measurement.reset(10)
    measurement.add_sample(11, 1, {"VPN": (100, 100)}, {"VPN"})
    assert measurement.started_at is None
    measurement.add_sample(12, 1, {"Ethernet": (0, 0)}, {"VPN"})
    measurement.add_sample(20, 0, {"Ethernet": (800, 1600)}, {"VPN"})
    measurement.add_sample(21, 1, {"VPN": (100, 100)}, {"VPN"})
    measurement.add_sample(22, 1, {"Ethernet": (12, 40)}, {"VPN"})
    assert measurement.incomplete
    assert measurement.duration == 10
    assert measurement.measured_seconds == 1
    assert (measurement.up_bytes, measurement.down_bytes) == (12, 40)
    measurement.reset(23)
    assert not measurement.incomplete and measurement.started_at is None


def test_controller_emits_existing_counter_deltas_and_marks_long_gaps(q_app):
    controller = StatsController({"interface_mode": "selected", "selected_interfaces": ["Ethernet"]}, None)
    samples = []
    controller.transfer_sampled.connect(lambda *sample: samples.append(sample))

    def poll(at, up, down):
        controller.last_check_time -= 2
        controller._handle_network_counters({"Ethernet": SimpleNamespace(bytes_sent=up, bytes_recv=down)},
                                            sample_time=(at, 10000 + at))

    poll(100, 10, 100)
    poll(101, 40, 150)
    poll(200, 40, 250)
    assert samples == [(101.0, 1.0, {"Ethernet": (30.0, 50.0)}, {"Ethernet"}),
                       (200.0, 0.0, {"Ethernet": (0.0, 100.0)}, {"Ethernet"})]


def test_network_button_opens_stopwatch_and_stop_freezes_copiable_results(qt_owned, monkeypatch):
    config = {"unit_type": "bits_decimal"}
    controller = StatsController(config, None)
    host = MagicMock()
    host.interface_filter = "Ethernet"
    owner = SimpleNamespace(controller=controller, get_unified_interface_list=lambda: ["Ethernet"])
    tab = qt_owned(NetworkTab(host, owner, config, I18nStrings("es_ES")))
    monkeypatch.setattr("netspeedtray.views.monitor.network.transfer.monotonic", lambda: 100)
    clipboard = MagicMock()
    monkeypatch.setattr(QApplication, "clipboard", lambda: clipboard)
    measure = tab.findChild(QPushButton, "measureTransferButton")
    measure.click()
    dialog = tab._transfer_dialog
    try:
        assert dialog.windowTitle() == "Medir transferencia"
        assert dialog._scope.text() == "Ethernet"
        dialog._start_button.click()
        assert controller.receivers(controller.transfer_sampled) == 1
        controller.transfer_sampled.emit(101, 1, {"Ethernet": (0, 0)}, {"VPN"})
        controller.transfer_sampled.emit(102, 1, {"Ethernet": (1000, 2000)}, {"VPN"})
        dialog._stop_button.click()
        assert controller.receivers(controller.transfer_sampled) == 0
        controller.transfer_sampled.emit(103, 1, {"Ethernet": (8000, 9000)}, {"VPN"})
        assert dialog._measurement.down_bytes == 2000
        assert dialog._copy_button.isEnabled()
        dialog._copy_button.click()
        text = clipboard.setText.call_args.args[0]
        assert "Ethernet" in text and "2,00 KB" in text and "16,0 Kbps" in text
        dialog._start_button.click()
        assert not dialog._copy_button.isEnabled()
    finally:
        tab.teardown()
    assert tab._transfer_dialog is None
    assert controller.receivers(controller.transfer_sampled) == 0
