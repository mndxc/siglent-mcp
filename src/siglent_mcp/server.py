"""MCP server exposing the scope to Claude.

Phase 3 of the plan. Rule: waveform data never goes into the model's context.
``capture`` writes full records to files; ``analyze`` returns numbers;
``plot`` returns a min/max-reduced PNG.

Settings (environment):
- ``SIGLENT_HOST``: scope address. Optional; otherwise the local /24 is scanned.
- ``SIGLENT_TIER``: ``read``, ``config`` (default) or ``full``.
- ``SIGLENT_DATA_DIR``: where captures go. Default ``./scope-captures`` in the
  server's working directory (the Claude Code project, when registered with
  ``uv run --project``; ``--directory`` would change the working directory).
- ``SIGLENT_AUDIT_LOG``: audit log file. Default ``~/.local/state/siglent-mcp/audit.log``.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.types import Image
from mcp_types import ToolAnnotations

from . import analysis, caveats, driver, setups, watch
from .captures import capture_filename, load_capture, save_capture
from .driver import Scope, ScopeError, UnsafeCommand, check_query, parse_number
from .plot import render

log = logging.getLogger("siglent_mcp")

TIERS = ("read", "config", "full")
CHANNELS = ("C1", "C2", "C3", "C4")

# TDIV takes these tokens (guide p. 175); the datasheet range is 1 ns – 100 s/div.
_TDIV_TOKENS = [
    (m * scale, f"{m}{unit}")
    for unit, scale in (("NS", 1e-9), ("US", 1e-6), ("MS", 1e-3), ("S", 1.0))
    for m in (1, 2, 5, 10, 20, 50, 100, 200, 500)
    if not (unit == "S" and m > 100)
]

# PAVA? parameters (guide p. 101) and their units.
MEASURE_UNITS = {
    "PKPK": "V", "MAX": "V", "MIN": "V", "AMPL": "V", "TOP": "V", "BASE": "V",
    "CMEAN": "V", "MEAN": "V", "STDEV": "V", "VSTD": "V", "RMS": "V", "CRMS": "V",
    "OVSN": "%", "FPRE": "%", "OVSP": "%", "RPRE": "%", "LEVELX": "V",
    "PER": "s", "FREQ": "Hz", "PWID": "s", "NWID": "s", "RISE": "s", "FALL": "s",
    "WID": "s", "DUTY": "%", "NDUTY": "%",
}
DEFAULT_MEASUREMENTS = ["PKPK", "MAX", "MIN", "MEAN", "RMS", "FREQ", "PER", "DUTY", "RISE", "FALL"]


def _tier() -> str:
    t = os.environ.get("SIGLENT_TIER", "config").strip().lower()
    if t not in TIERS:
        raise SystemExit(f"SIGLENT_TIER must be one of {', '.join(TIERS)}, not {t!r}")
    return t


def data_dir() -> Path:
    d = os.environ.get("SIGLENT_DATA_DIR")
    return Path(d).expanduser() if d else Path.cwd() / "scope-captures"


def _setup_audit_log() -> Path:
    path = Path(os.environ.get("SIGLENT_AUDIT_LOG") or "~/.local/state/siglent-mcp/audit.log").expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(driver.AUDIT_LOGGER)
    if not any(isinstance(h, logging.FileHandler) and Path(h.baseFilename) == path for h in logger.handlers):
        h = logging.FileHandler(path)
        h.setFormatter(logging.Formatter("%(asctime)s pid=%(process)d %(message)s"))
        logger.addHandler(h)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return path


# --- scope state ------------------------------------------------------------


class ScopeState:
    """The one connection, found by SIGLENT_HOST or discovery."""

    def __init__(self) -> None:
        self.scope: Scope | None = None
        self.idn: str | None = None
        self.discovered = False
        # True after single_capture triggered, until a setting changes:
        # the stopped frame on screen is then known to be fresh.
        self.fresh_single = False
        self.lock = threading.RLock()
        self.watches: dict[str, watch.WatchJob] = {}

    def active_watch(self) -> watch.WatchJob | None:
        return next((j for j in self.watches.values() if j.running), None)

    def get(self) -> Scope:
        with self.lock:
            if self.scope is None:
                host = os.environ.get("SIGLENT_HOST")
                port = driver.PORT
                self.discovered = not host
                if not host:
                    # A scope another process holds can't be scanned (it sends
                    # a second client nothing), but its lock says where it is.
                    held = [h for h in driver.lock_holders() if h.get("host") and h.get("pid") != os.getpid()]
                    if held:
                        host, port = held[0]["host"], int(held[0].get("port", driver.PORT))
                if not host:
                    silent: list[str] = []
                    found = driver.discover(silent=silent)
                    if not found:
                        msg = (
                            "no Siglent scope answered on port 5025 on the local /24 subnet. "
                            "Check that it is powered, on the LAN with DHCP, or set SIGLENT_HOST."
                        )
                        if silent:
                            msg += (
                                f" Port 5025 is open on {', '.join(silent)} but nothing answers *IDN?: "
                                "a scope held by another client looks like that (it serves one at a "
                                "time). Close the other program, or power-cycle the scope if none."
                            )
                        raise ScopeError(msg)
                    host, self.idn = found
                self.scope = Scope(host, port=port, timeout=15.0, idle_timeout=30.0)
            return self.scope

    def run(self, fn):
        """Run fn(scope); if a discovered scope can't be reached, rediscover once.

        Refused while a watch runs: it owns the scope until it ends.
        """
        job = self.active_watch()
        if job is not None:
            raise ScopeError(
                f"watch {job.id} is running and has the scope ({job.frames} frames so far). "
                "Use watch_status, or watch_stop to end it first."
            )
        scope = self.get()
        try:
            return fn(scope)
        except ScopeError as e:
            if self.discovered and "cannot connect" in str(e):
                with self.lock:
                    self.scope = None
                return fn(self.get())
            raise

    def reset(self) -> None:
        with self.lock:
            if self.scope:
                self.scope.close()
            self.scope = None


STATE = ScopeState()
TIER = _tier()
mcp = MCPServer(
    "siglent",
    instructions=(
        "Controls a Siglent SDS1104X-E oscilloscope on the LAN. Waveform data never comes back "
        "inline: `capture` saves full records to NPZ files and returns a summary and path; use "
        "`analyze` for numbers and `plot` for a picture of a saved capture, and `screenshot` to "
        "see the scope's own screen. Times are seconds from the trigger (t = 0). Volts are at the "
        "probe tip, using the channel's probe setting (ATTN): check it matches the probe (×1/×10)."
    ),
)


def _tool(tier: str, read_only: bool, **kw):
    """Register a tool if the tier allows it; turn expected failures into ToolError."""

    def deco(fn):
        @functools.wraps(fn)
        def wrapped(*a, **k):
            with driver.record_writes() as writes:
                try:
                    result = fn(*a, **k)
                except (ScopeError, UnsafeCommand, ValueError, FileNotFoundError) as e:
                    raise ToolError(_with_write_issues(str(e), writes)) from e
            issues = _write_issues(writes)
            if isinstance(result, dict):
                if issues:
                    result["write_check"] = issues
                _add_warnings(result, [caveats.write_issue(w) for w in issues])
            return result

        if TIERS.index(TIER) >= TIERS.index(tier):
            mcp.add_tool(
                wrapped,
                annotations=ToolAnnotations(read_only_hint=read_only, destructive_hint=False, open_world_hint=False),
                **kw,
            )
        return fn

    return deco


def _write_issues(writes: list[driver.WriteResult]) -> list[dict]:
    """Every command of a tool call that didn't read back as requested.

    The driver checks each write (``*OPC?``, then a read-back), so this
    covers every tool, including the commands a tool sends on its own.
    """
    return [w.to_dict() for w in writes if w.status in ("changed", "unverified")]


def _add_warnings(result: dict, more: list[str | None]) -> None:
    """Add sentences to ``result["warnings"]``: the one list of things to
    check that every tool result can carry (None and repeats are dropped)."""
    have = list(result.get("warnings") or [])
    for w in more:
        if w and w not in have:
            have.append(w)
    if have:
        result["warnings"] = have
    else:
        result.pop("warnings", None)


def _with_write_issues(message: str, writes: list[driver.WriteResult]) -> str:
    issues = _write_issues(writes)
    return f"{message} (write check: {json.dumps(issues)})" if issues else message


def _ch(channel: int | str) -> str:
    return driver._channel_name(channel)


def _run_state(s: Scope) -> tuple[str, str]:
    """(TRMD?, SAST?). SAST? is not asked when TRMD? reads STOP: measured on
    R17, a scope disarmed by a second TRMD SINGLE never answers SAST? until it
    is set running again."""
    mode = s.query("TRMD?")
    return mode, ("Stop" if mode == "STOP" else s.query("SAST?"))


def _settings_changed() -> None:
    STATE.fresh_single = False


def _num_or_none(text: str) -> float | None:
    try:
        return parse_number(text)
    except ScopeError:
        return None


# --- read tier --------------------------------------------------------------


@_tool("read", True)
def identify() -> dict:
    """Identify the scope and report its full current setup: acquisition status,
    time base, trigger and every channel (on/off, V/div, offset, coupling, probe
    attenuation, 20 MHz bandwidth limit). Call this first to see the state."""

    def run(s: Scope) -> dict:
        idn = s.idn()
        STATE.idn = idn
        bwl = s.query("BWL?").split(",")
        bwl_map = dict(zip(bwl[0::2], bwl[1::2]))
        out = {
            "idn": idn,
            "host": s.host,
            "tier": TIER,
            "data_dir": str(data_dir().resolve()),
            **dict(zip(("trigger_mode", "status"), _run_state(s))),
            "timebase": {
                "time_per_div_s": s.query_number("TDIV?"),
                "trigger_delay_s": s.query_number("TRDL?"),
            },
        }
        out["trigger"] = _trigger_state(s)
        chans = {}
        for ch in CHANNELS:
            on = s.query(f"{ch}:TRA?") == "ON"
            info: dict = {"on": on}
            if on:
                info.update(
                    volts_per_div=s.query_number(f"{ch}:VDIV?"),
                    offset_v=s.query_number(f"{ch}:OFST?"),
                    coupling=s.query(f"{ch}:CPL?"),
                    probe_attenuation=s.query_number(f"{ch}:ATTN?"),
                    bandwidth_limit_20mhz=bwl_map.get(ch) == "ON",
                )
            chans[ch] = info
        out["channels"] = chans
        out["acquisition"] = _acquisition(s, [c for c in CHANNELS if chans[c]["on"]])
        _add_warnings(out, [caveats.probe(c, i.get("probe_attenuation")) for c, i in chans.items() if i["on"]])
        return out

    return STATE.run(run)


@_tool("read", True)
def measure(channel: int, parameters: list[str] | None = None, statistics: bool = False, settle_s: float = 1.0) -> dict:
    """The scope's own automatic measurements on a channel (1–4).

    parameters: any of PKPK MAX MIN AMPL TOP BASE CMEAN MEAN STDEV VSTD RMS CRMS
    OVSN FPRE OVSP RPRE LEVELX PER FREQ PWID NWID RISE FALL WID DUTY NDUTY
    (default: PKPK MAX MIN MEAN RMS FREQ PER DUTY RISE FALL). A value of null
    means the scope could not measure it (shown as **** on screen).

    statistics=true (config tier; at most 5 parameters) installs them as the
    scope's custom measurements, turns statistics on, waits settle_s seconds,
    and returns current/mean/min/max/std-dev/count for each. This replaces the
    measurements shown on the scope's screen."""
    ch = _ch(channel)
    params = [p.strip().upper() for p in (parameters or DEFAULT_MEASUREMENTS)]
    bad = [p for p in params if p not in MEASURE_UNITS]
    if bad:
        raise ValueError(f"unknown measurement(s) {bad}; choose from {sorted(MEASURE_UNITS)}")

    if statistics:
        if TIERS.index(TIER) < TIERS.index("config"):
            raise ValueError("statistics=true changes the scope's measurement setup; it needs the config tier")
        if len(params) > 5:
            raise ValueError("statistics works on at most 5 parameters (the scope's 5 custom slots)")
        return STATE.run(lambda s: _measure_stats(s, ch, params, max(0.0, min(settle_s, 60.0))))

    def run(s: Scope) -> dict:
        if s.query(f"{ch}:TRA?") != "ON":
            raise ValueError(f"{ch} is off")
        out = {}
        for p in params:
            reply = s.query(f"{ch}:PAVA? {p}")
            val = reply.split(",", 1)[1] if "," in reply else reply
            out[p] = {"value": _num_or_none(val), "unit": MEASURE_UNITS[p]}
        res = {"channel": ch, "measurements": out}
        freq = out.get("FREQ", {}).get("value")
        if freq is None and out.get("PER", {}).get("value"):
            freq = 1 / out["PER"]["value"]
        _add_warnings(res, [
            caveats.probe(ch, _num_or_none(s.query(f"{ch}:ATTN?"))),
            caveats.sampling(ch, freq, _num_or_none(s.query("SARA?"))) if freq else None,
        ])
        return res

    return STATE.run(run)


def _measure_stats(s: Scope, ch: str, params: list[str], settle: float) -> dict:
    if s.query(f"{ch}:TRA?") != "ON":
        raise ValueError(f"{ch} is off")
    # Measured on firmware 8.3.6.1.37R8: PACU appends to the scope's list of
    # 5 custom measurements and skips one already there, so slot numbers
    # can't be predicted. Read all five slots and match by source and name.
    for p in params:
        s.write(f"PACU {p},{ch}")
    s.write("PASTAT ON")
    time.sleep(settle)
    found = {}
    for i in range(1, 6):
        reply = s.query(f"PAVA? STAT{i}")
        m = re.match(r"\s*(?:PAVA\s+)?STAT\d\s+(\S+)\s+([A-Z]+):", reply)
        if m and m.group(1) == ch and m.group(2) in params:
            found[m.group(2)] = _parse_stat(reply, MEASURE_UNITS[m.group(2)])
    out = {p: found.get(p, {"error": "not among the scope's 5 custom measurements"}) for p in params}
    res = {"channel": ch, "statistics": out, "settle_s": settle}
    _add_warnings(res, [f"{ch} {p}: {st['std_dev_note']}" for p, st in out.items() if st.get("std_dev_note")]
                  + [caveats.probe(ch, _num_or_none(s.query(f"{ch}:ATTN?")))])
    return res


def _parse_stat(reply: str, unit: str) -> dict:
    """Parse '... cur,<v>,mean,<v>,min,<v>,max,<v>,std-dev,<v>,count,<v>'."""
    m = re.search(r"cur,.*", reply, flags=re.IGNORECASE)
    if not m:
        return {"raw": reply}
    parts = m.group(0).split(",")
    stats: dict = {}
    for k, v in zip(parts[0::2], parts[1::2]):
        stats[k.strip().lower().replace("-", "_")] = _num_or_none(v)
    if stats.get("count") is not None:
        stats["count"] = int(stats["count"])
    stats["unit"] = unit
    sd, lo, hi = stats.get("std_dev"), stats.get("min"), stats.get("max")
    # A standard deviation can't exceed half the min–max span. Measured: the
    # scope reported FREQ std-dev 3.47E+06 with min 999.99 and max 1000.
    if sd is not None and lo is not None and hi is not None and sd > (hi - lo) / 2 * 1.001 + 1e-30:
        stats["std_dev_note"] = "the scope's std-dev exceeds half the min–max span, so it is wrong; ignore it"
    return stats


@_tool("read", True, structured_output=False)
def screenshot(save: bool = False) -> list:
    """A PNG of the scope's screen, to see what it shows. save=true also writes
    it to the data directory."""
    png = STATE.run(lambda s: s.screenshot())
    note = "Scope screen, 800×480."
    if save:
        p = data_dir() / f"{datetime.now().strftime('%Y%m%d-%H%M%S')}_screen.png"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(png)
        note += f" Saved to {p.resolve()}"
    return [Image(data=png, format="png"), note]


_BLOCK_QUERIES = re.compile(r"(^|:)(WF|WAVEFORM)\?|^SCDP|^SCREEN_DUMP", re.IGNORECASE)


@_tool("read", True)
def scpi_query(query: str) -> str:
    """Send one SCPI query (must end in '?') and return the text reply, for
    anything the other tools don't cover. Command syntax: Siglent programming
    guide EN02E. Replies have no header (CHDR OFF). A query the scope doesn't
    understand gets no reply and times out. Binary replies (WF?, SCDP) are refused:
    use capture or screenshot."""
    q = check_query(query)
    if _BLOCK_QUERIES.search(q):
        raise ValueError("binary-reply queries are not allowed here; use capture or screenshot")
    reply = STATE.run(lambda s: s.query(q))
    return reply if len(reply) <= 4000 else reply[:4000] + f"… [{len(reply)} chars, truncated]"


@_tool("read", True)
def analyze(
    path: str,
    channels: list[int] | None = None,
    t_start: float | None = None,
    t_end: float | None = None,
    hysteresis: float = 0.1,
    glitch_width_s: float | None = None,
    reference_channel: int | None = None,
) -> dict:
    """Numbers from a saved capture (path from `capture`). Per channel: DC
    stats; for switching signals also levels, edge counts and times,
    frequency, period stats and period jitter, high/low widths, duty cycle,
    10–90 % rise/fall times, overshoot/undershoot, narrowest pulse.

    t_start/t_end: window in seconds from the trigger. hysteresis: edge
    threshold band as a fraction of amplitude (default 0.1). glitch_width_s:
    report pulses narrower than this. reference_channel: also report the delay
    from each of its rising edges to the next rising edge on every other channel."""
    cap = load_capture(_resolve(path))
    chans = [_ch(c) for c in channels] if channels else list(cap.channels)
    missing = [c for c in chans if c not in cap.channels]
    if missing:
        raise ValueError(f"capture has no {', '.join(missing)}; it has {', '.join(cap.channels)}")
    if not 0 < hysteresis < 0.5:
        raise ValueError("hysteresis must be between 0 and 0.5")
    i0, i1 = cap.index_range(t_start, t_end)
    t0 = cap.t0 + i0 * cap.dt
    out = {
        "path": str(cap.path),
        "window_s": [t0, cap.t0 + (i1 - 1) * cap.dt],
        "sample_interval_s": cap.dt,
        "channels": {},
    }
    warn: list[str | None] = []
    settings = (cap.meta or {}).get("settings", {})
    for ch in chans:
        rec = cap.channels[ch]
        a = analysis.analyze_channel(rec.volts[i0:i1], t0, cap.dt, rec.volts_per_code, hysteresis, glitch_width_s)
        out["channels"][ch] = a
        warn += [
            caveats.probe(ch, (settings.get(ch) or {}).get("attn")),
            caveats.clipped(ch, analysis.offscreen_fraction(rec.codes[i0:i1])),
            caveats.sampling(ch, a.get("frequency_hz"), 1 / cap.dt),
            f"{ch}: {a['rise_fall_note']}" if a.get("rise_fall_note") else None,
        ]
    _add_warnings(out, warn)
    if reference_channel is not None:
        ref = _ch(reference_channel)
        if ref not in cap.channels:
            raise ValueError(f"capture has no {ref}")
        rr = cap.channels[ref]
        ref_t = analysis.rising_edge_times(rr.volts[i0:i1], t0, cap.dt, rr.volts_per_code, hysteresis)
        delays = {}
        for ch in chans:
            if ch == ref:
                continue
            r = cap.channels[ch]
            other = analysis.rising_edge_times(r.volts[i0:i1], t0, cap.dt, r.volts_per_code, hysteresis)
            delays[ch] = analysis.channel_delay(ref_t, other)
        out["delay_from_" + ref + "_rising_s"] = delays
    return out


@_tool("read", True, structured_output=False)
def plot(
    path: str,
    channels: list[int] | None = None,
    t_start: float | None = None,
    t_end: float | None = None,
    width: int = 1200,
    panel_height: int = 200,
) -> list:
    """A PNG plot of a saved capture, or a time window of it (t_start/t_end in
    seconds from the trigger). Each pixel column shows the min and max of its
    samples, so narrow glitches stay visible. One panel per channel."""
    cap = load_capture(_resolve(path))
    chans = [_ch(c) for c in channels] if channels else None
    png, info = render(cap, chans, t_start, t_end, width, panel_height)
    return [Image(data=png, format="png"), str(info)]


def _resolve(path: str) -> Path:
    p = Path(path).expanduser()
    if not p.is_absolute() and not p.exists():
        p = data_dir() / p
    if not p.exists():
        raise FileNotFoundError(f"no such capture: {path}")
    return p


# --- config tier ------------------------------------------------------------


@_tool("config", False)
def configure_channel(
    channel: int,
    enabled: bool | None = None,
    volts_per_div: float | None = None,
    offset_v: float | None = None,
    coupling: str | None = None,
    probe_attenuation: float | None = None,
    bandwidth_limit: bool | None = None,
) -> dict:
    """Set up one channel (1–4). Only the arguments given are changed.

    volts_per_div and offset_v are at the probe tip (they include the probe
    attenuation). coupling: DC, AC or GND (1 MΩ). probe_attenuation: 1 or 10
    for the PP510 (scope accepts 0.1–10000); set it before V/div. bandwidth_limit:
    the 20 MHz filter. Out-of-range values are clamped by the scope; the reply
    reads back what it actually set."""
    ch = _ch(channel)
    cpl = None
    if coupling is not None:
        cpl = {"DC": "D1M", "AC": "A1M", "GND": "GND"}.get(coupling.strip().upper())
        if cpl is None:
            raise ValueError("coupling must be DC, AC or GND")
    if probe_attenuation is not None and probe_attenuation not in (
        0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000
    ):
        raise ValueError("probe_attenuation must be one of 0.1 0.2 0.5 1 2 5 10 … 10000 (1-2-5)")

    def run(s: Scope) -> dict:
        if enabled is not None:
            s.write(f"{ch}:TRA {'ON' if enabled else 'OFF'}")
        if probe_attenuation is not None:
            s.write(f"{ch}:ATTN {probe_attenuation:g}")
        if volts_per_div is not None:
            s.write(f"{ch}:VDIV {volts_per_div:.6E}")
        if offset_v is not None:
            s.write(f"{ch}:OFST {offset_v:.6E}")
        if cpl is not None:
            s.write(f"{ch}:CPL {cpl}")
        if bandwidth_limit is not None:
            s.write(f"BWL {ch},{'ON' if bandwidth_limit else 'OFF'}")
        _settings_changed()
        bwl = s.query("BWL?").split(",")
        out = {
            "channel": ch,
            "on": s.query(f"{ch}:TRA?") == "ON",
            "volts_per_div": s.query_number(f"{ch}:VDIV?"),
            "offset_v": s.query_number(f"{ch}:OFST?"),
            "coupling": s.query(f"{ch}:CPL?"),
            "probe_attenuation": s.query_number(f"{ch}:ATTN?"),
            "bandwidth_limit_20mhz": dict(zip(bwl[0::2], bwl[1::2])).get(ch) == "ON",
        }
        _add_warnings(out, [caveats.probe(ch, out["probe_attenuation"])])
        return out

    return STATE.run(run)


def _tdiv_token(seconds: float) -> str:
    for val, tok in _TDIV_TOKENS:
        if abs(val - seconds) <= 1e-6 * val:
            return tok
    nearest = min(_TDIV_TOKENS, key=lambda vt: abs(vt[0] - seconds) / vt[0])
    raise ValueError(
        f"time_per_div must be a 1-2-5 step from 1 ns to 100 s (e.g. {nearest[0]:g} s); got {seconds:g}"
    )


@_tool("config", False)
def set_timebase(time_per_div_s: float | None = None, trigger_delay_s: float | None = None) -> dict:
    """Set the horizontal scale and position.

    time_per_div_s: a 1-2-5 step from 1e-9 to 100 (the screen is 14 divisions).
    trigger_delay_s: where the trigger sits relative to screen center; positive
    moves the trigger right (more pre-trigger data). Times in captures are
    always measured from the trigger. The reply reads back the actual values,
    including the sample rate and record length that follow from them."""
    tok = _tdiv_token(time_per_div_s) if time_per_div_s is not None else None

    def run(s: Scope) -> dict:
        if tok:
            s.write(f"TDIV {tok}")
        if trigger_delay_s is not None:
            s.write(f"TRDL {trigger_delay_s:.6E}")
        _settings_changed()
        time.sleep(0.2)  # let SARA/SANU follow the new time base
        return {
            "time_per_div_s": s.query_number("TDIV?"),
            "trigger_delay_s": s.query_number("TRDL?"),
            "sample_rate_sa_s": s.query_number("SARA?"),
            "record_points": _record_points(s, _channels_on(s)),
        }

    return STATE.run(run)


# Memory depths (MSIZ, guide p. 33). Measured on firmware 6.1.37R17
# (2026-12-03): the scope takes only the set that matches the channels on,
# and ignores the other set without an error. A pair is C1/C2 or C3/C4.
DEPTHS_ONE_PER_PAIR = ("14K", "140K", "1.4M", "14M")
DEPTHS_PAIR_SHARED = ("7K", "70K", "700K", "7M")
# Measured: AVERAGE and HIGH_RES refuse depths above 1.4M (700K with both
# channels of a pair on), and entering them lowers the depth to that limit,
# where it stays after going back to SAMPLING.
AVERAGING_MAX_DEPTH = {False: "1.4M", True: "700K"}
ACQUIRE_MODES = {
    "SAMPLING": "SAMPLING", "NORMAL": "SAMPLING", "SAMPLE": "SAMPLING",
    "PEAK_DETECT": "PEAK_DETECT", "PEAK": "PEAK_DETECT",
    "AVERAGE": "AVERAGE", "AVG": "AVERAGE",
    "HIGH_RES": "HIGH_RES", "ERES": "HIGH_RES", "HIRES": "HIGH_RES",
}
# AVGA counts: guide p. 32 lists 4, 16, 32, … and the datasheet lists
# 4, 16, 32, 64, 128, 256, 512, 1024. Measured: 1024 takes, 2048 is refused.
AVERAGE_COUNTS = (4, 16, 32, 64, 128, 256, 512, 1024)


def _channels_on(s: Scope) -> list[str]:
    return [c for c in CHANNELS if s.query(f"{c}:TRA?") == "ON"]


def _pair_shared(on: list[str]) -> bool:
    """True if both channels of a pair (C1/C2 or C3/C4) are on."""
    return {"C1", "C2"} <= set(on) or {"C3", "C4"} <= set(on)


def _record_points(s: Scope, on: list[str]) -> float:
    # Plain SANU? gets no reply; only SANU? C1 and SANU? C3 answer (measured).
    return s.query_number("SANU? C3" if on and not ({"C1", "C2"} & set(on)) else "SANU? C1")


def _acquisition(s: Scope, on: list[str]) -> dict:
    acqw = s.query("ACQW?").split(",")
    out: dict = {"mode": acqw[0]}
    if acqw[0] == "AVERAGE":
        out["average_count"] = int(parse_number(acqw[1] if len(acqw) > 1 else s.query("AVGA?")))
    out.update(
        memory_depth_setting=s.query("MSIZ?"),
        sample_rate_sa_s=s.query_number("SARA?"),
        record_points=_record_points(s, on),
    )
    return out


def _depth_token(depth: str | int | float) -> str:
    """'1.4M', '1.4 Mpts', 1400000 → '1.4M'; anything else raises ValueError."""
    text = str(depth).strip().upper().replace(" ", "")
    for unit in ("PTS", "PT"):
        if text.endswith(unit):
            text = text[: -len(unit)]
    value = driver.parse_value(text)
    for tok in DEPTHS_ONE_PER_PAIR + DEPTHS_PAIR_SHARED:
        if value is not None and abs(driver.parse_value(tok) - value) < 1:
            return tok
    raise ValueError(f"memory_depth must be one of {', '.join(DEPTHS_ONE_PER_PAIR + DEPTHS_PAIR_SHARED)}; got {depth!r}")


@contextlib.contextmanager
def _running(s: Scope):
    """Run a stopped or armed scope (TRMD AUTO) for settings it ignores while
    stopped, then put the run state back. Yields the run state found.

    Putting STOP back stops on a new frame: the one held before is lost.
    """
    mode, status = _run_state(s)
    if mode == "STOP":
        restore = "STOP"
    elif mode == "SINGLE":
        restore = "TRMD SINGLE"
    else:
        restore = None
    if restore:
        s.write("TRMD AUTO")
    try:
        yield {"trigger_mode": mode, "status": status, "restore": restore}
    finally:
        if restore:
            s.write(restore)


@_tool("config", False)
def set_acquisition(
    memory_depth: str | None = None,
    mode: str | None = None,
    average_count: int | None = None,
) -> dict:
    """Set the acquisition: memory depth and acquire mode. Only the arguments
    given are changed.

    memory_depth: the maximum record per channel. 14K, 140K, 1.4M or 14M while
    at most one channel of each pair (C1/C2, C3/C4) is on; 7K, 70K, 700K or 7M
    while both channels of a pair are on. The record you get also depends on
    the time base (it can exceed the setting: 1.4M at 500 µs/div gives 1.75 Mpts);
    the reply reads back record_points. A full 1.4 Mpt read takes about 0.3 s
    over Wi-Fi, 14 Mpts about 2.5 s per channel: keep 1.4M unless a long window
    needs a high sample rate.
    mode: SAMPLING (normal), PEAK_DETECT, AVERAGE or HIGH_RES (ERES, smoothing).
    AVERAGE and HIGH_RES allow at most 1.4M (700K with both channels of a pair
    on); entering them lowers the depth, and it stays lowered. average_count: 4, 16, 32, 64, 128,
    256, 512 or 1024; it selects AVERAGE mode.

    The scope ignores these settings while stopped, so a stopped or armed scope
    is set running for the change and then stopped or armed again (a stopped
    scope then holds a new frame)."""
    depth = _depth_token(memory_depth) if memory_depth is not None else None
    md = None
    if mode is not None:
        md = ACQUIRE_MODES.get(mode.strip().upper().replace(" ", "_").replace("-", "_"))
        if md is None:
            raise ValueError("mode must be SAMPLING, PEAK_DETECT, AVERAGE or HIGH_RES")
    if average_count is not None:
        if average_count not in AVERAGE_COUNTS:
            raise ValueError(f"average_count must be one of {', '.join(map(str, AVERAGE_COUNTS))}")
        if md not in (None, "AVERAGE"):
            raise ValueError(f"average_count needs mode AVERAGE, not {md}")
        md = "AVERAGE"

    def run(s: Scope) -> dict:
        on = _channels_on(s)
        if depth is not None:
            shared = _pair_shared(on)
            allowed = DEPTHS_PAIR_SHARED if shared else DEPTHS_ONE_PER_PAIR
            if depth not in allowed:
                why = "both channels of a pair are on" if shared else "no pair (C1/C2, C3/C4) has both channels on"
                raise ValueError(
                    f"with {', '.join(on) or 'no channel'} on, the scope takes only {', '.join(allowed)} ({why})"
                )
            final_mode = md or s.query("ACQW?").split(",")[0]
            limit = AVERAGING_MAX_DEPTH[shared]
            if final_mode in ("AVERAGE", "HIGH_RES") and driver.parse_value(depth) > driver.parse_value(limit):
                raise ValueError(f"{final_mode} mode allows at most {limit} here; the scope refuses {depth}")
        with _running(s) as found:
            # Mode first: entering HIGH_RES or AVERAGE can lower the depth.
            if md == "AVERAGE" and average_count is not None:
                s.write(f"ACQW AVERAGE,{average_count}")
            elif md is not None:
                s.write(f"ACQW {md}")
            if depth is not None:
                s.write(f"MSIZ {depth}")
            time.sleep(0.2)  # let SARA/SANU follow
            out = _acquisition(s, on)
        _settings_changed()
        if found["restore"]:
            out["run_state"] = (
                f"was {found['trigger_mode']} ({found['status']}): set running for the change, "
                f"then {'stopped again on a new frame' if found['restore'] == 'STOP' else 're-armed'}"
            )
        return out

    return STATE.run(run)


# Trigger types (TRSE, guide p. 190) and what their HT/HV pairs mean.
TRIGGER_TYPES = {
    "EDGE": "EDGE", "SLEW": "SLEW", "SLOPE": "SLEW", "GLIT": "GLIT", "GLITCH": "GLIT", "PULSE": "GLIT",
    "INTV": "INTV", "INTERVAL": "INTV", "RUNT": "RUNT", "DROP": "DROP", "DROPOUT": "DROP",
}
# condition word -> HT code, per family. P = pulse width (GLIT, RUNT);
# I = interval (SLEW: transition time between the two levels; INTV: time
# between edges of the same slope).
_CONDITIONS = {"less_than": "S", "greater_than": "L", "inside": "2", "outside": "1"}
_CONDITION_ALIASES = {
    "LESS_THAN": "less_than", "LESS": "less_than", "<": "less_than", "NARROWER": "less_than", "SHORTER": "less_than",
    "GREATER_THAN": "greater_than", "GREATER": "greater_than", ">": "greater_than", "WIDER": "greater_than",
    "LONGER": "greater_than", "INSIDE": "inside", "IN_RANGE": "inside", "IN": "inside", "OUTSIDE": "outside",
    "OUT_OF_RANGE": "outside", "OUT": "outside",
}
_HT_FAMILY = {"GLIT": "P", "RUNT": "P", "SLEW": "I", "INTV": "I"}
_QUANTITY = {"GLIT": "pulse width", "RUNT": "runt pulse width", "SLEW": "transition time between the levels",
             "INTV": "interval between edges of the same slope"}
# Guide p. 191: [80 ns, 1.5 s] for edge holdoff, [2 ns, 4.2 s] for the other
# types' times. Measured on R17: out-of-range values are clamped.
HOLDOFF_RANGE = (80e-9, 1.5)
TIME_RANGE = (2e-9, 4.2)


def _parse_trse(reply: str) -> tuple[str, dict[str, str]]:
    parts = [p.strip() for p in reply.split(",")]
    return parts[0], dict(zip(parts[1::2], parts[2::2]))


def _trigger_state(s: Scope) -> dict:
    """The trigger as the scope reports it: type, source, the type's own
    condition, and the source's level(s), slope and coupling (all of which
    the scope keeps separately for each trigger type)."""
    ttype, pairs = _parse_trse(s.query("TRSE?"))
    src = pairs.get("SR")
    out: dict = {"type": ttype, "source": src}
    ht = pairs.get("HT")
    hv = _num_or_none(pairs["HV"]) if "HV" in pairs else None
    hv2 = _num_or_none(pairs["HV2"]) if "HV2" in pairs else None
    if ttype == "EDGE":
        out["holdoff_s"] = hv if ht == "TI" else None
    elif ttype == "DROP":
        out["time_s"] = hv
        # Measured with a 1 kHz square wave: triggers below 500 us, not above,
        # so the time runs from an edge of the set slope until the level is
        # crossed again in either direction.
        if hv is not None:
            out["meaning"] = f"after an edge of the set slope, the signal doesn't cross the level again for {hv:g} s"
    elif ttype in _HT_FAMILY and ht and len(ht) == 2:
        cond = {v: k for k, v in _CONDITIONS.items()}.get(ht[1])
        out.update(condition=cond, time_s=hv)
        if cond in ("inside", "outside"):
            out["time2_s"] = hv2
        q = _QUANTITY[ttype]
        if cond == "less_than":
            out["meaning"] = f"{q} < {hv:g} s"
        elif cond == "greater_than":
            out["meaning"] = f"{q} > {hv:g} s"
        elif hv2 is not None:
            out["meaning"] = f"{hv:g} s < {q} < {hv2:g} s" if cond == "inside" else f"{q} < {hv:g} s or > {hv2:g} s"
    else:
        out["raw"] = pairs
    if src in CHANNELS:
        if ttype in ("SLEW", "RUNT"):
            out["level_high_v"] = _num_or_none(s.query(f"{src}:TRLV?"))
            out["level_low_v"] = _num_or_none(s.query(f"{src}:TRLV2?"))
        else:
            out["level_v"] = _num_or_none(s.query(f"{src}:TRLV?"))
        out["slope"] = s.query(f"{src}:TRSL?")
        out["coupling"] = s.query(f"{src}:TRCP?")
    return out


def _four_channel(idn: str | None) -> bool:
    m = re.search(r"SDS\d\d0(\d)", idn or "")
    return bool(m and m.group(1) == "4")


def _check_time(name: str, value: float, rng: tuple[float, float]) -> None:
    if not rng[0] <= value <= rng[1]:
        raise ValueError(f"{name} must be between {rng[0]:g} s and {rng[1]:g} s (guide p. 191); got {value:g}")


@_tool("config", False)
def set_trigger(
    type: str | None = None,
    source: int | str | None = None,
    level_v: float | None = None,
    level2_v: float | None = None,
    slope: str | None = None,
    mode: str | None = None,
    coupling: str | None = None,
    holdoff_s: float | None = None,
    condition: str | None = None,
    time_s: float | None = None,
    time2_s: float | None = None,
) -> dict:
    """Set up the trigger. Only the arguments given are changed; the type,
    source, holdoff and condition are kept unless given.

    type: EDGE, SLEW (transition time between two levels), GLITCH (pulse
    width), INTERVAL (time between edges of the same slope), RUNT (a pulse
    that crosses the low level but not the high one) or DROPOUT (no edge for
    longer than a time). The scope keeps each type's own condition, level(s),
    slope and coupling: switching type brings back that type's settings.
    source: channel 1–4 (it must be on), or LINE (EDGE only).
    level_v: trigger level in volts at the probe tip; for SLEW and RUNT the
    high level, with level2_v the low level.
    slope: RISING or FALLING (for GLITCH and RUNT: the pulse polarity,
    RISING = positive pulse); EITHER for EDGE only.
    mode: AUTO (free-runs without a trigger), NORMAL (waits for triggers,
    keeps running) or SINGLE (arms once; prefer single_capture).
    coupling: of the trigger path only: DC, AC, HFREJ (low-pass; stops noise
    on a slow edge from firing the trigger on the wrong edge) or LFREJ. HFREJ
    can stop triggering on fast clocks or short pulses: use DC for those.
    holdoff_s: EDGE only; 80e-9 to 1.5 s, or 0 to turn holdoff off. The scope
    has no holdoff setting for the other types.
    condition and time_s/time2_s, for GLITCH, RUNT, SLEW, INTERVAL: less_than
    (time_s), greater_than (time_s), inside or outside (time_s to time2_s);
    2e-9 to 4.2 s. For DROPOUT, time_s is the time after an edge of the set
    slope with no crossing of the level in either direction.
    With DC coupling, noise on a slow edge crosses the level several times
    and makes pulses a few ns wide, so less_than conditions fire on every edge
    (measured on the 1 kHz probe-compensation signal, even at 100 ns); HFREJ
    stops that, at the cost of missing fast pulses.
    The reply reads back the trigger, with a 'meaning' line for the condition."""
    tt = None
    if type is not None:
        tt = TRIGGER_TYPES.get(type.strip().upper())
        if tt is None:
            raise ValueError("type must be EDGE, SLEW, GLITCH, INTERVAL, RUNT or DROPOUT")
    src = None
    if source is not None:
        s_up = str(source).strip().upper()
        if s_up in ("EX", "EX5", "EXT"):
            src = "EX"
        else:
            src = "LINE" if s_up == "LINE" else _ch(source)
    sl = None
    if slope is not None:
        sl = {"RISING": "POS", "RISE": "POS", "POS": "POS", "POSITIVE": "POS", "FALLING": "NEG", "FALL": "NEG",
              "NEG": "NEG", "NEGATIVE": "NEG", "EITHER": "WINDOW", "BOTH": "WINDOW", "WINDOW": "WINDOW"}.get(slope.strip().upper())
        if sl is None:
            raise ValueError("slope must be RISING, FALLING or EITHER")
    md = None
    if mode is not None:
        md = {"AUTO": "AUTO", "NORMAL": "NORM", "NORM": "NORM", "SINGLE": "SINGLE"}.get(mode.strip().upper())
        if md is None:
            raise ValueError("mode must be AUTO, NORMAL or SINGLE")
    cp = None
    if coupling is not None:
        cp = {"DC": "DC", "AC": "AC", "HFREJ": "HFREJ", "HF_REJECT": "HFREJ", "HFR": "HFREJ",
              "LFREJ": "LFREJ", "LF_REJECT": "LFREJ", "LFR": "LFREJ"}.get(coupling.strip().upper().replace(" ", "_"))
        if cp is None:
            raise ValueError("coupling must be DC, AC, HFREJ or LFREJ")
    cond = None
    if condition is not None:
        cond = _CONDITION_ALIASES.get(condition.strip().upper().replace(" ", "_").replace("-", "_"))
        if cond is None:
            raise ValueError("condition must be less_than, greater_than, inside or outside")
    if holdoff_s is not None and holdoff_s != 0:
        _check_time("holdoff_s", holdoff_s, HOLDOFF_RANGE)
    for name, v in (("time_s", time_s), ("time2_s", time2_s)):
        if v is not None:
            _check_time(name, v, TIME_RANGE)

    def run(s: Scope) -> dict:
        ttype, pairs = _parse_trse(s.query("TRSE?"))
        target = tt or ttype
        if target not in ("EDGE", "SLEW", "GLIT", "INTV", "RUNT", "DROP"):
            raise ValueError(f"the trigger type is {ttype}; give type= to choose a supported one")
        new_src = src or pairs.get("SR")
        # Checks the scope makes silently (measured on R17): it ignores a
        # source that is off, and EX/EX5 on the 4-channel model, which has no
        # external trigger input; once, after a retry, it switched to LINE.
        if new_src == "EX":
            if _four_channel(STATE.idn or s.idn()):
                raise ValueError("the 4-channel SDS1104X-E has no external trigger input (EX/EX5)")
            new_src = str(source).strip().upper()
        if new_src == "LINE" and target != "EDGE":
            raise ValueError(f"source LINE works only with an EDGE trigger, not {target}")
        if new_src in CHANNELS and s.query(f"{new_src}:TRA?") != "ON":
            raise ValueError(f"{new_src} is off; the scope only triggers on a channel that is on. Turn it on first")
        if holdoff_s is not None and target != "EDGE":
            raise ValueError(f"holdoff_s is for EDGE only; the scope has no holdoff for {target} (guide p. 190)")
        if target == "EDGE" and (cond or time_s is not None or time2_s is not None):
            raise ValueError("an EDGE trigger has no condition or time_s; use holdoff_s")
        if target == "DROP" and (cond or time2_s is not None):
            raise ValueError("DROPOUT takes only time_s (the dropout time)")
        if level2_v is not None and target not in ("SLEW", "RUNT"):
            raise ValueError("level2_v (the low level) is for SLEW and RUNT only")
        if sl == "WINDOW" and target != "EDGE":
            raise ValueError("slope EITHER is for EDGE only")

        # 1. Type and source. A short TRSE keeps the rest: switching type
        # brings back that type's stored condition (measured).
        if target != ttype or new_src != pairs.get("SR"):
            s.write(f"TRSE {target},SR,{new_src}")
            ttype, pairs = _parse_trse(s.query("TRSE?"))
        # 2. The type's condition. HV is accepted only with HT, and HV2 only
        # with HV, so the full set is sent, filled in from the current values.
        ht, hv, hv2 = pairs.get("HT"), pairs.get("HV"), pairs.get("HV2")
        fmt = lambda x: f"{x:.6E}"  # bare seconds: R17 ignores unit suffixes (1US is read as 1 s)
        cmd = None
        if target == "EDGE" and holdoff_s is not None:
            cmd = f"HT,TI,HV,{fmt(holdoff_s)}" if holdoff_s else "HT,OFF"
        elif target == "DROP" and time_s is not None:
            cmd = f"HT,TI,HV,{fmt(time_s)}"
        elif target in _HT_FAMILY and (cond or time_s is not None or time2_s is not None):
            fam = _HT_FAMILY[target]
            c = _CONDITIONS[cond] if cond else (ht[1] if ht and len(ht) == 2 else None)
            if c is None:
                raise ValueError("give condition=less_than, greater_than, inside or outside")
            t1 = time_s if time_s is not None else _num_or_none(hv or "")
            t2 = time2_s if time2_s is not None else _num_or_none(hv2 or "")
            if t1 is None:
                raise ValueError("give time_s")
            cmd = f"HT,{fam}{c},HV,{fmt(t1)}"
            if c in "21":
                if t2 is None:
                    raise ValueError("inside/outside need time2_s too")
                if t2 <= t1:
                    raise ValueError("time2_s must be larger than time_s")
                cmd += f",HV2,{fmt(t2)}"
            elif time2_s is not None:
                raise ValueError("time2_s is only for inside/outside")
        if cmd:
            s.write(f"TRSE {target},SR,{new_src},{cmd}")
        cur = new_src
        if (level_v is not None or level2_v is not None or sl or cp) and cur not in CHANNELS:
            raise ValueError(f"trigger source {cur} has no level/slope/coupling to set")
        if cp is not None:
            s.write(f"{cur}:TRCP {cp}")
        # The high level can't go below the low one and the other way round
        # (measured), so set them in an order that keeps high >= low.
        if level_v is not None and level2_v is not None:
            if level2_v > level_v:
                raise ValueError("level2_v (low) must not be above level_v (high)")
            low_now = _num_or_none(s.query(f"{cur}:TRLV2?"))
            order = [("TRLV", level_v), ("TRLV2", level2_v)]
            if low_now is not None and level_v < low_now:
                order.reverse()
        else:
            order = [("TRLV", level_v), ("TRLV2", level2_v)]
        for key, val in order:
            if val is not None:
                s.write(f"{cur}:{key} {val:.6E}")
        if sl is not None:
            s.write(f"{cur}:TRSL {sl}")
        if md is not None and not (md == "SINGLE" and s.query("TRMD?") == "SINGLE"):
            s.write(f"TRMD {md}")  # never SINGLE to an armed scope: that disarms it (see single_capture)
        _settings_changed()
        return {**_trigger_state(s), "mode": s.query("TRMD?")}

    return STATE.run(run)


@_tool("config", False)
def single_capture(timeout_s: float = 10.0) -> dict:
    """Arm a single acquisition and wait for the trigger (up to timeout_s).

    If it triggers, the scope stops holding that frame; follow with `capture`.
    If not, the scope stays armed (status Ready) and will capture whenever the
    trigger comes; set_trigger(mode=AUTO) returns to free-running."""
    timeout_s = max(0.5, min(timeout_s, 300.0))

    def run(s: Scope) -> dict:
        STATE.fresh_single = False
        t0 = time.monotonic()
        seen_armed = False
        # Measured on R17: TRMD SINGLE sent to a scope already armed in SINGLE
        # disarms it (TRMD? reads STOP) and SAST? then gets no reply. So an
        # armed scope is left armed and only watched.
        if s.query("TRMD?") == "SINGLE":
            seen_armed = True
        else:
            s.write("TRMD SINGLE")
        status = ""
        while time.monotonic() - t0 < timeout_s:
            status = s.query("SAST?")
            if status in ("Arm", "Ready"):
                seen_armed = True
            elif status == "Stop" and (seen_armed or time.monotonic() - t0 > 0.5):
                # Measured: SAST goes Arm → Ready → Stop and TRMD? reads STOP
                # within ~0.3 s of a trigger.
                STATE.fresh_single = True
                return {"triggered": True, "status": status, "waited_s": round(time.monotonic() - t0, 3)}
            time.sleep(0.05)
        return {
            "triggered": False,
            "status": status,
            "waited_s": round(time.monotonic() - t0, 3),
            "note": "no trigger yet; the scope is still armed. Check trigger source/level, or set mode AUTO.",
        }

    return STATE.run(run)


@_tool("config", False)
def capture(channels: list[int] | None = None, label: str | None = None, allow_stale: bool = False) -> dict:
    """Read the full record of one or more channels (default: all that are on)
    and save it as an NPZ file in the data directory. Returns the path and a
    short summary per channel; nothing else of the waveform. Use analyze/plot
    on the path.

    If the scope is running it is stopped for the read, so all channels come
    from the same acquisition, then set running again. A stopped scope holds
    an old frame: that is refused unless the last single_capture triggered (and
    no setting changed since) or allow_stale=true. label goes into the file name."""

    def run(s: Scope) -> dict:
        chans = [_ch(c) for c in channels] if channels else [c for c in CHANNELS if s.query(f"{c}:TRA?") == "ON"]
        if not chans:
            raise ValueError("no channel is on")
        for c in chans:
            if s.query(f"{c}:TRA?") != "ON":
                raise ValueError(f"{c} is off; turn it on with configure_channel first")
        mode, status = _run_state(s)
        resume = None
        if mode in ("AUTO", "NORM"):
            resume = mode
            s.write("STOP")
            stale = False
        elif status == "Stop" or mode == "STOP":
            stale = not STATE.fresh_single
        else:  # SINGLE, still armed: no new frame yet
            raise ValueError(f"the scope is armed and waiting for a trigger (status {status}); no new frame to read")
        if stale and not allow_stale:
            raise ValueError(
                "the scope is stopped on a frame not taken by single_capture, which may be old. "
                "Use single_capture, set_trigger(mode=AUTO|NORMAL), or pass allow_stale=true."
            )
        try:
            t = time.monotonic()
            wfs = [s.get_waveform(c) for c in chans]
            read_s = time.monotonic() - t
        finally:
            if resume:
                s.write(f"TRMD {resume}")
        when = datetime.now(timezone.utc)
        meta = {
            "idn": STATE.idn or s.idn(),
            "host": s.host,
            "captured_utc": when.isoformat(),
            "label": label,
            "status_before": status,
            "trigger_mode_before": mode,
            "stale_allowed": bool(stale),
            "settings": {wf.channel: wf.settings for wf in wfs},
            "time_formula": "t = t0 + i*dt; t0 = -TDIV*7 - TRDL (trigger at t = 0)",
            "volt_formula": "V = code * VDIV/25 - OFST",
        }
        path = save_capture(data_dir() / capture_filename(label, chans, when.astimezone()), wfs, meta)
        first = wfs[0]
        out = {
            "path": str(path.resolve()),
            "samples": first.n,
            "sample_rate_sa_s": first.settings["sara"],
            "time_per_div_s": first.settings["tdiv"],
            "window_s": [float(first.t[0]), float(first.t[-1])] if first.n else None,
            "read_time_s": round(read_s, 3),
            "stale": bool(stale),
            "channels": {
                wf.channel: {
                    **analysis.summary(wf.v, float(wf.t[0]), 1 / wf.settings["sara"], wf.settings["vdiv"] / 25, wf.codes),
                    "volts_per_div": wf.settings["vdiv"],
                    "probe_attenuation": wf.settings["attn"],
                }
                for wf in wfs
            },
        }
        warn: list[str | None] = ["the frame was taken before this call and may be old (allow_stale=true)"] if stale else []
        for wf in wfs:
            c = out["channels"][wf.channel]
            warn += [
                caveats.probe(wf.channel, wf.settings["attn"]),
                caveats.clipped(wf.channel, (c.get("offscreen_pct") or 0) / 100),
                caveats.sampling(wf.channel, c.get("frequency_hz"), wf.settings["sara"]),
            ]
        _add_warnings(out, warn)
        return out

    return STATE.run(run)


# --- watching for rare events (Phase 6 item 3) ---------------------------------


def _settings_snapshot(s: Scope) -> dict:
    """Settings a watch must leave as it found them (not the run state)."""
    snap = {k: s.query(f"{k}?") for k in ("TDIV", "TRDL", "MSIZ", "ACQW", "TRSE")}
    for ch in CHANNELS:
        on = s.query(f"{ch}:TRA?")
        snap[f"{ch}:TRA"] = on
        if on == "ON":
            for k in ("VDIV", "OFST", "ATTN", "CPL"):
                snap[f"{ch}:{k}"] = s.query(f"{ch}:{k}?")
    _, pairs = _parse_trse(snap["TRSE"])
    src = pairs.get("SR")
    if src in CHANNELS:
        for k in ("TRLV", "TRSL", "TRCP"):
            snap[f"{src}:{k}"] = s.query(f"{src}:{k}?")
    return snap


@_tool("config", False)
def watch_start(
    condition: str,
    channel: int | None = None,
    channels: list[int] | None = None,
    slope: str | None = None,
    window_s: float | None = None,
    min_v: float | None = None,
    max_v: float | None = None,
    narrower_than_s: float | None = None,
    wider_than_s: float | None = None,
    min_hz: float | None = None,
    max_hz: float | None = None,
    max_duration_s: float = 60.0,
    max_frames: int = 1000,
    max_matches: int = 10,
    mode: str | None = None,
    label: str | None = None,
) -> dict:
    """Watch for a rare event in the background: take frame after frame
    (run, stop, read) and save each frame that meets the condition as an NPZ
    capture in <data_dir>/watch-<id>/, with summary.json. Returns at once with
    the id; follow with watch_status, and watch_stop to end early. While it
    runs, the other scope tools are refused (analyze and plot still work on
    saved files). About 6 frames per second at 14K points; deeper records
    read more slowly (set_acquisition sets the depth).

    condition, checked on `channel` (default: the trigger source):
    - wrong_slope: the edge nearest t = 0 isn't `slope` (RISING/FALLING;
      default: the edge trigger's slope), or no edge is within window_s of
      t = 0 (default 1 % of the record).
    - voltage_outside: a sample below min_v or above max_v.
    - pulse_width: a high or low pulse narrower_than_s or wider_than_s.
    - frequency_outside: frequency below min_hz or above max_hz.
    channels: what to save for each match (default: just `channel`).
    Limits: max_duration_s (default 60, at most 3600), max_frames (default
    1000, at most 100000), max_matches (default 10, at most 100); the watch
    ends at whichever comes first. mode: AUTO or NORMAL while watching
    (default: as found; NORMAL if the scope is stopped). Afterwards the run
    state is put back as found, and the settings are compared."""
    cond_type = condition.strip().lower()
    if cond_type not in analysis.CONDITIONS:
        raise ValueError(f"condition must be one of {', '.join(analysis.CONDITIONS)}")
    cond: dict = {"type": cond_type}
    if cond_type == "voltage_outside":
        if min_v is None and max_v is None:
            raise ValueError("voltage_outside needs min_v and/or max_v")
        cond.update(min_v=min_v, max_v=max_v)
    elif cond_type == "pulse_width":
        if narrower_than_s is None and wider_than_s is None:
            raise ValueError("pulse_width needs narrower_than_s and/or wider_than_s")
        cond.update(narrower_than_s=narrower_than_s, wider_than_s=wider_than_s)
    elif cond_type == "frequency_outside":
        if min_hz is None and max_hz is None:
            raise ValueError("frequency_outside needs min_hz and/or max_hz")
        cond.update(min_hz=min_hz, max_hz=max_hz)
    want_slope = None
    if slope is not None:
        want_slope = {"RISING": "rising", "RISE": "rising", "POS": "rising", "FALLING": "falling", "FALL": "falling",
                      "NEG": "falling"}.get(slope.strip().upper())
        if want_slope is None:
            raise ValueError("slope must be RISING or FALLING")
    md = None
    if mode is not None:
        md = {"AUTO": "AUTO", "NORMAL": "NORM", "NORM": "NORM"}.get(mode.strip().upper())
        if md is None:
            raise ValueError("mode must be AUTO or NORMAL")
    if not 0 < max_duration_s <= watch.MAX_DURATION_S:
        raise ValueError(f"max_duration_s must be more than 0 and at most {watch.MAX_DURATION_S:g}")
    if not 1 <= max_frames <= watch.MAX_FRAMES:
        raise ValueError(f"max_frames must be 1 to {watch.MAX_FRAMES}")
    if not 1 <= max_matches <= watch.MAX_MATCHES:
        raise ValueError(f"max_matches must be 1 to {watch.MAX_MATCHES}")

    def run(s: Scope) -> dict:
        trig = _trigger_state(s)
        ch = _ch(channel) if channel is not None else trig.get("source")
        if ch not in CHANNELS:
            raise ValueError(f"give channel=: the trigger source is {ch}")
        chans = [_ch(c) for c in channels] if channels else [ch]
        if ch not in chans:
            chans.insert(0, ch)
        for c in chans:
            if s.query(f"{c}:TRA?") != "ON":
                raise ValueError(f"{c} is off; turn it on with configure_channel first")
        if cond_type == "wrong_slope":
            sl = want_slope
            if sl is None:
                if trig["type"] != "EDGE" or trig.get("source") != ch or trig.get("slope") not in ("POS", "NEG"):
                    raise ValueError("give slope=RISING or FALLING (the trigger is not a rising or falling edge on this channel)")
                sl = "rising" if trig["slope"] == "POS" else "falling"
            span = 14 * s.query_number("TDIV?")
            cond.update(slope=sl, window_s=window_s if window_s is not None else span / 100)
        found = s.query("TRMD?")
        run_mode = md or (found if found in ("AUTO", "NORM") else "NORM")
        jid = watch.new_id()
        job = watch.WatchJob(
            id=jid,
            folder=data_dir() / f"watch-{jid}",
            channels=chans,
            check_channel=ch,
            condition=cond,
            run_mode=run_mode,
            max_duration_s=float(max_duration_s),
            max_frames=int(max_frames),
            max_matches=int(max_matches),
            label=label,
        )
        meta = {"idn": STATE.idn or s.idn(), "host": s.host}
        STATE.watches[jid] = job
        _settings_changed()
        t = threading.Thread(
            target=watch.run_job, args=(job, s, meta, _settings_snapshot, lambda j: None), name=f"watch-{jid}", daemon=True
        )
        job._thread = t
        t.start()
        return {**job.summary(), "note": "running in the background; poll watch_status, end early with watch_stop"}

    return STATE.run(run)


def _job(watch_id: str | None) -> watch.WatchJob:
    if watch_id is None:
        if not STATE.watches:
            raise ValueError("no watch has been started")
        return list(STATE.watches.values())[-1]
    job = STATE.watches.get(watch_id)
    if job is None:
        raise ValueError(f"no watch {watch_id!r}; known: {', '.join(STATE.watches) or 'none'}")
    return job


@_tool("read", True)
def watch_status(watch_id: str | None = None) -> dict:
    """Progress of a watch (default: the latest): state, frames checked,
    frames per second, and the matches so far (file path and reason each).
    Once it has ended: why, and whether the scope was put back."""
    return _job(watch_id).summary()


@_tool("config", False)
def watch_stop(watch_id: str | None = None, timeout_s: float = 30.0) -> dict:
    """End a watch (default: the latest) and wait until the scope is put
    back as found. Returns the final summary."""
    job = _job(watch_id)
    job._stop.set()
    if job._thread is not None:
        job._thread.join(timeout=max(1.0, min(timeout_s, 120.0)))
    out = job.summary()
    if job.running:
        out["note"] = "still finishing its current frame; check watch_status again"
    return out


# --- saved setups (Phase 6 item 4) ----------------------------------------------


def setups_dir() -> Path:
    return data_dir() / "setups"


def _read_setup(s: Scope) -> dict:
    """The core settings, in the order a restore sets them (see setups.py).

    Channels that are off answer their queries too (measured on R17), so all
    four are read."""
    bwl = s.query("BWL?").split(",")
    bwl_map = dict(zip(bwl[0::2], bwl[1::2]))
    chans = {}
    for ch in CHANNELS:
        chans[ch] = {
            "on": s.query(f"{ch}:TRA?") == "ON",
            "probe_attenuation": _num_or_none(s.query(f"{ch}:ATTN?")),
            "volts_per_div": _num_or_none(s.query(f"{ch}:VDIV?")),
            "offset_v": _num_or_none(s.query(f"{ch}:OFST?")),
            "coupling": s.query(f"{ch}:CPL?"),
            "bandwidth_limit_20mhz": bwl_map.get(ch) == "ON",
        }
    acqw = s.query("ACQW?").split(",")
    acq: dict = {"mode": acqw[0]}
    if acqw[0] == "AVERAGE":
        acq["average_count"] = int(parse_number(acqw[1] if len(acqw) > 1 else s.query("AVGA?")))
    acq["memory_depth"] = s.query("MSIZ?")
    ttype, pairs = _parse_trse(s.query("TRSE?"))
    src = pairs.get("SR")
    cond: dict = {"HT": pairs.get("HT")}
    for k in ("HV", "HV2"):
        if k in pairs:
            cond[k] = _num_or_none(pairs[k])
    trig: dict = {"mode": s.query("TRMD?"), "type": ttype, "source": src, "condition": cond}
    if src in CHANNELS:
        trig["level_v"] = _num_or_none(s.query(f"{src}:TRLV?"))
        if ttype in ("SLEW", "RUNT"):
            trig["level2_v"] = _num_or_none(s.query(f"{src}:TRLV2?"))
        trig["slope"] = s.query(f"{src}:TRSL?")
        trig["coupling"] = s.query(f"{src}:TRCP?")
    return {
        "channels": chans,
        "timebase": {"time_per_div_s": s.query_number("TDIV?"), "trigger_delay_s": s.query_number("TRDL?")},
        "acquisition": acq,
        "trigger": trig,
    }


def _setup_record(s: Scope, name: str, note: str | None) -> dict:
    return {
        "format": setups.FORMAT,
        "name": name,
        "saved": datetime.now().astimezone().isoformat(timespec="seconds"),
        "note": note,
        "idn": STATE.idn or s.idn(),
        "host": s.host,
        **_read_setup(s),
    }


def _not_restored(saved: dict, setting: str) -> str | None:
    """Why a difference is left alone by restore_setup, or None."""
    parts = setting.split(".")
    if parts[0] == "channels" and parts[2] != "on" and not saved["channels"][parts[1]]["on"]:
        return "channel is off in the setup; only channels that are on are set"
    if setting == "trigger.mode" and saved["trigger"]["mode"] not in ("AUTO", "NORM"):
        return "run state STOP/SINGLE is not restored; use single_capture or set_trigger(mode=...)"
    return None


def _plan(now: dict, saved: dict) -> list[dict]:
    out = []
    for d in setups.differences(now, saved):
        why = _not_restored(saved, d["setting"])
        out.append({**d, "restore": why is None, **({"why_not": why} if why else {})})
    return out


def _apply_setup(s: Scope, saved: dict) -> list[str]:
    """Write the settings of ``saved`` that differ, stage by stage, reading
    each stage's settings again first: a probe change rescales V/div,
    channels on/off change the allowed memory depths, and each trigger type
    keeps its own level, slope and coupling. Returns the commands sent."""
    sent: list[str] = []

    def put(cmd: str) -> None:
        s.write(cmd)
        sent.append(cmd)

    def differs(query: str, want, number: bool = True) -> bool:
        got = s.query(query)
        return not setups.same(_num_or_none(got) if number else got, want)

    sc = saved["channels"]
    # 1. Channels on, then off: on/off decides the memory-depth set, and the
    # trigger source must be a channel that is on.
    for want in (True, False):
        for ch in CHANNELS:
            if sc[ch]["on"] == want and (s.query(f"{ch}:TRA?") == "ON") != want:
                put(f"{ch}:TRA {'ON' if want else 'OFF'}")
    # 2. Each channel that is on: probe before V/div (it rescales V/div), V/div before offset.
    for ch in CHANNELS:
        c = sc[ch]
        if not c["on"]:
            continue
        if c.get("probe_attenuation") is not None and differs(f"{ch}:ATTN?", c["probe_attenuation"]):
            put(f"{ch}:ATTN {c['probe_attenuation']:g}")
        if c.get("volts_per_div") is not None and differs(f"{ch}:VDIV?", c["volts_per_div"]):
            put(f"{ch}:VDIV {c['volts_per_div']:.6E}")
        if c.get("offset_v") is not None and differs(f"{ch}:OFST?", c["offset_v"]):
            put(f"{ch}:OFST {c['offset_v']:.6E}")
        if c.get("coupling") and differs(f"{ch}:CPL?", c["coupling"], number=False):
            put(f"{ch}:CPL {c['coupling']}")
        bwl = s.query("BWL?").split(",")
        if (dict(zip(bwl[0::2], bwl[1::2])).get(ch) == "ON") != c["bandwidth_limit_20mhz"]:
            put(f"BWL {ch},{'ON' if c['bandwidth_limit_20mhz'] else 'OFF'}")
    # 3. Time base.
    tb = saved["timebase"]
    if differs("TDIV?", tb["time_per_div_s"]):
        put(f"TDIV {_tdiv_token(tb['time_per_div_s'])}")
    if differs("TRDL?", tb["trigger_delay_s"]):
        put(f"TRDL {tb['trigger_delay_s']:.6E}")
    # 4. Acquisition, with the scope running (ignored while stopped); mode
    # first, since entering AVERAGE or HIGH_RES lowers the depth.
    acq = saved["acquisition"]
    acqw = s.query("ACQW?").split(",")
    mode_now = acqw[0]
    count_now = int(parse_number(acqw[1])) if mode_now == "AVERAGE" and len(acqw) > 1 else None
    mode_off = mode_now != acq["mode"] or (acq["mode"] == "AVERAGE" and count_now != acq.get("average_count"))
    if mode_off or s.query("MSIZ?") != acq["memory_depth"]:
        with _running(s):
            if mode_off:
                put(f"ACQW AVERAGE,{acq['average_count']}" if acq["mode"] == "AVERAGE" else f"ACQW {acq['mode']}")
            if s.query("MSIZ?") != acq["memory_depth"]:
                put(f"MSIZ {_depth_token(acq['memory_depth'])}")
    # 5. Trigger: type and source, then the type's condition, then the
    # source's coupling, level(s) and slope for that type.
    tr = saved["trigger"]
    ttype, pairs = _parse_trse(s.query("TRSE?"))
    if ttype != tr["type"] or pairs.get("SR") != tr["source"]:
        put(f"TRSE {tr['type']},SR,{tr['source']}")
        ttype, pairs = _parse_trse(s.query("TRSE?"))
    cond = tr.get("condition") or {}
    now_cond = {"HT": pairs.get("HT"), **{k: _num_or_none(pairs[k]) for k in ("HV", "HV2") if k in pairs}}
    if cond.get("HT") and any(not setups.same(now_cond.get(k), v) for k, v in cond.items()):
        cmd = f"TRSE {tr['type']},SR,{tr['source']},HT,{cond['HT']}"
        if cond.get("HV") is not None:
            cmd += f",HV,{cond['HV']:.6E}"  # bare seconds: R17 ignores unit suffixes
            if cond.get("HV2") is not None:
                cmd += f",HV2,{cond['HV2']:.6E}"
        put(cmd)
    src = tr["source"]
    if src in CHANNELS:
        if tr.get("coupling") and differs(f"{src}:TRCP?", tr["coupling"], number=False):
            put(f"{src}:TRCP {tr['coupling']}")
        levels = [("TRLV", tr.get("level_v")), ("TRLV2", tr.get("level2_v"))]
        # The high level can't go below the low one (measured): if the new
        # high level is under the present low level, set the low one first.
        if tr.get("level2_v") is not None:
            low_now = _num_or_none(s.query(f"{src}:TRLV2?"))
            if low_now is not None and tr["level_v"] < low_now:
                levels.reverse()
        for key, val in levels:
            if val is not None and differs(f"{src}:{key}?", val):
                put(f"{src}:{key} {val:.6E}")
        if tr.get("slope") and differs(f"{src}:TRSL?", tr["slope"], number=False):
            put(f"{src}:TRSL {tr['slope']}")
    # 6. Run mode, AUTO or NORMAL only.
    if tr.get("mode") in ("AUTO", "NORM") and s.query("TRMD?") != tr["mode"]:
        put(f"TRMD {tr['mode']}")
    return sent


@_tool("read", True)
def save_setup(name: str, note: str | None = None, overwrite: bool = False) -> dict:
    """Save the scope's core settings to <data_dir>/setups/<name>.json, to put
    back later with restore_setup. Covers each channel (on/off, probe, V/div,
    offset, coupling, 20 MHz limit), the time base, the acquisition (mode,
    average count, memory depth) and the trigger (mode, type, source,
    condition, level(s), slope, coupling). Not covered: display, cursors,
    measurements, math, decode. name: letters, digits, '.', '_', '-'."""
    nm = setups.check_name(name)

    def run(s: Scope) -> dict:
        rec = _setup_record(s, nm, note)
        p = setups.save(setups_dir(), nm, rec, overwrite)
        return {"name": nm, "path": str(p.resolve()), **{k: rec[k] for k in ("channels", "timebase", "acquisition", "trigger")}}

    return STATE.run(run)


@_tool("read", True)
def list_setups() -> dict:
    """The setups saved in <data_dir>/setups, newest first (including the
    undo-<time> snapshots restore_setup makes)."""
    return {"folder": str(setups_dir().resolve()), "setups": setups.listing(setups_dir())}


@_tool("config", False)
def restore_setup(name: str, apply: bool = False) -> dict:
    """Compare the scope with a saved setup (name from save_setup or
    list_setups, or a path to its .json) and, with apply=true, put it back.

    apply=false (default) only lists the differences, changing nothing.
    apply=true first saves the present settings as an undo snapshot
    (undo-<time>; restore that name to go back), then writes only the
    settings that differ, each checked by reading it back, and reports any
    that still differ. Order: channels on/off, each channel's probe, V/div,
    offset, coupling and bandwidth limit, the time base, the acquisition
    (the scope is set running for it, then put back), the trigger, and last
    the run mode. Settings of channels that are off in the setup are not
    written, and a STOP or SINGLE run state is not restored."""

    def run(s: Scope) -> dict:
        path, saved = setups.load(setups_dir(), name)
        now = _read_setup(s)
        plan = _plan(now, saved)
        out: dict = {"setup": path.stem, "path": str(path.resolve()), "saved": saved.get("saved")}
        if saved.get("note"):
            out["note"] = saved["note"]
        idn = STATE.idn or s.idn()
        if saved.get("idn") and saved["idn"].split(",")[1:2] != idn.split(",")[1:2]:
            raise ValueError(f"the setup was saved from {saved['idn']}, not this scope ({idn})")
        if not apply:
            out["differences"] = plan
            out["applied"] = False
            if any(d["restore"] for d in plan):
                out["next"] = "restore_setup(name, apply=true) to write the differences marked restore=true"
            return out
        if not any(d["restore"] for d in plan):
            out.update(applied=True, commands=[], differences_left=plan, undo=None)
            return out
        undo = setups.undo_name(setups_dir(), datetime.now())
        setups.save(setups_dir(), undo, {"format": setups.FORMAT, "name": undo,
                                         "saved": datetime.now().astimezone().isoformat(timespec="seconds"),
                                         "note": f"before restoring {path.stem}", "idn": idn, "host": s.host, **now})
        _settings_changed()
        sent = _apply_setup(s, saved)
        time.sleep(0.2)
        left = _plan(_read_setup(s), saved)
        out.update(applied=True, undo=undo, changed=[d for d in plan if d["restore"]], commands=sent)
        out["differences_left"] = left
        if any(d["restore"] for d in left):
            out.setdefault("warnings", []).append(
                f"{sum(d['restore'] for d in left)} setting(s) still differ after the restore: see differences_left"
            )
        return out

    return STATE.run(run)


# --- full tier --------------------------------------------------------------


@_tool("full", False)
def scpi_command(command: str) -> str:
    """Send one SCPI command that has no reply (full tier only). One command,
    no ';' chaining. For queries use scpi_query."""
    cmd = driver.check_command(command)
    if cmd.endswith("?"):
        raise ValueError("that is a query; use scpi_query")
    result = STATE.run(lambda s: s.write(cmd))
    _settings_changed()
    text = f"sent: {cmd}; {result.status}"
    if result.readback is not None:
        text += f", reads back {result.readback}"
    if result.note:
        text += f" ({result.note})"
    return text


def main() -> None:
    audit = _setup_audit_log()
    logging.getLogger(driver.AUDIT_LOGGER).info("server start tier=%s cwd=%s data_dir=%s", TIER, Path.cwd(), data_dir())
    log.info("siglent-mcp: tier %s, audit log %s", TIER, audit)
    mcp.run("stdio")
