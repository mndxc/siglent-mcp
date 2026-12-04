"""Numbers from a saved record. Nothing here returns waveform arrays to the model.

Edges use a Schmitt trigger (thresholds at mid ± hysteresis) so noise on a
slow edge counts once, then each edge is timed at its interpolated
mid-level crossing.
"""

from __future__ import annotations

import numpy as np

# A record whose top−base spread is under this many ADC codes is treated as DC.
MIN_EDGE_CODES = 8
# Longest list of edge or glitch times returned.
LIST_LIMIT = 10


def _r(x: float, digits: int = 6) -> float | None:
    """Round to significant digits for compact JSON; None for nan/inf."""
    if x is None or not np.isfinite(x):
        return None
    if x == 0:
        return 0.0
    return float(f"{x:.{digits}g}")


def dc_stats(v: np.ndarray) -> dict:
    return {
        "min_v": _r(v.min()),
        "max_v": _r(v.max()),
        "pkpk_v": _r(v.max() - v.min()),
        "mean_v": _r(v.mean()),
        "rms_v": _r(np.sqrt(np.mean(v * v))),
        "std_v": _r(v.std()),
    }


def levels(v: np.ndarray) -> tuple[float, float]:
    """(base, top): medians of the samples below and above the 1–99 % midpoint."""
    lo, hi = np.percentile(v, [1, 99])
    mid = (lo + hi) / 2
    below, above = v[v < mid], v[v >= mid]
    if len(below) == 0 or len(above) == 0:
        return float(lo), float(hi)
    return float(np.median(below)), float(np.median(above))


def _schmitt_states(v: np.ndarray, lo_th: float, hi_th: float) -> np.ndarray | None:
    state = np.full(len(v), -1, dtype=np.int8)
    state[v >= hi_th] = 1
    state[v <= lo_th] = 0
    known = state >= 0
    if not known.any():
        return None
    idx = np.where(known, np.arange(len(v)), 0)
    np.maximum.accumulate(idx, out=idx)
    filled = state[idx]
    first = int(np.argmax(known))
    filled[:first] = state[first]
    return filled


def _cross_times(v: np.ndarray, level: float, k: np.ndarray, rising: bool) -> np.ndarray:
    """For each Schmitt edge index k, the fractional index of the last
    ``level`` crossing (in the edge's direction) before k. NaN if none."""
    if rising:
        c = np.flatnonzero((v[:-1] < level) & (v[1:] >= level))
    else:
        c = np.flatnonzero((v[:-1] > level) & (v[1:] <= level))
    out = np.full(len(k), np.nan)
    if len(c) == 0 or len(k) == 0:
        return out
    pos = np.searchsorted(c, k - 1, side="right") - 1
    ok = pos >= 0
    ci = c[pos[ok]]
    v0, v1 = v[ci].astype(np.float64), v[ci + 1].astype(np.float64)
    out[ok] = ci + (level - v0) / (v1 - v0)
    return out


def _next_cross(v: np.ndarray, level: float, k: np.ndarray, rising: bool) -> np.ndarray:
    """Fractional index of the first ``level`` crossing at or after each k."""
    if rising:
        c = np.flatnonzero((v[:-1] < level) & (v[1:] >= level))
    else:
        c = np.flatnonzero((v[:-1] > level) & (v[1:] <= level))
    out = np.full(len(k), np.nan)
    if len(c) == 0 or len(k) == 0:
        return out
    pos = np.searchsorted(c, np.floor(k).astype(np.int64), side="left")
    ok = pos < len(c)
    ci = c[pos[ok]]
    v0, v1 = v[ci].astype(np.float64), v[ci + 1].astype(np.float64)
    out[ok] = ci + (level - v0) / (v1 - v0)
    return out


def edges(v: np.ndarray, base: float, top: float, hysteresis: float = 0.1) -> dict:
    """Rising/falling edge positions (fractional sample indices) at mid level."""
    ampl = top - base
    mid = (base + top) / 2
    h = hysteresis * ampl
    states = _schmitt_states(v, mid - h, mid + h)
    empty = np.array([], dtype=np.float64)
    if states is None:
        return {"rising": empty, "falling": empty, "mid": mid}
    d = np.diff(states)
    rk = np.flatnonzero(d == 1) + 1
    fk = np.flatnonzero(d == -1) + 1
    r = _cross_times(v, mid, rk, rising=True)
    f = _cross_times(v, mid, fk, rising=False)
    return {"rising": r[np.isfinite(r)], "falling": f[np.isfinite(f)], "mid": mid}


def _stats(x: np.ndarray, scale: float = 1.0) -> dict | None:
    if len(x) == 0:
        return None
    x = x * scale
    return {"mean": _r(x.mean()), "std": _r(x.std()), "min": _r(x.min()), "max": _r(x.max()), "count": int(len(x))}


def _widths(starts: np.ndarray, ends: np.ndarray) -> np.ndarray:
    """For each start, the distance to the next end after it."""
    if len(starts) == 0 or len(ends) == 0:
        return np.array([])
    pos = np.searchsorted(ends, starts, side="right")
    ok = pos < len(ends)
    return ends[pos[ok]] - starts[ok]


def analyze_channel(
    v: np.ndarray,
    t0: float,
    dt: float,
    volts_per_code: float,
    hysteresis: float = 0.1,
    glitch_width: float | None = None,
) -> dict:
    """Everything useful about one channel's record, as numbers."""
    out: dict = {"samples": int(len(v)), "dc": dc_stats(v)}
    base, top = levels(v)
    ampl = top - base
    if ampl < MIN_EDGE_CODES * volts_per_code:
        out["kind"] = "dc"
        out["note"] = (
            f"no edges: top−base spread {ampl:.4g} V is under {MIN_EDGE_CODES} ADC codes "
            f"({MIN_EDGE_CODES * volts_per_code:.4g} V at this V/div)"
        )
        return out

    e = edges(v, base, top, hysteresis)
    r, f = e["rising"], e["falling"]
    out["kind"] = "edges"
    out["levels"] = {"base_v": _r(base), "top_v": _r(top), "amplitude_v": _r(ampl), "mid_v": _r(e["mid"])}
    out["edges"] = {
        "rising": int(len(r)),
        "falling": int(len(f)),
        "first_rising_s": [_r(t0 + x * dt, 9) for x in r[:LIST_LIMIT]],
        "first_falling_s": [_r(t0 + x * dt, 9) for x in f[:LIST_LIMIT]],
    }

    ref = r if len(r) >= 2 else f
    if len(ref) >= 2:
        periods = np.diff(ref) * dt
        out["period_s"] = _stats(periods)
        out["frequency_hz"] = _r(1.0 / periods.mean())
        # Period jitter: RMS spread of individual periods around their mean.
        out["period_jitter_rms_s"] = _r(periods.std())

    high = _widths(r, f) * dt
    low = _widths(f, r) * dt
    out["high_width_s"] = _stats(high)
    out["low_width_s"] = _stats(low)
    if len(high) and len(ref) >= 2:
        n = min(len(high), len(periods))
        out["duty_cycle_pct"] = _r(100 * np.mean(high[:n]) / np.mean(periods[:n]))

    # 10–90 % transition times.
    l10, l90 = base + 0.1 * ampl, base + 0.9 * ampl
    rise = (_next_cross(v, l90, r, True) - _cross_times(v, l10, np.ceil(r).astype(np.int64) + 1, True)) * dt
    fall = (_next_cross(v, l10, f, False) - _cross_times(v, l90, np.ceil(f).astype(np.int64) + 1, False)) * dt
    rise, fall = rise[np.isfinite(rise) & (rise > 0)], fall[np.isfinite(fall) & (fall > 0)]
    out["rise_time_10_90_s"] = _stats(rise)
    out["fall_time_90_10_s"] = _stats(fall)
    shortest = min([x.min() for x in (rise, fall) if len(x)], default=None)
    if shortest is not None and shortest < 3 * dt:
        out["rise_fall_note"] = (
            f"edges take under 3 samples ({dt:.3g} s each): transition times are "
            "limited by the sample rate, not the signal; use a faster time base"
        )

    out["overshoot_pct"] = _r(100 * (v.max() - top) / ampl)
    out["undershoot_pct"] = _r(100 * (base - v.min()) / ampl)

    widths = np.concatenate([high, low]) if len(high) or len(low) else np.array([])
    if glitch_width is not None:
        hs = _widths(r, f)
        ls = _widths(f, r)
        g_hi = r[: len(hs)][hs * dt < glitch_width]
        g_lo = f[: len(ls)][ls * dt < glitch_width]
        g = np.sort(np.concatenate([g_hi, g_lo]))
        out["glitches"] = {
            "narrower_than_s": glitch_width,
            "count": int(len(g)),
            "first_at_s": [_r(t0 + x * dt, 9) for x in g[:LIST_LIMIT]],
        }
    if len(widths):
        out["narrowest_pulse_s"] = _r(widths.min())
    return out


def rising_edge_times(v: np.ndarray, t0: float, dt: float, volts_per_code: float, hysteresis: float = 0.1) -> np.ndarray:
    base, top = levels(v)
    if top - base < MIN_EDGE_CODES * volts_per_code:
        return np.array([])
    return t0 + edges(v, base, top, hysteresis)["rising"] * dt


def channel_delay(ref_times: np.ndarray, other_times: np.ndarray) -> dict | None:
    """Delay from each reference edge to the next edge on the other channel.

    Pairs are kept only when the next edge comes before the reference's
    following edge, so a missing edge isn't matched a whole period late.
    """
    if len(ref_times) == 0 or len(other_times) == 0:
        return None
    pos = np.searchsorted(other_times, ref_times, side="left")
    ok = pos < len(other_times)
    d = other_times[pos[ok]] - ref_times[ok]
    if len(ref_times) >= 2:
        nxt = np.append(ref_times[1:], np.inf)[ok]
        keep = other_times[pos[ok]] < nxt
        d = d[keep]
    return _stats(d)


def summary(v: np.ndarray, t0: float, dt: float, volts_per_code: float, codes: np.ndarray) -> dict:
    """Short per-channel summary returned by ``capture``."""
    s = {"samples": int(len(v)), **dc_stats(v)}
    base, top = levels(v)
    if top - base >= MIN_EDGE_CODES * volts_per_code:
        e = edges(v, base, top)
        ref = e["rising"] if len(e["rising"]) >= 2 else e["falling"]
        if len(ref) >= 2:
            s["frequency_hz"] = _r(1.0 / (np.diff(ref).mean() * dt))
    off = offscreen_fraction(codes)
    if off:
        s["offscreen_pct"] = _r(100 * off, 4)
    return s


def offscreen_fraction(codes: np.ndarray) -> float:
    """Share of samples beyond the screen: it shows ±4 divisions = ±100 codes
    around the offset, and samples past that may be clipped."""
    if not len(codes):
        return 0.0
    return float(np.count_nonzero(np.abs(codes.astype(np.int16)) > 100)) / len(codes)


# --- watch conditions ---------------------------------------------------------

CONDITIONS = ("wrong_slope", "voltage_outside", "pulse_width", "frequency_outside")


def check_condition(v: np.ndarray, t0: float, dt: float, volts_per_code: float, cond: dict) -> str | None:
    """Does one record meet a watch condition? Returns the reason, or None.

    cond["type"] is one of :data:`CONDITIONS`:
    - ``wrong_slope``: the edge nearest t = 0 is not ``cond["slope"]``
      (``rising``/``falling``), or no edge lies within ``cond["window_s"]`` of 0.
    - ``voltage_outside``: a sample below ``min_v`` or above ``max_v``.
    - ``pulse_width``: a complete high or low pulse narrower than
      ``narrower_than_s`` or wider than ``wider_than_s``.
    - ``frequency_outside``: the mean frequency is below ``min_hz`` or above
      ``max_hz``. A record with fewer than 2 rising edges counts as below
      ``min_hz`` when even one period would not fit in it at ``min_hz``.
    Edges use the same Schmitt trigger as :func:`analyze_channel`.
    """
    kind = cond["type"]
    if len(v) < 2:
        return None
    if kind == "voltage_outside":
        lo, hi = cond.get("min_v"), cond.get("max_v")
        if lo is not None and v.min() < lo:
            i = int(np.argmin(v))
            return f"{_r(v[i], 4)} V at t = {_r(t0 + i * dt, 6)} s is below {lo} V"
        if hi is not None and v.max() > hi:
            i = int(np.argmax(v))
            return f"{_r(v[i], 4)} V at t = {_r(t0 + i * dt, 6)} s is above {hi} V"
        return None

    base, top = levels(v)
    has_edges = top - base >= MIN_EDGE_CODES * volts_per_code
    e = edges(v, base, top, cond.get("hysteresis", 0.1)) if has_edges else None

    if kind == "wrong_slope":
        window = cond["window_s"]
        if e is None:
            return f"no edges (flat record) within ±{window:g} s of t = 0"
        tr, tf = t0 + e["rising"] * dt, t0 + e["falling"] * dt
        best = None
        for name, ts in (("rising", tr), ("falling", tf)):
            if len(ts):
                j = int(np.argmin(np.abs(ts)))
                if best is None or abs(ts[j]) < abs(best[1]):
                    best = (name, float(ts[j]))
        if best is None or abs(best[1]) > window:
            return f"no edge within ±{window:g} s of t = 0"
        if best[0] != cond["slope"]:
            return f"{best[0]} edge at t = {_r(best[1], 4)} s is the one nearest t = 0 (expected {cond['slope']})"
        return None

    if kind == "pulse_width":
        if e is None:
            return None
        r, f = e["rising"], e["falling"]
        for name, w, starts in (("high", _widths(r, f) * dt, r), ("low", _widths(f, r) * dt, f)):
            if not len(w):
                continue
            narrow, wide = cond.get("narrower_than_s"), cond.get("wider_than_s")
            if narrow is not None and w.min() < narrow:
                i = int(np.argmin(w))
                return f"{name} pulse {_r(w[i], 4)} s wide at t = {_r(t0 + starts[i] * dt, 6)} s is narrower than {narrow:g} s"
            if wide is not None and w.max() > wide:
                i = int(np.argmax(w))
                return f"{name} pulse {_r(w[i], 4)} s wide at t = {_r(t0 + starts[i] * dt, 6)} s is wider than {wide:g} s"
        return None

    if kind == "frequency_outside":
        lo, hi = cond.get("min_hz"), cond.get("max_hz")
        r = e["rising"] if e is not None else np.array([])
        if len(r) < 2:
            span = (len(v) - 1) * dt
            if lo is not None and lo * span > 1:
                return f"fewer than 2 rising edges in {span:g} s, so the frequency is below {lo:g} Hz"
            return None
        f_hz = 1.0 / (np.diff(r).mean() * dt)
        if lo is not None and f_hz < lo:
            return f"frequency {_r(f_hz, 6)} Hz is below {lo:g} Hz"
        if hi is not None and f_hz > hi:
            return f"frequency {_r(f_hz, 6)} Hz is above {hi:g} Hz"
        return None

    raise ValueError(f"unknown condition {kind!r}; choose from {', '.join(CONDITIONS)}")
