"""
2.3 C10 - the widget's connection mark, on real pixels through the shared paint path (render_widget).

While the connection is down (or Windows reports no internet) the widget says so in one grammar, SOLID
vs HOLLOW: a pip in the upload arrow's cell - a disc for what we measured, a ring for Windows' verdict -
or, with no arrow cell ("Hide arrows", a side bar too narrow for arrows), a rail in the free left
margin - a solid bar / a tall "!" (no room: dimming alone). The values are drawn in the secondary text
colour. The promises checked here:

  * it is drawn in every layout that has a speed row (two-row, small taskbar, side by side, split graphs,
    an Auto-Cycle phase, the side taskbar's compact readout) x dark / light / High Contrast x LTR / RTL
    x 100 / 150 %, inside the widget, and never over a text pixel;
  * it costs ZERO width: the content bounds are identical with and without it, in all 17 locales, and
    nothing is painted outside the widget's rect;
  * the paused cue wins the arrow cell (and the rail); with "Hide arrows" the rail, never a pip, at the
    same place at any value, and the values are dimmed; High Contrast paints both cues in WindowText and
    the values in GrayText; one palette (>= 3:1 on every taskbar) for the pip and the rail;
  * docked at the taskbar's left end with "Hide arrows" the rail and the pause glyph keep the tray
    side's margin (a fixed inset, capped at the tray side's right-align shift; side bars untouched) -
    the glyph only where that margin fits it, checked in the real font (none at default sizes);
  * the pip is the same in RTL and round; the side bar's unit row dims with the values;
    the mark's colours follow the taskbar's theme, not the text colour.
"""
import numpy as np
import pytest
from dataclasses import replace
from PyQt6.QtCore import QRect
from PyQt6.QtGui import QColor, QImage, QPainter

from netspeedtray import constants
from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.tests.unit import test_ram_vram_render_guard as g
from netspeedtray.tests.unit import test_side_taskbar_compact as side
from netspeedtray.utils import color_scheme
from netspeedtray.utils.taskbar_appearance import PLAIN, TaskbarAppearance
from netspeedtray.utils.widget_paint import WidgetMetrics, font_from_config, render_widget
from netspeedtray.utils.widget_renderer import WidgetRenderer

R = constants.renderer
LOST, WIN = R.CONN_MARK_LOST, R.CONN_MARK_WINDOWS
METRICS = WidgetMetrics(upload_mbps=0.0, download_mbps=0.4, cpu_usage=37.0, gpu_usage=52.0,
                        ram_used=9.2, ram_total=16.0)
SBS = dict(widget_display_mode="side_by_side", monitor_cpu_enabled=True)
SPLIT = dict(graph_enabled=True, graph_split_directions=True)
# name: (overrides, "h<thickness>" | "v<thickness>", small taskbar, cycle phase)
LAYOUTS = {
    "two_row": ({}, "h48", False, "network_only"),
    "small_taskbar": ({}, "h32", True, "network_only"),
    "side_by_side": (SBS, "h48", False, "network_only"),
    "split_graphs": (SPLIT, "h48", False, "network_only"),
    "cycle_download_phase": (dict(SPLIT, widget_display_mode="cycle", monitor_cpu_enabled=True),
                             "h48", False, "network_download"),
    "side_bar_compact": ({}, "v48", False, "network_only"),
    "side_bar_split": (SPLIT, "v48", False, "network_only"),
}
HC = TaskbarAppearance(high_contrast=True, hc_text="#FFFFFF", hc_background="#000000", hc_gray_text="#A6A6A6")
THEMES = {"dark": (0, PLAIN), "light": (1, PLAIN), "hc": (0, HC)}


@pytest.fixture
def theme(monkeypatch):
    def set_theme(name):
        light, app = THEMES[name]
        monkeypatch.setattr(color_scheme, "read_system_uses_light_theme", lambda: light)
        monkeypatch.setattr(color_scheme, "read_taskbar_appearance", lambda shell_light=False: app)
        monkeypatch.setattr(color_scheme, "_shell_light", None)
        monkeypatch.setattr(color_scheme, "_appearance", None)
    return set_theme


def _size(cfg, layout, small, lang="en_US"):
    if layout.startswith("v"):
        w, h, _fit = side._size(cfg, side._taskbar(side.LEFT, int(layout[1:])), lang)
        return w, h, None, "vertical"
    w, h, nw = g._size(cfg, g.BOTTOM, int(layout[1:]), 1.0, small)
    return w, h, nw, "horizontal"


def _paint(cfg, layout, small, phase, mark, *, lang="en_US", dpr=1.0, paused=False, draw_mark=True,
           monkeypatch=None, metrics=METRICS, pinned=False, extra_slot=0):
    """(RGBA array on a canvas 2x the widget, renderer, (w, h)). ``draw_mark=False`` keeps the frame's
    mark state (dimmed values, no upload arrow) but paints no mark - the text mask. ``pinned``: docked
    at the taskbar's left end (slack_on_right); ``extra_slot``: px of spare width added to the widget
    and its network slot (a worst-case reserve wider than the live readout)."""
    w, h, nw, lm = _size(cfg, layout, small, lang)
    w += extra_slot
    if nw is not None:
        nw += extra_slot
    r = WidgetRenderer(cfg, I18nStrings(lang))
    if not draw_mark:
        monkeypatch.setattr(WidgetRenderer, "_draw_conn_mark", lambda self, p, box: None)
        monkeypatch.setattr(WidgetRenderer, "_draw_conn_rail", lambda self, p, box: None)
    img = QImage(round(2 * w * dpr), round(2 * h * dpr), QImage.Format.Format_ARGB32)
    img.setDevicePixelRatio(dpr)
    img.fill(QColor(0, 0, 0, 0))
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)      # as the live widget paints
    try:
        render_widget(p, QRect(0, 0, w, h), r, r.config, replace(metrics, conn_mark=mark), layout_mode=lm,
                      cycle_mode=phase, network_width=nw, font=font_from_config(cfg), paused=paused,
                      slack_on_right=pinned)
    finally:
        p.end()
    if not draw_mark:
        monkeypatch.undo()
    img = img.convertToFormat(QImage.Format.Format_RGBA8888)
    ptr = img.constBits()
    ptr.setsize(img.sizeInBytes())
    arr = np.frombuffer(ptr, dtype=np.uint8).reshape((img.height(), img.width(), 4)).copy()
    return arr, r, (w, h)


def _side_fit(cfg, kind, lang):
    return side._size(cfg, side._taskbar(side.LEFT, int(kind[1:])), lang)[2]


def _tier_no_arrows():
    from netspeedtray.utils.widget_paint import TIER_NO_ARROWS
    return TIER_NO_ARROWS


def _box(rect, dpr=1.0):
    """A recorded mark rect (logical px: the painter's transform, not the device pixel ratio) as the
    device-pixel box it covers."""
    return (int(np.floor(rect.left() * dpr)), int(np.floor(rect.top() * dpr)),
            int(np.ceil(rect.right() * dpr)) + 1, int(np.ceil(rect.bottom() * dpr)) + 1)


@pytest.mark.parametrize("dpr", [1.0, 1.5])
@pytest.mark.parametrize("lang", ["en_US", "he_IL"])
@pytest.mark.parametrize("theme_name", list(THEMES))
@pytest.mark.parametrize("layout", list(LAYOUTS))
@pytest.mark.parametrize("mark", [LOST, WIN])
def test_mark_in_every_layout_inside_the_widget_and_off_the_text(q_app, theme, monkeypatch, layout,
                                                                 theme_name, lang, dpr, mark):
    theme(theme_name)
    over, kind, small, phase = LAYOUTS[layout]
    cfg = g._config(dict(over))
    full, r, (w, h) = _paint(cfg, kind, small, phase, mark, lang=lang, dpr=dpr)
    rects = list(r.conn_mark_rects)
    if kind.startswith("v") and _side_fit(cfg, kind, lang).tier >= _tier_no_arrows():
        # A side bar too narrow for arrows: like "Hide arrows" (tested on its own below).
        assert len(rects) <= 1
        if not rects:
            return
    assert len(rects) == 1, f"{layout}: expected one mark, got {len(rects)}"
    x0, y0, x1, y1 = _box(rects[0], dpr)
    W, H = round(w * dpr), round(h * dpr)
    assert 0 <= x0 and x1 <= W and 0 <= y0 and y1 <= H, f"{layout}: mark outside the widget"
    assert (full[y0:y1, x0:x1, 3] > 2).any(), f"{layout}: mark rect recorded but nothing painted"
    text, _r, _ = _paint(cfg, kind, small, phase, mark, lang=lang, dpr=dpr, draw_mark=False,
                         monkeypatch=monkeypatch)
    # Only TEXT counts (glyph ink, not the graph): with the graph off the mask is text only.
    if not cfg.get("graph_enabled"):
        assert not (text[y0:y1, x0:x1, 3] > 2).any(), f"{layout}: the mark overlaps text"
    plain, _r, _ = _paint(cfg, kind, small, phase, None, lang=lang, dpr=dpr)
    beyond = np.ones(full.shape[:2], dtype=bool)
    beyond[:H, :W] = False
    added = (full[..., 3] > 0) & ~(plain[..., 3] > 0)
    assert not added[beyond].any(), f"{layout}: the mark frame painted outside the widget"


@pytest.mark.parametrize("layout", list(LAYOUTS))
def test_no_mark_means_no_mark_and_the_frame_is_unchanged(q_app, theme, layout):
    """OK / starting / checks off (conn_mark None) paints exactly today's frame."""
    theme("dark")
    over, kind, small, phase = LAYOUTS[layout]
    cfg = g._config(dict(over))
    a, r, _ = _paint(cfg, kind, small, phase, None)
    assert r.conn_mark_rects == []
    b, _r, _ = _paint(cfg, kind, small, phase, None)
    assert np.array_equal(a, b)


LANGS = sorted(I18nStrings.LANGUAGE_MAP)


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("layout", ["two_row", "side_by_side", "split_graphs", "side_bar_compact"])
def test_zero_width_cost_in_every_locale(q_app, theme, lang, layout):
    """The widget's size comes from the layout, which never sees the state; the content the renderer
    lays out (what the side-by-side right-align and the menu centring measure) is identical with and
    without a mark, and nothing is painted outside the widget."""
    assert len(LANGS) == 17
    theme("dark")
    over, kind, small, phase = LAYOUTS[layout]
    cfg = g._config(dict(over))
    sizes = set()
    bounds = []
    outside = []
    for mark in (None, LOST, WIN):
        arr, r, (w, h) = _paint(cfg, kind, small, phase, mark, lang=lang)
        sizes.add((w, h))
        bounds.append(r.get_content_bounds().getRect())
        beyond = np.ones(arr.shape[:2], dtype=bool)
        beyond[:h, :w] = False
        outside.append(arr[..., 3][beyond] > 0)
    # Whatever today's frame paints past its edge (a long unit at a large font), the mark adds none.
    assert not (outside[1] & ~outside[0]).any() and not (outside[2] & ~outside[0]).any(), lang
    assert len(sizes) == 1
    assert bounds[0] == bounds[1] == bounds[2], f"{lang}: content bounds moved with the mark: {bounds}"


def test_paused_cue_wins_the_cell(q_app, theme):
    theme("dark")
    cfg = g._config({})
    _arr, r, _ = _paint(cfg, "h48", False, "network_only", LOST, paused=True)
    assert r.conn_mark_rects == []
    assert len(r.pause_glyph_rects) == 1


def test_values_are_dimmed_while_a_mark_is_up(q_app, theme):
    """Every value pixel is drawn in the dimmed pen: the brightest text alpha drops to the secondary
    text alpha (white text on a transparent canvas: alpha IS the ink)."""
    theme("dark")
    cfg = g._config({})
    plain, _r, _ = _paint(cfg, "h48", False, "network_only", None)
    dim, r, (w, h) = _paint(cfg, "h48", False, "network_only", LOST)
    x0, y0, x1, y1 = _box(r.conn_mark_rects[0])
    dim[y0:y1, x0:x1] = 0                       # the mark itself is full strength
    assert plain[..., 3].max() == 255
    assert dim[..., 3].max() <= round(255 * R.CONN_DIM_ALPHA[0]) + 1


def test_high_contrast_mark_in_window_text_values_in_gray_text(q_app, theme):
    theme("hc")
    cfg = g._config({})
    arr, r, _ = _paint(cfg, "h48", False, "network_only", LOST)
    x0, y0, x1, y1 = _box(r.conn_mark_rects[0])
    mark = arr[y0:y1, x0:x1]
    solid = mark[mark[..., 3] == 255][:, :3]
    assert len(solid) and (solid == [255, 255, 255]).all(), "mark not in WindowText"
    rest = arr.copy()
    rest[y0:y1, x0:x1] = 0
    solid = rest[rest[..., 3] == 255][:, :3]
    assert len(solid) and (solid == [0xA6, 0xA6, 0xA6]).all(), "values not in GrayText (or with opacity)"


def test_rtl_pip_is_the_same(q_app, theme):
    """The pip is a symbol, like the arrows: the same pixels in a right-to-left UI."""
    theme("dark")
    cfg = g._config({})
    for mark in (LOST, WIN):
        en, r_en, _ = _paint(cfg, "h48", False, "network_only", mark, lang="en_US")
        he, r_he, _ = _paint(cfg, "h48", False, "network_only", mark, lang="he_IL")
        a, b = _box(r_en.conn_mark_rects[0]), _box(r_he.conn_mark_rects[0])
        assert a == b
        x0, y0, x1, y1 = a
        ink_en = en[y0:y1, x0:x1, 3] > 2      # (the widget's background is alpha 1, for hit-testing)
        ink_he = he[y0:y1, x0:x1, 3] > 2
        assert ink_en.any() and np.array_equal(ink_en, ink_he)


def test_the_two_shapes_differ(q_app, theme):
    theme("dark")
    cfg = g._config({})
    lost, r1, _ = _paint(cfg, "h48", False, "network_only", LOST)
    win, r2, _ = _paint(cfg, "h48", False, "network_only", WIN)
    x0, y0, x1, y1 = _box(r1.conn_mark_rects[0])
    assert not np.array_equal(lost[y0:y1, x0:x1, 3] > 2, win[y0:y1, x0:x1, 3] > 2)


@pytest.mark.parametrize("swap", [False, True])
def test_mark_takes_the_upload_row_and_the_download_arrow_stays(q_app, theme, swap):
    theme("dark")
    cfg = g._config(dict(swap_upload_download=swap))
    _arr, r, (w, h) = _paint(cfg, "h48", False, "network_only", LOST)
    rect = r.conn_mark_rects[0]
    assert (rect.center().y() > h / 2) is swap      # the upload row: on top unless swapped


NO_ARROW_LAYOUTS = {
    "two_row": ({}, "h48", False, "network_only"),
    "small_taskbar": ({}, "h32", True, "network_only"),
    "side_by_side": (SBS, "h48", False, "network_only"),
    "split_graphs": (SPLIT, "h48", False, "network_only"),
    "cycle_download_phase": (dict(SPLIT, widget_display_mode="cycle", monitor_cpu_enabled=True),
                             "h48", False, "network_download"),
    "side_bar_compact": ({}, "v48", False, "network_only"),
}
# Layouts whose left margin always has room for the rail (the rest may fall back to dimming alone).
RAIL_ALWAYS = ("two_row", "small_taskbar", "side_by_side", "split_graphs")


@pytest.mark.parametrize("pinned", [False, True])
@pytest.mark.parametrize("dpr", [1.0, 1.5])
@pytest.mark.parametrize("theme_name", list(THEMES))
@pytest.mark.parametrize("layout", list(NO_ARROW_LAYOUTS))
@pytest.mark.parametrize("mark", [LOST, WIN])
def test_hide_arrows_draws_the_rail_inside_the_widget_off_the_text(q_app, theme, monkeypatch, mark, layout,
                                                                  theme_name, dpr, pinned):
    """With no arrow cell the pip's stand-in is ONE rail in the free left margin (or, without room,
    nothing): inside the widget, never over a text pixel, nothing painted outside, the content bounds
    unchanged. Docked at the left end too (``pinned``, 2.3.1): the readout keeps a left margin."""
    theme(theme_name)
    over, kind, small, phase = NO_ARROW_LAYOUTS[layout]
    cfg = g._config(dict(over, hide_arrows=True))
    full, r, (w, h) = _paint(cfg, kind, small, phase, mark, dpr=dpr, pinned=pinned)
    rects = list(r.conn_mark_rects)
    assert len(rects) <= 1
    if layout in RAIL_ALWAYS:
        assert len(rects) == 1, f"{layout}: no rail"
    W, H = round(w * dpr), round(h * dpr)
    if rects:
        rect = rects[0]
        x0, y0, x1, y1 = _box(rect, dpr)
        assert 0 <= x0 and 0 <= y0 and x1 <= W and y1 <= H, f"{layout}: rail outside the widget"
        assert rect.height() >= 3 * rect.width(), f"{layout}: not a rail"
        assert (full[y0:y1, x0:x1, 3] > 2).any(), f"{layout}: rail recorded but nothing painted"
        text, _r, _ = _paint(cfg, kind, small, phase, mark, dpr=dpr, draw_mark=False, monkeypatch=monkeypatch,
                             pinned=pinned)
        if not cfg.get("graph_enabled"):
            assert not (text[y0:y1, x0:x1, 3] > 2).any(), f"{layout}: the rail overlaps text"
    plain, r0, _ = _paint(cfg, kind, small, phase, None, dpr=dpr, pinned=pinned)
    assert r0.conn_mark_rects == []
    assert r0.get_content_bounds() == r.get_content_bounds()
    beyond = np.ones(full.shape[:2], dtype=bool)
    beyond[:H, :W] = False
    added = (full[..., 3] > 0) & ~(plain[..., 3] > 0)
    assert not added[beyond].any(), f"{layout}: the rail painted outside the widget"


# --- docked at the left end (`pin_left_edge`, slack_on_right) with "Hide arrows" (2.3.1) -----------
# The tray side gets its left margin from the right-align; a pinned readout is shifted by a fixed inset
# (widget_paint._pinned_margin_inset), capped at that right-align shift, so the rail and the pause glyph
# keep their margin there too.
PAUSE_IN_MARGIN = ("two_row", "small_taskbar", "side_by_side", "cycle_download_phase")


@pytest.fixture
def real_font(q_app):
    """The app's real default font, loaded from its file for ONE test (test_hw_suffix_no_source's
    module-wide twin would leave it loaded for this module's fallback-font tests)."""
    import os
    from PyQt6.QtGui import QFontDatabase
    fonts = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    for file, family in (("SegUIVar.ttf", "Segoe UI Variable"), ("segoeui.ttf", "Segoe UI")):
        path = os.path.join(fonts, file)
        font_id = QFontDatabase.addApplicationFont(path) if os.path.exists(path) else -1
        if font_id >= 0:
            yield family
            QFontDatabase.removeApplicationFont(font_id)
            return
    pytest.skip("no Segoe UI font file on this machine")


@pytest.mark.parametrize("font_size", [9, 12])
@pytest.mark.parametrize("layout", PAUSE_IN_MARGIN)
def test_pinned_hide_arrows_pause_glyph_follows_the_tray_side(q_app, theme, real_font, layout, font_size):
    """In the REAL font (VM pass 2.3.1, bug 3): the offscreen platform's fallback font paints every
    character 12 px wide, so the widget's one-digit worst-case reserve ("8888.8" sized, "888.8" drawn)
    read as a 12 px margin and the margin glyph (12.4 px with its pads at 48 px) fit - in Segoe UI the
    digit is ~7 px and it never does, pinned or not: dimming alone, by design (the glyph never widens
    the widget). The pin keeps the tray side's outcome either way; with a margin to give (a wider
    reserve) the pinned inset makes room for the glyph left of the readout."""
    theme("dark")
    over, kind, small, phase = NO_ARROW_LAYOUTS[layout]
    cfg = g._config(dict(over, hide_arrows=True, font_family=real_font, font_size=font_size))
    _a, tray, _ = _paint(cfg, kind, small, phase, None, paused=True)
    _a, pin, _ = _paint(cfg, kind, small, phase, None, paused=True, pinned=True)
    assert len(pin.pause_glyph_rects) == len(tray.pause_glyph_rects), layout
    for r in (tray, pin):
        for glyph in r.pause_glyph_rects:
            assert glyph.right() < r.get_content_bounds().left()
    _a, wide, _ = _paint(cfg, kind, small, phase, None, paused=True, pinned=True, extra_slot=40)
    assert len(wide.pause_glyph_rects) == 1, f"{layout}: the pinned inset left no room for the glyph"
    assert wide.pause_glyph_rects[0].right() < wide.get_content_bounds().left()


@pytest.mark.parametrize("paused", [False, True])
@pytest.mark.parametrize("layout", [k for k in NO_ARROW_LAYOUTS if not k.startswith("side_bar")])
def test_pinned_hide_arrows_digits_hold_still_when_a_mark_appears(q_app, theme, layout, paused):
    theme("dark")
    over, kind, small, phase = NO_ARROW_LAYOUTS[layout]
    cfg = g._config(dict(over, hide_arrows=True))
    _a, plain, _ = _paint(cfg, kind, small, phase, None, pinned=True)
    _a, marked, _ = _paint(cfg, kind, small, phase, LOST, pinned=True, paused=paused)
    assert marked.get_content_bounds() == plain.get_content_bounds()


@pytest.mark.parametrize("layout", ["two_row", "side_by_side", "cycle_download_phase"])
def test_pinned_inset_is_fixed_and_capped_at_the_right_align_shift(q_app, theme, layout):
    """With spare width to give, the pinned readout moves by the inset only (the slack stays on the
    right); with less, by no more than the tray side's own shift."""
    from netspeedtray.utils.widget_paint import _pinned_margin_inset
    theme("dark")
    over, kind, small, phase = NO_ARROW_LAYOUTS[layout]
    cfg = g._config(dict(over, hide_arrows=True))
    _a, wide_tray, (_w, h) = _paint(cfg, kind, small, phase, LOST, extra_slot=40)
    _a, wide_pin, _ = _paint(cfg, kind, small, phase, LOST, pinned=True, extra_slot=40)
    assert wide_pin.get_content_bounds().left() == R.TEXT_MARGIN + _pinned_margin_inset(h)
    assert wide_pin.get_content_bounds().left() < wide_tray.get_content_bounds().left()
    assert len(wide_pin.conn_mark_rects) == 1
    _a, tray, _ = _paint(cfg, kind, small, phase, LOST)
    _a, pin, _ = _paint(cfg, kind, small, phase, LOST, pinned=True)
    assert R.TEXT_MARGIN < pin.get_content_bounds().left() <= tray.get_content_bounds().left()


def test_pinned_with_arrows_is_unchanged(q_app, theme):
    """An arrow cell carries the pip: no inset, the readout starts at the margin as before."""
    theme("dark")
    cfg = g._config(dict(SBS))
    _a, pin, _ = _paint(cfg, "h48", False, "network_only", LOST, pinned=True, extra_slot=40)
    assert pin.get_content_bounds().left() == R.TEXT_MARGIN


@pytest.mark.parametrize("mark", [None, LOST])
def test_pinned_inset_never_touches_a_side_taskbar(q_app, theme, mark):
    theme("dark")
    cfg = g._config(dict(hide_arrows=True))
    tray, r1, _ = _paint(cfg, "v48", False, "network_only", mark)
    pin, r2, _ = _paint(cfg, "v48", False, "network_only", mark, pinned=True)
    assert np.array_equal(tray, pin)
    assert r1.get_content_bounds() == r2.get_content_bounds()


@pytest.mark.parametrize("small", [False, True])
@pytest.mark.parametrize("mark", [LOST, WIN])
@pytest.mark.parametrize("up", [0.0, 9.9, 12.3, 888.8])
def test_hide_arrows_rail_holds_still_and_the_values_dim(q_app, theme, up, mark, small):
    """The rail sits left of the number area - the SAME place at any value (it never moves with the
    digit count); every other pixel is in the dimmed pen."""
    theme("dark")
    cfg = g._config(dict(hide_arrows=True))
    kind = "h32" if small else "h48"
    arr, r, (w, h) = _paint(cfg, kind, small, "network_only", mark, metrics=replace(METRICS, upload_mbps=up))
    _a, r0, _ = _paint(cfg, kind, small, "network_only", mark, metrics=replace(METRICS, upload_mbps=0.0))
    assert len(r.conn_mark_rects) == 1
    assert r0.conn_mark_rects[0] == r.conn_mark_rects[0], "the rail moved with the value"
    x0, y0, x1, y1 = _box(r.conn_mark_rects[0])
    rest = arr.copy()
    rest[y0:y1, x0:x1] = 0
    assert rest[..., 3].max() <= round(255 * R.CONN_DIM_ALPHA[0]) + 1


@pytest.mark.parametrize("theme_name", list(THEMES))
def test_the_two_rails_differ_solid_vs_bang(q_app, theme, theme_name):
    """A solid bar vs a tall "!" - a gap near the bottom tells them apart without colour, in High
    Contrast too."""
    theme(theme_name)
    cfg = g._config(dict(hide_arrows=True))
    lost, r1, _ = _paint(cfg, "h48", False, "network_only", LOST)
    win, r2, _ = _paint(cfg, "h48", False, "network_only", WIN)
    assert r1.conn_mark_rects[0] == r2.conn_mark_rects[0]
    x0, y0, x1, y1 = _box(r1.conn_mark_rects[0])
    cx = int(r1.conn_mark_rects[0].center().x())
    col_lost = lost[y0:y1, cx, 3] > 128
    col_win = win[y0:y1, cx, 3] > 128
    assert col_lost[1:-1].all(), "the lost rail is one solid bar"
    assert not col_win[1:-1].all() and col_win[-2], "the Windows rail is a bar, a gap and a dot"


@pytest.mark.parametrize("theme_name", ["dark", "light"])
@pytest.mark.parametrize("mark", [LOST, WIN])
def test_rail_is_drawn_in_the_pip_palette(q_app, theme, theme_name, mark):
    """One palette for both cues: the rail's body is the pip's colour for the taskbar's theme."""
    theme(theme_name)
    cfg = g._config(dict(hide_arrows=True))
    arr, r, _ = _paint(cfg, "h48", False, "network_only", mark)
    rect = r.conn_mark_rects[0]
    cx, cy = int(rect.center().x()), int(rect.top() + rect.height() / 3)
    want = QColor(R.CONN_MARK_COLORS[mark][0 if theme_name == "dark" else 1])
    assert tuple(arr[cy, cx]) == (want.red(), want.green(), want.blue(), 255)


def test_high_contrast_rail_in_window_text(q_app, theme):
    theme("hc")
    cfg = g._config(dict(hide_arrows=True))
    for mark in (LOST, WIN):
        arr, r, _ = _paint(cfg, "h48", False, "network_only", mark)
        x0, y0, x1, y1 = _box(r.conn_mark_rects[0])
        rail = arr[y0:y1, x0:x1]
        solid = rail[rail[..., 3] == 255][:, :3]
        assert len(solid) and (solid == [255, 255, 255]).all(), f"{mark}: rail not in WindowText"


def test_palette_clears_3_to_1_on_every_taskbar():
    """The soft rose / warm amber clear 3:1 (non-text graphics) against every dark and light taskbar
    background - the pip and the rail share them."""
    dark = ("#000000", "#1C1C1C", "#202020", "#2B2B2B")
    light = ("#E8E8E8", "#EEEEEE", "#F3F3F3", "#FFFFFF")
    for mark, (on_dark, on_light) in R.CONN_MARK_COLORS.items():
        assert min(color_scheme.contrast_ratio(on_dark, b) for b in dark) >= 3.0, mark
        assert min(color_scheme.contrast_ratio(on_light, b) for b in light) >= 3.0, mark


def test_paused_wins_over_the_rail(q_app, theme):
    theme("dark")
    cfg = g._config(dict(hide_arrows=True))
    _arr, r, _ = _paint(cfg, "h48", False, "network_only", LOST, paused=True)
    assert r.conn_mark_rects == []
    _arr, r, _ = _paint(cfg, "h32", True, "network_only", WIN, paused=True)
    assert r.conn_mark_rects == []


def test_no_rail_while_arrows_are_shown(q_app, theme, monkeypatch):
    """With arrows the pip carries it: the rail is never drawn too."""
    theme("dark")
    calls = []
    monkeypatch.setattr(WidgetRenderer, "_draw_conn_rail", lambda self, p, box: calls.append(box))
    for layout in ("two_row", "small_taskbar", "side_by_side", "split_graphs"):
        over, kind, small, phase = LAYOUTS[layout]
        _paint(g._config(dict(over)), kind, small, phase, LOST)
    assert calls == []


def test_side_bar_unit_row_dims_with_the_values(q_app, theme):
    """The side taskbar's compact readout puts the unit ("Mbps") on a row of its own: it is part of the
    reading, so it dims too - no full-strength pixel outside the mark."""
    theme("dark")
    cfg = g._config({})
    fit = _side_fit(cfg, "v48", "en_US")
    from netspeedtray.utils.widget_paint import TIER_INLINE_UNIT
    assert fit.tier > TIER_INLINE_UNIT, "this layout must have a unit row"
    plain, _r, _ = _paint(cfg, "v48", False, "network_only", None)
    assert plain[..., 3].max() == 255
    arr, r, _ = _paint(cfg, "v48", False, "network_only", LOST)
    for rect in r.conn_mark_rects:
        x0, y0, x1, y1 = _box(rect)
        arr[y0:y1, x0:x1] = 0
    assert arr[..., 3].max() <= round(255 * R.CONN_DIM_ALPHA[0]) + 1


def test_dim_alpha_is_fluents_secondary_text_per_theme(q_app, theme):
    """TextFillColorSecondary: white at 0.77 on a dark taskbar, black at 0.62 on a light one."""
    assert R.CONN_DIM_ALPHA == (0.77, 0.62)
    for name, idx in (("dark", 0), ("light", 1)):
        theme(name)
        cfg = g._config({})
        arr, r, _ = _paint(cfg, "h48", False, "network_only", LOST)
        x0, y0, x1, y1 = _box(r.conn_mark_rects[0])
        arr[y0:y1, x0:x1] = 0
        assert abs(int(arr[..., 3].max()) - round(255 * R.CONN_DIM_ALPHA[idx])) <= 1, name


@pytest.mark.parametrize("theme_name,text,expected", [
    ("dark", "#333333", "dark"),      # a dark text colour on a dark taskbar: still the dark-bar mark
    ("light", "#F0F0F0", "light"),    # a light text colour on a light taskbar: the light-bar mark
])
def test_mark_colours_follow_the_taskbar_theme_not_the_text(q_app, theme, theme_name, text, expected):
    theme(theme_name)
    stem = "default_color_" + theme_name
    cfg = g._config({stem: text})
    arr, r, _ = _paint(cfg, "h48", False, "network_only", LOST)
    x0, y0, x1, y1 = _box(r.conn_mark_rects[0])
    mark = arr[y0:y1, x0:x1]
    solid = mark[mark[..., 3] == 255][:, :3]
    want = QColor(R.CONN_MARK_COLORS[LOST][0 if expected == "dark" else 1])
    assert len(solid) and (solid == [want.red(), want.green(), want.blue()]).all()


@pytest.mark.parametrize("s", [7, 9, 11, 13, 15, 19, 29])
def test_disc_is_solid_and_ring_is_hollow(q_app, theme, s):
    """At every pip size: the disc's centre is full ink, the ring's is clear while its edge is inked -
    so the two read apart by form alone. Both are round: the ink is symmetric about the centre."""
    from PyQt6.QtGui import QImage as _QImage
    theme("dark")
    r = WidgetRenderer(g._config({}), I18nStrings("en_US"))
    out = {}
    for mark in (LOST, WIN):
        r.conn_mark = mark
        img = _QImage(s, s, _QImage.Format.Format_ARGB32)
        img.fill(QColor(0, 0, 0, 0))
        p = QPainter(img)
        try:
            r._draw_conn_mark(p, QRect(0, 0, s, s))
        finally:
            p.end()
        a = np.array([[QColor.fromRgba(img.pixel(x, y)).alpha() for x in range(s)] for y in range(s)])
        assert np.abs(a - a[::-1, :]).max() <= 2 and np.abs(a - a[:, ::-1]).max() <= 2, f"{mark} not round"
        out[mark] = a
    mid = s // 2
    assert out[LOST][mid, mid] == 255
    assert out[WIN][mid, mid] <= 2
    assert out[WIN][mid].max() >= 200, "the ring has no edge"


def test_speed_line_allocates_no_closure_per_paint():
    """_draw_speed_line runs for every row of every frame: no nested function built per call."""
    import types
    code = WidgetRenderer._draw_speed_line.__code__
    assert not [c for c in code.co_consts if isinstance(c, types.CodeType)]


def test_hardware_only_modes_have_no_row_for_a_mark(q_app, theme):
    theme("dark")
    cfg = g._config(dict(widget_display_mode="cycle", monitor_cpu_enabled=True))
    _arr, r, _ = _paint(cfg, "h48", False, "cpu_only", LOST)
    assert r.conn_mark_rects == []


def test_pip_is_centred_in_the_arrow_cell(q_app, theme):
    """The pip's ink is centred in its box (the arrow glyph's ink centre), so it sits where the arrow
    was, at 100 % and 150 %."""
    theme("dark")
    cfg = g._config({})
    for dpr in (1.0, 1.5):
        for mark in (LOST, WIN):
            arr, r, _ = _paint(cfg, "h48", False, "network_only", mark, dpr=dpr)
            rect = r.conn_mark_rects[0]
            x0, y0, x1, y1 = _box(rect, dpr)
            a = arr[y0:y1, x0:x1, 3].astype(float)
            a[a <= 2] = 0
            ys, xs = np.nonzero(a)
            cx = x0 + (a.sum(0) * np.arange(a.shape[1])).sum() / a.sum() + 0.5
            cy = y0 + (a.sum(1) * np.arange(a.shape[0])).sum() / a.sum() + 0.5
            assert abs(cx - rect.center().x() * dpr) <= 0.75 and abs(cy - rect.center().y() * dpr) <= 0.75
