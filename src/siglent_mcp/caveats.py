"""Warnings every tool result can carry, as one list of plain sentences
(Phase 6 item 5; the idea comes from masahiro's ``caveats[]``).

The server's tool wrapper puts them under ``warnings``, together with any
write that didn't read back as requested. Each check here returns a
sentence or None.
"""

from __future__ import annotations

import os

# Fewer samples per period than this and the timing numbers get coarse.
MIN_SAMPLES_PER_PERIOD = 10


def expected_probe() -> float | None:
    """The probe setting the bench normally uses: ``SIGLENT_PROBE_ATTN``
    (default 10, the PP510 at ×10; ``any`` turns the check off)."""
    v = os.environ.get("SIGLENT_PROBE_ATTN", "10").strip().lower()
    if v in ("", "any", "off", "none"):
        return None
    return float(v)


def probe(ch: str, attn: float | None) -> str | None:
    """The channel's probe setting isn't the usual one. The scope can't see
    the probe's ×1/×10 switch, so a wrong setting scales every volt by 10.
    The firmware update of 2026-12-03 reset C1 to ×1 without notice."""
    want = expected_probe()
    if want is None or attn is None or abs(attn - want) < 1e-9:
        return None
    return (
        f"{ch} probe setting is ×{attn:g}, not the usual ×{want:g}: volts are right only if the probe's "
        f"switch is at ×{attn:g}. Check it, or set it with configure_channel(probe_attenuation=…)."
    )


def sampling(ch: str, freq_hz: float | None, sample_rate: float | None) -> str | None:
    """Too few samples per period: timing is coarse, and a signal faster
    than half the sample rate shows up at a false, lower frequency."""
    if not freq_hz or not sample_rate or freq_hz <= 0 or sample_rate <= 0:
        return None
    spp = sample_rate / freq_hz
    if spp >= MIN_SAMPLES_PER_PERIOD:
        return None
    msg = f"{ch}: only {spp:.3g} samples per period ({freq_hz:.4g} Hz at {sample_rate:.4g} Sa/s)"
    if spp < 2.5:
        return msg + ": the signal may be aliased (its real frequency can be higher). Use a faster time base."
    return msg + ": edge times and widths are coarse. Use a faster time base or a deeper memory."


def clipped(ch: str, fraction: float) -> str | None:
    if fraction <= 0:
        return None
    return (
        f"{ch}: {100 * fraction:.3g} % of samples are off-screen (beyond ±4 div) and may be clipped. "
        "Increase V/div or adjust the offset."
    )


def write_issue(w: dict) -> str:
    """A write that didn't read back as requested, as a sentence."""
    text = f"{w['command']}: {w['status']}"
    if w.get("readback") is not None:
        text += f", the scope reads back {w['readback']}"
    if w.get("note"):
        text += f" ({w['note']})"
    return text
