"""PNG plots of saved captures, drawn with Pillow.

Reduction is min/max per pixel column, never every Nth point, so a
one-sample glitch still shows as a spike. Each channel gets its own panel
and voltage axis (no shared or dual y-axis); panels share the time axis.
Colors follow the channel, from the validated categorical palette (the
dataviz skill's reference instance, light surface); each panel names its
channel in text, so identity never rests on color alone.
"""

from __future__ import annotations

import io
import math

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .captures import Capture

SURFACE = "#ffffff"
INK = "#191919"
INK_2 = "#666666"
GRID = "#e7e7e7"
AXIS = "#c2c2c2"
CHANNEL_COLOR = {"C1": "#257de0", "C2": "#f47230", "C3": "#00b894", "C4": "#f2a600"}

LEFT, RIGHT, TOP, BOTTOM, GAP = 86, 24, 36, 52, 12
# Each panel has a header strip above it for the channel label, so the label
# never covers data.
HEADER = 24

# "u" for micro: Pillow's built-in font has no µ glyph.
_PREFIX = [(1e-12, "p"), (1e-9, "n"), (1e-6, "u"), (1e-3, "m"), (1.0, ""), (1e3, "k"), (1e6, "M"), (1e9, "G")]


def si(x: float, unit: str, digits: int = 4) -> str:
    if x == 0 or not math.isfinite(x):
        return f"0 {unit}" if x == 0 else f"{x} {unit}"
    mag = abs(x)
    scale, prefix = _PREFIX[0]
    for s, p in _PREFIX:
        if mag >= s * 0.9999:
            scale, prefix = s, p
    return f"{x / scale:.{digits}g} {prefix}{unit}"


def nice_ticks(lo: float, hi: float, target: int = 6) -> np.ndarray:
    if hi <= lo:
        hi = lo + 1e-12
    raw = (hi - lo) / target
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    first = math.ceil(lo / step) * step
    return np.arange(first, hi + step * 1e-6, step)


def _font(size: int) -> ImageFont.ImageFont:
    return ImageFont.load_default(size=size)


def minmax_columns(v: np.ndarray, columns: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Per pixel column: (min, max, last sample). Keeps every extreme."""
    edges = np.linspace(0, len(v), columns + 1).astype(np.int64)
    starts = edges[:-1]
    nonempty = edges[1:] > starts
    starts = starts[nonempty]
    lo = np.minimum.reduceat(v, starts)
    hi = np.maximum.reduceat(v, starts)
    last = v[edges[1:][nonempty] - 1]
    out_lo = np.full(columns, np.nan)
    out_hi = np.full(columns, np.nan)
    out_last = np.full(columns, np.nan)
    out_lo[nonempty], out_hi[nonempty], out_last[nonempty] = lo, hi, last
    return out_lo, out_hi, out_last


def render(
    cap: Capture,
    channels: list[str] | None = None,
    t_start: float | None = None,
    t_end: float | None = None,
    width: int = 1200,
    panel_height: int = 200,
) -> tuple[bytes, dict]:
    """Return (PNG bytes, info about what was drawn)."""
    chans = channels or list(cap.channels)
    missing = [c for c in chans if c not in cap.channels]
    if missing:
        raise ValueError(f"capture has no {', '.join(missing)}; it has {', '.join(cap.channels)}")
    width = int(min(max(width, 400), 3000))
    panel_height = int(min(max(panel_height, 80), 800))
    i0, i1 = cap.index_range(t_start, t_end)
    n = i1 - i0
    ta, tb = cap.t0 + i0 * cap.dt, cap.t0 + (i1 - 1) * cap.dt

    plot_w = width - LEFT - RIGHT
    height = TOP + len(chans) * (panel_height + HEADER) + (len(chans) - 1) * GAP + BOTTOM
    img = Image.new("RGB", (width, height), SURFACE)
    d = ImageDraw.Draw(img)
    f_tick, f_label, f_title = _font(12), _font(13), _font(14)

    def x_of(t):
        return LEFT + (np.asarray(t) - ta) / (tb - ta) * (plot_w - 1)

    t_ticks = nice_ticks(ta, tb)
    title = f"{cap.path.name}   {si(ta, 's')} to {si(tb, 's')}   ({n:,} samples)"
    d.text((LEFT, 12), title, fill=INK, font=f_title)

    samples_per_col = n / plot_w
    for k, ch in enumerate(chans):
        rec = cap.channels[ch]
        v = rec.volts[i0:i1]
        y0 = TOP + k * (panel_height + HEADER + GAP) + HEADER
        y1 = y0 + panel_height - 1
        vmin, vmax = float(v.min()), float(v.max())
        pad = max((vmax - vmin) * 0.08, rec.volts_per_code * 2)
        lo, hi = vmin - pad, vmax + pad

        def y_of(val, lo=lo, hi=hi, y0=y0, y1=y1):
            return y1 - (np.asarray(val) - lo) / (hi - lo) * (y1 - y0)

        # Grid and axes (recessive).
        for tv in t_ticks:
            x = float(x_of(tv))
            d.line([(x, y0), (x, y1)], fill=GRID)
        for vv in nice_ticks(lo, hi, 4):
            y = float(y_of(vv))
            d.line([(LEFT, y), (LEFT + plot_w - 1, y)], fill=GRID)
            label = si(vv, "V", 3)
            tw = d.textlength(label, font=f_tick)
            d.text((LEFT - 8 - tw, y - 7), label, fill=INK_2, font=f_tick)
        d.rectangle([LEFT, y0, LEFT + plot_w - 1, y1], outline=AXIS)

        color = CHANNEL_COLOR.get(ch, INK)
        if samples_per_col <= 1:
            xs = x_of(cap.t0 + np.arange(i0, i1) * cap.dt)
            pts = list(zip(xs.tolist(), y_of(v).tolist()))
            d.line(pts, fill=color, width=2)
            if samples_per_col < 0.2:
                for x, y in pts:
                    d.ellipse([x - 2, y - 2, x + 2, y + 2], fill=color)
        else:
            cmin, cmax, clast = minmax_columns(v, plot_w)
            prev = np.concatenate([[np.nan], clast[:-1]])
            span_lo = np.fmin(cmin, prev)  # join each column to the previous one
            span_hi = np.fmax(cmax, prev)
            ylo, yhi = y_of(span_lo), y_of(span_hi)
            for x in range(plot_w):
                if np.isfinite(ylo[x]):
                    d.line([(LEFT + x, float(yhi[x])), (LEFT + x, float(ylo[x]))], fill=color, width=1)

        # Channel name in ink, with a color key beside it.
        label = f"{ch}   {si(rec.vdiv, 'V')}/div   min {si(vmin, 'V')}   max {si(vmax, 'V')}"
        d.rectangle([LEFT, y0 - HEADER + 4, LEFT + 12, y0 - HEADER + 16], fill=color)
        d.text((LEFT + 18, y0 - HEADER + 2), label, fill=INK, font=f_label)

    # Shared time axis.
    yb = TOP + len(chans) * (panel_height + HEADER) + (len(chans) - 1) * GAP
    for tv in t_ticks:
        x = float(x_of(tv))
        label = si(tv, "s", 4)
        tw = d.textlength(label, font=f_tick)
        d.text((x - tw / 2, yb + 9), label, fill=INK_2, font=f_tick)
    if 0 >= ta and 0 <= tb:
        x = float(x_of(0.0))
        d.polygon([(x, yb + 1), (x - 5, yb + 7), (x + 5, yb + 7)], fill=INK_2)  # trigger mark
    foot = (
        f"time from trigger (marked on the axis) · min/max per pixel column ({samples_per_col:.3g} samples/column)"
        if samples_per_col > 1
        else "time from trigger (marked on the axis) · every sample drawn"
    )
    d.text((LEFT, yb + 28), foot, fill=INK_2, font=f_tick)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    info = {
        "t_start_s": ta,
        "t_end_s": tb,
        "samples": int(n),
        "samples_per_pixel": round(samples_per_col, 3),
        "channels": chans,
        "size_px": [width, height],
    }
    return buf.getvalue(), info
