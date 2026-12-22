"""
The speed units are a step dimmer than their numbers (#692, 2.3).

Each factory text colour - the text and the three speed bands, dark and light taskbar - has a unit twin
(constants.renderer.UNIT_COLORS) that still clears 4.5:1 (body text) on all four reference taskbars of
its theme. A colour the user picked keeps its unit the same colour, High Contrast never dims, and a twin
that would fall under 4.5:1 on what the text really sits on (an opaque widget background) falls back to
the number's colour. The arrows and the value keep their colours, and the width does not move.
"""
import pytest
from PyQt6.QtGui import QColor, QImage, QPainter

from netspeedtray import constants
from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.utils import color_scheme, widget_renderer
from netspeedtray.utils.taskbar_appearance import PLAIN, TaskbarAppearance
from netspeedtray.utils.widget_renderer import RenderConfig, WidgetRenderer

D = constants.config.defaults
R = constants.renderer
DARK_TASKBARS = ("#202020", "#2B2B2B", "#1C1C1C", "#000000")
LIGHT_TASKBARS = ("#EEEEEE", "#E8E8E8", "#F3F3F3", "#FFFFFF")
TEXT_STEMS = ("default_color", "low_speed_color", "medium_speed_color", "high_speed_color")
HC = TaskbarAppearance(high_contrast=True, hc_text="#FFFFFF", hc_background="#000000", hc_gray_text="#A6A6A6")
MBPS = 125_000.0


@pytest.fixture
def theme(monkeypatch):
    def set_theme(light, app=PLAIN):
        monkeypatch.setattr(color_scheme, "read_system_uses_light_theme", lambda: 1 if light else 0)
        monkeypatch.setattr(color_scheme, "read_taskbar_appearance", lambda shell_light=False: app)
        monkeypatch.setattr(color_scheme, "_shell_light", None)
        monkeypatch.setattr(color_scheme, "_appearance", None)
    return set_theme


def _cfg(**overrides):
    cfg = dict(D.DEFAULT_CONFIG)
    cfg.update(overrides)
    return cfg


# --- The twins -----------------------------------------------------------------------------------

def test_every_text_colour_has_a_twin():
    assert tuple(R.UNIT_COLORS) == TEXT_STEMS


@pytest.mark.parametrize("light", [False, True])
@pytest.mark.parametrize("stem", TEXT_STEMS)
def test_every_twin_reads_on_every_reference_taskbar(stem, light):
    """>= 4.5:1 (the widget's ~9 pt text is body text) on all four taskbars of its theme."""
    twin = R.UNIT_COLORS[stem][1 if light else 0]
    for bar in (LIGHT_TASKBARS if light else DARK_TASKBARS):
        ratio = color_scheme.contrast_ratio(twin, bar)
        assert ratio >= R.UNIT_MIN_CONTRAST, (stem, twin, bar, round(ratio, 2))


@pytest.mark.parametrize("light", [False, True])
@pytest.mark.parametrize("stem", TEXT_STEMS)
def test_every_twin_is_dimmer_than_its_number_but_only_slightly(stem, light):
    """Dimmer: less contrast than the factory number on every reference taskbar. Slightly: it is the
    factory colour blended at most UNIT_DIM_BLEND toward the theme's reference taskbar (one channel
    of rounding allowed), so the hue - the band's colour signal - is the number's."""
    i = 1 if light else 0
    value, twin = D.THEMED_COLOR_DEFAULTS[stem][i], R.UNIT_COLORS[stem][i]
    for bar in (LIGHT_TASKBARS if light else DARK_TASKBARS):
        assert color_scheme.contrast_ratio(twin, bar) < color_scheme.contrast_ratio(value, bar)
    ref = constants.color.TASKBAR_REFERENCE_LIGHT if light else constants.color.TASKBAR_REFERENCE_DARK
    v, t, b = color_scheme._rgb(value), color_scheme._rgb(twin), color_scheme._rgb(ref)
    fractions = [(vc - tc) / (vc - bc) for vc, tc, bc in zip(v, t, b) if abs(vc - bc) > 40]
    assert fractions and all(0 < f <= R.UNIT_DIM_BLEND + 0.01 for f in fractions), (stem, light, fractions)
    assert max(fractions) - min(fractions) < 0.03, "one blend for every channel (no hue shift)"


# --- What the widget paints ------------------------------------------------------------------------

@pytest.mark.parametrize("light", [False, True])
def test_factory_colours_paint_their_twins(theme, light):
    theme(light)
    rc = RenderConfig.from_dict(_cfg())
    i = 1 if light else 0
    assert rc.unit_colors == {stem: R.UNIT_COLORS[stem][i] for stem in TEXT_STEMS}


@pytest.mark.parametrize("light", [False, True])
def test_a_picked_colour_keeps_its_unit_the_same_colour(theme, light):
    theme(light)
    half = "light" if light else "dark"
    rc = RenderConfig.from_dict(_cfg(**{f"default_color_{half}": "#3366CC", f"low_speed_color_{half}": "#AA00AA"}))
    assert rc.unit_colors["default_color"] == "#3366CC"
    assert rc.unit_colors["low_speed_color"] == "#AA00AA"
    # ...and the colours left at the factory value still get their twins.
    assert rc.unit_colors["high_speed_color"] == R.UNIT_COLORS["high_speed_color"][1 if light else 0]


def test_high_contrast_never_dims(theme):
    theme(False, HC)
    rc = RenderConfig.from_dict(_cfg())
    assert set(rc.unit_colors.values()) == {"#FFFFFF"}
    assert rc.default_color == "#FFFFFF"


def test_a_twin_too_faint_on_an_opaque_background_keeps_the_number_colour(theme):
    """A mid-grey opaque widget background on a dark taskbar: white reads (7.5:1) but its twin #C7C7C7
    would fall under 4.5:1 there, so the unit stays white."""
    theme(False)
    cfg = _cfg(background_color="#555555", background_opacity=100)
    rc = RenderConfig.from_dict(cfg)
    assert rc.default_color == "#FFFFFF"
    assert color_scheme.contrast_ratio(R.UNIT_COLORS["default_color"][0], "#555555") < R.UNIT_MIN_CONTRAST
    assert rc.unit_colors["default_color"] == "#FFFFFF"


# --- The paint ----------------------------------------------------------------------------------------

def _record(monkeypatch, rc, upload=2.5 * MBPS, download=40 * MBPS, compact=False):
    """Paint one readout and return [(pen hex, text)] for every draw_text call."""
    drawn = []
    real = widget_renderer.draw_text

    def spy(painter, x, y, text, *a, **kw):
        drawn.append((painter.pen().color().name().upper(), text))
        return real(painter, x, y, text, *a, **kw)
    monkeypatch.setattr(widget_renderer, "draw_text", spy)
    r = WidgetRenderer(rc, I18nStrings("en_US"))
    img = QImage(200, 48, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(0)
    p = QPainter(img)
    try:
        if compact:
            from netspeedtray.utils.widget_paint import side_bar_fit
            fit = side_bar_fit(r.config, r.metrics, r.arrow_metrics, r.i18n, 48)
            assert not fit.classic
            r.draw_network_compact(p, upload, download, 48, 60, rc, fit)
        else:
            r.draw_network_speeds(p, upload, download, 200, 48, rc)
    finally:
        p.end()
    return drawn, r


@pytest.mark.parametrize("light", [False, True])
@pytest.mark.parametrize("coding", [False, True])
def test_units_paint_dimmer_and_numbers_and_arrows_do_not(q_app, theme, monkeypatch, light, coding):
    theme(light)
    rc = RenderConfig.from_dict(_cfg(color_coding=coding))
    drawn, _ = _record(monkeypatch, rc)
    units = [(pen, t) for pen, t in drawn if t.endswith("ps") or t.endswith("/s")]
    numbers = [(pen, t) for pen, t in drawn if t[:1].isdigit()]
    assert len(units) == 2 and len(numbers) == 2, drawn
    stems_by_pen = {}
    for stem in TEXT_STEMS:
        stems_by_pen[getattr(rc, stem).upper()] = stem
    for (num_pen, _), (unit_pen, _) in zip(numbers, units):
        stem = stems_by_pen[num_pen]
        assert unit_pen == rc.unit_colors[stem].upper() != num_pen
    # The arrows share the number's pen (no custom arrow colours), as before.
    arrows = [pen for pen, t in drawn if t in (rc.arrow_up_symbol or "\u2191", rc.arrow_down_symbol or "\u2193")]
    assert arrows and all(pen in {n for n, _ in numbers} for pen in arrows)


def test_the_side_bar_unit_row_is_dimmer_too(q_app, theme, monkeypatch):
    theme(False)
    rc = RenderConfig.from_dict(_cfg(color_coding=False))
    drawn, _ = _record(monkeypatch, rc, compact=True)
    unit_rows = [pen for pen, t in drawn if t.endswith("ps") or t.endswith("/s")]
    assert unit_rows and set(unit_rows) == {R.UNIT_COLORS["default_color"][0]}


def test_a_connection_mark_dims_the_unit_with_the_number(q_app, theme, monkeypatch):
    """While a connection mark is up the whole reading is the one dimmed pen, units included."""
    theme(False)
    rc = RenderConfig.from_dict(_cfg(color_coding=False))
    drawn = []
    real = widget_renderer.draw_text
    monkeypatch.setattr(widget_renderer, "draw_text",
                        lambda p, x, y, t, *a, **kw: (drawn.append(p.pen().color().name(QColor.NameFormat.HexArgb)), real(p, x, y, t, *a, **kw)))
    r = WidgetRenderer(rc, I18nStrings("en_US"))
    r.conn_mark = R.CONN_MARK_LOST
    img = QImage(200, 48, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(0)
    p = QPainter(img)
    try:
        r.draw_network_speeds(p, 2.5 * MBPS, 40 * MBPS, 200, 48, rc)
    finally:
        p.end()
    assert drawn and len(set(drawn)) == 1


def test_the_width_does_not_move(q_app, theme):
    """Units are measured in the number's font: the twin changes the pen only."""
    theme(False)
    rc = RenderConfig.from_dict(_cfg())
    plain = RenderConfig.from_dict(_cfg())
    plain.unit_colors = {}
    i18n = I18nStrings("en_US")
    assert (WidgetRenderer(rc, i18n).network_panel_width(2.5 * MBPS, 40 * MBPS, rc)
            == WidgetRenderer(plain, i18n).network_panel_width(2.5 * MBPS, 40 * MBPS, plain))

