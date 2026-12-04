"""Saved scope setups: the core settings as a JSON file (Phase 6 item 4).

A setup is the state that the tools can set and check: each channel (on/off,
probe, V/div, offset, coupling, 20 MHz limit), the time base, the acquisition
(mode, average count, memory depth) and the trigger (mode, type, source,
condition, level(s), slope, coupling). It is read with ordinary queries and
put back with the same verified writes the other tools use.

Not ``PNSU``: on firmware 6.1.37R17 sending a ``PNSU`` block back to the scope
set 130 of 1368 settings to zero or their minimum (2026-12-03). So the
scope's own panel file is never written back, and front-panel-only settings
(display, cursors, measurements, math, decode) are not part of a setup.

This module is pure: file format, names and differences. Reading and writing
the scope is in ``server.py``.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime
from pathlib import Path

FORMAT = "siglent-mcp setup v1"
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
UNDO_PREFIX = "undo-"

# Numbers come back with 3 significant figures (5.00E-01), so a value saved
# from a reply and read again matches within this.
REL_TOL = 0.006


def check_name(name: str) -> str:
    name = name.strip()
    if name.endswith(".json"):
        name = name[:-5]
    if not _NAME.match(name):
        raise ValueError("setup name: 1-64 letters, digits, '.', '_' or '-', starting with a letter or digit")
    return name


def setup_path(folder: Path, name: str) -> Path:
    return folder / f"{check_name(name)}.json"


def save(folder: Path, name: str, setup: dict, overwrite: bool = False) -> Path:
    p = setup_path(folder, name)
    if p.exists() and not overwrite:
        raise ValueError(f"setup {p.stem!r} exists; pass overwrite=true to replace it")
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(setup, indent=2) + "\n")
    tmp.replace(p)
    return p


def load(folder: Path, name_or_path: str) -> tuple[Path, dict]:
    p = Path(name_or_path).expanduser()
    if not (p.suffix == ".json" and p.exists()):
        p = setup_path(folder, name_or_path)
    if not p.exists():
        have = ", ".join(x["name"] for x in listing(folder)) or "none"
        raise FileNotFoundError(f"no setup {name_or_path!r} in {folder} (saved: {have})")
    data = json.loads(p.read_text())
    if data.get("format") != FORMAT:
        raise ValueError(f"{p} is not a {FORMAT} file")
    return p, data


def listing(folder: Path) -> list[dict]:
    out = []
    for p in sorted(folder.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            d = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if d.get("format") != FORMAT:
            continue
        out.append({"name": p.stem, "saved": d.get("saved"), "note": d.get("note"), "path": str(p.resolve())})
    return out


def undo_name(folder: Path, when: datetime) -> str:
    """``undo-<time>``, with ``-2``, ``-3`` … if that name is taken."""
    base = f"{UNDO_PREFIX}{when.strftime('%Y%m%d-%H%M%S')}"
    name, i = base, 1
    while (folder / f"{name}.json").exists():
        i += 1
        name = f"{base}-{i}"
    return name


# --- differences ------------------------------------------------------------------


def flatten(setup: dict) -> dict[str, object]:
    """``{"channels.C1.volts_per_div": 0.5, ...}`` from the settings part."""
    out: dict[str, object] = {}

    def walk(prefix: str, x) -> None:
        if isinstance(x, dict):
            for k, v in x.items():
                walk(f"{prefix}.{k}" if prefix else k, v)
        else:
            out[prefix] = x

    for part in ("channels", "timebase", "acquisition", "trigger"):
        if part in setup:
            walk(part, setup[part])
    return out


def same(a, b) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isclose(a, b, rel_tol=REL_TOL, abs_tol=1e-12)
    if isinstance(a, str) and isinstance(b, str):
        return a.strip().upper() == b.strip().upper()
    return a == b


def differences(now: dict, saved: dict) -> list[dict]:
    """Settings whose value in ``now`` differs from ``saved``, in setup order.

    A key only in ``saved`` counts as a difference (``now`` is ``None``); a
    key only in ``now`` doesn't: it is a setting the saved setup doesn't fix
    (the condition time of a trigger type that has none, say).
    """
    a, b = flatten(now), flatten(saved)
    return [{"setting": k, "now": a.get(k), "saved": v} for k, v in b.items() if not same(a.get(k), v)]
