"""
#693: the AUTOMATIC speed units never go below the kilo unit.

The Settings "Speed units" picker lists the automatic entries as "Kbps · Mbps · Gbps",
"KB/s · MB/s · GB/s" (and the binary Kibps / KiB/s ones), so no reading may show bps or B/s:
300 B/s reads "0.3 KB/s", idle reads "0.0 KB/s". One rule for every reader - format_speed (the
widget, the Monitor's Overview, stats detail and graph hover, the running panel), the side-taskbar
compact readout, and the tiers the live widget's unit hold compares. The fixed "Mbps · Gbps" entries
are unchanged. Speeds are bytes/sec, as the helpers take them.
"""
import pytest

from netspeedtray import constants
from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.utils.helpers import (compact_speed_unit_tier, format_speed, format_speed_compact,
                                        get_reference_value_string, get_unit_labels_for_type,
                                        speed_unit_tier)


@pytest.fixture(scope="module")
def en():
    return I18nStrings("en_US")


# (unit_type, kilo label key, {speed in bytes/sec: expected text at 1 decimal place})
AUTOMATIC_ENTRIES = [
    ("bits_decimal", "KBITS_LABEL", {0: "0.0", 300: "2.4", 999: "8.0", 1_000: "8.0"}),
    ("bits_binary", "KIBITS_LABEL", {0: "0.0", 300: "2.3", 999: "7.8", 1_000: "7.8"}),
    ("bytes_decimal", "KBPS_LABEL", {0: "0.0", 300: "0.3", 999: "1.0", 1_000: "1.0"}),
    ("bytes_binary", "KIBPS_LABEL", {0: "0.0", 300: "0.3", 999: "1.0", 1_000: "1.0"}),
]
CASES = [(ut, key, speed, text) for ut, key, table in AUTOMATIC_ENTRIES for speed, text in table.items()]


def test_the_floor_is_the_graph_axis_floor():
    assert constants.network.units.MIN_SPEED_UNIT_TIER == 1
    assert constants.graph.VALUE_AXIS_MIN_UNIT_TIER == constants.network.units.MIN_SPEED_UNIT_TIER


@pytest.mark.parametrize("unit_type,label_key,speed,text", CASES)
def test_format_speed_reads_in_kilo_at_the_bottom(en, unit_type, label_key, speed, text):
    assert format_speed(speed, en, unit_type=unit_type, split_unit=True) == (text, getattr(en, label_key))
    assert speed_unit_tier(speed, unit_type=unit_type) == 1


@pytest.mark.parametrize("unit_type,label_key,speed,text", CASES)
def test_compact_readout_reads_in_kilo_at_the_bottom(en, unit_type, label_key, speed, text):
    up, dw, unit = format_speed_compact(0, speed, en, unit_type=unit_type)
    assert (up, dw, unit) == ("0.0", text, getattr(en, label_key))
    assert compact_speed_unit_tier(0, speed, unit_type=unit_type) == 1


def test_bits_below_one_kilobit_read_in_kilobits(en):
    # 100 B/s = 800 bit/s: under one kilo-unit of the bits families too.
    assert format_speed(100, en, split_unit=True) == ("0.8", en.KBITS_LABEL)
    assert format_speed(100, en, unit_type="bits_binary", split_unit=True) == ("0.8", en.KIBITS_LABEL)
    assert format_speed_compact(100, 0, en) == ("0.8", "0.0", en.KBITS_LABEL)


@pytest.mark.parametrize("unit_type", ["bits_decimal", "bits_binary", "bytes_decimal", "bytes_binary"])
@pytest.mark.parametrize("short", [False, True])
def test_no_automatic_reading_uses_the_base_unit(en, unit_type, short):
    base = get_unit_labels_for_type(en, unit_type, short)[0]
    for speed in (0, 1, 7, 50, 124, 125, 300, 500, 999, 1_000, 1_023, 1_024, 5_000, float("nan"), -5):
        for dp in (0, 1, 2):
            _v, unit = format_speed(speed, en, unit_type=unit_type, decimal_places=dp,
                                    short_labels=short, split_unit=True)
            assert unit != base, (speed, dp, unit)
        assert format_speed_compact(speed, speed, en, unit_type=unit_type, short_labels=short)[2] != base


@pytest.mark.parametrize("unit_type", ["bits_decimal", "bits_binary", "bytes_decimal", "bytes_binary"])
@pytest.mark.parametrize("dp", [0, 1, 2])
def test_kilo_floor_readings_fit_the_reference_width(en, unit_type, dp):
    # The widget is sized from get_reference_value_string ("888.8" at 1 dp); the readings the floor
    # now produces (sub-kilo values with decimals) never outgrow it.
    ref = get_reference_value_string(False, dp, unit_type)
    for speed in list(range(0, 2_100, 7)) + [999, 1_000, 1_023, 1_024, 124_999, 999_999]:
        val, _u = format_speed(speed, en, unit_type=unit_type, decimal_places=dp, split_unit=True)
        assert len(val) <= len(ref), (speed, val, ref)


@pytest.mark.parametrize("unit_type,mega_key", [("bits_decimal", "MBITS_LABEL"), ("bytes_decimal", "MBPS_LABEL"),
                                                ("bits_binary", "MIBITS_LABEL"), ("bytes_binary", "MIBPS_LABEL")])
def test_fixed_mega_entries_are_unchanged(en, unit_type, mega_key):
    mega = getattr(en, mega_key)
    for speed in (0, 300, 999):
        assert format_speed(speed, en, force_mega_unit=True, unit_type=unit_type, split_unit=True) == ("0.0", mega)
        assert format_speed_compact(0, speed, en, force_mega_unit=True, unit_type=unit_type)[2] == mega
        assert speed_unit_tier(speed, force_mega_unit=True, unit_type=unit_type) == 2
