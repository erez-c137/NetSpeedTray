"""
2.3 C10 - the widget's connection mark, on real pixels through the shared paint path (render_widget).

While the connection is down (or Windows reports no internet) a small vector mark takes the upload
arrow's cell - a slashed ring for what we measured, a warning triangle for Windows' verdict - and the
values are drawn in the secondary text colour. The promises checked here:

  * it is drawn in every layout that has a speed row (two-row, small taskbar, side by side, split graphs,
    an Auto-Cycle phase, the side taskbar's compact readout) x dark / light / High Contrast x LTR / RTL
    x 100 / 150 %, inside the widget, and never over a text pixel;
  * it costs ZERO width: the content bounds are identical with and without it, in all 17 locales, and
    nothing is painted outside the widget's rect;
  * the paused cue wins the arrow cell; "Hide arrows" puts it in the number area's leading slack only
    when the value leaves room; High Contrast paints it in WindowText and the values in GrayText;
  * the RTL slash is the LTR slash mirrored.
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
           monkeypatch=None, metrics=METRICS):
    """(RGBA array on a canvas 2x the widget, renderer, (w, h)). ``draw_mark=False`` keeps the frame's
    mark state (dimmed values, no upload arrow) but paints no mark - the text mask."""
    w, h, nw, lm = _size(cfg, layout, small, lang)
    r = WidgetRenderer(cfg, I18nStrings(lang))
    if not draw_mark:
        monkeypatch.setattr(WidgetRenderer, "_draw_conn_mark", lambda self, p, box: None)
    img = QImage(round(2 * w * dpr), round(2 * h * dpr), QImage.Format.Format_ARGB32)
    img.setDevicePixelRatio(dpr)
    img.fill(QColor(0, 0, 0, 0))
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)      # as the live widget paints
    try:
        render_widget(p, QRect(0, 0, w, h), r, r.config, replace(metrics, conn_mark=mark), layout_mode=lm,
                      cycle_mode=phase, network_width=nw, font=font_from_config(cfg), paused=paused)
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


def test_rtl_slash_is_the_ltr_slash_mirrored(q_app, theme):
    theme("dark")
    cfg = g._config({})
    en, r_en, _ = _paint(cfg, "h48", False, "network_only", LOST, lang="en_US")
    he, r_he, _ = _paint(cfg, "h48", False, "network_only", LOST, lang="he_IL")
    a, b = _box(r_en.conn_mark_rects[0]), _box(r_he.conn_mark_rects[0])
    assert a == b
    x0, y0, x1, y1 = a
    x1 -= 1                               # the mark's own s x s box (_box pads one px)
    ink_en = en[y0:y1, x0:x1, 3] > 2      # (the widget's background is alpha 1, for hit-testing)
    ink_he = he[y0:y1, x0:x1, 3] > 2
    assert not np.array_equal(ink_en, ink_he)
    assert np.array_equal(ink_en, ink_he[:, ::-1])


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


def test_hide_arrows_uses_the_leading_slack_when_there_is_room(q_app, theme):
    theme("dark")
    cfg = g._config(dict(hide_arrows=True))
    _arr, r, _ = _paint(cfg, "h48", False, "network_only", LOST)      # "0.0" in an "888.8" area
    assert len(r.conn_mark_rects) == 1
    wide = replace(METRICS, upload_mbps=888.8)
    arr, r, _ = _paint(cfg, "h48", False, "network_only", LOST, metrics=wide)
    assert r.conn_mark_rects == []                                     # no room: dimmed values only
    assert arr[..., 3].max() <= round(255 * R.CONN_DIM_ALPHA[0]) + 1


def test_hardware_only_modes_have_no_row_for_a_mark(q_app, theme):
    theme("dark")
    cfg = g._config(dict(widget_display_mode="cycle", monitor_cpu_enabled=True))
    _arr, r, _ = _paint(cfg, "h48", False, "cpu_only", LOST)
    assert r.conn_mark_rects == []


def test_the_mark_is_drawn_aliased_like_the_hardware_icons(q_app, theme):
    """Crisp 1 px strokes (the #668 rule): at 100 % every mark pixel is fully on or fully off."""
    theme("dark")
    cfg = g._config({})
    for mark in (LOST, WIN):
        arr, r, _ = _paint(cfg, "h48", False, "network_only", mark)
        x0, y0, x1, y1 = _box(r.conn_mark_rects[0])
        alpha = arr[y0:y1, x0:x1, 3]
        assert set(np.unique(alpha)) <= {0, 1, 255}        # 1: the hit-test background
