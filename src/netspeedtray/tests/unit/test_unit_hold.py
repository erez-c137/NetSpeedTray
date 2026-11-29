"""
Calmer automatic units on the live widget (#633, #577): with "Kbps · Mbps · Gbps", a larger unit shows at
once, a smaller one only after it has fit for UNIT_DOWNSHIFT_HOLD_S seconds without a break. The fixed
"Mbps · Gbps" mode, the Monitor, previews and every other format_speed caller are untouched.
"""
import types

import pytest

from netspeedtray import constants
from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.core.unit_hold import UnitHold
from netspeedtray.utils.helpers import (compact_speed_unit_tier, format_speed, format_speed_compact,
                                        get_reference_value_string, speed_unit_tier)

HOLD = constants.network.units.UNIT_DOWNSHIFT_HOLD_S
KBPS_900 = 112_500       # bytes/s = 900 Kbps
MBPS_1_1 = 137_500       # bytes/s = 1.1 Mbps


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture(scope="module")
def en():
    return I18nStrings("en_US")


def test_hold_constant():
    assert HOLD == 5.0


# --- the hold itself ----------------------------------------------------------------------------------

def _run(rates, step_s, clock, hold):
    """Feed one rate per poll; return the tier shown after each."""
    shown = []
    for r in rates:
        shown.append(hold.update("download", speed_unit_tier(r)))
        clock.t += step_s
    return shown


@pytest.mark.parametrize("step_s", [0.5, 1.0, 2.0])
def test_oscillating_around_1_mbps_stays_in_mbps(en, step_s):
    clock = Clock()
    hold = UnitHold(clock=clock)
    shown = _run([MBPS_1_1, KBPS_900] * 30, step_s, clock, hold)
    assert set(shown) == {2}
    texts = {format_speed(r, en, split_unit=True, min_tier=t)
             for r, t in zip([MBPS_1_1, KBPS_900] * 30, shown)}
    assert texts == {("1.1", en.MBITS_LABEL), ("0.9", en.MBITS_LABEL)}


@pytest.mark.parametrize("step_s", [0.5, 1.0])
def test_a_sustained_drop_steps_down_after_the_hold_not_before(step_s):
    clock = Clock()
    hold = UnitHold(clock=clock)
    assert hold.update("download", speed_unit_tier(MBPS_1_1)) == 2
    clock.t += step_s
    first_low = clock.t
    while clock.t - first_low < HOLD:
        assert hold.update("download", speed_unit_tier(KBPS_900)) == 2, clock.t - first_low
        clock.t += step_s
    assert hold.update("download", speed_unit_tier(KBPS_900)) == 1
    # Time, not samples: at 0.5 s the drop takes twice the polls it takes at 1 s.
    assert round((clock.t - first_low) / step_s) == round(HOLD / step_s)


def test_a_break_in_the_drop_restarts_the_countdown():
    clock = Clock()
    hold = UnitHold(clock=clock)
    hold.update("download", 2)
    for _ in range(4):
        clock.t += 1
        assert hold.update("download", 1) == 2
    clock.t += 1
    assert hold.update("download", 2) == 2     # back in Mbps: not "continuously lower" any more
    for _ in range(4):
        clock.t += 1
        assert hold.update("download", 1) == 2
    clock.t += 1
    assert hold.update("download", 1) == 2
    clock.t += 1
    assert hold.update("download", 1) == 1


def test_a_jump_up_shows_at_once():
    clock = Clock()
    hold = UnitHold(clock=clock)
    assert hold.update("upload", 1) == 1
    assert hold.update("upload", 2) == 2       # same instant
    assert hold.update("upload", 3) == 3


def test_directions_hold_independently():
    clock = Clock()
    hold = UnitHold(clock=clock)
    hold.update("upload", 2)
    hold.update("download", 1)
    clock.t += 1
    assert hold.update("upload", 1) == 2
    assert hold.update("download", 1) == 1


def test_context_change_resets():
    clock = Clock()
    hold = UnitHold(clock=clock)
    hold.set_context(("bits_decimal", "auto"))
    hold.update("download", 2)
    hold.set_context(("bits_decimal", "auto"))   # same settings: kept
    assert hold.shown("download") == 2
    hold.set_context(("bytes_decimal", "auto"))
    assert hold.shown("download") is None
    assert hold.update("download", 1) == 1        # starts fresh, no hold from the old unit


def test_restart_countdowns_keeps_the_shown_tier():
    clock = Clock()
    hold = UnitHold(clock=clock)
    hold.update("download", 2)
    clock.t += 1
    hold.update("download", 1)
    clock.t += 100                               # e.g. paused for a while
    hold.restart_countdowns()
    assert hold.update("download", 1) == 2       # the countdown starts over
    clock.t += HOLD
    assert hold.update("download", 1) == 1


# --- format_speed / format_speed_compact with a held tier ------------------------------------------

@pytest.mark.parametrize("unit_type", ["bits_decimal", "bits_binary", "bytes_decimal", "bytes_binary"])
@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("dp", [0, 1, 2])
def test_default_path_unchanged_and_tier_helper_agrees(en, unit_type, force, dp):
    for speed in (0, 0.4, 1, 124, 125, 999, 1_000, 124_999, 125_000, 9_999_999, 124_999_999, 2e11):
        base = format_speed(speed, en, force_mega_unit=force, decimal_places=dp, unit_type=unit_type,
                            split_unit=True)
        assert format_speed(speed, en, force_mega_unit=force, decimal_places=dp, unit_type=unit_type,
                            split_unit=True, min_tier=None) == base
        tier = speed_unit_tier(speed, force_mega_unit=force, decimal_places=dp, unit_type=unit_type)
        labels = [getattr(en, k) for k in ("BITS_LABEL", "KBITS_LABEL", "MBITS_LABEL", "GBITS_LABEL")]
        if unit_type == "bits_decimal":
            assert base[1] == labels[tier]
        # A held tier at or below the value's own changes nothing.
        for t in range(tier + 1):
            assert format_speed(speed, en, force_mega_unit=force, decimal_places=dp, unit_type=unit_type,
                                split_unit=True, min_tier=t) == base


@pytest.mark.parametrize("unit_type", ["bits_decimal", "bits_binary", "bytes_decimal", "bytes_binary"])
@pytest.mark.parametrize("dp", [0, 1, 2])
def test_a_held_tier_never_reads_wider_than_the_reference(en, unit_type, dp):
    # A larger held unit only ever makes the number smaller: never wider than the reference string the
    # widget is sized from, nor than the value's own reading (binary "1000 B/s" is already 4 digits).
    ref = get_reference_value_string(False, dp, unit_type)
    for speed in (0, 1, 124, 999, 1_000, 112_500, 124_999, 125_000, 124_999_999, 1.3e9):
        own, _ = format_speed(speed, en, decimal_places=dp, unit_type=unit_type, split_unit=True)
        for t in range(4):
            val, _ = format_speed(speed, en, decimal_places=dp, unit_type=unit_type, split_unit=True,
                                  min_tier=t)
            assert len(val) <= max(len(ref), len(own)), (speed, t, val, ref)
            if t > speed_unit_tier(speed, decimal_places=dp, unit_type=unit_type):
                assert len(val) <= len(ref), (speed, t, val, ref)


def test_compact_shared_tier(en):
    assert compact_speed_unit_tier(100, KBPS_900) == 1
    assert format_speed_compact(100, KBPS_900, en) == ("0.8", "900", en.KBITS_LABEL)
    assert format_speed_compact(100, KBPS_900, en, min_tier=2) == ("0.0", "0.9", en.MBITS_LABEL)
    assert format_speed_compact(100, MBPS_1_1, en, min_tier=1) == format_speed_compact(100, MBPS_1_1, en)
    assert format_speed_compact(100, KBPS_900, en, min_tier=None) == format_speed_compact(100, KBPS_900, en)


# --- the live widget feeds it; the renderer paints with it ---------------------------------------------

def _widget(config, clock):
    from netspeedtray.views.widget.main import NetworkSpeedWidget as W

    class Stub:
        _unit_context = W._unit_context
        _feed_unit_hold = W._feed_unit_hold
        held_unit_tiers = W.held_unit_tiers
        update_display_speeds = W.update_display_speeds

        def update(self):
            self.repaints += 1

    s = Stub()
    s.config = dict(config)
    s.is_paused = False
    s.repaints = 0
    s.logger = types.SimpleNamespace(debug=lambda *a, **k: None)
    s.upload_speed = s.download_speed = 0.0
    s._unit_hold = UnitHold(clock=clock)
    s._unit_tiers = None
    return s


def test_widget_holds_in_auto_mode():
    clock = Clock()
    w = _widget({"unit_type": "bits_decimal", "speed_display_mode": "auto", "decimal_places": 1}, clock)
    w.update_display_speeds(0.01, 1.1)
    assert w.held_unit_tiers() == (1, 2, 2)
    clock.t += 1
    w.update_display_speeds(0.01, 0.9)
    assert w.held_unit_tiers() == (1, 2, 2)
    assert w.repaints == 2


def test_widget_fixed_mode_has_no_hold():
    clock = Clock()
    w = _widget({"unit_type": "bits_decimal", "speed_display_mode": "always_mbps"}, clock)
    w.update_display_speeds(0.01, 1.1)
    assert w.held_unit_tiers() is None


def test_widget_settings_change_drops_the_held_tiers_until_the_next_reading():
    clock = Clock()
    w = _widget({"unit_type": "bits_decimal", "speed_display_mode": "auto"}, clock)
    w.update_display_speeds(1.1, 1.1)
    assert w.held_unit_tiers() == (2, 2, 2)
    w.config["unit_type"] = "bytes_decimal"           # 1.1 Mbps = 137.5 KB/s
    assert w.held_unit_tiers() is None                # never a megabit tier painted on bytes
    clock.t += 1
    w.update_display_speeds(1.1, 1.1)
    assert w.held_unit_tiers() == (1, 1, 1)           # fresh: KB/s at once, no hold from Mbps


def test_widget_paused_does_not_feed():
    clock = Clock()
    w = _widget({"unit_type": "bits_decimal", "speed_display_mode": "auto"}, clock)
    w.update_display_speeds(1.1, 1.1)
    w.is_paused = True
    for _ in range(20):
        clock.t += 1
        w.update_display_speeds(0.0, 0.0)
    assert w.held_unit_tiers() == (2, 2, 2)
    assert (w.upload_speed, w.download_speed) == (1.1, 1.1)


def _drawn_texts(q_app, config_over, tiers, upload_mbps, download_mbps):
    from PyQt6.QtCore import QRect
    from PyQt6.QtGui import QColor, QImage, QPainter

    from netspeedtray.utils import widget_renderer as wr
    from netspeedtray.utils.widget_paint import WidgetMetrics, font_from_config, render_widget

    cfg = dict(constants.config.defaults.DEFAULT_CONFIG)
    cfg.update(widget_display_mode="network_only", graph_enabled=False, default_color="#FFFFFF")
    cfg.update(config_over)
    img = QImage(220, 40, QImage.Format.Format_ARGB32)
    img.fill(QColor(0, 0, 0, 255))
    renderer = wr.WidgetRenderer(cfg, I18nStrings("en_US"))
    spy = []
    orig = wr.draw_text
    wr.draw_text = lambda painter, x, y, text, user=False: (spy.append(text), orig(painter, x, y, text, user))
    p = QPainter(img)
    try:
        render_widget(p, QRect(0, 0, 220, 40), renderer, renderer.config,
                      WidgetMetrics(upload_mbps=upload_mbps, download_mbps=download_mbps, unit_tiers=tiers),
                      layout_mode="horizontal", cycle_mode="network_only", network_width=None,
                      font=font_from_config(cfg))
    finally:
        wr.draw_text = orig
        p.end()
    assert renderer.held_unit_tiers is None          # set for the frame only
    return spy


def test_renderer_paints_the_held_unit(q_app):
    auto = {"speed_display_mode": "auto", "unit_type": "bits_decimal"}
    held = _drawn_texts(q_app, auto, (1, 2, 2), 0.01, 0.9)
    assert "0.9" in held and "Mbps" in held and "900.0" not in held
    free = _drawn_texts(q_app, auto, None, 0.01, 0.9)
    assert "900.0" in free and "Kbps" in free


def test_renderer_ignores_tiers_in_the_fixed_mode(q_app):
    fixed = {"speed_display_mode": "always_mbps", "unit_type": "bits_decimal"}
    texts = _drawn_texts(q_app, fixed, (3, 3, 3), 0.01, 0.9)
    assert "0.9" in texts and "Mbps" in texts and "Gbps" not in texts


def test_compact_side_bar_readout_uses_the_held_shared_unit(q_app):
    from PyQt6.QtGui import QColor, QImage, QPainter

    from netspeedtray.utils import widget_renderer as wr
    from netspeedtray.utils.widget_paint import TIER_UNIT_ROW

    cfg = dict(constants.config.defaults.DEFAULT_CONFIG)
    cfg.update(speed_display_mode="auto", unit_type="bits_decimal", default_color="#FFFFFF")
    renderer = wr.WidgetRenderer(cfg, I18nStrings("en_US"))
    img = QImage(60, 80, QImage.Format.Format_ARGB32)
    img.fill(QColor(0, 0, 0, 255))
    spy = []
    orig = wr.draw_text
    wr.draw_text = lambda painter, x, y, text, user=False: (spy.append(text), orig(painter, x, y, text, user))
    p = QPainter(img)
    try:
        fit = types.SimpleNamespace(tier=TIER_UNIT_ROW)
        renderer.held_unit_tiers = (0, 1, 2)
        renderer.draw_network_compact(p, 100, KBPS_900, 60, 80, renderer.config, fit)
        held = list(spy)
        spy.clear()
        renderer.held_unit_tiers = None
        renderer.draw_network_compact(p, 100, KBPS_900, 60, 80, renderer.config, fit)
        free = list(spy)
    finally:
        wr.draw_text = orig
        p.end()
    assert "0.9" in held and "900" not in held, held
    assert "900" in free, free


def test_running_panel_reads_the_widget_held_unit(en):
    from netspeedtray.views import running_panel as rp

    mw = types.SimpleNamespace(config={"unit_type": "bits_decimal", "decimal_places": 1,
                                       "speed_display_mode": "auto", "short_unit_labels": False},
                               held_unit_tiers=lambda: (1, 2, 2))
    stub = types.SimpleNamespace(_mw=mw, i18n=en)
    live = rp.RunningPanel._speeds_text(stub, 0.9, 0.01, rtl=False, held=True)
    assert "0.9 Mbps" in live
    probe = rp.RunningPanel._speeds_text(stub, 0.9, 0.01, rtl=False)
    assert "900.0 Kbps" in probe


def test_resume_restarts_pending_step_downs():
    from unittest.mock import MagicMock

    from netspeedtray.views.widget.main import NetworkSpeedWidget as W

    hold = MagicMock()
    fake = types.SimpleNamespace(is_paused=True, _paused_histories=None, _unit_hold=hold, update=lambda: None,
                                 logger=types.SimpleNamespace(info=lambda *a: None, debug=lambda *a: None))
    W.resume(fake)
    hold.restart_countdowns.assert_called_once_with()
