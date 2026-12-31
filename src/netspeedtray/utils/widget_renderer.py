"""
Widget rendering utilities for NetSpeedTray.

Handles drawing of network speeds and an optional mini graph for NetworkSpeedWidget, using
a configurable RenderConfig derived from the main application configuration. This renderer
supports multiple layouts (e.g., vertical, horizontal) to adapt to different UI constraints.
"""

import contextlib
import functools
import itertools
import logging
import math
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Tuple, TYPE_CHECKING
from dataclasses import dataclass, field

from netspeedtray.core.widget_state import SpeedDataSnapshot, AggregatedSpeedData
from netspeedtray.utils.helpers import (has_dedicated_vram, format_speed, calculate_monotone_cubic_interpolation,
                                        memory_label_width, memory_below_label_width, effective_display_mode,
                                        format_temperature, hw_suffix_reference, temperature_unit, line_spacing_px)
from PyQt6.QtGui import QPainter, QColor, QFont, QFontMetrics, QPen, QPainterPath, QFontDatabase
from PyQt6.QtCore import Qt, QPoint, QPointF, QRect, QRectF
from netspeedtray import constants
from netspeedtray.utils.timer_utils import graph_sample_seconds
from netspeedtray.utils import hardware_vendors
from netspeedtray.utils import color_scheme
from netspeedtray.utils.font_runs import (WidgetFontMetrics, draw_text, draw_text_centered, set_text_language,
                                         user_text_advance)

# v2.1 network-identity band tag, drawn as a rounded pill/badge. The layout RESERVES the fixed
# worst-case slot and the renderer DRAWS the actual (usually narrower) tag in it - both MUST use these
# same values or the tag clips (#106 class). "2.4G" is the widest band label. See KICKOFF.md §3.
IDENTITY_BAND_REFERENCE: str = "2.4G"
IDENTITY_BAND_GAP_PX: int = 6
IDENTITY_PILL_PAD_X: int = 7      # horizontal padding inside the band pill


# The labels a memory-only hardware row carries: RAM shown with CPU monitoring off, VRAM with GPU off
# (2.2.1). They take the CPU / GPU slot - its place in the display order and its colour.
MEMORY_ONLY_LABELS: Tuple[str, str] = ("RAM", "VRAM")


def compact_hw_label_width(fm, labels: List[str], style: str) -> int:
    """Width of the label column of the compact side-bar hardware rows (draw_hardware_compact; the
    side-bar fit sizes from it too): the CPU/GPU icon or text label, and the "RAM" / "VRAM" word of a
    memory-only stat - the word in icon style too: it is the row's only identifier (an icon alone
    could not tell RAM from VRAM in High Contrast's single colour, or for colour-blind users)."""
    widths = [fm.horizontalAdvance(s) if (style == "text" or s in MEMORY_ONLY_LABELS)
              else constants.renderer.HW_ICON_SIZE_PX for s in labels]
    return max(widths, default=constants.renderer.HW_ICON_SIZE_PX)


def memory_only_label_width(fm, lone_label: Optional[str] = None) -> int:
    """The label cell of a memory-only row. Stacked with another row it is the shared cell sized for
    "VRAM " (memory_label_width), so RAM and VRAM line up; a row alone in its segment (RAM alone or
    VRAM alone) sizes it for its own word, ``lone_label`` - a fixed string, never a live value. The
    word in either label style (see compact_hw_label_width)."""
    return fm.horizontalAdvance(lone_label + " ") if lone_label else memory_label_width(fm)


def memory_only_row_width(fm, mem_num_col: int, lone_label: Optional[str] = None) -> int:
    """Width of a memory-only hardware row (draw_hardware_stats): its RAM/VRAM label cell, always
    drawn - a bare "9.2/16.0G" would not say what it is - plus the memory number column. The side-bar
    fit and the layout size from this too, so the paint and the reservation cannot drift apart."""
    return memory_only_label_width(fm, lone_label) + mem_num_col


def identity_pill_width(fm, text: str) -> int:
    """Total pill width for `text` under font metrics `fm` (advance + both-side padding)."""
    return fm.horizontalAdvance(text) + 2 * IDENTITY_PILL_PAD_X


def identity_layout(fm, ssid, band):
    """Geometry for the identity badge. Returns (total_width, parts dict).

    Three shapes, all one capsule high:
      - band only  -> a single band pill.
      - ssid only  -> a single outline pill with the name.
      - both       -> a COMPOUND capsule: an outer outline pill holding the name, with the band as a
                      same-height pill nested flush to the right edge ("one big pill with two left edges").
    `parts` carries 'mode', 'w', 'h', and the relative x offsets the drawer needs.
    """
    pad = IDENTITY_PILL_PAD_X
    h = fm.height() + 2
    ssid_w = user_text_advance(fm, ssid) if ssid else 0   # a Wi-Fi name is user text (font_runs)
    band_pill_w = (fm.horizontalAdvance(band) + 2 * pad) if band else 0
    if ssid and band:
        w = pad + ssid_w + pad + band_pill_w
        return w, {"mode": "both", "w": w, "h": h, "ssid_x": pad, "band_x": w - band_pill_w, "band_w": band_pill_w}
    if ssid:
        w = 2 * pad + ssid_w
        return w, {"mode": "ssid", "w": w, "h": h, "ssid_x": pad}
    if band:
        return band_pill_w, {"mode": "band", "w": band_pill_w, "h": h, "band_x": 0, "band_w": band_pill_w}
    return 0, {"mode": "none", "w": 0, "h": h}

logger = logging.getLogger("NetSpeedTray.WidgetRenderer")

_variable_font_installed: Optional[bool] = None


def _has_variable_font() -> bool:
    """Segoe UI Variable is installed (Windows 11). Checked once per process."""
    global _variable_font_installed
    if _variable_font_installed is None:
        try:
            _variable_font_installed = constants.fonts.VARIABLE_FAMILY in QFontDatabase.families()
        except Exception:
            _variable_font_installed = False
    return _variable_font_installed


def make_widget_font(family: str, point_size: int, weight: int) -> QFont:
    """The widget's QFont for a configured family (7a). "Segoe UI Variable" (the default) gets its Text
    optical size through the opsz axis - set explicitly, so every Qt measures it alike (Qt 6.9 applied the
    Text size by itself, 6.10 the Small one: "888.8 Mbps" 60 vs 64 px). The named sizes ("... Text",
    "... Small", "... Display") map to the family and their axis value. Without the variable font
    (Windows 10) it is Segoe UI outright; QFont alone would pick Tahoma. Every other family is passed
    through unchanged, exactly as before.

    Always ONE family. Until 2.2.0 Segoe UI was a second family of the request, for the glyphs the
    variable font lacks (Hebrew, CJK...): a family list makes Qt resolve its whole fallback chain on the
    first measurement, which loads the styles of every installed font family (~38 MB, never freed).
    Those glyphs are now drawn run by run in a face that has them (utils/font_runs, #194's Segoe UI for
    Hebrew), measured with WidgetFontMetrics."""
    f = constants.fonts
    family = f.FAMILY_RENAMES.get(family, family)
    opsz = f.VARIABLE_OPSZ.get(family)
    if opsz is None:
        return QFont(family, point_size, weight)
    if not _has_variable_font():
        return QFont(f.FALLBACK_FONT, point_size, weight)
    font = QFont(f.VARIABLE_FAMILY, point_size, weight)
    try:
        font.setVariableAxis(QFont.Tag.fromString("opsz"), float(opsz))
    except Exception:   # Qt < 6.7: the variable font's default instance
        pass
    return font


def trend_window(num_points: int) -> int:
    """Smoothing window (in samples) for the Trend mini graph's interior: a fixed fraction of the
    samples on screen, so the curve is equally calm at any timespan, at least TREND_MIN_WINDOW. The
    right edge uses the short TREND_EDGE_WINDOW instead (see trend_smooth)."""
    r = constants.renderer
    return max(r.TREND_MIN_WINDOW, int(round(num_points * r.TREND_WINDOW_FRACTION)))


@functools.lru_cache(maxsize=64)
def _trend_kernel(half: int, damping: float) -> Tuple[Tuple[float, ...], Tuple[float, ...], Tuple[float, ...], float]:
    """The Gaussian of one smoothing window: weights g(d), g(d)*d, g(d)*d*d for d in [-half, half]
    (sigma = half / 2, so the cut is at +-2 sigma), and the slope ridge scaled to the full kernel's
    own second moment."""
    sigma = max(half / 2.0, 0.5)
    d = [float(k) for k in range(-half, half + 1)]
    g = tuple(math.exp(-0.5 * (x / sigma) ** 2) for x in d)
    gd = tuple(a * x for a, x in zip(g, d))
    gdd = tuple(a * x for a, x in zip(gd, d))
    return g, gd, gdd, damping * math.fsum(gdd)


@functools.lru_cache(maxsize=1024)
def _trend_moments(half: int, damping: float, lo: int, hi: int) -> Tuple[float, float, float]:
    """s0, s1, s2 (+ ridge) of the kernel slice [lo, hi) - the samples that exist around one position.
    Exact sums (fsum), so the centred kernel's s1 is exactly 0."""
    g, gd, gdd, ridge = _trend_kernel(half, damping)
    return math.fsum(g[lo:hi]), math.fsum(gd[lo:hi]), math.fsum(gdd[lo:hi]) + ridge


def _trend_half(window: int, n: int) -> int:
    # The kernel must not be longer than the data.
    return min(int(window) // 2, (n - 1) // 2)


def _local_linear_at(y: List[float], half: int, damping: float, i: int) -> float:
    """The smoother at ONE position, from the raw samples (any position; used at the ends)."""
    n = len(y)
    g, gd, _gdd, _ridge = _trend_kernel(half, damping)
    k = 2 * half + 1
    lo, hi = max(0, half - i), k - max(0, i + half + 1 - n)
    s0, s1, s2 = _trend_moments(half, damping, lo, hi)
    ys = y[i - half + lo:i - half + hi]
    if s1 == 0.0:   # the whole kernel inside the data: _gaussian_local_linear's interior formula
        return s2 * math.sumprod(ys, g) / (s0 * s2)
    t0, t1 = math.sumprod(ys, g[lo:hi]), math.sumprod(ys, gd[lo:hi])
    return (s2 * t0 - s1 * t1) / (s0 * s2 - s1 * s1)


def _gaussian_local_linear(y: List[float], window: int, start: int = 0) -> List[float]:
    """The smoother behind trend_smooth for ONE window, at positions start..n-1: a centred Gaussian
    in the interior, a slope-damped local-linear fit where the window runs off the ends.

    Per position: out = (s2*t0 - s1*t1) / (s0*s2 - s1^2), with t0 = sum(y*g), t1 = sum(y*g*d) and
    s0/s1/s2 the same sums over a series of ones (+ the ridge on s2), each taken over the samples that
    exist. In the interior s1 is exactly 0, so out = s2*t0 / (s0*s2) and t1 is not needed."""
    n = len(y)
    half = _trend_half(window, n)
    if half < 1:
        return y[start:]
    damping = float(constants.renderer.TREND_EDGE_SLOPE_DAMPING)
    g = _trend_kernel(half, damping)[0]
    k = 2 * half + 1
    s0, s1, s2 = _trend_moments(half, damping, 0, k)
    out = [_local_linear_at(y, half, damping, i) for i in range(start, min(half, n))]
    lo, hi = max(start, half), n - half
    if lo < hi:
        sp = math.sumprod
        if s1 == 0.0:
            den = s0 * s2
            out += [s2 * sp(y[i - half:i + half + 1], g) / den for i in range(lo, hi)]
        else:   # not reached (s1 is an exact sum of +-pairs); kept so the formula stays honest
            out += [_local_linear_at(y, half, damping, i) for i in range(lo, hi)]
    out += [_local_linear_at(y, half, damping, i) for i in range(max(start, hi, half), n)]
    return out


def _none_as_nan(fn):
    """Feed ``fn`` the series as a list, with None read as NaN the way numpy's asarray(float) did.
    Samples are floats in practice, so the None scan runs only when the math trips over one (a
    TypeError) - or on a short series, where a None could pass through untouched (half < 1)."""
    @functools.wraps(fn)
    def wrapper(values, *args, **kwargs):
        y = values if isinstance(values, list) else list(values)
        if len(y) <= 64 and None in y:
            y = [math.nan if v is None else v for v in y]
        try:
            return fn(y, *args, **kwargs)
        except TypeError:
            if None not in y:
                raise
            return fn([math.nan if v is None else v for v in y], *args, **kwargs)
    return wrapper


@_none_as_nan
def trend_smooth(values: List[float], window: int, edge_window: Optional[int] = None) -> List[float]:
    """Smooth an evenly spaced series for the Trend mini graph: a centred Gaussian moving average,
    with a slope-damped local-linear fit where the window runs off the ends, and a short window at
    the right edge.

    Interior: a centred Gaussian average (sigma = window / 4, cut at +-2 sigma). Centred, so a burst
    stays where it happened instead of sliding right and smearing the way a trailing EMA does.

    Ends: there are no samples past them. A plain truncated average lags there (a step 2 s old reached
    75% of its level at the 3 min default); a full local-linear fit has no lag but overshoots (115%)
    and wags with the per-second noise (77% of the raw noise, vs 35% in the interior). Damping the
    fitted slope (TREND_EDGE_SLOPE_DAMPING, a ridge on the slope term) keeps most of the catch-up (87%
    after 2 s, 96% after 3 s) with no overshoot and nearly the truncated average's calm (52% of the
    raw noise). In the interior the slope term is exactly zero (symmetric weights).

    Right edge = "now": its lag must not grow with the timespan, or the line still shows half a
    finished download while the text beside it reads 0 (a 6% window is 108 samples on 30 min). So the
    newest half-window blends linearly from the interior smoothing into a fixed short window
    (``edge_window``, default TREND_EDGE_WINDOW samples): after a drop to 0 the last point is near 0
    within ~5 samples at every timespan. Long timespans stay calm where it matters - many samples
    share one pixel there.

    Pure Python (math.sumprod), no numpy: the widget must not load numpy (+9 MB, +40 MB commit) just
    to draw this line. O(n * window); the renderer uses it while every sample gets a point (a few
    hundred samples, well under a millisecond) and trend_smooth_sampled beyond that."""
    y = values
    n = len(y)
    out = _gaussian_local_linear(y, window)
    edge = constants.renderer.TREND_EDGE_WINDOW if edge_window is None else int(edge_window)
    blend = min(int(window) // 2, n - 1)
    if edge < window and blend > 0:
        start = n - blend                   # samples less than `blend` back from "now" (weight > 0)
        short = _gaussian_local_linear(y, edge, start)
        for j, i in enumerate(range(start, n)):
            w = 1.0 - (n - 1 - i) / blend   # 1 at "now", 0 a half-window back
            out[i] = (1.0 - w) * out[i] + w * short[j]
    return out


def _trend_smooth_at(y: List[float], window: int, edge_window: Optional[int],
                     positions: List[int]) -> List[float]:
    """trend_smooth(y, window, edge_window) at ``positions`` only, operation for operation (so bit-
    identical): _gaussian_local_linear's interior formula is _local_linear_at's whole-kernel branch."""
    n = len(y)
    damping = float(constants.renderer.TREND_EDGE_SLOPE_DAMPING)
    half = _trend_half(window, n)
    edge = constants.renderer.TREND_EDGE_WINDOW if edge_window is None else int(edge_window)
    half_edge = _trend_half(edge, n)
    blend = min(int(window) // 2, n - 1)
    start = n - blend if edge < window and blend > 0 else n
    out = []
    for i in positions:
        v = _local_linear_at(y, half, damping, i) if half >= 1 else y[i]
        if i >= start:
            w = 1.0 - (n - 1 - i) / blend
            v = (1.0 - w) * v + w * (_local_linear_at(y, half_edge, damping, i) if half_edge >= 1 else y[i])
        out.append(v)
    return out


# Bins smaller than this (strides of a few samples) are not worth their moments: the lattice sums the
# raw kernel instead (see _gaussian_local_linear_lattice).
_TREND_MIN_BIN = 8
# trend_smooth_sampled searches around this many of the highest lattice points, and of the zone's local
# maxima (3 exact samples each).
_TREND_EXACT_PEAKS = 4
# A graph too narrow for the lattice (2 * stride > half) takes its auto-fit from the lattice path at
# stride half // this: measured within 1e-4 of the full smoothing's max (bit-identical ~90% of the time),
# ~1-2 ms at 7,200 samples. half // 2 (the widest the lattice allows) read up to 1.5% low on spiky data.
_TREND_FIT_STRIDE_DIV = 8


@functools.lru_cache(maxsize=32)
def _bin_basis(b: int) -> Tuple[Tuple[float, ...], ...]:
    """Orthogonal polynomials over a bin's b sample offsets: 1, r - c, (r - c)^2 - mean (the last one
    only from 3 samples up - on 2 samples every weight profile is already linear)."""
    c = (b - 1) / 2.0
    p1 = tuple(r - c for r in range(b))
    if b < 3:
        return (tuple(1.0 for _ in range(b)), p1)
    v = math.fsum(x * x for x in p1) / b
    return (tuple(1.0 for _ in range(b)), p1, tuple(x * x - v for x in p1))


class _LatticePlan(NamedTuple):
    q: int                     # bin moments per bin (len(_bin_basis(b)))
    kmin: int                  # bin offset of the bin the -half cut falls in (bins [k*b, (k+1)*b))
    first: int                 # first kernel offset of the binned stretch: (kmin + 1) * b
    last: int                  # first offset past it: kmax * b
    wg: Tuple[float, ...]      # binned g (bin-basis coefficients, flattened like the moments)
    wgd: Tuple[float, ...]     # binned g*d
    comb_g: Tuple[float, ...]  # wg + raw g over [-half, first) + raw g over [last, half]


@functools.lru_cache(maxsize=64)
def _trend_lattice_plan(half: int, damping: float, b: int) -> _LatticePlan:
    """The kernel split for _gaussian_local_linear_lattice. Bins of kernel offsets [k*b, (k+1)*b) that
    lie strictly inside the +-half cut are projected on the bin basis (least squares: sum(y * g) over
    such a bin = sum(bin moments * coefficients), exact when g is a quadratic over the bin - a
    Gaussian over a bin a fraction of sigma wide is that to ~0.1%). The two bins the cut falls in
    (g drops from e^-2 to 0 there) stay per-sample."""
    g, gd, _gdd, _ridge = _trend_kernel(half, damping)
    basis = _bin_basis(b)
    norms = [math.fsum(x * x for x in p) for p in basis]
    kmin, kmax = -((half + b - 1) // b), half // b
    wg, wgd = [], []
    for kk in range(kmin + 1, kmax):
        seg_g = g[kk * b + half:kk * b + half + b]
        seg_gd = gd[kk * b + half:kk * b + half + b]
        for p, nrm in zip(basis, norms):
            wg.append(math.fsum(a * x for a, x in zip(seg_g, p)) / nrm)
            wgd.append(math.fsum(a * x for a, x in zip(seg_gd, p)) / nrm)
    first, last = (kmin + 1) * b, kmax * b
    comb_g = tuple(wg) + g[:first + half] + g[last + half:]
    return _LatticePlan(len(basis), kmin, first, last, tuple(wg), tuple(wgd), comb_g)


def _gaussian_local_linear_lattice(y: List[float], window: int, b: int) -> List[float]:
    """_gaussian_local_linear at the lattice positions 0, b, 2b, ... only, from the series' moments
    over bins of b samples ([l*b, (l+1)*b)), see _trend_lattice_plan, with the two cut bins summed
    sample by sample; the points near the data's ends (and the last partial bin) are exact. Cost O(n + (n / b) * (window / b)), so a
    5,000-sample series costs about what 2 * graph-width samples did."""
    n = len(y)
    half = _trend_half(window, n)
    if half < 1:
        return y[::b]
    damping = float(constants.renderer.TREND_EDGE_SLOPE_DAMPING)
    g, gd, _gdd, _ridge = _trend_kernel(half, damping)
    k = 2 * half + 1
    if b < _TREND_MIN_BIN:
        # Small bins save almost nothing over the raw kernel (q moments per bin of b samples), so
        # sum the raw samples at each lattice point: exact, and as fast.
        s0, s1, s2 = _trend_moments(half, damping, 0, k)
        total = (n + b - 1) // b
        m_lo, m_hi = -(-half // b), (n - half - 1) // b
        out = [_local_linear_at(y, half, damping, m * b) for m in range(0, min(m_lo, total))]
        if m_lo <= m_hi:
            sp = math.sumprod
            den = s0 * s2
            out += [s2 * sp(y[s:s + k], g) / den for s in range(m_lo * b - half, m_hi * b - half + 1, b)]
        out += [_local_linear_at(y, half, damping, m * b) for m in range(max(m_lo, m_hi + 1), total)]
        return out
    plan = _trend_lattice_plan(half, damping, b)
    q, kmin, first, last, wg, wgd, comb_g = plan
    sp = math.sumprod
    nfull = n // b
    chunks = [y[s:s + b] for s in range(0, nfull * b, b)]
    moments = [0.0] * (q * nfull)
    basis = _bin_basis(b)
    moments[0::q] = list(map(sum, chunks))
    for j in range(1, q):
        moments[j::q] = list(map(sp, chunks, itertools.repeat(basis[j])))
    s0, s1, s2 = _trend_moments(half, damping, 0, k)
    den = s0 * s2
    nb = len(wg) // q                                  # binned bins per position
    total = (n + b - 1) // b
    # Interior lattice points: the whole kernel inside the data and every binned bin a whole one.
    m_lo = -(-half // b)
    m_hi = min((n - half - 1) // b, (nfull * b - last) // b)
    out = [0.0] * total

    if m_lo <= m_hi:
        # One sumprod per point: [its bins' moments, the raw samples of its two cut bins].
        span, n_left, right = nb * q, first + half, last + half
        c = s2 / den
        mo_starts = range((m_lo + kmin + 1) * q, (m_hi + kmin + 2) * q, q)
        y_starts = range(m_lo * b - half, m_hi * b - half + 1, b)   # i - half
        out[m_lo:m_hi + 1] = [sp(moments[a:a + span] + y[s:s + n_left] + y[s + right:s + k], comb_g) * c
                              for a, s in zip(mo_starts, y_starts)]
        rest = itertools.chain(range(0, m_lo), range(m_hi + 1, total))
    else:
        rest = range(total)
    for m in rest:   # the ends and the last partial bin: exact (as cheap as the binned sum there)
        out[m] = _local_linear_at(y, half, damping, m * b)
    return out


@_none_as_nan
def trend_smooth_sampled(values: List[float], window: int, stride: int,
                         edge_window: Optional[int] = None) -> Tuple[List[int], List[float], List[float]]:
    """trend_smooth for a long series that the graph only samples every ``stride`` samples (~2 per
    pixel): returns (indices, smoothed values at them, the values the auto-fit should size to).

    The drawn indices are 0, stride, 2*stride, ... and the newest sample - the points the Trend paint
    path always took from the full smoothed series. All n smoothed samples cost O(n * window), in
    pure Python ~20 ms at 5,000 samples, so only what the graph needs is computed: the long window at
    the drawn points (_gaussian_local_linear_lattice: exact below _TREND_MIN_BIN, from bin moments
    above), the newest TREND_EDGE_WINDOW // 2 samples exactly, and the short "now" window exactly over
    its whole blend zone, where the long window is interpolated between lattice points.

    The auto-fit read the max over EVERY smoothed sample, not only the drawn ones, so the third list
    adds what the lattice cannot see: around the highest lattice points, the samples a search finds
    highest (computed exactly - see below), the blend zone sample by sample with its peaks recomputed
    exactly, then trend_scale_values's mean of the newest samples. On the widget's graph rects the
    drawn points and the axis stay within 0.08 px of the full computation for a single spike anywhere
    and 0.15 px on any traffic; 0.25 px for any stride up to half / 2 (pinned by
    test_mini_graph_no_numpy). Every drawn value but the newest TREND_EDGE_WINDOW // 2 is itself in
    the third list, on every path, so the auto-fit never lands below the line it sizes."""
    y = values
    n = len(y)
    b = int(stride)
    # Drawn points too far apart for the kernel (2 * stride > half): a lattice point at this stride can
    # miss a sample's whole bump, and nothing below can find it. That is a graph narrower than ~40 px
    # on a long history, where the full smoothing cost 30-50 ms a series per sample (5,000-7,200
    # samples). Few points are drawn, so compute exactly those (trend_smooth's own arithmetic, so the
    # values are identical), and take the auto-fit from the lattice path at a stride well inside it.
    if b > 1 and n >= 4 * b and 2 * b > _trend_half(window, n):
        b_fit = _trend_half(window, n) // _TREND_FIT_STRIDE_DIV
        if b_fit > 1 and n >= 4 * b_fit:
            idx = list(range(0, n, b))
            if idx[-1] != n - 1:
                idx.append(n - 1)
            drawn = _trend_smooth_at(y, window, edge_window, idx)
            # The fit is the lattice path's (approximate) and the drawn points are exact, so a drawn
            # point could sit a hair above it (2.2.1: 7e-6 for a lone spike near "now"). The drawn
            # points join the fit, so the axis never lands below the line - all but the newest
            # TREND_EDGE_WINDOW // 2, which the fit reads as their mean (trend_scale_values).
            newest = n - constants.renderer.TREND_EDGE_WINDOW // 2
            return idx, drawn, trend_smooth_sampled(y, window, b_fit, edge_window)[2] + [
                v for i, v in zip(idx, drawn) if i < newest]
    # The full computation when every sample is drawn, when there are too few to bin, or when the
    # kernel is too short for the narrow-graph path above (half < 2 * _TREND_FIT_STRIDE_DIV: cheap).
    if b <= 1 or n < 4 * b or 2 * b > _trend_half(window, n):
        full = trend_smooth(y, window, edge_window)
        idx = list(range(0, n, max(1, b)))
        if idx and idx[-1] != n - 1:
            idx.append(n - 1)
        return idx, (full if len(idx) == n else [full[i] for i in idx]), trend_scale_values(full)
    window = int(window)
    damping = float(constants.renderer.TREND_EDGE_SLOPE_DAMPING)
    half = _trend_half(window, n)
    lattice = _gaussian_local_linear_lattice(y, window, b)
    edge = constants.renderer.TREND_EDGE_WINDOW if edge_window is None else int(edge_window)
    blend = min(window // 2, n - 1)
    blending = edge < window and blend > 0
    h = constants.renderer.TREND_EDGE_WINDOW // 2
    tail = n - max(1, h)                          # the newest samples: computed exactly
    zone = min(n - blend if blending else n, tail)
    tail_long = ([_local_linear_at(y, half, damping, i) for i in range(tail, n)] if half >= 1
                 else y[tail:])

    # The long window over the zone: linear between lattice points, then the exact tail (its peaks
    # are recomputed exactly below).
    zone_vals = []
    i = zone
    while i < tail:
        m0 = i // b
        x0, x1 = m0 * b, (m0 + 1) * b
        v0, v1 = lattice[m0], (lattice[m0 + 1] if x1 < tail else tail_long[0])
        x1 = min(x1, tail)
        slope = (v1 - v0) / (x1 - x0)
        zone_vals += [v0 + slope * (j - x0) for j in range(i, x1)]
        i = x1
    zone_vals += tail_long
    long_zone = zone_vals
    if blending:
        short = _gaussian_local_linear(y, edge, zone)
        ws = [max(0.0, 1.0 - (n - 1 - i) / blend) for i in range(zone, n)]
        zone_vals = [(1.0 - w) * v + w * s for w, v, s in zip(ws, long_zone, short)]
    # Where the zone peaks, the interpolated long window can be ~1% off a sharp smoothed peak: redo
    # the zone's highest local maxima exactly (the long window at +-1 sample, re-blended).
    if half >= 1 and len(zone_vals) >= 3:
        tops = sorted((v, j) for j, v in enumerate(zone_vals[:tail - zone])
                      if (j == 0 or v >= zone_vals[j - 1]) and v >= zone_vals[j + 1])[-_TREND_EXACT_PEAKS:]
        for _v, j in tops:
            for k in range(max(0, j - 1), min(tail - zone, j + 2)):
                exact = _local_linear_at(y, half, damping, zone + k)
                zone_vals[k] = ((1.0 - ws[k]) * exact + ws[k] * short[k]) if blending else exact

    idx = list(range(0, n, b))
    if idx[-1] != n - 1:
        idx.append(n - 1)
    drawn = [lattice[m] if i < zone else zone_vals[i - zone] for m, i in enumerate(idx)]

    # The auto-fit: the max over every sample but the newest h, which count as their mean.
    n_before = -(-zone // b)
    scale = lattice[:n_before]                    # the lattice points before the zone
    # A peak between two lattice points, around each of the highest lattice points (the oldest one, a
    # spike half a window from the oldest edge, and the first point inside the zone - blend weight ~0
    # there - included). In the interior the smoothing is t0 / s0 = C(i) + g_cut * B(i) / s0, with
    # B(i) the plain sum of the window's samples (exact at any i from prefix sums) and C(i) continuous:
    # the cut's step (g_cut = e^-2) lives entirely in B. So C gets a parabola through three lattice
    # points, B is added sample by sample over the two strides around the point, and the best few
    # samples are then computed EXACTLY. (A parabola through the smoothing itself was off by up to 1%
    # where a spike crossed the cut beside a peak.) Near the ends - the local-linear fit - the
    # parabola goes through the smoothing itself.
    peaks = lattice[:n_before + 1]
    if len(peaks) >= 3 and half >= 1:
        k_cut = _trend_kernel(half, damping)[0][0] / _trend_moments(half, damping, 0, 2 * half + 1)[0]
        for m in sorted(range(min(n_before, len(peaks))), key=peaks.__getitem__,
                        reverse=True)[:_TREND_EXACT_PEAKS]:
            c = min(max(m, 1), len(peaks) - 2)         # middle of the three nodes
            xa, xb, xc = (c - 1) * b, c * b, (c + 1) * b
            va, vb, vc = peaks[c - 1], peaks[c], peaks[c + 1]
            interior = xa >= half and xc <= n - 1 - half
            if interior:   # prefix sums over just this stretch's windows: [xa - half, xc + half]
                base = xa - half
                prefix = list(itertools.accumulate(y[base:xc + half + 1], initial=0.0))

                def box(i, prefix=prefix, base=base):
                    return prefix[i + half + 1 - base] - prefix[i - half - base]
                va, vb, vc = va - k_cut * box(xa), vb - k_cut * box(xb), vc - k_cut * box(xc)
            d1 = (vb - va) / (xb - xa)
            d2 = ((vc - vb) / (xc - xb) - d1) / (xc - xa)
            lo_i, hi_i = max(0, (m - 1) * b), min(zone - 1, (m + 1) * b)
            if lo_i > hi_i:
                continue
            if interior:
                est = [va + (i - xa) * (d1 + (i - xb) * d2) + k_cut * box(i) for i in range(lo_i, hi_i + 1)]
            else:
                est = [va + (i - xa) * (d1 + (i - xb) * d2) for i in range(lo_i, hi_i + 1)]
            j = lo_i + max(range(len(est)), key=est.__getitem__)
            scale += [_local_linear_at(y, half, damping, i) for i in range(max(0, j - 1), min(zone, j + 2))]
    if h < 1:
        return idx, drawn, scale + zone_vals
    newest = zone_vals[n - h - zone:]
    return idx, drawn, scale + zone_vals[:n - h - zone] + [sum(newest) / len(newest)]


def trend_scale_values(smoothed: List[float]) -> List[float]:
    """What the Trend auto-fit sizes the axis to: the smoothed series, with its newest half edge
    window (TREND_EDGE_WINDOW // 2 samples) stood in for by its MEAN.

    At "now" a lone 1 s spike and the first second of a sustained burst look the same, and the edge
    fit draws both high (~40% of the spike's height) before a spike settles to ~16% as it scrolls into
    the interior. Sizing the axis to that edge peak re-scaled the whole graph by 2.2x over 3 s after
    every lone spike; the edge mean keeps that within 1.3x. A burst still grows the axis as its level
    is confirmed (its line rides the top edge meanwhile, capped). The line itself is drawn unchanged."""
    h = constants.renderer.TREND_EDGE_WINDOW // 2
    if h < 1 or len(smoothed) <= h + 1:
        return smoothed
    edge = smoothed[-h:]
    return smoothed[:-h] + [sum(edge) / len(edge)]


# --- Mini graph bars ("bars" and "detailed" = Trend + bars) -------------------------------------------

def _snap_px(value: float) -> int:
    """Round half up to a whole (device) pixel - not Python's round(), whose half-to-even would give a
    4.5 px pitch 4 at 150 % but 5.5 px 6 at a hypothetical 183 %."""
    return int(math.floor(value + 0.5))


def bar_grid(dpr: float) -> Tuple[int, int]:
    """(slot pitch, bar width) in whole DEVICE pixels at device pixel ratio ``dpr``: BAR_PITCH_PX /
    BAR_WIDTH_PX scaled and snapped, the gap at least one device pixel, so every bar and every gap
    starts on a pixel edge and stays sharp at 125 / 150 / 175 % instead of blurring across two pixels.
    100 % -> (3, 2), 125 % -> (4, 3), 150 % -> (5, 3), 175 % -> (5, 3), 200 % -> (6, 4)."""
    r = constants.renderer
    if not isinstance(dpr, (int, float)) or not math.isfinite(dpr) or dpr <= 0:
        dpr = 1.0
    pitch = max(2, _snap_px(r.BAR_PITCH_PX * dpr))
    gap = max(1, _snap_px((r.BAR_PITCH_PX - r.BAR_WIDTH_PX) * dpr))
    return pitch, max(1, pitch - gap)


def sample_epoch_seconds(history: List[Any], sample_seconds: float) -> List[float]:
    """Each graph point's wall-clock time in seconds (its ``timestamp``), or - for points without one
    (synthetic data) - evenly spaced ``sample_seconds`` apart, ending now."""
    try:
        return [d.timestamp.timestamp() for d in history]
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        n = len(history)
        return [(i - n + 1) * sample_seconds for i in range(n)]


def bar_bucket_means(times: List[float], values: List[float], bucket_seconds: float,
                     slots: int) -> List[Optional[float]]:
    """The mean of ``values`` in each of the newest ``slots`` wall-clock buckets, oldest first.

    A bucket is ``bucket_seconds`` long and starts on a whole multiple of it since the epoch, so a
    sample's bucket never changes as newer samples arrive and the bars do not jitter as the graph
    scrolls; the last bucket is the one holding the newest sample (it may still be filling). A mean,
    not a max: the bar's area is the data moved in that time. None = no sample in that bucket (a gap,
    or before the history starts). A NaN sample is skipped; an inf one makes its bucket inf (drawn to
    the top edge, like the lines do). ``times`` ascend (graph history is append-only)."""
    out: List[Optional[float]] = [None] * max(0, slots)
    if not times or slots <= 0 or not (bucket_seconds > 0) or not math.isfinite(bucket_seconds):
        return out
    newest = math.floor(times[-1] / bucket_seconds)
    sums = [0.0] * slots
    counts = [0] * slots
    infinite = [False] * slots
    for t, v in zip(reversed(times), reversed(values)):
        slot = slots - 1 - (newest - math.floor(t / bucket_seconds))
        if slot < 0:
            break
        if slot >= slots:   # out of order (a clock step back): not in any drawn bucket
            continue
        v = float(v) if v is not None else math.nan
        if math.isnan(v):
            continue
        if math.isinf(v):
            infinite[slot] = v > 0 or infinite[slot]
            counts[slot] += 1
            continue
        sums[slot] += max(0.0, v)
        counts[slot] += 1
    for k in range(slots):
        if counts[k]:
            out[k] = math.inf if infinite[k] else sums[k] / counts[k]
    return out


def _finite_bar_values(*series: Optional[List[Optional[float]]]) -> List[float]:
    """The finite bucket means of ``series`` (what a bar auto-fit sizes to); [0.0] if there are none."""
    vals = [v for s in series if s for v in s if v is not None and math.isfinite(v)]
    return vals or [0.0]


class _DeviceFrame(NamedTuple):
    """Where a graph rect falls on the painter's device, in whole device pixels (right / bottom
    exclusive), plus how to turn device pixels back into the coordinates bars are drawn in."""
    dpr: float
    left: int
    top: int
    right: int
    bottom: int
    reset: bool        # True: draw with an identity world transform (device px / dpr)

    def rect(self, x0: int, y0: int, x1: int, y1: int) -> QRectF:
        return QRectF(x0 / self.dpr, y0 / self.dpr, (x1 - x0) / self.dpr, (y1 - y0) / self.dpr)


def _device_frame(painter: Any, graph_rect: QRect) -> _DeviceFrame:
    """The graph rect in whole device pixels. With a translate-only world transform (every widget
    path: the side strip and the split panels translate), bars are snapped on the DEVICE grid, so a
    strip at an odd logical x on a 125 % display still gets sharp gaps. Anything else (a scaled
    painter, a test double) draws in plain painter coordinates at a ratio of 1."""
    l, t = graph_rect.left(), graph_rect.top()
    r, b = graph_rect.right() + 1, graph_rect.bottom() + 1
    try:
        from PyQt6.QtGui import QTransform
        dev = painter.device()
        dpr = float(dev.devicePixelRatioF()) if dev is not None else 1.0
        if not math.isfinite(dpr) or dpr <= 0:
            dpr = 1.0
        tf = painter.worldTransform()
        if not isinstance(tf, QTransform) or tf.type().value > QTransform.TransformationType.TxTranslate.value:
            raise TypeError("not a translation")
        dx, dy = tf.dx(), tf.dy()
        return _DeviceFrame(dpr, _snap_px((dx + l) * dpr), _snap_px((dy + t) * dpr),
                            _snap_px((dx + r) * dpr), _snap_px((dy + b) * dpr), True)
    except Exception:
        return _DeviceFrame(1.0, l, t, r, b, False)


class _SpeedColumns(NamedTuple):
    """Formatted speeds and the column geometry shared by every speed row (see _speed_columns)."""
    up_val: str
    up_unit: str
    dw_val: str
    dw_unit: str
    number_area_width: int
    max_arrow_width: int
    arrow_gap: int
    unit_gap: int
    max_unit_width: int


@dataclass
class RenderConfig:
    """A data class holding a snapshot of all configuration relevant to rendering."""
    # ... (existing fields) ...
    color_coding: bool
    graph_enabled: bool
    high_speed_threshold: float
    low_speed_threshold: float
    arrow_width: int
    font_family: str
    font_size: int
    font_weight: int
    # The themed colours (2.2 rc.2) hold the CURRENT taskbar's half of each <stem>_dark/_light pair -
    # from_dict resolves them (utils/color_scheme), so every consumer gets the right theme for free.
    default_color: str
    high_speed_color: str
    low_speed_color: str
    # Optional third band between Low and High (#9); 0 = Off, which bands exactly as before.
    medium_speed_threshold: float = constants.config.defaults.DEFAULT_MEDIUM_SPEED_THRESHOLD
    medium_speed_color: str = constants.config.defaults.DEFAULT_MEDIUM_SPEED_COLOR
    # The mini graph's direction colours (#117); the Monitor window keeps constants.graph's.
    graph_upload_color: str = constants.graph.UPLOAD_LINE_COLOR
    graph_download_color: str = constants.graph.DOWNLOAD_LINE_COLOR
    background_color: str = field(default_factory=lambda: constants.config.defaults.DEFAULT_BACKGROUND_COLOR)
    background_opacity: float = field(default_factory=lambda: constants.config.defaults.DEFAULT_BACKGROUND_OPACITY / 100.0)
    graph_opacity: float = field(default_factory=lambda: constants.config.defaults.DEFAULT_GRAPH_OPACITY / 100.0)
    speed_display_mode: str = constants.config.defaults.DEFAULT_SPEED_DISPLAY_MODE
    decimal_places: int = constants.config.defaults.DEFAULT_DECIMAL_PLACES
    text_alignment: str = constants.config.defaults.DEFAULT_TEXT_ALIGNMENT
    force_decimals: bool = False
    unit_type: str = constants.config.defaults.DEFAULT_UNIT_TYPE
    swap_upload_download: bool = constants.config.defaults.DEFAULT_SWAP_UPLOAD_DOWNLOAD
    hide_arrows: bool = constants.config.defaults.DEFAULT_HIDE_ARROWS
    hide_unit_suffix: bool = constants.config.defaults.DEFAULT_HIDE_UNIT_SUFFIX
    short_unit_labels: bool = constants.config.defaults.DEFAULT_SHORT_UNIT_LABELS
    line_spacing: int = constants.config.defaults.DEFAULT_LINE_SPACING
    max_samples: int = 1800 # Default 30 mins * 60s
    # Seconds per graph point (graph_sample_seconds): with max_samples, the graph's timespan in seconds,
    # which the bar styles spread over their slots (one bucket per slot).
    graph_sample_seconds: float = 1.0
    # Fixed mini-graph y-axis. graph_scale_ceiling is the advertised plan speed in bytes/sec - the larger
    # of down/up, since both series share one axis - and 0 means no plan is set, which keeps the graph
    # automatic even with graph_fixed_scale on. graph_scale_headroom is a fraction (0.10 == 10%).
    graph_fixed_scale: bool = constants.config.defaults.DEFAULT_GRAPH_FIXED_SCALE
    graph_scale_ceiling: float = 0.0
    graph_scale_headroom: float = constants.config.defaults.DEFAULT_GRAPH_SCALE_HEADROOM / 100.0
    graph_show_ceiling: bool = constants.config.defaults.DEFAULT_GRAPH_SHOW_CEILING
    # Separate upload/download graphs. Each panel scales to its own direction's plan speed (0 = not set,
    # so that panel stays automatic); graph_scale_ceiling above is the shared axis of the combined graph.
    graph_split_directions: bool = constants.config.defaults.DEFAULT_GRAPH_SPLIT_DIRECTIONS
    graph_scale_ceiling_up: float = 0.0
    graph_scale_ceiling_down: float = 0.0
    # "trend" (smoothed line), "bars" (mirrored per-bucket bars) or "detailed" (Trend + bars: bars under
    # the trend lines) - see _draw_mini_graph.
    graph_style: str = constants.config.defaults.DEFAULT_GRAPH_STYLE
    # "behind" the numbers, or a strip of its own "left" / "right" of them (#691) - where it applies,
    # see widget_paint.side_graph_position.
    graph_position: str = constants.config.defaults.DEFAULT_GRAPH_POSITION
    use_separate_arrow_font: bool = False
    arrow_font_family: str = constants.config.defaults.DEFAULT_FONT_FAMILY
    arrow_font_size: int = 9
    arrow_font_weight: int = constants.fonts.WEIGHT_DEMIBOLD
    # Custom arrow glyphs; empty falls back to the native i18n arrow (the Windows default).
    arrow_up_symbol: str = ""
    arrow_down_symbol: str = ""
    use_custom_arrow_colors: bool = constants.config.defaults.DEFAULT_USE_CUSTOM_ARROW_COLORS
    arrow_up_color: str = constants.config.defaults.DEFAULT_ARROW_UP_COLOR
    arrow_down_color: str = constants.config.defaults.DEFAULT_ARROW_DOWN_COLOR
    
    # New: Hardware Monitoring Toggles
    monitor_cpu_enabled: bool = False
    monitor_gpu_enabled: bool = False
    monitor_ram_enabled: bool = False
    monitor_vram_enabled: bool = False
    show_memory_labels: bool = False
    stack_hardware_stats: bool = False
    hardware_label_style: str = constants.config.defaults.DEFAULT_HARDWARE_LABEL_STYLE
    hardware_label_color: str = constants.config.defaults.DEFAULT_HARDWARE_LABEL_COLOR
    cpu_label_color: str = constants.config.defaults.DEFAULT_CPU_LABEL_COLOR
    gpu_label_color: str = constants.config.defaults.DEFAULT_GPU_LABEL_COLOR
    # The mode the widget PAINTS with - helpers.effective_display_mode (the user's Display Mode, or
    # network_only while "Show hardware in the hover card" is active).
    widget_display_mode: str = "network_only"
    widget_display_order: List[str] = field(default_factory=lambda: ["network", "cpu", "gpu"])
    show_hardware_temps: bool = False
    show_hardware_power: bool = False
    # "celsius" | "fahrenheit" - display only; every reading is Celsius (rc.2 F8).
    temperature_unit: str = constants.config.defaults.DEFAULT_TEMPERATURE_UNIT
    # Windows High Contrast is on (legibility "L", 4a): every pen is the system text colour (from_dict),
    # coding and the widget background are off, and the mini graph is not drawn - but graph_enabled
    # stays as configured, so the layout (e.g. the split panels) keeps its shape.
    high_contrast: bool = False
    # On an accent-coloured taskbar (5a): what the text sits on (#RRGGBB), so the hardware label colours
    # - picked per paint, not themed - get the same contrast floor as the themed pens. None elsewhere.
    pen_backdrop: Optional[str] = None
    # High Contrast's GrayText (#RRGGBB): the values while a connection mark is up (2.3 C10). None
    # outside High Contrast, or when unreadable (the values then keep the text colour).
    hc_gray_text: Optional[str] = None
    # The backdrop the text sits on is light (color_scheme.backdrop_is_light: the taskbar's Windows mode,
    # or the widget's own background when mostly opaque). Picks the connection mark's light / dark
    # colours (2.3 C10); None (a hand-built config) falls back to the text colour's lightness.
    backdrop_light: Optional[bool] = None
    # The speed units' colours (#692): a step dimmer than their numbers for the factory colours,
    # the number's own colour otherwise (color_scheme.unit_colors). Empty = each unit in its number's
    # colour (a hand-built config).
    unit_colors: Dict[str, str] = field(default_factory=dict)


    @classmethod
    def from_dict(cls, config: Dict[str, Any]) -> 'RenderConfig':
        """Creates a RenderConfig instance from a standard application config dictionary."""
        try:
            opacity_raw = config.get('graph_opacity', constants.config.defaults.DEFAULT_GRAPH_OPACITY)
            opacity = float(opacity_raw) / 100.0 if opacity_raw is not None else (constants.config.defaults.DEFAULT_GRAPH_OPACITY / 100.0)
            
            hist_mins = int(config.get('history_minutes', constants.config.defaults.DEFAULT_HISTORY_MINUTES))
            # Seconds per graph POINT: the poll interval, or 1 s at the 0.5 s preset (WidgetState
            # merges each second's samples), so the window is history_minutes long at every rate.
            rate = graph_sample_seconds(
                config.get('update_rate', constants.config.defaults.DEFAULT_UPDATE_RATE))
            max_samples = int((hist_mins * 60) / rate)

            weight_raw = config.get('font_weight', constants.fonts.WEIGHT_DEMIBOLD)
            if isinstance(weight_raw, str):
                weight_val = {
                    "normal": constants.fonts.WEIGHT_NORMAL, 
                    "bold": constants.fonts.WEIGHT_BOLD
                }.get(weight_raw.lower(), constants.fonts.WEIGHT_NORMAL)
            else:
                try: weight_val = int(weight_raw)
                except: weight_val = constants.fonts.WEIGHT_DEMIBOLD

            mbps_to_bytes = constants.network.units.MEGA_DIVISOR / constants.network.units.BITS_PER_BYTE
            plan_down = max(0.0, float(config.get('plan_down_mbps', 0) or 0)) * mbps_to_bytes
            plan_up = max(0.0, float(config.get('plan_up_mbps', 0) or 0)) * mbps_to_bytes
            scale_ceiling = max(plan_down, plan_up)
            headroom_pct = config.get('graph_scale_headroom', constants.config.defaults.DEFAULT_GRAPH_SCALE_HEADROOM)
            graph_style = str(config.get('graph_style', constants.config.defaults.DEFAULT_GRAPH_STYLE))
            if graph_style not in constants.config.defaults.GRAPH_STYLE_CHOICES:
                graph_style = constants.config.defaults.DEFAULT_GRAPH_STYLE
            graph_position = str(config.get('graph_position', constants.config.defaults.DEFAULT_GRAPH_POSITION))
            if graph_position not in constants.config.defaults.GRAPH_POSITION_CHOICES:
                graph_position = constants.config.defaults.DEFAULT_GRAPH_POSITION

            # The one place the theme enters: the current Windows mode's colours (never the inert
            # pre-1.3 single-value keys a migrated file still carries for a rollback), adjusted for High
            # Contrast and an accent-coloured taskbar (paint time only; the config is untouched).
            colors = color_scheme.paint_colors(config)
            hc = colors.high_contrast

            return cls(
                color_coding=bool(config.get('color_coding', constants.config.defaults.DEFAULT_COLOR_CODING))
                and not colors.coding_off,
                graph_enabled=bool(config.get('graph_enabled', constants.config.defaults.DEFAULT_GRAPH_ENABLED)),
                high_speed_threshold=float(config.get('high_speed_threshold', constants.config.defaults.DEFAULT_HIGH_SPEED_THRESHOLD)),
                low_speed_threshold=float(config.get('low_speed_threshold', constants.config.defaults.DEFAULT_LOW_SPEED_THRESHOLD)),
                arrow_width=constants.renderer.DEFAULT_ARROW_WIDTH,
                font_family=str(config.get('font_family', constants.config.defaults.DEFAULT_FONT_FAMILY)),
                font_size=int(config.get('font_size', constants.config.defaults.DEFAULT_FONT_SIZE)),
                font_weight=weight_val,
                default_color=colors['default_color'],
                high_speed_color=colors['high_speed_color'],
                low_speed_color=colors['low_speed_color'],
                medium_speed_threshold=float(config.get(
                    'medium_speed_threshold', constants.config.defaults.DEFAULT_MEDIUM_SPEED_THRESHOLD) or 0.0),
                medium_speed_color=colors['medium_speed_color'],
                graph_upload_color=colors['graph_upload_color'],
                graph_download_color=colors['graph_download_color'],
                background_color=str(config.get('background_color', constants.config.defaults.DEFAULT_BACKGROUND_COLOR)),
                background_opacity=0.0 if hc else max(0.0, min(1.0, float(config.get('background_opacity', constants.config.defaults.DEFAULT_BACKGROUND_OPACITY)) / 100.0)),
                graph_opacity=max(0.0, min(1.0, opacity)),
                speed_display_mode=str(config.get('speed_display_mode', constants.config.defaults.DEFAULT_SPEED_DISPLAY_MODE)),
                decimal_places=int(config.get('decimal_places', constants.config.defaults.DEFAULT_DECIMAL_PLACES)),
                text_alignment=str(config.get('text_alignment', constants.config.defaults.DEFAULT_TEXT_ALIGNMENT)),
                force_decimals=bool(config.get('force_decimals', constants.config.defaults.DEFAULT_FORCE_DECIMALS)),
                unit_type=str(config.get('unit_type', constants.config.defaults.DEFAULT_UNIT_TYPE)),
                swap_upload_download=bool(config.get('swap_upload_download', constants.config.defaults.DEFAULT_SWAP_UPLOAD_DOWNLOAD)),
                hide_arrows=bool(config.get('hide_arrows', constants.config.defaults.DEFAULT_HIDE_ARROWS)),
                hide_unit_suffix=bool(config.get('hide_unit_suffix', constants.config.defaults.DEFAULT_HIDE_UNIT_SUFFIX)),
                hardware_label_style=str(config.get(
                    'hardware_label_style', constants.config.defaults.DEFAULT_HARDWARE_LABEL_STYLE)),
                hardware_label_color="match_text" if hc else str(config.get(
                    'hardware_label_color', constants.config.defaults.DEFAULT_HARDWARE_LABEL_COLOR)),
                cpu_label_color=str(config.get(
                    'cpu_label_color', constants.config.defaults.DEFAULT_CPU_LABEL_COLOR)),
                gpu_label_color=str(config.get(
                    'gpu_label_color', constants.config.defaults.DEFAULT_GPU_LABEL_COLOR)),
                short_unit_labels=bool(config.get('short_unit_labels', constants.config.defaults.DEFAULT_SHORT_UNIT_LABELS)),
                line_spacing=line_spacing_px(config.get('line_spacing')),
                max_samples=max_samples,
                graph_sample_seconds=float(rate),
                graph_fixed_scale=bool(config.get('graph_fixed_scale', constants.config.defaults.DEFAULT_GRAPH_FIXED_SCALE)),
                graph_scale_ceiling=max(0.0, scale_ceiling),
                graph_scale_headroom=max(0.0, float(headroom_pct or 0)) / 100.0,
                graph_show_ceiling=bool(config.get('graph_show_ceiling', constants.config.defaults.DEFAULT_GRAPH_SHOW_CEILING)),
                graph_split_directions=bool(config.get('graph_split_directions', constants.config.defaults.DEFAULT_GRAPH_SPLIT_DIRECTIONS)),
                graph_scale_ceiling_up=plan_up,
                graph_scale_ceiling_down=plan_down,
                graph_style=graph_style,
                graph_position=graph_position,
                use_custom_arrow_colors=bool(config.get(
                    'use_custom_arrow_colors', constants.config.defaults.DEFAULT_USE_CUSTOM_ARROW_COLORS)),
                arrow_up_color=colors['arrow_up_color'],
                arrow_down_color=colors['arrow_down_color'],
                use_separate_arrow_font=bool(config.get('use_separate_arrow_font', False)),
                arrow_font_family=str(config.get('arrow_font_family', constants.config.defaults.DEFAULT_FONT_FAMILY)),
                arrow_font_size=int(config.get('arrow_font_size', constants.config.defaults.DEFAULT_FONT_SIZE)),
                arrow_font_weight=int(config.get('arrow_font_weight', constants.fonts.WEIGHT_DEMIBOLD)),
                arrow_up_symbol=str(config.get('arrow_up_symbol', '') or ''),
                arrow_down_symbol=str(config.get('arrow_down_symbol', '') or ''),

                # New
                monitor_cpu_enabled=bool(config.get('monitor_cpu_enabled', False)),
                monitor_gpu_enabled=bool(config.get('monitor_gpu_enabled', False)),
                monitor_ram_enabled=bool(config.get('monitor_ram_enabled', False)),
                monitor_vram_enabled=bool(config.get('monitor_vram_enabled', False)),
                show_memory_labels=bool(config.get('show_memory_labels', False)),
                stack_hardware_stats=bool(config.get('stack_hardware_stats', False)),
                widget_display_mode=effective_display_mode(config),
                widget_display_order=list(config.get('widget_display_order', ["network", "cpu", "gpu"])),
                show_hardware_temps=bool(config.get('show_hardware_temps', False)),
                show_hardware_power=bool(config.get('show_hardware_power', False)),
                temperature_unit=temperature_unit(config),
                high_contrast=hc,
                pen_backdrop=colors.backdrop,
                hc_gray_text=color_scheme.appearance().hc_gray_text if hc else None,
                backdrop_light=colors.light,
                unit_colors=dict(colors.units or {}),
            )
        except Exception as e:
            logger.error("Failed to create RenderConfig: %s", e)
            raise ValueError(f"Invalid rendering config: {e}")


class WidgetRenderer:
    """
    Renders network speeds and optional mini graph for NetworkSpeedWidget.
    """
    def __init__(self, config: Dict[str, Any], i18n) -> None:
            """
            Initializes renderer with config, handling setup errors.
            """
            self.logger = logger
            self.i18n = i18n
            
            # Ensure config is a RenderConfig object if a dict is passed
            if isinstance(config, dict):
                self.config = RenderConfig.from_dict(config)
            else:
                self.config = config
                
            try:
                self.paused = False
                # Pause cue (widget_paint.render_widget): while set, each speed row's arrow is NOT drawn
                # and its cell is recorded (device coords) in _pause_slots, for the pause glyph to fill.
                self._pause_cue = False
                self._pause_slots: List[QRectF] = []
                # The connection-state mark of this frame (2.3 C10; renderer CONN_MARK_* or None), set
                # by widget_paint.render_widget for one frame like held_unit_tiers. While set, the upload
                # row's arrow cell holds the pip and every value is drawn dimmed. _mark_lone_row: the
                # readout being drawn has ONE row (an Auto-Cycle phase), which then carries the pip
                # whichever direction it is. _conn_rows: the union of the number areas of the rows drawn
                # WITHOUT an arrow cell ("Hide arrows", a side bar too narrow for arrows; device coords) -
                # where widget_paint puts the margin rail. conn_mark_rects: the pips and rails drawn
                # (device coords; tests).
                self.conn_mark: Optional[str] = None
                self._mark_lone_row = False
                self._conn_rows = QRectF()
                self.conn_mark_rects: List[QRectF] = []
                
                # Bounding rect for coordinates. _last_text_rect is the LAST segment drawn (the
                # side-by-side layout advances by it); _content_bounds is the UNION of all segments
                # this paint - what the context menu centers on, so it stays centered over the WHOLE
                # widget when CPU/GPU stats sit beside the network text (not just the last segment).
                self._last_text_rect = QRect()
                self._content_bounds = QRect()

                # Mini graph polyline cache, one slot per graph kind - (is_hardware, series, style) - since the
                # split view draws an upload and a download panel every paint, which would thrash a
                # single slot. Value: (size, history key, upload points, download points, ceiling row).
                self._graph_cache: Dict[Tuple[bool, str, str], Tuple[Any, ...]] = {}

                # The erasing halo (widget_paint): while render_widget paints with layers, the mini graph
                # (and the split divider) go to this painter - the graph layer - instead of the one passed
                # in, which then holds only text. None = paint straight through, as before.
                self._graph_painter: Optional[QPainter] = None

                # Caching for high-frequency paint events
                self._cached_pens = {}
                self._cached_bg_color = None
                self._cached_bg_opacity = -1.0
                self._refresh_resource_cache()
                
                self.logger.debug("WidgetRenderer initialized.")
            except Exception as e:
                self.logger.error("Failed to initialize WidgetRenderer: %s", e)
                # Fail gracefully
                self.config = None
                self.font = QFont()
                self.metrics = QFontMetrics(self.font)
                raise RuntimeError("Renderer initialization failed") from e

    def _refresh_resource_cache(self) -> None:
        """Pre-calculates colors, fonts, and pens to avoid allocation in paint loop."""
        if not self.config:
            return
            
        self.default_color = QColor(self.config.default_color)
        self.high_color = QColor(self.config.high_speed_color)
        self.low_color = QColor(self.config.low_speed_color)
        
        weight = int(self.config.font_weight)
        set_text_language(getattr(getattr(self, "i18n", None), "language", ""))
        self.font = make_widget_font(self.config.font_family, self.config.font_size, weight)
        self.metrics = WidgetFontMetrics(self.font)   # measures runs as draw_text draws them
        
        if self.config.use_separate_arrow_font:
            self.arrow_font = make_widget_font(self.config.arrow_font_family, self.config.arrow_font_size,
                                               int(self.config.arrow_font_weight))
        else:
            self.arrow_font = self.font
        self.arrow_metrics = WidgetFontMetrics(self.arrow_font)
        
        # Pre-cache pens
        self._cached_pens = {
            'default': QPen(self.default_color),
            'high': QPen(self.high_color),
            'medium': QPen(QColor(self.config.medium_speed_color)),
            'low': QPen(self.low_color),
            'cpu': QPen(QColor(constants.renderer.CPU_LINE_COLOR)),
            'gpu': QPen(QColor(constants.renderer.GPU_LINE_COLOR)),
            # Pre-baked like every other pen - _draw_speed_line runs on every repaint, so it must
            # never allocate. Present unconditionally; whether they are USED is a config check (#168).
            'arrow_up': QPen(QColor(self.config.arrow_up_color)),
            'arrow_down': QPen(QColor(self.config.arrow_down_color)),
        }
        self._cached_pens.update(self._conn_pens(self.config))
        # The speed units' pens (#692), one per text pen: 'unit_default', 'unit_high', ... Without a
        # unit colour (a hand-built config) a unit is its number's pen.
        for key, stem in (('default', 'default_color'), ('high', 'high_speed_color'),
                          ('medium', 'medium_speed_color'), ('low', 'low_speed_color')):
            hex_code = (self.config.unit_colors or {}).get(stem)
            self._cached_pens['unit_' + key] = (QPen(QColor(hex_code)) if hex_code and QColor.isValidColorName(hex_code)
                                                else self._cached_pens[key])
        self._conn_glyph_ink: Dict[str, QRectF] = {}

    @staticmethod
    def _conn_pens(config: "RenderConfig") -> Dict[str, QPen]:
        """The connection mark's pens and the dimmed value pen (2.3 C10). Light / dark is the backdrop's
        (RenderConfig.backdrop_light - the real taskbar theme, not the text colour: a user's dark text on
        a dark taskbar still gets the dark-taskbar mark). High Contrast: the mark in WindowText (the text
        colour there), the values in GrayText - no opacity. On an accent bar a mark colour too faint
        against it falls back to the text colour, like every other pen (color_scheme.legible_on)."""
        r = constants.renderer
        text = QColor(config.default_color)
        if config.backdrop_light is not None:
            dark_bar = not config.backdrop_light
        else:
            dark_bar = text.lightnessF() >= 0.5
        pens: Dict[str, QPen] = {}
        for shape, (on_dark, on_light) in r.CONN_MARK_COLORS.items():
            hex_code = config.default_color if config.high_contrast else (on_dark if dark_bar else on_light)
            if config.pen_backdrop and not config.high_contrast:
                hex_code = color_scheme.legible_on(hex_code, config.pen_backdrop, config.default_color)
            pens['conn_' + shape] = QPen(QColor(hex_code))
        if config.high_contrast:
            dim = QColor(config.hc_gray_text or config.default_color)
        else:
            dim = QColor(text)
            dim.setAlphaF(text.alphaF() * r.CONN_DIM_ALPHA[0 if dark_bar else 1])
        pens['conn_dim'] = QPen(dim)
        return pens


    def draw_background(self, painter: QPainter, rect: QRect, config: RenderConfig) -> None:
        """Draws the widget background. Ensures at least minimal opacity for hit testing."""
        # Check if we need to refresh cache (if config values moved)
        if (self._cached_bg_color is None or 
            self._cached_bg_opacity != config.background_opacity or
            self.config.background_color != config.background_color):
            
            self._cached_bg_color = QColor(config.background_color)
            self._cached_bg_opacity = config.background_opacity
            # Ensure minimum opacity for hit-testing
            min_alpha = 1.0 / 255.0
            self._cached_bg_color.setAlphaF(max(config.background_opacity, min_alpha))
            
        painter.fillRect(rect, self._cached_bg_color)

    def draw_network_speeds(self, painter: QPainter, upload: float, download: float, width: int, height: int, config: RenderConfig, layout_mode: str = 'vertical', x_offset: int = 0, slot_width: Optional[int] = None, fixed_width: Optional[int] = None, identity_text: Optional[str] = None, identity_color: Optional[str] = None, identity_solid: bool = False, identity_ssid: Optional[str] = None, y_offset: int = 0, right_align: bool = True, left_inset: int = 0) -> None:
        """Draws current upload and download speeds.

        identity_text: optional network-identity band tag (e.g. "5G") drawn to the right of the unit
        column, vertically centered. When present it participates in the block width (so side_by_side
        right-align accounts for it) and the content bounds. Reserved width is the fixed worst-case
        (IDENTITY_BAND_REFERENCE), so a 2.4G<->5G change never shifts the layout.
        y_offset: top of the band (`height` tall) the readout is centered in; side_by_side on a side
        taskbar stacks its segments in bands down the widget.
        right_align: when True (tray-side dock), spare slot_width lands on the left so the readout
        hugs the hardware / tray; when False (left-anchored pin), spare width stays on the right.
        left_inset: with right_align False, push the readout this far right inside its slot - at most
        the slot's spare width, the shift right_align would make - so a pinned readout with no arrow
        cell keeps a left margin for the connection rail / pause glyph (widget_paint._draw_content).
        """
        try:
            cols = self._speed_columns(upload, download, config)
            up_val, up_unit, dw_val, dw_unit = cols.up_val, cols.up_unit, cols.dw_val, cols.dw_unit
            number_area_width, max_arrow_width = cols.number_area_width, cols.max_arrow_width
            arrow_gap, unit_gap, max_unit_width = cols.arrow_gap, cols.unit_gap, cols.max_unit_width

            painter.setFont(self.font)
            line_height = self.metrics.height()
            ascent = self.metrics.ascent()
            vertical_gap = config.line_spacing
            margin = constants.renderer.TEXT_MARGIN

            # Right-align the whole readout inside its reserved slot (side_by_side) when docked at
            # the tray so the network hugs the hardware instead of floating left in the worst-case
            # width; a left-anchored pinned widget sets right_align=False so slack stays on the right.
            # v2.1: reserve the identity badge slot (SSID pill / band pill / compound capsule) so
            # right-align accounts for it and the layout reserves the same amount. Matches
            # NetworkSpeedWidget._identity_reserve_px (same identity_layout geometry).
            identity_badge_w, identity_parts = identity_layout(self.metrics, identity_ssid, identity_text)
            identity_reserve = (IDENTITY_BAND_GAP_PX + identity_badge_w) if identity_badge_w else 0
            block_width = max_arrow_width + arrow_gap + number_area_width + unit_gap + max_unit_width + identity_reserve
            if right_align and slot_width and slot_width > block_width + 2 * margin:
                x_offset += slot_width - block_width - 2 * margin
            elif left_inset > 0 and slot_width and slot_width > block_width + 2 * margin:
                x_offset += min(left_inset, slot_width - block_width - 2 * margin)

            # Fixed Offsets (Arrow and Number start are fixed)
            arrow_x = x_offset + margin
            number_x = arrow_x + max_arrow_width + arrow_gap
            
            # Unit offset is relative to the (potentially expanded) number area
            unit_x = number_x + number_area_width + unit_gap
            
            # Default Vertical Layout (Stack UP over DW)
            total_height = (line_height * 2) + vertical_gap
            top_y = y_offset + int((height - total_height) / 2 + ascent)
            
            # Draw top line (upload by default, download when swapped).
            # Pass the canonical bytes/sec value (not the formatted string) so color
            # banding can compare against the Mbps thresholds regardless of display unit.
            top_val, top_unit, top_is_upload = (dw_val, dw_unit, False) if config.swap_upload_download else (up_val, up_unit, True)
            top_raw = upload if top_is_upload else download
            self._draw_speed_line(painter, top_is_upload, top_val, top_unit, top_raw, arrow_x, number_x, unit_x, top_y, config, number_area_width)

            # Draw bottom line (download by default, upload when swapped)
            dw_y = top_y + line_height + vertical_gap
            bot_val, bot_unit, bot_is_upload = (up_val, up_unit, True) if config.swap_upload_download else (dw_val, dw_unit, False)
            bot_raw = upload if bot_is_upload else download
            self._draw_speed_line(painter, bot_is_upload, bot_val, bot_unit, bot_raw, arrow_x, number_x, unit_x, dw_y, config, number_area_width)

            # v2.1: draw the network-identity badge to the right of the unit column, vertically centered.
            if identity_badge_w:
                badge_x = unit_x + max_unit_width + IDENTITY_BAND_GAP_PX
                badge_y = y_offset + (height - identity_parts["h"]) / 2.0
                self._draw_identity_badge(painter, badge_x, badge_y, identity_parts,
                                          identity_ssid, identity_text, identity_color, identity_solid)

            # Update bounding rect for context menu positioning (max_unit_width + band reserve)
            total_width = (unit_x - arrow_x) + max_unit_width + identity_reserve
            self._last_text_rect = QRect(arrow_x, top_y, total_width, total_height)
            self._extend_content_bounds(self._last_text_rect)

        except Exception as e:
            self.logger.error("Failed to draw network speeds: %s", e)

    def _speed_columns(self, upload: float, download: float, config: RenderConfig) -> "_SpeedColumns":
        """Formatted speeds plus the shared arrow / number / unit column geometry of the readout. Both
        values feed it, so the two rows (or the two split panels, or the two cycle phases) line up."""
        up_tier, dw_tier, _shared = self._held_tiers(config)
        up_val, up_unit = format_speed(
            upload, self.i18n, force_mega_unit=(config.speed_display_mode == "always_mbps"),
            decimal_places=config.decimal_places, unit_type=config.unit_type,
            short_labels=config.short_unit_labels, split_unit=True, min_tier=up_tier
        )
        dw_val, dw_unit = format_speed(
            download, self.i18n, force_mega_unit=(config.speed_display_mode == "always_mbps"),
            decimal_places=config.decimal_places, unit_type=config.unit_type,
            short_labels=config.short_unit_labels, split_unit=True, min_tier=dw_tier
        )

        # --- FIXED/DYNAMIC WIDTH CALCULATIONS ---
        # We want units to stay put for 3 digits, but move for 4.
        from netspeedtray.utils.helpers import get_reference_value_string

        # 1. Base 3-digit width for alignment stability
        # We use a 3-digit ref string to pin the "normal" unit position
        ref_str_3 = get_reference_value_string(False, config.decimal_places, config.unit_type, min_digits=3)
        base_number_width = self.metrics.horizontalAdvance(ref_str_3)

        # 2. Actual max width of currently displayed values
        actual_up_width = self.metrics.horizontalAdvance(up_val)
        actual_dw_width = self.metrics.horizontalAdvance(dw_val)
        actual_max_width = max(actual_up_width, actual_dw_width)

        # The area width follows the baseline, but expands if actual values are wider (4 digits)
        number_area_width = max(base_number_width, actual_max_width)

        # 3. Arrow Width (use max of UP/DW arrows). Custom glyph or the native default.
        arrow_up = self.config.arrow_up_symbol or self.i18n.UPLOAD_ARROW
        arrow_dw = self.config.arrow_down_symbol or self.i18n.DOWNLOAD_ARROW
        max_arrow_width = max(
            self.arrow_metrics.horizontalAdvance(arrow_up),
            self.arrow_metrics.horizontalAdvance(arrow_dw)
        ) if not config.hide_arrows else 0

        # Constants for gaps
        arrow_gap = constants.renderer.ARROW_NUMBER_GAP if not config.hide_arrows else 0
        unit_gap = constants.renderer.VALUE_UNIT_GAP if not config.hide_unit_suffix else 0
        max_unit_width = max(self.metrics.horizontalAdvance(up_unit), self.metrics.horizontalAdvance(dw_unit)) if not config.hide_unit_suffix else 0
        return _SpeedColumns(up_val, up_unit, dw_val, dw_unit, number_area_width, max_arrow_width,
                             arrow_gap, unit_gap, max_unit_width)

    def _held_tiers(self, config: RenderConfig) -> Tuple[Optional[int], Optional[int], Optional[int]]:
        """(upload, download, side-taskbar shared) unit tiers to render at least in: the live widget's
        held automatic units (#633), set by render_widget for its frame. (None, None, None) otherwise -
        previews, the fixed "Mbps · Gbps" mode, or no reading yet."""
        tiers = getattr(self, "held_unit_tiers", None)
        if config.speed_display_mode != "auto" or not tiers or len(tiers) != 3:
            return None, None, None
        return tiers[0], tiers[1], tiers[2]

    def identity_reserve(self, identity_text: Optional[str], identity_ssid: Optional[str]) -> int:
        """Width the identity badge adds after the unit column (0 without one) - the same geometry
        draw_network_speeds and NetworkSpeedWidget._identity_reserve_px use."""
        badge_w, _parts = identity_layout(self.metrics, identity_ssid, identity_text)
        return (IDENTITY_BAND_GAP_PX + badge_w) if badge_w else 0

    def network_panel_width(self, upload: float, download: float, config: RenderConfig) -> int:
        """Width of one split panel, without the identity badge, measured from the live values - for
        callers without the layout manager's reserved width (the Settings preview). Same span the
        two-row readout occupies."""
        cols = self._speed_columns(upload, download, config)
        return (2 * constants.renderer.TEXT_MARGIN + cols.max_arrow_width + cols.arrow_gap
                + cols.number_area_width + cols.unit_gap + cols.max_unit_width)

    def draw_network_split(self, painter: QPainter, upload: float, download: float, rects: List[QRect],
                           config: RenderConfig, history: List[Any], layout_mode: str = 'vertical',
                           identity_text: Optional[str] = None, identity_color: Optional[str] = None,
                           identity_solid: bool = False, identity_ssid: Optional[str] = None) -> None:
        """Separate upload/download graphs: two panels (``rects``, in reading order), each with its own
        graph - own scale, own plan-speed line - and its own speed row. Upload comes first unless
        swap_upload_download is on, matching the stacked readout's top row. The identity badge goes in
        the last panel, after its unit column."""
        try:
            cols = self._speed_columns(upload, download, config)
            first_is_upload = not config.swap_upload_download
            for i, (rect, is_upload) in enumerate(zip(rects, (first_is_upload, not first_is_upload))):
                painter.save()
                painter.translate(rect.x(), rect.y())
                self.draw_mini_graph(painter, rect.width(), rect.height(), config, history, layout_mode,
                                     series="upload" if is_upload else "download")
                painter.restore()
                last = i == len(rects) - 1
                self._draw_speed_row(painter, is_upload, upload, download, cols, rect, config,
                                     identity_text if last else None, identity_color,
                                     identity_solid, identity_ssid if last else None)

            with self.graph_layer(painter) as gp:
                self.draw_split_divider(gp, rects, config)
        except Exception as e:
            self.logger.error("Failed to draw split network graphs: %s", e)

    @staticmethod
    def draw_split_divider(painter: QPainter, rects: List[QRect], config: RenderConfig) -> None:
        """A faint divider in the gap between the two split panels, so the graphs read as two charts."""
        if len(rects) != 2:
            return
        a, b = rects
        inset = constants.renderer.GRAPH_MARGIN * 2
        divider = QColor(config.default_color)
        divider.setAlpha(60)
        painter.save()
        painter.setPen(QPen(divider, 1))
        if b.x() > a.x():   # side by side
            x = (a.right() + b.left()) / 2.0 + 0.5
            painter.drawLine(QPointF(x, a.top() + inset), QPointF(x, a.bottom() - inset))
        else:               # stacked
            y = (a.bottom() + b.top()) / 2.0 + 0.5
            painter.drawLine(QPointF(a.left() + inset, y), QPointF(a.right() - inset, y))
        painter.restore()

    def draw_network_compact(self, painter: QPainter, upload: float, download: float, width: int,
                             height: int, config: RenderConfig, fit: Any, *, y_offset: int = 0,
                             only_upload: Optional[bool] = None, unit_row: bool = True,
                             unit_only: bool = False, lone_row: bool = False) -> None:
        """The side-taskbar compact readout (``widget_paint.side_bar_fit`` tiers T1-T5): arrow + a
        <= 3-digit number per row in ONE shared unit, the unit inline (T1, short label) or on a row of
        its own under the numbers (T2+), whole numbers from 10 up (T3+), no arrows (T4+). Centred in
        the ``width`` x ``height`` band at ``y_offset``.

        only_upload: True/False draws just that direction's row (a split panel / cycle phase).
        unit_row: False leaves the unit row to the caller (split panels share one); unit_only draws
        only the unit row. lone_row: the row drawn is the widget's only speed row (an Auto-Cycle
        phase), so it carries the connection mark whichever direction it is.
        """
        from netspeedtray.utils.widget_paint import TIER_INLINE_UNIT, TIER_WHOLE, TIER_NO_ARROWS, TIER_CLIP
        from netspeedtray.utils.helpers import format_speed_compact, compact_speed_reference_strings
        try:
            tier = fit.tier
            inline_unit = tier == TIER_INLINE_UNIT and not config.hide_unit_suffix
            whole = tier >= TIER_WHOLE
            margin = constants.renderer.TEXT_MARGIN
            show_unit_row = (unit_only or unit_row) and not inline_unit and not config.hide_unit_suffix
            # The configured label (7e): the short "Mb" / "MB" differ by case alone, so "49 Mb" on a side
            # bar read as megabits or megabytes. A unit row too wide for the bar steps its font down; only
            # when even the smallest step can't hold the full label (a Small 32 px bar with binary units,
            # "MiB/s") does it fall back to the short one, rather than clip. Decided from the whole unit
            # family, never the live unit, so it can't flip as traffic changes.
            short = config.short_unit_labels
            if show_unit_row and not short and not self._unit_family_fits(config, False, width - 2 * margin):
                short = True
            up_t, dw_t, unit = format_speed_compact(
                upload, download, self.i18n, force_mega_unit=(config.speed_display_mode == "always_mbps"),
                decimal_places=config.decimal_places, unit_type=config.unit_type, short_labels=short,
                whole_from_ten=whole, min_tier=self._held_tiers(config)[2])
            show_arrows = not config.hide_arrows and tier < TIER_NO_ARROWS
            first_up = not config.swap_upload_download
            rows = [] if unit_only else [(is_up, up_t if is_up else dw_t, upload if is_up else download)
                                         for is_up in (first_up, not first_up)
                                         if only_upload is None or is_up == only_upload]

            fm, afm = self.metrics, self.arrow_metrics
            sep = getattr(self.i18n, "DECIMAL_SEPARATOR", ".")
            sep = sep if isinstance(sep, str) and sep else "."
            refs = compact_speed_reference_strings(config.decimal_places, whole, sep)
            num_col = max([fm.horizontalAdvance(s) for s in refs] + [fm.horizontalAdvance(t) for _, t, _ in rows])
            glyphs = [config.arrow_up_symbol or self.i18n.UPLOAD_ARROW,
                      config.arrow_down_symbol or self.i18n.DOWNLOAD_ARROW]
            arrow_w = max(afm.horizontalAdvance(g) for g in glyphs) if show_arrows else 0
            arrow_gap = constants.renderer.COMPACT_ARROW_GAP_PX if show_arrows else 0
            unit_gap = constants.renderer.COMPACT_UNIT_GAP_PX if inline_unit else 0
            unit_w = fm.horizontalAdvance(unit) if (inline_unit or show_unit_row) else 0
            block_w = arrow_w + arrow_gap + num_col + (unit_gap + unit_w if inline_unit else 0)
            # A long locale unit at a large font ("МиБ" at 11 pt on a 32 px bar) can be wider than the
            # bar even in its short form. There is no shorter honest label (dropping the "и" would say
            # decimal MB), so the unit row alone steps its font down until the unit fits the bar. The
            # step is sized from the WIDEST unit of the family (B/K/M/G), never the live one, so the
            # row keeps one size as traffic crosses K <-> M <-> G instead of shrinking and growing.
            unit_font = self.font
            if show_unit_row:
                family = self._unit_family(config, short) + [unit]
                widest = max(family, key=fm.horizontalAdvance)
                if fm.horizontalAdvance(widest) > width - 2 * margin:
                    unit_font, _ = self._fit_font(widest, width - 2 * margin)
                    unit_w = WidgetFontMetrics(unit_font).horizontalAdvance(unit)
            x0 = max(margin, (width - block_w) // 2)

            line_h, asc, gap = fm.height(), fm.ascent(), constants.renderer.TWO_ROW_GAP_PX
            n = len(rows) + (1 if show_unit_row else 0)
            block_h = n * line_h + max(0, n - 1) * gap
            y = y_offset + int((height - block_h) / 2 + asc)

            painter.save()
            # Never paint outside the band: at T5 nothing fits, and a long locale unit at a large font
            # ("МиБ" at 11 pt on a 32 px bar) can be wider than the bar even in its short form.
            painter.setClipRect(QRect(0, y_offset, width, height), Qt.ClipOperation.IntersectClip)
            if tier >= TIER_CLIP or (show_unit_row and unit_w > width - 2 * margin):   # past the floor
                if not getattr(self, "_compact_clip_logged", False):
                    self._compact_clip_logged = True
                    self.logger.warning("Side taskbar too narrow (%d px) for the compact readout at this "
                                        "font; clipping it.", width)
            row_cfg = config
            if not show_arrows or not inline_unit:
                from dataclasses import replace
                row_cfg = replace(config, hide_arrows=not show_arrows, hide_unit_suffix=not inline_unit)
            arrow_x = x0
            number_x = arrow_x + arrow_w + arrow_gap
            unit_x = number_x + num_col + unit_gap
            top = y
            lone, self._mark_lone_row = self._mark_lone_row, bool(lone_row) or self._mark_lone_row
            try:
                for is_up, text, raw in rows:
                    self._draw_speed_line(painter, is_up, text, unit, raw, arrow_x, number_x, unit_x, y,
                                          row_cfg, num_col)
                    y += line_h + gap
            finally:
                self._mark_lone_row = lone
            if show_unit_row:
                painter.setFont(unit_font)
                # Dimmed with the values while a connection mark is up: the unit is part of the reading.
                painter.setPen(self._cached_pens['conn_dim' if self.conn_mark else 'unit_default'])
                draw_text(painter, max(margin, (width - unit_w) // 2), y, unit)
            painter.restore()

            self._last_text_rect = QRect(min(x0, (width - unit_w) // 2) if show_unit_row else x0,
                                         top - asc, max(block_w, unit_w), block_h)
            self._extend_content_bounds(self._last_text_rect)
        except Exception as e:
            self.logger.error("Failed to draw compact network speeds: %s", e)

    _MIN_UNIT_POINT_SIZE = 6.0

    def _unit_family(self, config: RenderConfig, short: bool) -> List[str]:
        """The unit labels the compact readout can show (K/M/G - automatic never drops below kilo, #693;
        "always Mbps" never below mega)."""
        from netspeedtray.utils.helpers import get_unit_labels_for_type
        labels = get_unit_labels_for_type(self.i18n, config.unit_type, short)
        if config.speed_display_mode == "always_mbps":
            labels = labels[2:]
        else:
            labels = labels[constants.network.units.MIN_SPEED_UNIT_TIER:]
        return [u for u in labels if isinstance(u, str) and u]

    def _unit_family_fits(self, config: RenderConfig, short: bool, avail: int) -> bool:
        """Every label of the family fits ``avail`` px at the unit row's smallest font step."""
        family = self._unit_family(config, short)
        if not family:
            return True
        widest = max(family, key=self.metrics.horizontalAdvance)
        return self._fit_font(widest, avail)[1] <= avail

    def _fit_font(self, text: str, avail: int) -> Tuple[QFont, int]:
        """(font, width): the widget font stepped down in half points until ``text`` fits ``avail``
        px, never below _MIN_UNIT_POINT_SIZE (past that it is clipped - and logged - as before)."""
        font = QFont(self.font)
        width = WidgetFontMetrics(font).horizontalAdvance(text)
        size = font.pointSizeF()
        if size <= 0:   # a pixel-sized font
            px = font.pixelSize()
            while width > avail and px > 6:
                px -= 1
                font.setPixelSize(px)
                width = WidgetFontMetrics(font).horizontalAdvance(text)
            return font, width
        while width > avail and size > self._MIN_UNIT_POINT_SIZE:
            size = max(self._MIN_UNIT_POINT_SIZE, size - 0.5)
            font.setPointSizeF(size)
            width = WidgetFontMetrics(font).horizontalAdvance(text)
        return font, width

    def draw_hardware_compact(self, painter: QPainter, stats: List[Tuple[str, Optional[float]]], width: int,
                              height: int, config: RenderConfig, *, inline: bool = True,
                              y_offset: int = 0, percent_sign: bool = True) -> None:
        """CPU/GPU on a side taskbar too narrow for today's rows: ``[icon] 37%`` per stat (``inline``)
        or the icon centred over the value; memory, temperature and power live in the hover card.
        ``percent_sign`` False (side_bar_fit: even "100%" is wider than the bar) draws "100" - still
        read as a percent under its CPU/GPU icon, and whole instead of clipped at both ends.

        A stat labelled 'RAM' / 'VRAM' is memory shown without its CPU / GPU monitor (2.2.1): its value
        is the memory's percent used, under the "RAM" / "VRAM" word in either label style (the word is
        the row's only identifier), stepped down to fit the bar when the word is wider than it."""
        try:
            if not stats:
                return
            fm = self.metrics
            style = getattr(config, 'hardware_label_style', constants.config.defaults.DEFAULT_HARDWARE_LABEL_STYLE)
            cpu_color, gpu_color = self.hardware_label_colors(config)
            icon_w = compact_hw_label_width(fm, [s for s, _ in stats], style)
            avail = max(1, width - 2 * constants.renderer.TEXT_MARGIN)
            gap = constants.renderer.COMPACT_HW_ICON_GAP_PX
            pct_col = fm.horizontalAdvance("100%" if percent_sign else "100")
            line_h, asc, row_gap = fm.height(), fm.ascent(), constants.renderer.TWO_ROW_GAP_PX
            n = len(stats) * (1 if inline else 2)
            block_h = n * line_h + max(0, n - 1) * row_gap
            y = y_offset + int((height - block_h) / 2 + asc)
            top = y
            block_w = icon_w + gap + pct_col if inline else max(icon_w, pct_col)
            x0 = max(constants.renderer.TEXT_MARGIN, (width - block_w) // 2)
            painter.save()
            painter.setClipRect(QRect(0, y_offset, width, height), Qt.ClipOperation.IntersectClip)
            painter.setFont(self.font)
            for label, val in stats:
                color = QColor(cpu_color if label in ('CPU', 'RAM') else gpu_color)
                pct = self._fmt_hw_percent(val if val is not None else float("nan"))
                if not percent_sign:
                    pct = pct.rstrip("%")
                icon_x = x0 if inline else (width - icon_w) // 2
                if label in MEMORY_ONLY_LABELS:
                    painter.setPen(QPen(color))
                    label_w = fm.horizontalAdvance(label)
                    if not inline and label_w > avail:
                        small, label_w = self._fit_font(label, avail)
                        painter.setFont(small)
                    draw_text(painter, icon_x if inline else max(0, (width - label_w) // 2), y, label)
                elif style == "text":
                    painter.setPen(QPen(color))
                    draw_text(painter, icon_x, y, label)
                else:
                    self._draw_icon(painter, label, icon_x, y, color)
                painter.setFont(self.font)
                painter.setPen(self.default_color)
                if inline:
                    draw_text(painter, x0 + icon_w + gap + pct_col - fm.horizontalAdvance(pct), y, pct)
                else:
                    y += line_h + row_gap
                    draw_text(painter, (width - fm.horizontalAdvance(pct)) // 2, y, pct)
                y += line_h + row_gap
            painter.restore()
            self._last_text_rect = QRect(x0, top - asc, block_w, block_h)
            self._extend_content_bounds(self._last_text_rect)
        except Exception as e:
            self.logger.error("Failed to draw compact hardware stats: %s", e)

    def draw_network_single(self, painter: QPainter, upload: float, download: float, is_upload: bool,
                            width: int, height: int, config: RenderConfig,
                            identity_text: Optional[str] = None, identity_color: Optional[str] = None,
                            identity_solid: bool = False, identity_ssid: Optional[str] = None) -> None:
        """One direction's speed row, vertically centered - the foreground of an Auto-Cycle upload or
        download phase when the graphs are split (render_widget draws that phase's graph)."""
        lone, self._mark_lone_row = self._mark_lone_row, True   # its one row carries any mark
        try:
            cols = self._speed_columns(upload, download, config)
            self._draw_speed_row(painter, is_upload, upload, download, cols, QRect(0, 0, width, height), config,
                                 identity_text, identity_color, identity_solid, identity_ssid)
        except Exception as e:
            self.logger.error("Failed to draw network speed: %s", e)
        finally:
            self._mark_lone_row = lone

    def _draw_speed_row(self, painter: QPainter, is_upload: bool, upload: float, download: float,
                        cols: "_SpeedColumns", rect: QRect, config: RenderConfig,
                        identity_text: Optional[str], identity_color: Optional[str],
                        identity_solid: bool, identity_ssid: Optional[str]) -> None:
        """A single arrow + value + unit row, left-aligned at the margin of ``rect`` and vertically
        centered in it (the split-panel counterpart of draw_network_speeds' two-row stack)."""
        painter.setFont(self.font)
        margin = constants.renderer.TEXT_MARGIN
        arrow_x = rect.x() + margin
        number_x = arrow_x + cols.max_arrow_width + cols.arrow_gap
        unit_x = number_x + cols.number_area_width + cols.unit_gap
        y = int(rect.y() + (rect.height() - self.metrics.height()) / 2 + self.metrics.ascent())
        val, unit = (cols.up_val, cols.up_unit) if is_upload else (cols.dw_val, cols.dw_unit)
        self._draw_speed_line(painter, is_upload, val, unit, upload if is_upload else download,
                              arrow_x, number_x, unit_x, y, config, cols.number_area_width)

        identity_badge_w, identity_parts = identity_layout(self.metrics, identity_ssid, identity_text)
        if identity_badge_w:
            badge_x = unit_x + cols.max_unit_width + IDENTITY_BAND_GAP_PX
            badge_y = rect.y() + (rect.height() - identity_parts["h"]) / 2.0
            self._draw_identity_badge(painter, badge_x, badge_y, identity_parts,
                                      identity_ssid, identity_text, identity_color, identity_solid)
        identity_reserve = (IDENTITY_BAND_GAP_PX + identity_badge_w) if identity_badge_w else 0

        row_width = (unit_x - arrow_x) + cols.max_unit_width + identity_reserve
        self._last_text_rect = QRect(arrow_x, y - self.metrics.ascent(), row_width, self.metrics.height())
        self._extend_content_bounds(self._last_text_rect)

    def _draw_pill(self, painter: QPainter, rect: QRectF, accent: QColor, text: str, solid: bool, radius: float,
                   user: bool = False) -> None:
        """Draw one rounded pill: SOLID fills `accent` with white text; OUTLINE strokes `accent`, text in `accent`."""
        if solid:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(accent)
            painter.drawRoundedRect(rect, radius, radius)
            painter.setPen(QColor("#FFFFFF"))
        else:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(accent, 1.3))
            painter.drawRoundedRect(rect, radius, radius)
            painter.setPen(accent)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        draw_text_centered(painter, rect, text, user)

    def _draw_identity_badge(self, painter: QPainter, x: float, y: float, parts: dict,
                             ssid: Optional[str], band: Optional[str],
                             band_color: Optional[str], band_solid: bool) -> None:
        """Draw the identity badge (band pill / ssid pill / compound capsule) per `parts` geometry."""
        h = parts["h"]
        radius = h / 2.0
        accent = QColor(band_color) if band_color else self.default_color
        mode = parts["mode"]
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setFont(self.font)
        if mode == "band":
            self._draw_pill(painter, QRectF(x, y, parts["band_w"], h), accent, band, band_solid, radius)
        elif mode == "ssid":
            # Neutral outline pill with the name.
            self._draw_pill(painter, QRectF(x, y, parts["w"], h), self.default_color, ssid, False, radius, user=True)
        elif mode == "both":
            # Outer outline capsule holding the name; band as a same-height pill nested flush to the
            # right edge ("two left edges"). The nested band honors band_solid just like the band-only
            # pill: OUTLINE for the calm "always"/"colored" modes, SOLID only for the alert. Forcing it
            # solid here filled the neutral band with default_color (white in dark mode) under white
            # text, making it invisible.
            outer = QRectF(x, y, parts["w"], h)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(self.default_color, 1.3))
            painter.drawRoundedRect(outer, radius, radius)
            painter.setPen(self.default_color)
            ssid_baseline = int(y + (h + self.metrics.ascent() - self.metrics.descent()) / 2)
            draw_text(painter, int(x + parts["ssid_x"]), ssid_baseline, ssid, user=True)
            band_rect = QRectF(x + parts["band_x"], y, parts["band_w"], h)
            self._draw_pill(painter, band_rect, accent, band, band_solid, radius)
        painter.restore()

    @staticmethod
    def _speed_band(raw_bytes: float, high_threshold_mbps: float, low_threshold_mbps: float,
                    medium_threshold_mbps: float = 0.0) -> str:
        """
        Return the color band ('high' | 'medium' | 'low' | 'default') for a speed.

        `raw_bytes` is the canonical speed in bytes/sec; it is converted to Mbps -
        the unit the high/low thresholds are defined in - before comparison. This is
        deliberately independent of the on-screen display unit: parsing the displayed
        number (which may be in Kbps, MB/s, ...) banded incorrectly whenever that unit
        wasn't Mbps. Bands ascend: default (< low) -> low (low..high) -> high (>= high).

        The optional Medium threshold (#9) splits low..high at itself: low (low..medium) -> medium
        (medium..high). It counts only when strictly between Low and High - 0 (Off) or a misplaced
        value (config validation turns one off on the next load) bands exactly as the 3-level rule.
        """
        try:
            # Be order-robust: clamp so banding stays monotonic even if a caller passes
            # low > high (config validation normally enforces low < high, but this static
            # helper shouldn't silently invert if it ever doesn't).
            hi = max(high_threshold_mbps, low_threshold_mbps)
            lo = min(high_threshold_mbps, low_threshold_mbps)
            mbps = (raw_bytes * constants.network.units.BITS_PER_BYTE) / constants.network.units.MEGA_DIVISOR
            if mbps >= hi:
                return 'high'
            medium = float(medium_threshold_mbps or 0.0)
            if lo < medium < hi and mbps >= medium:
                return 'medium'
            if mbps >= lo:
                return 'low'
        except (TypeError, ValueError):
            return 'default'
        # Below the low threshold (incl. idle/0) uses the Default Color so the widget
        # matches the tray default at rest. (issue #153)
        return 'default'

    def _draw_speed_line(self, painter: QPainter, is_upload: bool, val: str, unit: str, raw_bytes: float, arrow_x: int, number_x: int, unit_x: int, y: int, config: RenderConfig, number_area_width: int) -> None:
        """Unified helper to draw a single speed line (Arrow + Value + Unit) with stable alignment.

        While a connection mark is up (``self.conn_mark``, 2.3 C10) the row's text is drawn in the
        dimmed pen, and the mark row (the upload row, or the only row) gets the pip in its arrow cell.
        With "Hide arrows" there is no cell: the row's number area is recorded in ``_conn_rows`` and
        widget_paint draws the margin rail left of it after the content (a pip in the number area's
        slack came and went as the value's digit count changed). Nothing here moves: the cell, the
        number area and the unit column are the same with or without it."""
        dim = bool(self.conn_mark)
        mark_row = dim and (is_upload or self._mark_lone_row)
        unit_pen = None   # the number's pen, unless a dimmer unit twin applies (#692)
        if dim:
            text_pen = self._cached_pens['conn_dim']
            if config.hide_arrows:
                row = painter.transform().mapRect(
                    QRectF(number_x, y - self.metrics.ascent(), max(1, number_area_width), self.metrics.height()))
                self._conn_rows = row if self._conn_rows.isNull() else self._conn_rows.united(row)
        elif config.color_coding:
            # Color coding - band by the canonical speed (see _speed_band), never the
            # on-screen number, so banding is correct in every display unit.
            band = self._speed_band(raw_bytes, config.high_speed_threshold, config.low_speed_threshold,
                                    config.medium_speed_threshold)
            text_pen, unit_pen = self._cached_pens[band], self._cached_pens['unit_' + band]
        else:
            text_pen, unit_pen = self._cached_pens['default'], self._cached_pens['unit_default']
        painter.setPen(text_pen)

        # 1. Draw Arrow - or, while paused, leave its cell (through the arrow gap) for the pause glyph
        # (the pause cue wins the cell over a connection mark); or the connection mark in its place.
        if not config.hide_arrows and self._pause_cue:
            cell = QRectF(arrow_x, y - self.metrics.ascent(), max(0, number_x - arrow_x), self.metrics.height())
            self._pause_slots.append(painter.transform().mapRect(cell))
        elif not config.hide_arrows:
            if is_upload:
                arrow = config.arrow_up_symbol or self.i18n.UPLOAD_ARROW
            else:
                arrow = config.arrow_down_symbol or self.i18n.DOWNLOAD_ARROW
            if mark_row:
                self._draw_conn_mark(painter, self._conn_mark_cell_box(arrow, arrow_x, number_x, y))
            else:
                painter.setFont(self.arrow_font)
                # Opt-in per-direction arrow color (#168). Off by default, so the arrow keeps sharing
                # the band pen set above and the whole line stays one color signal.
                if config.use_custom_arrow_colors and not dim:
                    painter.setPen(self._cached_pens['arrow_up' if is_upload else 'arrow_down'])
                draw_text(painter, arrow_x, y, arrow)
                # Restore the text pen BEFORE the number. Forgetting this makes the value silently
                # inherit the arrow color, which reads as a color-coding regression (cf. #153).
                painter.setPen(text_pen)

        # 2. Draw Value (Right-aligned within fixed/expanded number area)
        painter.setFont(self.font)
        val_width = self.metrics.horizontalAdvance(val)
        aligned_number_x = number_x + (number_area_width - val_width)
        draw_text(painter, int(aligned_number_x), y, val)

        # 3. Draw Unit - a step dimmer than the number (#692); same font, so its width is unchanged.
        if not config.hide_unit_suffix:
            if unit_pen is not None:
                painter.setPen(unit_pen)
            draw_text(painter, unit_x, y, unit)
            painter.setPen(text_pen)

    # --- Connection-state mark (2.3 C10) ------------------------------------------------------------

    def _conn_mark_size(self) -> int:
        """The pip's box side in logical px: about the arrow glyph's height (the arrow font's ascent x
        CONN_MARK_HEIGHT_RATIO), at least CONN_MARK_MIN_PX, and odd - so its centre falls on a whole
        pixel's centre."""
        r = constants.renderer
        s = max(r.CONN_MARK_MIN_PX, int(round(self.arrow_metrics.ascent() * r.CONN_MARK_HEIGHT_RATIO)))
        return s if s % 2 else s - 1

    def _arrow_ink(self, glyph: str) -> QRectF:
        """The arrow glyph's ink box relative to its origin on the baseline (cached per glyph; the
        cache resets with the fonts)."""
        ink = self._conn_glyph_ink.get(glyph)
        if ink is None:
            ink = QRectF(self.arrow_metrics.tightBoundingRect(glyph))
            if ink.isEmpty():
                asc = self.arrow_metrics.ascent()
                ink = QRectF(0, -asc * 0.7, self.arrow_metrics.horizontalAdvance(glyph), asc * 0.7)
            self._conn_glyph_ink[glyph] = ink
        return ink

    def _conn_mark_cell_box(self, glyph: str, arrow_x: int, number_x: int, y: int) -> QRect:
        """The mark's box in the arrow cell: centred where the arrow glyph's ink would be, never past
        the cell (``arrow_x`` .. 1 px before ``number_x``) - so it can never touch the number."""
        ink = self._arrow_ink(glyph)
        room = max(1, number_x - arrow_x - 1)
        s = self._conn_mark_size()
        if s > room:
            s = room if room % 2 else max(1, room - 1)
        cx = arrow_x + ink.center().x()
        cy = y + ink.center().y()
        left = int(round(cx - s / 2.0))
        left = max(arrow_x, min(left, number_x - 1 - s))
        top = int(round(cy - s / 2.0))
        return QRect(left, top, s, s)

    def _draw_conn_mark(self, painter: QPainter, box: QRect) -> None:
        """Draw this frame's pip, centred in ``box``: CONN_MARK_LOST - a solid disc (we measured it);
        CONN_MARK_WINDOWS - a hollow ring (Windows' second-hand verdict). Round, so the same in a
        right-to-left UI. Antialiased: a 6 px circle drawn aliased is a jagged plus sign."""
        r = constants.renderer
        shape = self.conn_mark
        color = QColor(self._cached_pens.get('conn_' + str(shape), self._cached_pens['default']).color())
        s = box.width()
        # Odd, like the box: centred on a pixel's centre, its edge then falls on whole pixels - crisp.
        d = max(r.CONN_PIP_MIN_PX, round(s * r.CONN_PIP_RATIO))
        d = min(s, d if d % 2 else d - 1 if d - 1 >= r.CONN_PIP_MIN_PX else d + 1)
        cx, cy = box.left() + s / 2.0, box.top() + s / 2.0
        painter.save()
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if shape == r.CONN_MARK_WINDOWS:
                w = max(r.CONN_RING_STROKE_MIN_PX, d * r.CONN_RING_STROKE_RATIO)
                pen = QPen(color)
                pen.setWidthF(w)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                rr = (d - w) / 2.0
                painter.drawEllipse(QPointF(cx, cy), rr, rr)
            else:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(color)
                painter.drawEllipse(QPointF(cx, cy), d / 2.0, d / 2.0)
        finally:
            painter.restore()
        self.conn_mark_rects.append(painter.transform().mapRect(QRectF(box)))

    def _draw_conn_rail(self, painter: QPainter, box: QRectF) -> None:
        """The pip's stand-in when the rows have no arrow cell ("Hide arrows", a side bar too narrow for
        arrows): a vertical rail filling ``box`` in the free left margin (widget_paint._conn_rail_rect).
        CONN_MARK_LOST - one solid bar (we measured it); CONN_MARK_WINDOWS - a tall "!" (a bar, a clear
        gap one rail-width tall, a square dot: Windows' verdict). Same colours as the pip; High Contrast
        draws it in WindowText."""
        shape = self.conn_mark
        color = QColor(self._cached_pens.get('conn_' + str(shape), self._cached_pens['default']).color())
        w = box.width()
        rad = w / 2.0
        painter.save()
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            if shape == constants.renderer.CONN_MARK_WINDOWS:
                painter.drawRoundedRect(QRectF(box.left(), box.top(), w, box.height() - 2 * w), rad, rad)
                painter.drawRoundedRect(QRectF(box.left(), box.bottom() - w, w, w), rad, rad)
            else:
                painter.drawRoundedRect(box, rad, rad)
        finally:
            painter.restore()
        self.conn_mark_rects.append(painter.transform().mapRect(QRectF(box)))

    def _fmt_hw_percent(self, val: float) -> str:
        """CPU/GPU percent as plain text ("9%" / "100%"), or N/A when there is no measurement.

        The FIXED percent COLUMN in draw_hardware_stats (not this string) provides the constant width
        now, so the value reads naturally: it's right-aligned in that column when memory is inline
        (stacked - keeps the memory column lined up across rows) and left-aligned when memory is on its own row
        (single-stat modes - lines up under the percent). Either way the segment width never changes,
        so the readout no longer slides or clips (#179 and the side-by-side alignment work).

        A non-finite value means "this stat is enabled but nothing has measured it" - the widget seeds
        its usage fields with NaN and only replaces them when a real sample arrives. That distinction
        matters: under RDP the GPU poll is skipped entirely (monitor_thread.run), so no sample ever
        arrives, and seeding with 0.0 made the widget display a confident "GPU 0%" that was really
        just the initialiser. N/A is the same idiom _build_hw_suffix already uses for an unavailable
        temperature or wattage.
        """
        try:
            if not math.isfinite(float(val)):
                return self.i18n.DEFAULT_TEXT
        except (TypeError, ValueError):
            return self.i18n.DEFAULT_TEXT
        return f"{int(val)}%"

    def draw_hardware_stats(self, painter: QPainter, cpu_usage: Optional[float], gpu_usage: Optional[float],
                           width: int, height: int, config: RenderConfig,
                           cpu_temp: Optional[float] = None, gpu_temp: Optional[float] = None,
                           ram_info: Optional[Tuple[float, float]] = None,
                           vram_info: Optional[Tuple[float, float]] = None,
                           layout_mode: str = 'vertical', x_offset: int = 0, fixed_width: Optional[int] = None,
                           cpu_power: Optional[float] = None, gpu_power: Optional[float] = None,
                           y_offset: int = 0, memory_below: bool = False,
                           ram_only: bool = False, vram_only: bool = False,
                           cpu_sensor_source: Optional[bool] = None,
                           gpu_sensor_source: Optional[bool] = None) -> None:
        """Draws CPU and/or GPU utilization statistics with optional temperature, power, and memory.

        y_offset: top of the band (`height` tall) the rows are centered in (see draw_network_speeds).
        memory_below: give each RAM/VRAM value a row of its own under its stat even when CPU and GPU
            share the segment (where it is otherwise inline); a side taskbar is too narrow for it inline.
        ram_only / vram_only: RAM (VRAM) is on with CPU (GPU) monitoring off (2.2.1) - pass
            ``cpu_usage`` (``gpu_usage``) None and the memory in ``ram_info`` (``vram_info``): that
            slot paints one memory-only row, "RAM 9.2/16.0G" - its label always drawn (a bare number
            would not say what it is), no percent, no temperature/power suffix, N/A until measured.
        cpu_sensor_source / gpu_sensor_source (#609): False = nothing can supply that device's
            temperature / power - its row has no suffix (not a permanent "(N/A)"), and when no row
            has one the suffix column is not reserved. None / True: as before."""
        try:
            order = getattr(config, 'widget_display_order', ["network", "cpu", "gpu"])
            cpu_idx = order.index("cpu") if "cpu" in order else 999
            gpu_idx = order.index("gpu") if "gpu" in order else 999

            cpu_color, gpu_color = self.hardware_label_colors(config)

            items = []
            if cpu_usage is not None:
                items.append((cpu_idx, ('CPU', cpu_usage, cpu_temp, ram_info, cpu_color, cpu_power,
                                        cpu_sensor_source)))
            elif ram_only and ram_info is not None:
                items.append((cpu_idx, ('RAM', None, None, ram_info, cpu_color, None, None)))
            if gpu_usage is not None:
                items.append((gpu_idx, ('GPU', gpu_usage, gpu_temp, vram_info, gpu_color, gpu_power,
                                        gpu_sensor_source)))
            elif vram_only and vram_info is not None:
                items.append((gpu_idx, ('VRAM', None, None, vram_info, gpu_color, None, None)))

            items.sort(key=lambda x: x[0])
            enabled_stats = [x[1] for x in items]

            if not enabled_stats: return

            painter.setFont(self.font)

            line_height = self.metrics.height()
            ascent = self.metrics.ascent()
            total_height = line_height * len(enabled_stats)
            top_y = int((height - total_height) / 2 + ascent)

            margin = constants.renderer.TEXT_MARGIN
            current_x = x_offset + margin

            is_compact = getattr(config, 'widget_display_mode', 'network_only') == "compact_stack" or len(enabled_stats) > 1

            show_temps = getattr(config, "show_hardware_temps", False)
            show_power = getattr(config, "show_hardware_power", False)
            temp_unit = temperature_unit(config)

            style = getattr(config, 'hardware_label_style', constants.config.defaults.DEFAULT_HARDWARE_LABEL_STYLE)
            sp =self.metrics.horizontalAdvance(" ")

            # Keep percent / suffix / memory as SEPARATE cells (not one concatenated string) so each sits
            # in its own fixed-width column. That lines the rows up (the memory values align across CPU
            # and GPU even when one has a temp sensor and the other doesn't) AND makes the segment width
            # CONSTANT as values cross digit boundaries - so the whole readout stops sliding and never
            # clips. Worst-case column widths are computed once and are identical for every row.
            rows = []
            for (label, val, temp, mem_info, color_hex, power, source) in enabled_stats:
                mem_only = label in MEMORY_ONLY_LABELS
                mem_text, total = "", 0.0
                if mem_info and mem_info[0] is not None:
                    used, total = mem_info[0], (mem_info[1] or 0.0)
                    # An iGPU has no dedicated VRAM and PDH reports 0.0 for it. Draw nothing rather
                    # than spend width on a "0.0G" that reads like a measurement. RAM is unaffected:
                    # it always has a real total. Matches the Monitor's Overview tile, which has
                    # always hidden itself in this case.
                    if total <= 0 and not has_dedicated_vram(used):
                        mem_text = ""
                    else:
                        mem_text = f"{used:.1f}/{total:.1f}G" if total > 0 else f"{used:.1f}G"
                if mem_only and not mem_text:
                    # A memory-only row is the slot's whole readout: on but not measured (yet) - or an
                    # iGPU's 0.0 - reads N/A, the idiom of an unmeasured percent, instead of vanishing.
                    mem_text = self.i18n.DEFAULT_TEXT
                mem_label = (constants.renderer.MEMORY_LABEL_RAM if label in ('CPU', 'RAM')
                             else constants.renderer.MEMORY_LABEL_VRAM)
                rows.append({'label': label, 'color': color_hex, 'total': total, 'mem_only': mem_only,
                             'pct': '' if mem_only else self._fmt_hw_percent(val),
                             'suffix': '' if mem_only else self._build_hw_suffix(
                                 temp, power, show_temps, show_power, temp_unit, source_available=source),
                             'source': source,
                             'mem': mem_text, 'mem_label': mem_label if mem_text else ''})
            stat_rows = [r for r in rows if not r['mem_only']]

            if not stat_rows:
                label_col = 0
            elif style == "text":
                label_col = max(self.metrics.horizontalAdvance(r['label']) for r in stat_rows) + 4
            else:
                label_col = constants.renderer.HW_ICON_LABEL_COL_PX
            pct_col = self.metrics.horizontalAdvance("100%")   # the >3d percent is already a fixed 4-char field
            # The column is reserved while any CPU/GPU row may carry a suffix: it goes only when no row's
            # device has a temperature / power source (#609) - the layout gives the same width back.
            any_source = (False if stat_rows and all(r['source'] is False and not r['suffix'] for r in stat_rows)
                          else None)
            suffix_ref = hw_suffix_reference(show_temps, show_power, temp_unit, any_source)
            suffix_col = (sp + self.metrics.horizontalAdvance(suffix_ref)) if suffix_ref else 0

            any_mem = any(r['mem'] for r in stat_rows)       # memory beside / under a CPU/GPU row
            mem_only_rows = any(r['mem_only'] for r in rows)
            totals = [r['total'] for r in rows if r['total'] > 0]
            t = max(totals) if totals else 0.0
            mem_num_col = (self.metrics.horizontalAdvance(f"{t:.1f}/{t:.1f}G" if t > 0 else "9999G")
                           if (any_mem or mem_only_rows) else 0)
            # A gap, not a glyph. The memory value used to be introduced by " | ", which read as
            # clutter on a readout that is only a few characters wide (#250). Whitespace separates
            # it just as well, and drops a few pixels of reserved width while it is at it.
            sep_col = self.metrics.horizontalAdvance("  ")
            # #250: an optional "RAM"/"VRAM" cell in front of the number, sized for the widest label
            # so the numbers stay aligned across rows. Zero when off: the widget keeps its width. In
            # icon style the cell holds the memory icon instead of the word (memory_label_width).
            show_mem_labels = bool(getattr(config, 'show_memory_labels', False))
            mem_label_col = memory_label_width(self.metrics, style) if (show_mem_labels and any_mem) else 0
            inline_mem = is_compact and not memory_below
            mem_col = (sep_col + mem_label_col + mem_num_col) if (any_mem and inline_mem) else 0
            # Memory painted BELOW its row: in icon style its icon takes the icon column the row above
            # already reserves - no cell of its own, shown with the labels on or off.
            below_label_col = memory_below_label_width(self.metrics, style, show_mem_labels) if any_mem else 0
            icon_style = style != "text"
            # A memory-only row alone in the segment sizes its label cell for its own word (see
            # memory_only_label_width); stacked with another row it keeps the shared cell. It keeps
            # the word in icon style too: the word is the row's only identifier.
            lone_label = rows[0]['mem_label'] if (mem_only_rows and len(rows) == 1) else None
            mem_only_label_w = memory_only_label_width(self.metrics, lone_label)
            mem_only_w = memory_only_row_width(self.metrics, mem_num_col, lone_label) if mem_only_rows else 0

            extra_rows = 0 if inline_mem else sum(1 for r in stat_rows if r['mem'])
            total_height = line_height * (len(rows) + extra_rows)
            top_y = y_offset + int((height - total_height) / 2 + ascent)
            current_x = x_offset + margin

            stat_col = (label_col + pct_col + suffix_col + mem_col) if stat_rows else 0
            seg_w = max(stat_col, (label_col + below_label_col + mem_num_col) if (any_mem and not inline_mem) else 0,
                        mem_only_w)
            # Every memory number ends on the segment's right edge. Without a memory-only row seg_w is
            # stat_col whenever memory is inline, so the shift is 0 and CPU/GPU rows paint as before.
            inline_shift = (seg_w - stat_col) if stat_rows else 0

            y = top_y
            for r in rows:
                if r['mem_only']:
                    mem_right = current_x + seg_w
                    self._draw_memory_label(painter, mem_right - mem_num_col - mem_only_label_w, y, r)
                    draw_text(painter, mem_right - self.metrics.horizontalAdvance(r['mem']), y, r['mem'])
                    y += line_height
                    continue
                if style == "text":
                    painter.setPen(QPen(QColor(r['color'])))
                    draw_text(painter, current_x, y, r['label'])
                else:
                    self._draw_icon(painter, r['label'], current_x, y, QColor(r['color']))
                vx = current_x + label_col
                painter.setPen(self.default_color)
                # Right-align the percent in its fixed "100%" column whenever something trails it on the
                # same row (a suffix, or inline memory) so "8% (48C)" / "8% | 11.8/15.7G" stay tight and
                # line up across rows. Also right-align when the percent is the row's ONLY content (no
                # suffix, no memory anywhere) so a sub-100 value hugs the tray instead of leaving the
                # fixed-column surplus as a gap (#106). Left-align ONLY when it sits alone above a stacked
                # memory row (CPU+RAM), so it lines up with the memory beneath it (#179).
                has_trailing = (inline_mem and mem_col and r['mem']) or bool(suffix_col and r['suffix'])
                has_mem_below = (not inline_mem) and bool(r['mem'])
                right_align_pct = has_trailing or not has_mem_below
                px = (vx + pct_col - self.metrics.horizontalAdvance(r['pct'])) if right_align_pct else vx
                draw_text(painter, px, y, r['pct'])
                if suffix_col and r['suffix']:
                    draw_text(painter, vx + pct_col + sp, y, r['suffix'])  # live suffix in its worst-case column
                if inline_mem and mem_col and r['mem']:
                    mx = vx + pct_col + suffix_col + inline_shift
                    label_x = mx + sep_col
                    number_col_x = label_x + mem_label_col
                    # Right-align the number in its fixed-width column so the trailing 'G'
                    # lines up across rows while RAM/VRAM stay anchored in their own cell.
                    num_x = number_col_x + mem_num_col - self.metrics.horizontalAdvance(r['mem'])
                    if mem_label_col:
                        self._draw_memory_label(painter, label_x, y, r, style)
                    draw_text(painter, num_x, y, r['mem'])
                y += line_height
                if not inline_mem and r['mem']:
                    # Right-align memory to the segment's right edge while keeping the
                    # RAM/VRAM label anchored in its fixed-width label cell.
                    mem_right = current_x + seg_w
                    number_col_x = mem_right - mem_num_col
                    label_x = number_col_x - below_label_col
                    num_x = mem_right - self.metrics.horizontalAdvance(r['mem'])

                    if icon_style:   # the icon column, under the row's CPU/GPU icon
                        self._draw_icon(painter, r['mem_label'], current_x, y, QColor(r['color']))
                    elif below_label_col:
                        self._draw_memory_label(painter, label_x, y, r)

                    draw_text(painter, num_x, y, r['mem'])
                    y += line_height

            self._last_text_rect = QRect(x_offset, top_y, seg_w + margin, total_height)
            self._extend_content_bounds(self._last_text_rect)

        except Exception as e:
            self.logger.error("Failed to draw hardware stats: %s", e)


    @staticmethod
    def hardware_label_colors(config: RenderConfig) -> Tuple[str, str]:
        """(cpu_hex, gpu_hex) for the CPU/GPU labels - icons, text labels and the RAM/VRAM tags alike.

        - match_text: the widget's text colour, so the labels follow it onto a light taskbar (it turns
          black there) instead of the hard-coded white that pre-2.2 "monochrome" painted, invisibly.
        - custom: the two picked colours (an unparsable one falls back to the text colour), painted as
          picked even on an accent taskbar (#556): the accent shade Windows reports can be wrong (taskbar
          mods such as Windhawk repaint the bar), and the user sees the result and can pick again.
        - a brand palette (default branch: "brand_soft", "brand" = Vivid, "brand_muted",
          "brand_pastel"): that vendor palette in hardware_vendors.LABEL_PALETTES. The taskbar is
          judged light or dark from the text color - the widget background is usually transparent, and the text
          colour is the current taskbar's half of the themed pair (the user's choice for that taskbar,
          or its default), so it is the honest proxy and costs no registry read per paint.
        """
        text = str(getattr(config, 'default_color', constants.config.defaults.DEFAULT_COLOR))
        mode = getattr(config, 'hardware_label_color', constants.config.defaults.DEFAULT_HARDWARE_LABEL_COLOR)
        if mode == "match_text":
            return text, text
        if mode == "custom":
            pair = []
            for key in ('cpu_label_color', 'gpu_label_color'):
                value = str(getattr(config, key, '') or '')
                pair.append(value if QColor.isValidColorName(value) else text)
            return pair[0], pair[1]
        else:
            text_qc = QColor(text)
            light_taskbar = text_qc.isValid() and text_qc.lightnessF() < 0.5
            pair = [hardware_vendors.widget_label_color("cpu", light_taskbar, palette=str(mode)),
                    hardware_vendors.widget_label_color("gpu", light_taskbar, palette=str(mode))]
        backdrop = getattr(config, 'pen_backdrop', None)
        if backdrop:   # an accent-coloured taskbar (5a): same floor as the themed pens
            pair = [color_scheme.legible_on(QColor(c).name().upper(), backdrop, text) for c in pair]
        return pair[0], pair[1]

    def _draw_memory_label(self, painter: QPainter, label_x: int, y: int, row: Dict[str, Any],
                           style: str = "text") -> None:
        """Paint a row's RAM/VRAM label at the fixed start of its reserved label cell, in the row's
        CPU/GPU colour - the word, or in icon style the memory icon - then restore the value pen."""
        if style != "text":
            self._draw_icon(painter, row['mem_label'], label_x, y, QColor(row['color']))
            return
        painter.setPen(QPen(QColor(row['color'])))
        draw_text(painter, label_x, y, row['mem_label'])
        painter.setPen(self.default_color)

    def _draw_icon(self, painter: QPainter, icon_type: str, x: int, y_ascent: int, color: Optional[QColor] = None) -> None:
        """Draws a tiny symbolic icon for CPU, GPU or memory ('RAM' / 'VRAM')."""
        painter.save()
        # The widget paints antialiased; on these whole-pixel 1 px lines that smears every stroke into
        # two half-tone pixels (the memory icon's pins merge into a bar). Draw the primitives aliased -
        # crisp. Text keeps its own TextAntialiasing hint, so the GPU card's 'G' stays smooth;
        # restore() puts the painter's hint back.
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)

        # Icon box size
        size = constants.renderer.HW_ICON_SIZE_PX
        rect = QRect(x, y_ascent - size + 1, size, size)
        
        draw_color = color if color else self.default_color
        pen = QPen(draw_color, 1)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        
        if icon_type == 'CPU':
            # Microchip with visible legs extending from PCB edge
            for dx in [3, 5, 7]:
                painter.drawLine(rect.left() + dx, rect.top(), rect.left() + dx, rect.top() + 1)
                painter.drawLine(rect.left() + dx, rect.bottom() - 1, rect.left() + dx, rect.bottom())
            for dy in [3, 5, 7]:
                painter.drawLine(rect.left(), rect.top() + dy, rect.left() + 1, rect.top() + dy)
                painter.drawLine(rect.right() - 1, rect.top() + dy, rect.right(), rect.top() + dy)

            # Draw PCB package (Outer outline)
            painter.drawRect(rect)
                
            # Draw Integrated Heatspreader (Inner filled package)
            ihs_rect = rect.adjusted(2, 2, -2, -2)
            painter.setBrush(painter.pen().color())
            painter.drawRect(ihs_rect) # Solid-filled IHS
            painter.setBrush(Qt.BrushStyle.NoBrush)
            
            # Silicon Die Core (Inner dark center)
            core_rect = rect.adjusted(4, 4, -4, -4) 
            # The die is a contrasting dot: near-black inside a light package, near-white inside a dark
            # one - a black (match-text, light taskbar) icon would otherwise lose it entirely.
            painter.fillRect(core_rect, QColor("#121212" if draw_color.lightnessF() >= 0.5 else "#F0F0F0"))

        elif icon_type == 'GPU':
            # Graphics card with 'G' and Fan
            card_rect = rect.adjusted(0, 3, 0, -1)
            painter.drawRect(card_rect)
            # Bracket on left
            painter.drawLine(rect.left(), rect.top(), rect.left(), rect.bottom())
            # Fan circle
            fan_size = 5
            fan_rect = QRect(rect.center().x() - 1, rect.center().y() + 1, fan_size, fan_size)
            painter.drawEllipse(fan_rect.adjusted(-2, -1, -2, -1))
            
            # Tiny 'G'
            small_font = QFont(self.font.family(), 6)
            painter.setFont(small_font)
            painter.drawText(card_rect, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, "G")

        elif icon_type in MEMORY_ONLY_LABELS:
            # Memory module (RAM, and VRAM - its GPU colour and place tell them apart): a wide board
            # outline with three chips, its row of contact pins standing on the baseline. 1 px lines
            # drawn like the CPU chip's legs, so it scales the same way (and stays inside the ink the
            # layout's fit check measures); the colour itself carries the contrast (the chips are
            # ink, not holes), so it reads on light and dark taskbars alike.
            left, top = rect.left(), rect.top()
            painter.drawRect(QRect(left, top + 3, size - 1, 5))        # board: rows 3-8, full width
            for dx in (2, 5, 8):                                       # chips: rows 5-6
                painter.drawLine(left + dx, top + 5, left + dx, top + 6)
            for dx in (1, 3, 5, 7, 9):                                 # contact pins: rows 9-10
                painter.drawLine(left + dx, rect.bottom() - 1, left + dx, rect.bottom())

        painter.restore()


    def _build_hw_suffix(self, temp: Optional[float], power: Optional[float],
                        show_temps: bool, show_power: bool,
                        unit: str = constants.config.defaults.DEFAULT_TEMPERATURE_UNIT,
                        source_available: Optional[bool] = None) -> str:
        """Builds a parenthetical suffix string from available hardware extras.

        Examples: "(43°C, 7.8W)", "(109°F)", "(7.8W)", "(N/A)", or "" if nothing enabled.
        ``temp`` is Celsius; ``unit`` is the display unit (rc.2 F8).
        ``source_available`` (#609): False - nothing can supply this device's temperature / power (an
        Intel / AMD GPU without LibreHardwareMonitor) - gives "" instead of a "(N/A)" that would never
        fill; a reading, should one arrive anyway, still shows. None (unknown) / True: "(N/A)" as before.
        """
        if not show_temps and not show_power:
            return ""

        parts = []
        has_any_data = False

        if show_temps:
            try:
                temp_ok = temp is not None and math.isfinite(float(temp))
            except Exception:
                temp_ok = False
            if temp_ok:
                # Round, don't truncate. int() floors, so 27.9 rendered as "27" on the taskbar
                # while the Monitor window - which uses :.0f everywhere - said "28" for the same
                # sample, and users reasonably read the disagreement as a bug (#237).
                parts.append(format_temperature(float(temp), unit))
                has_any_data = True
            else:
                parts.append(None)  # placeholder - will be replaced with N/A if nothing else has data

        if show_power:
            try:
                power_ok = power is not None and math.isfinite(float(power))
            except Exception:
                power_ok = False
            if power_ok:
                parts.append(f"{float(power):.1f}W")
                has_any_data = True
            else:
                parts.append(None)

        if not has_any_data:
            return "" if source_available is False else f"({self.i18n.DEFAULT_TEXT})"

        # Filter out None placeholders (partial data is fine - just show what we have)
        valid_parts = [p for p in parts if p is not None]
        return f"({', '.join(valid_parts)})"

    @contextlib.contextmanager
    def graph_layer(self, painter: QPainter) -> Iterator[QPainter]:
        """The painter graph elements go to: the halo's graph layer while render_widget paints with
        layers (with ``painter``'s transform, so coordinates match), else ``painter`` itself."""
        gp = getattr(self, "_graph_painter", None)
        if gp is None or gp is painter:
            yield painter
            return
        gp.save()
        try:
            gp.setWorldTransform(painter.worldTransform())
            yield gp
        finally:
            gp.restore()

    def draw_mini_graph(self, painter: QPainter, width: int, height: int, config: RenderConfig,
                        history: List[Any], layout_mode: str = 'vertical',
                        is_hardware: bool = False, hardware_color: str = "#FFFFFF",
                        series: str = "both") -> None:
        """Draws a mini graph of history (speed or hardware utilization).

        ``series`` picks the network line(s): "both" (one shared axis), or "upload" / "download" alone
        on their own axis - the panels of the split view. Not drawn in High Contrast (4a)."""
        if (not config.graph_enabled or getattr(config, "high_contrast", False)
                or len(history) < constants.renderer.MIN_GRAPH_POINTS):
            return
        with self.graph_layer(painter) as gp:
            self._draw_mini_graph(gp, width, height, config, history, is_hardware, hardware_color, series)

    def _draw_mini_graph(self, painter: QPainter, width: int, height: int, config: RenderConfig,
                         history: List[Any], is_hardware: bool, hardware_color: str, series: str) -> None:

        # Honor the configured graph timespan: the series buffers more than the visible window (so a
        # longer timespan reveals already-recorded samples at once), so show only the last `max_samples`
        # points (= history_minutes worth). Without this the graph plotted the whole buffer and 3 min
        # looked identical to 20 min.
        if config.max_samples and len(history) > config.max_samples:
            history = history[-config.max_samples:]

        try:
            side_margin = constants.renderer.GRAPH_LEFT_PADDING
            top_margin = constants.renderer.GRAPH_MARGIN
            bottom_margin = constants.renderer.GRAPH_BOTTOM_PADDING
            
            graph_rect = QRect(side_margin, top_margin, width - (side_margin * 2), height - (top_margin + bottom_margin))
            if graph_rect.width() <= 0 or graph_rect.height() <= 0: return

            if config.graph_style == "trend":
                self._draw_trend_graph(painter, graph_rect, width, height, config, history,
                                       is_hardware, hardware_color, series)
            elif config.graph_style == "bars":
                self._draw_bars_graph(painter, graph_rect, config, history, is_hardware, hardware_color, series)
            else:   # "detailed" = Trend + bars
                self._draw_trend_bars_graph(painter, graph_rect, width, height, config, history,
                                            is_hardware, hardware_color, series)
        except Exception as e:
            self.logger.error("Failed to draw mini graph: %s", e)

    def _draw_trend_graph(self, painter: QPainter, graph_rect: QRect, width: int, height: int,
                          config: RenderConfig, history: List[Any], is_hardware: bool,
                          hardware_color: str, series: str, scale_floor: float = 0.0,
                          span_samples: Optional[int] = None,
                          underlay: Optional[Callable[[float], None]] = None) -> None:
        """The "trend" mini graph style: each series smoothed (trend_smooth) and drawn as a clean line
        (no fill unless TREND_FILL_ALPHA is raised), instead of every per-second sample. A fixed scale
        is honored as is; the auto-fit is sized to the SMOOTHED data, so the trend fills the height
        instead of leaving room for spikes it no longer draws. Points are cached per (style, series).

        Trend + bars (_draw_trend_bars_graph) passes three extras; plain Trend passes none and draws
        exactly as before. ``scale_floor``: the bars' auto-fit, so both share one axis (the higher).
        ``span_samples``: the graph's full window in samples, so a history shorter than the window
        (just started, or a long timespan the buffer can't fill) is drawn at the bars' time scale,
        right-aligned, instead of stretched over the width. ``underlay(max_y)``: paints the bars on
        the final axis before the lines go on top."""
        combo = underlay is not None
        current_hash = (hash((history[0], history[-1], len(history), is_hardware, scale_floor, span_samples))
                        if combo else hash((history[0], history[-1], len(history), is_hardware)))
        cache_key = (is_hardware, series, "trend+bars" if combo else "trend")
        cached = self._graph_cache.get(cache_key)

        if cached is None or cached[0] != (width, height) or cached[1] != current_hash:
            num_points = len(history)
            window = trend_window(num_points)
            # Fewer samples than pixels (a short history stretched across the graph): interpolate so
            # the line stays a curve, not a chain of segments. Denser than that (the usual case): the
            # smoothed series has no detail finer than a pixel, so ~2 points per pixel are plenty -
            # and trend_smooth_sampled computes only those (plus what the auto-fit needs).
            sparse = num_points < graph_rect.width()
            stride = 1 if sparse else max(1, num_points // (2 * max(1, graph_rect.width())))

            def smooth(values):   # (indices drawn, smoothed values there, the auto-fit's values)
                return trend_smooth_sampled(values, window, stride)

            if is_hardware:
                ups, downs = smooth([d.value for d in history]), None
                max_y, ceiling = 100.0, None
            else:
                ups = smooth([d.upload for d in history]) if series in ("both", "upload") else None
                downs = smooth([d.download for d in history]) if series in ("both", "download") else None
                # No outlier clip: smoothing already took out the 1 s spikes it exists for, and on
                # smoothed data it fired on real (smoothed) peaks and set the axis below them.
                max_y, ceiling = self._network_graph_scale(history, config, series,
                                                           ups[2] if ups else [], downs[2] if downs else [],
                                                           outlier_clip=False)
                if ceiling is None and scale_floor > max_y:
                    max_y = scale_floor   # Trend + bars: one axis for the bars and the lines
            # Always inside the graph: the auto-fit reads the edge damped (trend_scale_values) and a
            # fixed axis can be outrun, so cap at the top edge either way - never draw off the rect.
            y_cap = max_y

            span = max(num_points, span_samples or 0)
            step_x = graph_rect.width() / (span - 1) if span > 1 else graph_rect.width()
            right_edge = float(graph_rect.right())
            base_y = float(graph_rect.bottom())
            # QRect.bottom() is top + height - 1, so span height - 1: max_y lands ON the top row, not above it.
            h = float(max(1, graph_rect.height() - 1))

            def polyline(smoothed):
                if not smoothed or not smoothed[1]:
                    return []
                idx, values, _scale = smoothed
                px = [right_edge - (num_points - 1 - i) * step_x for i in idx]
                py = values
                if sparse:
                    now_x = px[-1]
                    px, py = calculate_monotone_cubic_interpolation(px, values, density=5)
                    if not px or px[-1] != now_x:   # end exactly on "now"
                        px.append(now_x)
                        py.append(values[-1])
                return [QPointF(x, base_y - (min(max(0.0, y), y_cap) / max_y) * h) for x, y in zip(px, py)]

            if ceiling is not None and config.graph_show_ceiling and config.graph_scale_headroom > 0:
                ceiling_y = math.floor(base_y - (ceiling / max_y) * h) + 0.5
            else:
                ceiling_y = None
            cached = ((width, height), current_hash, polyline(ups), polyline(downs), ceiling_y)
            if combo:
                cached += (max_y,)
            self._graph_cache[cache_key] = cached

        upload_points, download_points, ceiling_y = cached[2], cached[3], cached[4]
        from PyQt6.QtGui import QLinearGradient, QBrush, QPolygonF

        if combo:
            underlay(cached[5])
        painter.save()
        painter.setOpacity(config.graph_opacity)
        if ceiling_y is not None:
            ceiling_pen = QPen(QColor(config.default_color), 1)
            ceiling_pen.setStyle(Qt.PenStyle.DotLine)
            painter.setPen(ceiling_pen)
            painter.drawLine(QPointF(float(graph_rect.left()), ceiling_y),
                             QPointF(float(graph_rect.right()), ceiling_y))

        if is_hardware:
            lines = [(upload_points, hardware_color)]
        else:
            lines = [(upload_points, config.graph_upload_color),
                     (download_points, config.graph_download_color)]
        lines = [(pts, c) for pts, c in lines if pts]

        fill_alpha = constants.renderer.TREND_FILL_ALPHA
        if fill_alpha > 0:
            # A faint wash in plain SourceOver (not the old Detailed graph's additive Plus, which all but vanishes on
            # a light taskbar): it only says "area under the line"; the line carries the data.
            bottom = float(graph_rect.bottom())
            painter.setPen(Qt.PenStyle.NoPen)
            for pts, color_hex in lines:
                grad = QLinearGradient(0, graph_rect.top(), 0, graph_rect.bottom())
                c = QColor(color_hex)
                c.setAlpha(fill_alpha)
                grad.setColorAt(0.0, c)
                c.setAlpha(0)
                grad.setColorAt(1.0, c)
                painter.setBrush(QBrush(grad))
                painter.drawPolygon(QPolygonF([QPointF(pts[0].x(), bottom), *pts, QPointF(pts[-1].x(), bottom)]))

        painter.setBrush(Qt.BrushStyle.NoBrush)
        for pts, color_hex in lines:
            pen = QPen(QColor(color_hex), constants.renderer.TREND_LINE_WIDTH)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.drawPolyline(pts)
        painter.restore()

    # --- bar styles ---------------------------------------------------------------------------------

    def _bar_means(self, config: RenderConfig, history: List[Any], is_hardware: bool, series: str,
                   frame: _DeviceFrame, pitch: int
                   ) -> Tuple[int, Optional[List[Optional[float]]], Optional[List[Optional[float]]]]:
        """(slot count, upload means, download means) for the bar styles; hardware puts its values in
        the first list. One slot per ``pitch`` device pixels; each slot's bucket lasts the graph's
        timespan (max_samples x graph_sample_seconds) divided by the slots, so a bar's duration comes
        from pixels and the timespan, never from how much history there is yet. Cached per (style,
        series) like the line points: the bucket means only change when the history or the slots do."""
        slots = max(0, (frame.right - frame.left) // max(1, pitch))
        if slots <= 0:
            return 0, None, None
        sample_s = config.graph_sample_seconds if config.graph_sample_seconds > 0 else 1.0
        window = max(1, config.max_samples or len(history)) * sample_s
        bucket = window / slots
        key = hash((history[0], history[-1], len(history), is_hardware, slots, bucket))
        cache_key = (is_hardware, series, "bars")
        cached = self._graph_cache.get(cache_key)
        if cached is None or cached[0] != key:
            times = sample_epoch_seconds(history, sample_s)
            if is_hardware:
                ups, downs = bar_bucket_means(times, [d.value for d in history], bucket, slots), None
            else:
                ups = (bar_bucket_means(times, [d.upload for d in history], bucket, slots)
                       if series in ("both", "upload") else None)
                downs = (bar_bucket_means(times, [d.download for d in history], bucket, slots)
                         if series in ("both", "download") else None)
            cached = (key, slots, ups, downs)
            self._graph_cache[cache_key] = cached
        return cached[1], cached[2], cached[3]

    def _bar_scale(self, history: List[Any], config: RenderConfig, series: str,
                   ups: Optional[List[Optional[float]]], downs: Optional[List[Optional[float]]]
                   ) -> Tuple[float, Optional[float]]:
        """_network_graph_scale sized to the bucket MEANS (what the bars draw). No outlier clip: a mean
        has already absorbed a lone 1 s spike, so a tall bar is a real one."""
        return self._network_graph_scale(history, config, series,
                                         _finite_bar_values(ups) if ups is not None else None,
                                         _finite_bar_values(downs) if downs is not None else None,
                                         outlier_clip=False)

    @staticmethod
    def _paint_bars(painter: QPainter, frame: _DeviceFrame, pitch: int, bar_w: int,
                    means: List[Optional[float]], scale: float, color_hex: str,
                    base: int, extent: int, upward: bool = True) -> None:
        """One bar per bucket, the newest flush with the graph's right edge, growing ``extent`` device
        pixels at most from the ``base`` row (up, or down for the mirrored style's lower half). Widths,
        gaps and heights are whole device pixels; the color is the series' at BAR_ALPHA."""
        if extent <= 0 or not (scale > 0):
            return
        color = QColor(color_hex)
        color.setAlpha(constants.renderer.BAR_ALPHA)
        # The rects lie on device pixel edges already; antialiasing would only turn the float error of
        # x / dpr into a 1-level sliver along an edge.
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        slots = len(means)
        for k, v in enumerate(means):
            if v is None or not (v > 0):
                continue
            frac = 1.0 if math.isinf(v) else min(1.0, v / scale)
            h = _snap_px(frac * extent)
            if h <= 0:
                continue
            x1 = frame.right - (slots - 1 - k) * pitch
            y0, y1 = (base - h, base) if upward else (base, base + h)
            painter.fillRect(frame.rect(x1 - bar_w, y0, x1, y1), color)

    @staticmethod
    def _paint_bar_ceiling(painter: QPainter, frame: _DeviceFrame, config: RenderConfig,
                           scale: float, ceiling: Optional[float], base: int, extent: int, upward: bool) -> None:
        """The dotted plan-speed line of a fixed scale (only with headroom above 0%, as the lines do),
        on a device pixel row so the 1 px dots stay crisp."""
        if ceiling is None or not config.graph_show_ceiling or config.graph_scale_headroom <= 0 or extent <= 0:
            return
        off = min(extent - 1, _snap_px(ceiling / scale * extent))
        row = base - off - 1 if upward else base + off
        pen = QPen(QColor(config.default_color), 0)   # cosmetic: one device pixel
        pen.setStyle(Qt.PenStyle.DotLine)
        painter.setPen(pen)
        y = (row + 0.5) / frame.dpr
        painter.drawLine(QPointF(frame.left / frame.dpr, y), QPointF(frame.right / frame.dpr, y))
        painter.setPen(Qt.PenStyle.NoPen)

    def _draw_bars_graph(self, painter: QPainter, graph_rect: QRect, config: RenderConfig,
                         history: List[Any], is_hardware: bool, hardware_color: str, series: str) -> None:
        """The "bars" style: per-bucket bars, no line. The combined network graph is MIRRORED around a
        thin center line - the readout's top row's direction (upload, or download with swap on) grows
        up from it, the other down - so each half sits behind its own row, each on its own scale, and a
        small upload stays visible next to a big download. Separate upload/download graphs do not apply
        to this style (it is split already; widget_paint.split_active). A single series - a hardware
        graph, or one direction - is plain bars up from the baseline."""
        from PyQt6.QtGui import QTransform
        frame = _device_frame(painter, graph_rect)
        pitch, bar_w = bar_grid(frame.dpr)
        slots, ups, downs = self._bar_means(config, history, is_hardware, series, frame, pitch)
        if slots <= 0:
            return
        r = constants.renderer
        painter.save()
        try:
            if frame.reset:
                painter.setWorldTransform(QTransform())
            painter.setOpacity(config.graph_opacity)
            painter.setPen(Qt.PenStyle.NoPen)
            height = frame.bottom - frame.top
            if is_hardware or series != "both":
                if is_hardware:
                    vals, color, (scale, ceiling) = ups, hardware_color, (100.0, None)
                elif series == "upload":
                    vals, color = ups, config.graph_upload_color
                    scale, ceiling = self._bar_scale(history, config, series, ups, None)
                else:
                    vals, color = downs, config.graph_download_color
                    scale, ceiling = self._bar_scale(history, config, series, None, downs)
                self._paint_bar_ceiling(painter, frame, config, scale, ceiling, frame.bottom, height, True)
                self._paint_bars(painter, frame, pitch, bar_w, vals or [], scale, color,
                                 frame.bottom, height, upward=True)
                return
            line_w = max(1, _snap_px(r.BAR_CENTER_LINE_PX * frame.dpr))
            c0 = frame.top + max(0, height - line_w) // 2
            c1 = c0 + line_w
            top_is_upload = not config.swap_upload_download
            halves = ((top_is_upload, c0, c0 - frame.top, True), (not top_is_upload, c1, frame.bottom - c1, False))
            for is_up, base, extent, upward in halves:
                half = "upload" if is_up else "download"
                scale, ceiling = (self._bar_scale(history, config, half, ups, None) if is_up
                                  else self._bar_scale(history, config, half, None, downs))
                self._paint_bar_ceiling(painter, frame, config, scale, ceiling, base, extent, upward)
                self._paint_bars(painter, frame, pitch, bar_w, (ups if is_up else downs) or [], scale,
                                 config.graph_upload_color if is_up else config.graph_download_color,
                                 base, extent, upward)
            axis = QColor(config.default_color)
            axis.setAlphaF(axis.alphaF() * r.BAR_CENTER_LINE_ALPHA)
            painter.fillRect(frame.rect(frame.left, c0, frame.right, c1), axis)
        finally:
            painter.restore()

    def _draw_trend_bars_graph(self, painter: QPainter, graph_rect: QRect, width: int, height: int,
                               config: RenderConfig, history: List[Any], is_hardware: bool,
                               hardware_color: str, series: str) -> None:
        """The "detailed" style, shown as "Trend + bars": the per-bucket bars of each series overlaid
        from the baseline (upload over download), with the Trend lines (_draw_trend_graph) on top, all
        on ONE axis - the higher of the bars' and the smoothed lines' auto-fit, or the fixed scale. The
        lines use the bars' time scale (span_samples), so a peak and its bar line up."""
        from PyQt6.QtGui import QTransform
        frame = _device_frame(painter, graph_rect)
        pitch, bar_w = bar_grid(frame.dpr)
        slots, ups, downs = self._bar_means(config, history, is_hardware, series, frame, pitch)
        if is_hardware or slots <= 0:
            floor = 0.0
        else:
            floor = self._bar_scale(history, config, series, ups, downs)[0]

        def underlay(max_y: float) -> None:
            if slots <= 0:
                return
            painter.save()
            try:
                if frame.reset:
                    painter.setWorldTransform(QTransform())
                painter.setOpacity(config.graph_opacity)
                painter.setPen(Qt.PenStyle.NoPen)
                extent = frame.bottom - frame.top
                if is_hardware:
                    layers = [(ups, hardware_color)]
                else:
                    layers = [(downs, config.graph_download_color), (ups, config.graph_upload_color)]
                for vals, color in layers:
                    if vals is not None:
                        self._paint_bars(painter, frame, pitch, bar_w, vals, max_y, color,
                                         frame.bottom, extent, upward=True)
            finally:
                painter.restore()

        self._draw_trend_graph(painter, graph_rect, width, height, config, history, is_hardware,
                               hardware_color, series, scale_floor=floor,
                               span_samples=config.max_samples or None, underlay=underlay)

    @staticmethod
    def _network_graph_scale(history: List[Any], config: RenderConfig,
                             series: str = "both", uploads: Optional[List[float]] = None,
                             downloads: Optional[List[float]] = None,
                             outlier_clip: bool = True) -> Tuple[float, Optional[float]]:
        """Top of the network mini graph's y-axis in bytes/sec, plus the fixed ceiling it was built from
        (None while auto-scaling).

        Auto-scaling re-fits the axis to the busiest sample in the window, so once a download scrolls out
        the axis shrinks and idle background traffic fills the graph as tall as the download did - the two
        are only told apart by reading the numbers. A fixed scale (graph_fixed_scale with a plan speed
        set) tops out at the plan speed plus the headroom instead, so a given height always means the
        same speed. A single-direction panel ("upload" / "download") scales to that direction's own
        samples and plan speed, so a 30 Mbps upload isn't flattened by a 300 Mbps download.
        History is non-empty here (len >= MIN_GRAPH_POINTS). ``uploads`` / ``downloads`` override the
        samples the auto-fit reads (the Trend style's smoothed series); None reads them from history."""
        ceiling = {"upload": config.graph_scale_ceiling_up,
                   "download": config.graph_scale_ceiling_down}.get(series, config.graph_scale_ceiling)
        if config.graph_fixed_scale and ceiling > 0:
            return max(ceiling * (1.0 + config.graph_scale_headroom), constants.renderer.MIN_Y_SCALE), ceiling

        # The Trend style passes its smoothed series in, so the auto-fit is sized to what is drawn.
        if uploads is None:
            uploads = [d.upload for d in history] if series in ("both", "upload") else []
        if downloads is None:
            downloads = [d.download for d in history] if series in ("both", "download") else []
        max_speed_val = max(uploads + downloads)
        if not math.isfinite(max_speed_val):
            # max() keeps a NaN it starts on (nothing compares greater), which made the whole axis NaN
            # while a NaN sample sat at the oldest edge; an inf made every finite point flat. Size the
            # axis to the finite samples (the paint paths draw a NaN point on the baseline, an inf one at
            # the top edge).
            max_speed_val = max((v for v in uploads + downloads if math.isfinite(v)), default=0.0)

        if outlier_clip and len(history) > 10:
            # Finite samples only: sorted() with a NaN in the list does not sort (every comparison with
            # it is False), so the "95th percentile" could be any sample and clip the axis far too low.
            all_speeds_sorted = sorted(v for v in uploads + downloads if math.isfinite(v))
            percentile_95 = (all_speeds_sorted[int(len(all_speeds_sorted) * 0.95)]
                             if all_speeds_sorted else 0.0)
            if percentile_95 > 0 and max_speed_val > percentile_95 * 3.0:
                max_speed_val = percentile_95

        padded_max_speed = max_speed_val * constants.renderer.GRAPH_Y_AXIS_PADDING_FACTOR
        return max(padded_max_speed, constants.renderer.MIN_Y_SCALE), None


    def update_config(self, config_dict: Dict[str, Any]) -> None:
        """Updates rendering configuration."""
        try:
            self.config = RenderConfig.from_dict(config_dict)
            # Rebuild colors, fonts, metrics AND the pen cache from the new config.
            # update_config previously re-derived colors/fonts inline but never
            # rebuilt self._cached_pens - which is what the paint loop actually uses -
            # so saved color/threshold edits did nothing until the next restart
            # (issue #153). Delegating to _refresh_resource_cache() is the single
            # source of truth and makes edits apply live.
            self._refresh_resource_cache()

            self._graph_cache.clear()
            self.logger.debug("Renderer config updated.")
        except Exception as e:
            self.logger.error("Failed to update config: %s", e)


    def get_last_text_rect(self) -> QRect:
        """Returns last text bounding rect."""
        return self._last_text_rect

    def reset_content_bounds(self) -> None:
        """Clear the per-paint content union; render_widget calls this before drawing the segments."""
        self._content_bounds = QRect()
        self._pause_slots = []
        self.conn_mark_rects = []
        self._conn_rows = QRectF()

    def _extend_content_bounds(self, rect: QRect) -> None:
        """Grow _content_bounds to include ``rect`` (each drawn segment)."""
        if rect is None or not rect.isValid() or rect.isEmpty():
            return
        if self._content_bounds.isNull() or self._content_bounds.isEmpty():
            self._content_bounds = QRect(rect)
        else:
            self._content_bounds = self._content_bounds.united(rect)

    def get_content_bounds(self) -> QRect:
        """Bounding rect of ALL segments drawn this paint (network + CPU/GPU), for centering the
        context menu over the whole widget. Falls back to the last segment if nothing accumulated."""
        if self._content_bounds.isValid() and not self._content_bounds.isEmpty():
            return self._content_bounds
        return self._last_text_rect


    def pause(self) -> None:
        """Pauses graph updates."""
        self.paused = True
        self.logger.debug("Renderer paused.")


    def resume(self) -> None:
        """Resumes graph updates."""
        self.paused = False
        self.logger.debug("Renderer resumed.")
