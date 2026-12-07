"""
The memory icon (#662): in icon style ("hardware_label_style": "icons") RAM and VRAM get a small
memory-module icon where text style paints the "RAM" / "VRAM" word, in the row's colour:

- memory beside its CPU/GPU row (stacked rows): with "Show RAM/VRAM labels" on, in the label cell,
  which is the icon's width (icon + gap, like the CPU/GPU icon column) instead of the word's;
- memory BELOW its row (the row alone in its segment): always, in the icon column under the CPU/GPU
  icon - space the row already reserves, so it costs no width, and labels on adds none;
- a memory-only row (RAM without CPU, VRAM without GPU) and the compact side-bar rows KEEP the word
  in icon style: there it is the row's only identifier (High Contrast paints both slots one colour,
  red/green CPU/GPU colours fail colour-blind users, and a lone VRAM row could pass for RAM).

Text style is unchanged. All the hardware icons draw their primitives aliased, though the widget
paints antialiased: whole-pixel 1 px lines would otherwise smear into 2 px half-tones.
"""
from unittest.mock import patch

import pytest
from PyQt6.QtGui import QColor, QFontMetrics, QImage, QPainter

from netspeedtray import constants
from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.tests.color_helpers import themed
from netspeedtray.utils.helpers import memory_label_width, memory_below_label_width
from netspeedtray.utils.widget_renderer import (WidgetRenderer, compact_hw_label_width,
                                                memory_only_label_width)

ICON_COL = constants.renderer.HW_ICON_LABEL_COL_PX
SIZE = constants.renderer.HW_ICON_SIZE_PX


@pytest.fixture
def renderer(q_app):
    cfg = dict(constants.config.defaults.DEFAULT_CONFIG)
    cfg.update({"default_color": "#FFFFFF"})
    return WidgetRenderer(themed(cfg), I18nStrings("en_US"))


def _paint(renderer, compact=False, **kwargs):
    """Paint draw_hardware_stats (or draw_hardware_compact with ``compact``); return the strings it
    drew, the icons it drew as (type, x), and the content width."""
    img = QImage(420, 60, QImage.Format.Format_ARGB32)
    img.fill(QColor(0, 0, 0, 0))
    painter = QPainter(img)
    words, icons = [], []
    real_text, real_icon = QPainter.drawText, WidgetRenderer._draw_icon

    def text_spy(self, *args):
        if args and isinstance(args[-1], str):
            words.append(args[-1])
        return real_text(self, *args)

    def icon_spy(self, painter_, icon_type, x, y, color=None):
        icons.append((icon_type, x))
        return real_icon(self, painter_, icon_type, x, y, color)

    try:
        with patch.object(QPainter, "drawText", text_spy), patch.object(WidgetRenderer, "_draw_icon", icon_spy):
            if compact:
                renderer.draw_hardware_compact(painter, kwargs.pop("stats"), 48, 60, renderer.config, **kwargs)
            else:
                renderer.draw_hardware_stats(painter, width=420, height=60, config=renderer.config,
                                             layout_mode="horizontal", **kwargs)
    finally:
        painter.end()
    return words, icons, renderer.get_last_text_rect().width()


BOTH = dict(cpu_usage=8.0, gpu_usage=30.0, ram_info=(9.2, 16.0), vram_info=(3.1, 8.0))   # stacked: inline
CPU_ALONE = dict(cpu_usage=8.0, gpu_usage=None, ram_info=(9.2, 16.0))                     # memory below
MEM_ONLY = dict(cpu_usage=None, gpu_usage=None, ram_info=(9.2, 16.0), vram_info=(3.1, 8.0),
                ram_only=True, vram_only=True)


def _set(renderer, style, labels):
    renderer.config.hardware_label_style = style
    renderer.config.show_memory_labels = labels


def _mem_icons(icons):
    return [i for i in icons if i[0] in ("RAM", "VRAM")]


# ------------------------------------------------------------------------- helpers: the cell widths

def test_label_cell_is_the_icon_column_in_icon_style(q_app):
    fm = WidgetRenderer(themed(dict(constants.config.defaults.DEFAULT_CONFIG)), I18nStrings("en_US")).metrics
    assert memory_label_width(fm, "icons") == ICON_COL
    assert memory_label_width(fm, "text") == memory_label_width(fm) == fm.horizontalAdvance("VRAM ")
    assert memory_only_label_width(fm, "RAM") == fm.horizontalAdvance("RAM ")   # the word, any style
    # below a row: icon style rides the row's icon column; text style keeps the word's cell when on
    assert memory_below_label_width(fm, "icons", True) == memory_below_label_width(fm, "icons", False) == 0
    assert memory_below_label_width(fm, "text", True) == fm.horizontalAdvance("VRAM ")
    assert memory_below_label_width(fm, "text", False) == 0
    assert compact_hw_label_width(fm, ["RAM", "VRAM"], "icons") == fm.horizontalAdvance("VRAM")
    assert compact_hw_label_width(fm, ["CPU"], "icons") == SIZE


# ------------------------------------------------------------------------- what is painted

def test_icon_style_inline_labels_paint_the_icon_not_the_word(renderer):
    _set(renderer, "icons", True)
    words, icons, _ = _paint(renderer, **BOTH)
    assert "RAM" not in words and "VRAM" not in words, words
    assert [t for t, _ in _mem_icons(icons)] == ["RAM", "VRAM"], icons


def test_icon_style_inline_labels_off_paint_nothing_extra(renderer):
    """Beside the percent the icon needs its own cell - only with the labels on, so the widths of
    existing widgets with the labels off do not change."""
    _set(renderer, "icons", False)
    words, icons, _ = _paint(renderer, **BOTH)
    assert not _mem_icons(icons) and "RAM" not in words, (words, icons)


def test_text_style_is_unchanged(renderer):
    _set(renderer, "text", True)
    for kwargs in (BOTH, CPU_ALONE, MEM_ONLY):
        words, icons, _ = _paint(renderer, **kwargs)
        assert "RAM" in words and not _mem_icons(icons), (kwargs, words, icons)


@pytest.mark.parametrize("labels", [False, True])
def test_icon_style_memory_below_sits_under_the_cpu_icon(renderer, labels):
    """#662: the empty cell under the CPU icon (labels off in the report) gets the memory icon."""
    _set(renderer, "icons", labels)
    words, icons, _ = _paint(renderer, **CPU_ALONE)
    assert "RAM" not in words, words
    cpu_x = [x for t, x in icons if t == "CPU"]
    assert _mem_icons(icons) == [("RAM", cpu_x[0])], icons


def test_icon_style_memory_below_costs_no_width(renderer):
    """The icon column is already reserved by the row above: the labels add no width (the word's
    cell they used to add would now be dead space)."""
    _set(renderer, "icons", False)
    off = _paint(renderer, **CPU_ALONE)[2]
    _set(renderer, "icons", True)
    assert _paint(renderer, **CPU_ALONE)[2] == off


@pytest.mark.parametrize("style", ["icons", "text"])
def test_memory_only_rows_keep_the_word_in_both_styles(renderer, style):
    """The word is a memory-only row's only identifier - icon style must not swap it for the icon."""
    _set(renderer, style, False)
    words, icons, width = _paint(renderer, **MEM_ONLY)
    assert "RAM" in words and "VRAM" in words and not _mem_icons(icons), (words, icons)
    fm = renderer.metrics
    assert width - constants.renderer.TEXT_MARGIN == fm.horizontalAdvance("VRAM ") + fm.horizontalAdvance("16.0/16.0G")


@pytest.mark.parametrize("style", ["icons", "text"])
def test_compact_side_bar_keeps_the_word_in_both_styles(renderer, style):
    _set(renderer, style, False)
    words, icons, _ = _paint(renderer, compact=True, stats=[("RAM", 57.0), ("VRAM", 39.0)])
    assert "RAM" in words and "VRAM" in words and not _mem_icons(icons), (words, icons)


# ------------------------------------------------------------------------- the icon itself

def _paint_icon(renderer, kind, ink, x=5, y=20):
    """One icon on a transparent canvas, painted like the widget paints: Antialiasing ON
    (views/widget/main.py paintEvent). Returns {(x, y): (name, alpha)} of the inked pixels."""
    img = QImage(30, 30, QImage.Format.Format_ARGB32)
    img.fill(QColor(0, 0, 0, 0))
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer._draw_icon(p, kind, x, y, QColor(ink))
    p.end()
    return {(px, py): (QColor(img.pixel(px, py)).name(), QColor.fromRgba(img.pixel(px, py)).alpha())
            for px in range(30) for py in range(30) if QColor.fromRgba(img.pixel(px, py)).alpha()}


@pytest.mark.parametrize("ink", ["#FFFFFF", "#000000", "#4FA3E8"])
def test_memory_icon_stays_in_its_box_crisp_in_the_row_colour(renderer, ink):
    """Drawn inside the same HW_ICON_SIZE_PX box as the CPU/GPU icons, standing on the baseline, in
    exactly the colour asked for - every pixel fully opaque even on an antialiased painter (no
    half-tone smear: the pins would merge into a bar); VRAM is the same module."""
    ram = _paint_icon(renderer, "RAM", ink)
    assert ram and ram == _paint_icon(renderer, "VRAM", ink)
    xs, ys = {x for x, _ in ram}, {y for _, y in ram}
    assert min(xs) >= 5 and max(xs) <= 5 + SIZE - 1, xs
    assert min(ys) >= 20 - SIZE + 1 and max(ys) == 20, ys        # pins touch the baseline row
    assert set(ram.values()) == {(QColor(ink).name(), 255)}
    # the five pins stay five separate pins on the baseline row
    assert sorted(x - 5 for x, y in ram if y == 20) == [1, 3, 5, 7, 9]


def test_cpu_icon_is_crisp_on_an_antialiased_painter(renderer):
    """The CPU chip's lines and package too (pre-2.2.3 they smeared on the antialiased widget)."""
    cpu = _paint_icon(renderer, "CPU", "#4FA3E8")
    assert {a for _, a in cpu.values()} == {255}, sorted({a for _, a in cpu.values()})


def test_gpu_icon_lines_are_crisp_on_an_antialiased_painter(renderer):
    """The GPU card's outline and bracket are opaque 1 px lines (its tiny 'G' is text and keeps
    the text antialiasing): the bracket column is solid ink."""
    gpu = _paint_icon(renderer, "GPU", "#76B900")
    bracket = [gpu.get((5, y)) for y in range(20 - SIZE + 1, 21)]
    assert all(b is not None and b[1] == 255 for b in bracket), bracket


# ------------------------------------------------------------------------- the layout reserves the same

def _layout_width(over):
    from netspeedtray.tests.unit import test_ram_vram_render_guard as g
    cfg = g._config(over)
    return g._size(cfg, g.BOTTOM, 48, 1.0, False)[0]


def test_layout_reserves_the_icon_cell(q_app):
    """resize_widget_for_font sizes from the same helpers: stacked inline memory gains exactly the
    icon cell with the labels on; a row alone (memory below) gains nothing; text style keeps the
    word's cell."""
    from netspeedtray.utils.widget_paint import font_from_config
    from netspeedtray.tests.unit import test_ram_vram_render_guard as g
    fm = QFontMetrics(font_from_config(g._config({})))
    sbs = dict(widget_display_mode="side_by_side", monitor_cpu_enabled=True, monitor_ram_enabled=True,
               monitor_gpu_enabled=True, monitor_vram_enabled=True)
    stacked = dict(sbs, stack_hardware_stats=True)
    on, off = dict(show_memory_labels=True), dict(show_memory_labels=False)
    assert _layout_width({**stacked, **on}) - _layout_width({**stacked, **off}) == ICON_COL
    text = dict(hardware_label_style="text")
    assert (_layout_width({**stacked, **on, **text}) - _layout_width({**stacked, **off, **text})
            == fm.horizontalAdvance("VRAM "))
    alone = dict(widget_display_mode="side_by_side", monitor_cpu_enabled=True, monitor_ram_enabled=True)
    assert _layout_width({**alone, **on}) == _layout_width({**alone, **off})
