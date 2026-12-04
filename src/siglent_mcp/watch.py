"""Watching for rare events: repeat acquisitions in a background thread and
save the frames that meet a condition (Phase 6 item 3 of the plan).

Each frame is taken by stop-and-read: set the scope running, stop it, check
that ``TRMD?`` reads STOP, then read each channel. Measured on firmware
6.1.37R17 (2026-12-03) at 14K points: 6.4–6.5 frames per second. Reading
the scope's history frames (``HSMD ON``, ``FRAM n``, ``WF?``) was slower,
5.1–5.3 frames per second with 2 s of recording per 60 frames, because the
scope takes about 80 ms to switch to each frame; so history isn't used.

Waveforms never leave this module except as NPZ files: a matching frame is
saved under the job's folder, with ``summary.json`` beside it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import analysis, driver
from .captures import save_capture
from .driver import Scope, ScopeError

log = logging.getLogger("siglent_mcp.audit")

# Hard limits, whatever a caller asks for.
MAX_DURATION_S = 3600.0
MAX_FRAMES = 100_000
MAX_MATCHES = 100
# Shortest extra time the scope runs before each stop. The scope already runs
# for driver.COMMAND_GAP_S (50 ms) while the run command waits for *OPC?.
MIN_DWELL_S = 0.0


@dataclass
class WatchJob:
    id: str
    folder: Path
    channels: list[str]
    check_channel: str
    condition: dict
    run_mode: str  # AUTO or NORM while watching
    max_duration_s: float
    max_frames: int
    max_matches: int
    label: str | None = None
    state: str = "starting"  # starting, running, finished, stopped, failed
    stop_reason: str | None = None
    error: str | None = None
    started_utc: str = ""
    ended_utc: str | None = None
    frames: int = 0  # frames checked against the condition
    repeated: int = 0  # stops that gave the same frame as before (no new trigger)
    empty: int = 0  # frames with no data
    matches: list[dict] = field(default_factory=list)
    restore: dict = field(default_factory=dict)
    _t0: float = 0.0
    _t_end: float | None = None
    _stop: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def running(self) -> bool:
        return self.state in ("starting", "running")

    def elapsed(self) -> float:
        end = self._t_end if self._t_end is not None else time.monotonic()
        return end - self._t0 if self._t0 else 0.0

    def summary(self, last: int = 10) -> dict:
        with self._lock:
            el = self.elapsed()
            out = {
                "id": self.id,
                "state": self.state,
                "folder": str(self.folder.resolve()),
                "condition": self.condition,
                "check_channel": self.check_channel,
                "channels_saved": self.channels,
                "run_mode": self.run_mode,
                "limits": {
                    "max_duration_s": self.max_duration_s,
                    "max_frames": self.max_frames,
                    "max_matches": self.max_matches,
                },
                "started_utc": self.started_utc,
                "elapsed_s": round(el, 1),
                "frames_checked": self.frames,
                "frames_per_s": round(self.frames / el, 2) if el > 0 else None,
                "repeated_frames_skipped": self.repeated,
                "empty_frames_skipped": self.empty,
                "matches": len(self.matches),
                "recent_matches": self.matches[-last:],
            }
            if self.label:
                out["label"] = self.label
            if self.ended_utc:
                out["ended_utc"] = self.ended_utc
                out["stop_reason"] = self.stop_reason
                out["restore"] = self.restore
            if self.error:
                out["error"] = self.error
            return out

    def write_summary(self) -> None:
        data = self.summary(last=MAX_MATCHES)
        data["all_matches"] = data.pop("recent_matches")
        tmp = self.folder / "summary.json.part"
        tmp.write_text(json.dumps(data, indent=1))
        tmp.replace(self.folder / "summary.json")


def new_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]


def run_job(job: WatchJob, scope: Scope, meta: dict, settings_snapshot, on_done) -> None:
    """The watch loop, run in its own thread. ``settings_snapshot(scope)``
    returns the settings to compare before and after; ``on_done(job)`` is
    called last, whatever happens."""
    found_mode = None
    before = None
    final = "failed"
    try:
        job._t0 = time.monotonic()
        job.started_utc = datetime.now(timezone.utc).isoformat()
        job.folder.mkdir(parents=True, exist_ok=True)
        before = settings_snapshot(scope)
        found_mode = scope.query("TRMD?")
        settings = {ch: scope.waveform_settings(ch) for ch in job.channels}
        first = settings[job.channels[0]]
        # Run long enough for at least one sweep (14 divisions) to finish;
        # the pause before *OPC? already counts.
        dwell = max(MIN_DWELL_S, first["tdiv"] * 14 * 1.2 - driver.COMMAND_GAP_S)
        job.state = "running"
        job.write_summary()
        prev_digest = None
        last_write = time.monotonic()
        deadline = job._t0 + job.max_duration_s
        while True:
            if job._stop.is_set():
                job.stop_reason = "watch_stop"
                break
            if time.monotonic() >= deadline:
                job.stop_reason = f"max_duration_s ({job.max_duration_s:g} s)"
                break
            if job.frames >= job.max_frames:
                job.stop_reason = f"max_frames ({job.max_frames})"
                break
            if len(job.matches) >= job.max_matches:
                job.stop_reason = f"max_matches ({job.max_matches})"
                break
            scope.command(f"TRMD {job.run_mode}")
            if dwell > 0:
                time.sleep(dwell)
            scope.command("STOP")
            if scope.query("TRMD?") != "STOP":
                raise ScopeError("the scope did not stop when asked (TRMD? does not read STOP)")
            wfs = [scope.read_waveform(ch, settings[ch]) for ch in job.channels]
            check = next(w for w in wfs if w.channel == job.check_channel)
            if check.n < 2:
                with job._lock:
                    job.empty += 1
                continue
            digest = hashlib.blake2b(b"".join(w.codes.tobytes() for w in wfs), digest_size=16).digest()
            if digest == prev_digest:
                with job._lock:
                    job.repeated += 1
                continue
            prev_digest = digest
            s = check.settings
            reason = analysis.check_condition(
                check.v, float(check.t[0]), 1.0 / s["sara"], s["vdiv"] / 25, job.condition
            )
            with job._lock:
                job.frames += 1
                n = job.frames
            if reason:
                when = datetime.now(timezone.utc)
                name = f"match-{len(job.matches) + 1:03d}_frame-{n:06d}.npz"
                fmeta = {
                    **meta,
                    "captured_utc": when.isoformat(),
                    "label": job.label,
                    "watch_id": job.id,
                    "frame": n,
                    "condition": job.condition,
                    "reason": reason,
                    "settings": {w.channel: w.settings for w in wfs},
                    "time_formula": "t = t0 + i*dt; t0 = -TDIV*7 - TRDL (trigger at t = 0)",
                    "volt_formula": "V = code * VDIV/25 - OFST",
                }
                path = save_capture(job.folder / name, wfs, fmeta)
                with job._lock:
                    job.matches.append(
                        {"frame": n, "time_utc": when.isoformat(), "path": str(path.resolve()), "reason": reason}
                    )
                log.info("watch %s match %d: %s", job.id, len(job.matches), reason)
                job.write_summary()
            elif time.monotonic() - last_write > 5:
                job.write_summary()
                last_write = time.monotonic()
        final = "stopped" if job.stop_reason == "watch_stop" else "finished"
    except Exception as e:  # noqa: BLE001 - any failure ends the job and is reported
        final = "failed"
        job.error = f"{type(e).__name__}: {e}"
        job.stop_reason = "error"
        log.warning("watch %s failed: %s", job.id, job.error)
    finally:
        job._t_end = time.monotonic()
        job.ended_utc = datetime.now(timezone.utc).isoformat()
        job.restore = _restore(scope, found_mode, before, settings_snapshot)
        # The state changes last, so a caller that sees the job ended also
        # sees how the scope was put back.
        job.state = final
        try:
            job.write_summary()
        except OSError:
            pass
        on_done(job)


def _restore(scope: Scope, found_mode: str | None, before: dict | None, settings_snapshot) -> dict:
    """Put the run state back as it was found and compare the settings."""
    out: dict = {}
    try:
        if found_mode in ("AUTO", "NORM"):
            r = scope.write(f"TRMD {found_mode}")
            out["run_state"] = f"set back to {found_mode} ({r.status})"
        elif found_mode == "SINGLE":
            r = scope.write("TRMD SINGLE")
            out["run_state"] = f"re-armed SINGLE ({r.status})"
        elif found_mode == "STOP":
            scope.command("STOP")
            out["run_state"] = "left stopped, on the last watched frame"
        else:
            out["run_state"] = "unknown at start; not changed"
        if before is not None:
            after = settings_snapshot(scope)
            diff = {k: {"before": before[k], "after": after.get(k)} for k in before if after.get(k) != before[k]}
            out["settings_unchanged"] = not diff
            if diff:
                out["settings_changed"] = diff
    except Exception as e:  # noqa: BLE001
        out["error"] = f"could not restore: {type(e).__name__}: {e}"
    return out
