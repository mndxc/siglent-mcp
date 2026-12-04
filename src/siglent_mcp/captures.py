"""Saved captures: one NPZ file per capture, holding every channel's full record.

The file keeps the raw int8 codes (lossless, 1 byte per point) and the
scaling, not volts, so a 1.4 Mpt channel costs ~1.4 MB before compression.
Load it with :func:`load_capture`, or by hand with numpy:

    z = np.load(path)
    v = z["C1_codes"] * (z["C1_vdiv"] / 25) - z["C1_ofst"]      # volts
    t = z["t0"] + np.arange(len(v)) * z["dt"]                    # s, trigger at 0
    meta = json.loads(str(z["meta"]))
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import numpy as np

from .driver import CODES_PER_DIV, Waveform, codes_to_volts

FORMAT = "siglent-mcp capture v1"


@dataclass
class ChannelRecord:
    codes: np.ndarray
    vdiv: float
    ofst: float

    @property
    def volts(self) -> np.ndarray:
        return codes_to_volts(self.codes, self.vdiv, self.ofst)

    @property
    def volts_per_code(self) -> float:
        return self.vdiv / CODES_PER_DIV


@dataclass
class Capture:
    path: Path
    t0: float
    dt: float
    channels: dict[str, ChannelRecord]
    meta: dict = field(default_factory=dict)

    @property
    def n(self) -> int:
        return len(next(iter(self.channels.values())).codes) if self.channels else 0

    def time(self, start: int = 0, stop: int | None = None) -> np.ndarray:
        stop = self.n if stop is None else stop
        return self.t0 + np.arange(start, stop, dtype=np.float64) * self.dt

    def index_range(self, t_start: float | None, t_end: float | None) -> tuple[int, int]:
        """Sample indices [start, stop) covering the time window (clipped)."""
        # The 1e-6-sample slack absorbs float error (14e-6 / 1e-9 = 14000.000000000002).
        start = 0 if t_start is None else int(np.ceil((t_start - self.t0) / self.dt - 1e-6))
        stop = self.n if t_end is None else int(np.floor((t_end - self.t0) / self.dt + 1e-6)) + 1
        start, stop = max(0, start), min(self.n, stop)
        if stop - start < 2:
            raise ValueError(
                f"time window holds fewer than 2 samples; the record spans "
                f"{self.t0:.6g} s to {self.t0 + (self.n - 1) * self.dt:.6g} s"
            )
        return start, stop


def capture_filename(label: str | None, channels: list[str], when: datetime) -> str:
    stamp = when.strftime("%Y%m%d-%H%M%S")
    parts = [stamp]
    if label:
        clean = re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip("-.")[:60]
        if clean:
            parts.append(clean)
    parts.append("".join(channels))
    return "_".join(parts) + ".npz"


def save_capture(path: Path, waveforms: list[Waveform], meta: dict) -> Path:
    """Write all channels of one acquisition. They must share the time base."""
    if not waveforms:
        raise ValueError("no waveforms to save")
    first = waveforms[0]
    for wf in waveforms[1:]:
        if wf.n != first.n or any(wf.settings[k] != first.settings[k] for k in ("tdiv", "sara", "trdl")):
            raise ValueError("channels in one capture must share the time base and length")
    arrays: dict[str, np.ndarray] = {
        "format": np.array(FORMAT),
        "t0": np.float64(first.t[0]) if first.n else np.float64(0.0),
        "dt": np.float64(1.0 / first.settings["sara"]),
        "meta": np.array(json.dumps(meta)),
    }
    for wf in waveforms:
        arrays[f"{wf.channel}_codes"] = wf.codes
        arrays[f"{wf.channel}_vdiv"] = np.float64(wf.settings["vdiv"])
        arrays[f"{wf.channel}_ofst"] = np.float64(wf.settings["ofst"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    with open(tmp, "wb") as f:
        np.savez_compressed(f, **arrays)
    tmp.replace(path)
    return path


def load_capture(path: str | Path) -> Capture:
    path = Path(path)
    with np.load(path, allow_pickle=False) as z:
        if "format" not in z or str(z["format"]) != FORMAT:
            raise ValueError(f"{path} is not a siglent-mcp capture")
        channels = {}
        for key in z.files:
            if key.endswith("_codes"):
                ch = key[: -len("_codes")]
                channels[ch] = ChannelRecord(
                    codes=z[key], vdiv=float(z[f"{ch}_vdiv"]), ofst=float(z[f"{ch}_ofst"])
                )
        return Capture(
            path=path,
            t0=float(z["t0"]),
            dt=float(z["dt"]),
            channels=dict(sorted(channels.items())),
            meta=json.loads(str(z["meta"])),
        )
