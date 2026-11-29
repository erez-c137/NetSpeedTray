"""
Settings > Appearance > "Speed units" (#633): one combo replaced the "Unit type" combo and the "Always show
megabytes" switch. Each entry is a (unit_type, speed_display_mode) pair - the config keys are unchanged - and
its text is built from the unit labels the widget paints.
"""
import json
import unicodedata
from pathlib import Path

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QLabel

from netspeedtray import constants
from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.views.settings.pages.units import SPEED_UNIT_CHOICES, UnitsPage

LOCALES = Path(constants.__file__).parent / "locales"

EXPECTED_EN = [
    ("Mbps · Gbps", ("bits_decimal", "always_mbps")),
    ("Kbps · Mbps · Gbps", ("bits_decimal", "auto")),
    ("MB/s · GB/s", ("bytes_decimal", "always_mbps")),
    ("KB/s · MB/s · GB/s", ("bytes_decimal", "auto")),
    None,
    ("Mibps · Gibps", ("bits_binary", "always_mbps")),
    ("Kibps · Mibps · Gibps", ("bits_binary", "auto")),
    ("MiB/s · GiB/s", ("bytes_binary", "always_mbps")),
    ("KiB/s · MiB/s · GiB/s", ("bytes_binary", "auto")),
]


def _page(lang="en_US"):
    return UnitsPage(I18nStrings(lang), lambda: None)


def _rows(page):
    combo = page.speed_units
    return [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())]


def test_entries_order_text_and_data(q_app):
    rows = _rows(_page())
    assert len(rows) == len(EXPECTED_EN)
    for (text, data), expected in zip(rows, EXPECTED_EN):
        if expected is None:
            assert data is None          # the separator
        else:
            assert (text, data) == expected


def test_separator_is_not_selectable_and_arrows_skip_it(q_app):
    from PyQt6.QtTest import QTest

    page = _page()
    combo = page.speed_units
    sep = SPEED_UNIT_CHOICES.index(None)
    item = combo.model().item(sep)
    assert not (item.flags() & Qt.ItemFlag.ItemIsEnabled)
    combo.setCurrentIndex(sep - 1)
    QTest.keyClick(combo, Qt.Key.Key_Down)
    assert combo.currentIndex() == sep + 1
    QTest.keyClick(combo, Qt.Key.Key_Up)
    assert combo.currentIndex() == sep - 1


@pytest.mark.parametrize("choice", [c for c in SPEED_UNIT_CHOICES if c is not None])
def test_load_and_save_round_trip_both_keys(q_app, choice):
    page = _page()
    unit_type, mode = choice
    page.load_settings({"unit_type": unit_type, "speed_display_mode": mode})
    assert page.speed_units.currentData() == choice
    out = page.get_settings()
    assert (out["unit_type"], out["speed_display_mode"]) == choice


def test_defaults_and_unknown_values_select_the_default_entry(q_app):
    page = _page()
    page.load_settings({})
    assert page.speed_units.currentIndex() == 0
    page.load_settings({"unit_type": "bits_binary", "speed_display_mode": "auto"})
    page.load_settings({"unit_type": "furlongs", "speed_display_mode": "auto"})
    assert page.speed_units.currentIndex() == 0
    out = page.get_settings()
    defaults = constants.config.defaults
    assert (out["unit_type"], out["speed_display_mode"]) == (defaults.DEFAULT_UNIT_TYPE,
                                                             defaults.DEFAULT_SPEED_DISPLAY_MODE)


def test_changing_the_choice_reports_a_change(q_app):
    calls = []
    page = UnitsPage(I18nStrings("en_US"), lambda: calls.append(1))
    page.load_settings({"unit_type": "bits_decimal", "speed_display_mode": "always_mbps"})
    calls.clear()
    page.speed_units.setCurrentIndex(page._speed_units_index(("bytes_binary", "auto")))
    assert calls


def test_old_controls_are_gone(q_app):
    page = _page()
    assert not hasattr(page, "unit_type")
    assert not hasattr(page, "speed_display_mode")
    assert not hasattr(page, "_on_force_mb_toggled")


def test_card_shows_title_and_description(q_app):
    page = _page()
    desc = "The widget only uses the units shown. Mbps matches internet plans, MB/s matches download apps."
    texts = {label.text() for label in page.findChildren(QLabel)}
    assert "Speed units" in texts and desc in texts
    # Narrator: the card names the combo AND describes it (a pre-set name made the card skip both).
    assert page.speed_units.accessibleName() == "Speed units"
    assert page.speed_units.accessibleDescription() == desc


@pytest.mark.parametrize("path", sorted(LOCALES.glob("*.json")), ids=lambda p: p.stem)
def test_narrator_gets_title_and_description_in_every_locale(q_app, path):
    data = json.loads(path.read_text(encoding="utf-8"))
    page = _page(path.stem)
    combo = page.speed_units
    assert combo.accessibleName() == data["SPEED_UNITS_LABEL"]
    assert combo.accessibleDescription() and combo.accessibleDescription() == data["SPEED_UNITS_DESC"]


@pytest.mark.parametrize("path", sorted(LOCALES.glob("*.json")), ids=lambda p: p.stem)
def test_every_locale_builds_its_entries_from_its_own_unit_labels(q_app, path):
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data.get("SPEED_UNITS_LABEL") and data.get("SPEED_UNITS_DESC")
    for gone in ("FORCE_MB_LABEL", "UNIT_TYPE_LABEL", "UNIT_TYPE_BITS_DECIMAL", "UNIT_TYPE_BITS_BINARY",
                 "UNIT_TYPE_BYTES_DECIMAL", "UNIT_TYPE_BYTES_BINARY"):
        assert gone not in data
    # The description names the megabit and megabyte units by the locale's own labels, as the list shows them.
    assert data["MBITS_LABEL"] in data["SPEED_UNITS_DESC"] and data["MBPS_LABEL"] in data["SPEED_UNITS_DESC"]
    rows = _rows(_page(path.stem))
    assert rows[0][0] == f"{data['MBITS_LABEL']} · {data['GBITS_LABEL']}"
    assert rows[1][0] == f"{data['KBITS_LABEL']} · {data['MBITS_LABEL']} · {data['GBITS_LABEL']}"
    assert rows[8][0] == f"{data['KIBPS_LABEL']} · {data['MIBPS_LABEL']} · {data['GIBPS_LABEL']}"


def test_hebrew_entries_are_one_left_to_right_run(q_app):
    # In the right-to-left app an entry must still read "Kbps · Mbps · Gbps", not reordered: every entry
    # starts and ends with a strong left-to-right letter and holds nothing right-to-left, so the neutral
    # middle dots between the labels resolve LTR (no bidi marks needed).
    for text, data in _rows(_page("he_IL")):
        if data is None:
            continue
        classes = [unicodedata.bidirectional(ch) for ch in text]
        assert classes[0] == "L" and classes[-1] == "L", text
        assert not {"R", "AL"} & set(classes), text


def test_separator_is_a_fluent_hairline_row(q_app):
    from netspeedtray.constants.styles import styles as tokens
    from netspeedtray.utils.components import ComboSeparatorDelegate

    page = _page()
    combo = page.speed_units
    sep = SPEED_UNIT_CHOICES.index(None)
    assert isinstance(combo.itemDelegate(), ComboSeparatorDelegate)
    view = combo.view()
    assert view.sizeHintForRow(sep) == tokens.COMBOBOX_SEPARATOR_ROW_HEIGHT == 9
    assert view.sizeHintForRow(0) > tokens.COMBOBOX_SEPARATOR_ROW_HEIGHT    # the entries keep their own size


@pytest.mark.parametrize("dark", [False, True])
@pytest.mark.parametrize("dpr", [1.0, 1.5])
def test_separator_paints_one_device_pixel_in_the_stroke_colour(q_app, monkeypatch, dark, dpr):
    from PyQt6.QtCore import QRect
    from PyQt6.QtGui import QColor, QImage, QPainter
    from PyQt6.QtWidgets import QStyleOptionViewItem

    import netspeedtray.utils.components as comp
    from netspeedtray.constants.styles import styles as tokens

    import netspeedtray.utils.styles as su
    monkeypatch.setattr(comp, "is_dark_mode", lambda: dark)
    monkeypatch.setattr(su, "is_dark_mode", lambda: dark)        # semantic_colors() reads this one
    expected = QColor(tokens.COMBOBOX_SEPARATOR_DARK if dark else tokens.CARD_STROKE_LIGHT)
    page = _page()
    combo = page.speed_units
    sep = SPEED_UNIT_CHOICES.index(None)
    bg = QColor("#3C3C3C" if dark else "#F9F9F9")
    w, h = 120, tokens.COMBOBOX_SEPARATOR_ROW_HEIGHT
    img = QImage(int(w * dpr), int(h * dpr), QImage.Format.Format_ARGB32)
    img.setDevicePixelRatio(dpr)
    img.fill(bg)
    opt = QStyleOptionViewItem()
    opt.rect = QRect(0, 0, w, h)
    p = QPainter(img)
    combo.itemDelegate().paint(p, opt, combo.model().index(sep, 0))
    p.end()
    x = img.width() // 2
    column = [QColor(img.pixel(x, y)) for y in range(img.height())]
    lines = [y for y, c in enumerate(column) if c != bg]
    assert len(lines) == 1, [c.name() for c in column]                  # a hairline: one device pixel
    assert column[lines[0]].name() == expected.name()
    assert QColor(img.pixel(1, lines[0])) == bg                          # inset from the sides
