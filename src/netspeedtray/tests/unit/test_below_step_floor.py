"""
Fixed mega units ("Mbps · Gbps", the default) with light traffic (#633): a non-zero rate that rounds to zero at
the chosen precision reads plain "0.0" - the same as true zero - so background trickle cannot flip the widget
between "0.0" and "<0.1" every second. 2.2.1 (#578, for #556) showed "<0.1" there; #633 removed it.
"""
import pytest

from netspeedtray import constants
from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.utils.helpers import format_speed

UNIT_TYPES = ("bits_decimal", "bits_binary", "bytes_decimal", "bytes_binary")
ZEROS = {0: "0", 1: "0.0", 2: "0.00"}


@pytest.fixture(scope="module")
def en():
    return I18nStrings("en_US")


@pytest.fixture(scope="module")
def de():
    return I18nStrings("de_DE")


def test_the_below_step_prefix_is_gone():
    assert not hasattr(constants.network.units, "BELOW_STEP_PREFIX")


@pytest.mark.parametrize("unit_type", UNIT_TYPES)
@pytest.mark.parametrize("decimal_places", [0, 1, 2])
@pytest.mark.parametrize("speed", [0.01, 1, 3, 40, 120])   # bytes/s: well under 0.01 of any mega unit
def test_tiny_traffic_reads_plain_zero(en, unit_type, decimal_places, speed):
    val, _ = format_speed(speed, en, force_mega_unit=True, unit_type=unit_type,
                          decimal_places=decimal_places, split_unit=True)
    assert val == ZEROS[decimal_places]


@pytest.mark.parametrize("unit_type", UNIT_TYPES)
@pytest.mark.parametrize("decimal_places", [0, 1, 2])
def test_true_zero_reads_zero(en, unit_type, decimal_places):
    val, _ = format_speed(0, en, force_mega_unit=True, unit_type=unit_type,
                          decimal_places=decimal_places, split_unit=True)
    assert val == ZEROS[decimal_places]


def test_trickle_and_idle_read_the_same(en):
    # #633: a poll-by-poll mix of idle and background trickle must paint one steady string.
    readings = {format_speed(s, en, force_mega_unit=True, split_unit=True) for s in (0, 3, 0, 120, 0.5, 0, 6_000)}
    assert readings == {("0.0", en.MBITS_LABEL)}


@pytest.mark.parametrize("speed", [float("nan"), float("inf"), -5.0])
def test_non_finite_or_negative_is_zero(en, speed):
    val, _ = format_speed(speed, en, force_mega_unit=True, split_unit=True)
    assert val == "0.0"


@pytest.mark.parametrize("unit_type", UNIT_TYPES)
@pytest.mark.parametrize("decimal_places", [0, 1, 2])
@pytest.mark.parametrize("speed", [0.01, 0.4, 1, 3, 40, 999, 1_000, 3_000, 40_000, 124_999])
def test_no_value_ever_carries_a_less_than_sign(en, unit_type, decimal_places, speed):
    for force in (False, True):
        val, _ = format_speed(speed, en, force_mega_unit=force, unit_type=unit_type,
                              decimal_places=decimal_places, split_unit=True)
        assert "<" not in val


def test_values_that_show_a_digit_keep_it(en):
    assert format_speed(3_000, en, force_mega_unit=True, decimal_places=2, split_unit=True)[0] == "0.02"
    assert format_speed(8_000, en, force_mega_unit=True, decimal_places=1, split_unit=True)[0] == "0.1"


def test_zero_takes_the_locale_separator(de):
    assert format_speed(3, de, force_mega_unit=True, decimal_places=1, split_unit=True)[0] == "0,0"
    assert format_speed(3, de, force_mega_unit=True, decimal_places=2, split_unit=True)[0] == "0,00"


def test_rounding_edge_pair(en):
    # 6249 B/s = 0.049992 Mbps -> "0.0"; 6250 B/s = 0.05 Mbps rounds the way Python's format does -> "0.1".
    assert format_speed(6_249, en, force_mega_unit=True, split_unit=True)[0] == "0.0"
    assert format_speed(6_250, en, force_mega_unit=True, split_unit=True)[0] == f"{0.05:.1f}" == "0.1"


def test_monitor_graph_hover_keeps_every_row(q_app):
    # The hover label is rich text (series names and values are escaped); a tiny rate reads "0.0 Mbps" and the
    # rows after it survive. Parse it the way the QLabel does.
    from types import SimpleNamespace

    import matplotlib.dates as mdates
    from datetime import datetime
    from PyQt6.QtGui import QTextDocument

    from netspeedtray.views.monitor.graph_hover import GraphHoverTooltip

    host = SimpleNamespace(_current_stat="network", i18n=I18nStrings("en_US"),
                           config={"unit_type": "bits_decimal", "decimal_places": 1,
                                   "speed_display_mode": "always_mbps"})
    x = mdates.date2num(datetime(2026, 6, 28, 14, 30, 0))
    rich = GraphHoverTooltip(host)._format(x, [("Download <a>", 0.01, "#42B883"), ("Upload", 0.3, "#E91E63")])
    doc = QTextDocument()
    doc.setHtml(rich)
    text = doc.toPlainText()
    assert "Download <a> 0.0 Mbps" in text, text
    assert "Upload 0.3 Mbps" in text, text
