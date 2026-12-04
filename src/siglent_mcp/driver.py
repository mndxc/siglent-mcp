"""SCPI driver for the SDS1000X-E over raw TCP (port 5025).

Phase 2 of the plan. Protocol facts come from the programming guide EN02E;
facts marked "measured" were checked on the user's SDS1104X-E
(firmware 8.3.6.1.37R8) on 2026-12-03.

Rules this module keeps (see CLAUDE.md):
- Binary blocks are read by their ``#9<length>`` header, never up to an LF:
  the data can contain 0x0A and 0x0D.
- LAN only, one TCP client: the scope serves a single client on port 5025,
  so :class:`Scope` holds one connection and closes it after an idle timeout.
- Only private-LAN addresses; every command sent goes to the audit log.
- Every command is checked (:meth:`Scope.write`): it is followed by ``*OPC?``
  so the next one waits until it has finished, and then the setting is read
  back and compared with the request. The scope reports no errors over SCPI:
  it ignores a command it refuses, so reading back is the only way to know.
- One process at a time: while its connection is open a :class:`Scope` holds
  an exclusive file lock for that address (:class:`ScopeLock`), so a second
  server or a script gets a clear "held by pid N" message instead of the
  silence a second TCP client gets, which looks like the SCPI hang.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import fcntl
import ipaddress
import json
import logging
import math
import os
import re
import socket
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

PORT = 5025
AUDIT_LOGGER = "siglent_mcp.audit"

# Codes per vertical division (guide p. 248).
CODES_PER_DIV = 25
# Horizontal divisions on the SDS1000X-E grid (guide p. 249; datasheet p. 14).
HORIZONTAL_DIVS = 14

_audit = logging.getLogger(AUDIT_LOGGER)
_NUMBER = re.compile(r"^\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*([a-zA-Z/]*)")
_SUFFIX = {"n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9}


class ScopeError(Exception):
    """The scope did not answer as expected, or the connection failed."""


class UnsafeCommand(ValueError):
    """A command was rejected by the safety checks before being sent."""


# --- safety -----------------------------------------------------------------


def check_host(host: str) -> str:
    """Resolve ``host`` and return its IPv4 address if it is private, else raise.

    Loopback counts as private (the fake scope in the tests runs on it).
    """
    try:
        addr = socket.gethostbyname(host)
    except OSError as e:
        raise UnsafeCommand(f"cannot resolve {host!r}: {e}") from e
    ip = ipaddress.ip_address(addr)
    if not (ip.is_private or ip.is_loopback) or ip.is_multicast or ip.is_unspecified:
        raise UnsafeCommand(f"{host} ({addr}) is not a private-LAN address")
    return addr


def check_command(cmd: str) -> str:
    """Reject newlines, other control characters and ``;`` (command chaining)."""
    if not cmd or not cmd.strip():
        raise UnsafeCommand("empty command")
    for ch in cmd:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            raise UnsafeCommand(f"control character {ch!r} in command")
    if ";" in cmd:
        raise UnsafeCommand("';' is not allowed (one command at a time)")
    if not cmd.isascii():
        raise UnsafeCommand("non-ASCII character in command")
    return cmd.strip()


def check_query(cmd: str) -> str:
    """A pass-through query must be safe and end in ``?``."""
    cmd = check_command(cmd)
    if not cmd.endswith("?"):
        raise UnsafeCommand("only queries ending in '?' are allowed")
    return cmd


# --- parsing ----------------------------------------------------------------


def parse_number(text: str) -> float:
    """Parse a numeric reply such as ``1.00E+09``, ``2.80E+04`` or ``1.4M``.

    With ``CHDR OFF`` replies are bare numbers (measured), but a unit or an
    SI multiplier is tolerated in case a command ignores CHDR.
    """
    m = _NUMBER.match(text)
    if not m:
        raise ScopeError(f"expected a number, got {text!r}")
    value = float(m.group(1))
    # A multiplier is a prefix letter followed by a unit, or a letter alone
    # ("1.4M" from MSIZ?). Bare units such as "V", "S" or "Sa/s" are ignored.
    return value * _SUFFIX.get(m.group(2)[:1], 1.0)


# --- write verification -----------------------------------------------------

# Commands with an argument but no query form to read it back. A query the
# scope doesn't know gets no reply (measured), which costs a timeout and a
# reconnect, so these are skipped. Anything else is read back; a header that
# turns out to have no query is remembered by the Scope (see Scope.write).
NO_READBACK = frozenset({"PACU"})

# Pause between a command and the *OPC? that follows it. Measured on firmware
# 6.1.37R17 (2026-12-03): when the command and *OPC? reach the scope in one TCP
# segment, the command's value is misread as its minimum (TDIV 100US -> 1 ns,
# C1:VDIV 1V -> 500 uV), with no error. Wrong 17/30 with no gap, 1/30 at 1 ms,
# 0/30 at 2 ms or more. R8 did not do this. 50 ms leaves room for Wi-Fi jitter.
COMMAND_GAP_S = 0.05

# Read-back values that also count as a match. After TRMD SINGLE triggers,
# TRMD? reads STOP (measured).
EQUIVALENT = {("TRMD", "SINGLE"): {"STOP"}}

# Known reasons a setting doesn't take, shown with a mismatch.
_STOPPED_HINT = (
    "The scope ignores {} while stopped (it shows 'please exit stop mode' for a moment; "
    "measured 2026-12-03). Set it running (TRMD AUTO) first."
)
HINTS = {
    "MSIZ": _STOPPED_HINT.format("MSIZ") + " It also ignores a depth from the wrong set: "
    "14K/140K/1.4M/14M with one channel per pair (C1/C2, C3/C4) on, 7K/70K/700K/7M with "
    "both channels of a pair on; and above 1.4M (700K with a pair) in AVERAGE or HIGH_RES mode.",
    "ACQW": _STOPPED_HINT.format("ACQW"),
    "AVGA": _STOPPED_HINT.format("AVGA") + " Counts are 4, 16, 32, 64, 128, 256, 512, 1024.",
}

# Relative tolerance for numbers: the scope replies with 3 significant figures
# (e.g. 5.00E-01), so rounding alone can differ by up to 0.5 %.
REL_TOL = 0.006

_VALUE = re.compile(r"^\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*([A-Za-z/%]*)\s*$")
_UNITS = ("SA/S", "PTS", "HZ", "S", "V", "A", "W", "%")
_PREFIX = {"N": 1e-9, "U": 1e-6, "M": 1e-3, "K": 1e3, "G": 1e9}

_journal = threading.local()


def parse_value(token: str) -> float | None:
    """A number from a command argument or a reply, or None if it isn't one.

    Handles bare numbers (``5.00E-05``), SCPI units with a prefix (``50US``,
    ``1MS``, ``100MV``: M is milli before a unit) and a bare multiplier
    (``1.4M``, ``14K`` from MSIZ: M alone is mega).
    """
    m = _VALUE.match(token)
    if not m:
        return None
    value, suffix = float(m.group(1)), m.group(2).upper()
    if not suffix:
        return value
    for unit in _UNITS:
        if suffix.endswith(unit):
            prefix = suffix[: -len(unit)]
            if not prefix:
                return value
            return value * _PREFIX[prefix] if prefix in _PREFIX else None
    if suffix == "M":
        return value * 1e6
    if suffix in ("K", "G"):
        return value * _PREFIX[suffix]
    return None


def _same_token(want: str, got: str) -> bool:
    if want == got:
        return True
    a, b = parse_value(want), parse_value(got)
    if a is None or b is None:
        return False
    return math.isclose(a, b, rel_tol=REL_TOL, abs_tol=1e-15)


def _split(text: str) -> list[str]:
    return [t.strip().upper() for t in text.split(",")]


def values_match(header: str, requested: str, reply: str) -> bool:
    """Does the read-back ``reply`` show the ``requested`` argument took?

    Comparison is case-insensitive, item by item for comma lists, and numbers
    match within :data:`REL_TOL`. A request that is a subset of key,value
    pairs also matches: ``BWL C4,ON`` against ``C1,OFF,…,C4,ON``, with or
    without a leading item (``TRSE EDGE,SR,C4`` against ``EDGE,SR,C4,HT,OFF``).
    """
    want, got = _split(requested), _split(reply)
    if len(want) == 1 and len(got) == 1:
        alt = EQUIVALENT.get((header.split(":")[-1].upper(), want[0]), set())
        return _same_token(want[0], got[0]) or got[0] in alt
    if len(want) == len(got) and all(map(_same_token, want, got)):
        return True
    for lead in (0, 1):
        w, g = want[lead:], got[lead:]
        if lead and not (want and got and _same_token(want[0], got[0])):
            continue
        if len(w) % 2 or len(g) % 2 or not w:
            continue
        pairs = dict(zip(g[0::2], g[1::2]))
        if all(k in pairs and _same_token(v, pairs[k]) for k, v in zip(w[0::2], w[1::2])):
            return True
    return False


@dataclass
class WriteResult:
    """What happened to one command.

    status: ``confirmed`` (read back as requested), ``changed`` (the scope
    holds a different value: it refused, clamped or rounded the request),
    ``unverified`` (the setting has no query form) or ``skipped`` (an action
    such as STOP, or a command known to have no read-back).
    """

    command: str
    status: str
    readback: str | None = None
    note: str | None = None

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}


@contextlib.contextmanager
def record_writes():
    """Collect the :class:`WriteResult` of every write made in this thread."""
    prev = getattr(_journal, "items", None)
    items: list[WriteResult] = []
    _journal.items = items
    try:
        yield items
    finally:
        _journal.items = prev


def decode_codes(data: bytes) -> np.ndarray:
    """Raw ``WF? DAT2`` bytes → signed int8 codes (byte > 127 means byte − 256)."""
    return np.frombuffer(data, dtype=np.int8)


def codes_to_volts(codes: np.ndarray, vdiv: float, ofst: float) -> np.ndarray:
    """``V = code × VDIV/25 − OFST`` (guide p. 248)."""
    return codes.astype(np.float64) * (vdiv / CODES_PER_DIV) - ofst


def sample_times(n: int, tdiv: float, sara: float, trdl: float) -> np.ndarray:
    """Time of each point, with the trigger at t = 0.

    The guide gives ``t0 = −TDIV × 14/2`` and spacing ``1/SARA`` but leaves
    out the delay. Measured on the SDS1104X-E (2026-12-03): with TRDL = +2 µs
    the trigger edge sits at +2 µs on the uncorrected axis, so the delay is
    subtracted: ``t[i] = −TDIV × 7 − TRDL + i / SARA``.
    """
    t0 = -tdiv * HORIZONTAL_DIVS / 2 - trdl
    return t0 + np.arange(n, dtype=np.float64) / sara


# --- waveform ---------------------------------------------------------------


@dataclass
class Waveform:
    channel: str
    t: np.ndarray  # seconds, trigger at 0
    v: np.ndarray  # volts at the probe tip (VDIV already includes ATTN)
    codes: np.ndarray  # raw int8 codes, kept for re-scaling
    settings: dict = field(default_factory=dict)
    timestamp: str = ""

    @property
    def n(self) -> int:
        return len(self.v)


# --- connection -------------------------------------------------------------


# --- one process per scope ------------------------------------------------------


def lock_dir() -> Path:
    """Where the scope locks live: ``SIGLENT_LOCK_DIR`` or ``~/.local/state/siglent-mcp/locks``."""
    return Path(os.environ.get("SIGLENT_LOCK_DIR") or "~/.local/state/siglent-mcp/locks").expanduser()


class ScopeBusy(ScopeError):
    """Another process holds the scope's lock."""


class ScopeLock:
    """An exclusive ``flock`` on ``<lock_dir>/scope-<addr>-<port>.lock``.

    The scope serves one TCP client and sends a second one nothing, which
    looks just like its SCPI hang (2026-12-03). The lock makes a second
    process say who holds the scope instead. The kernel drops it when the
    holder exits, so a crashed process leaves no stale lock. The file holds
    the holder's pid, working directory and start time, for the message.
    """

    def __init__(self, addr: str, port: int, folder: Path | None = None) -> None:
        self.path = (folder or lock_dir()) / f"scope-{addr}-{port}.lock"
        self.addr, self.port = addr, port
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self, wait_s: float = 0.0) -> None:
        if self._fd is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        deadline = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    info = _read_lock_info(fd)
                    os.close(fd)
                    raise ScopeBusy(busy_message(self.addr, self.port, info)) from None
                time.sleep(0.1)
        os.ftruncate(fd, 0)
        os.pwrite(fd, json.dumps({
            "pid": os.getpid(), "cwd": os.getcwd(), "host": self.addr, "port": self.port,
            "since": datetime.now().astimezone().isoformat(timespec="seconds"),
        }).encode(), 0)
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            os.ftruncate(fd, 0)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_lock_info(fd: int) -> dict:
    try:
        return json.loads(os.pread(fd, 4096, 0) or b"{}")
    except (OSError, ValueError):
        return {}


def busy_message(addr: str, port: int, info: dict) -> str:
    who = f"pid {info['pid']}" if info.get("pid") else "another process"
    if info.get("cwd"):
        who += f" (started in {info['cwd']})"
    since = f", connected since {info['since']}" if info.get("since") else ""
    return (
        f"the scope at {addr}:{port} is in use by {who}{since}. It serves one client at a time. "
        "A siglent-mcp server lets go 30 s after its last command; a script when it ends. "
        "Try again then, or end that process."
    )


def lock_holders(folder: Path | None = None) -> list[dict]:
    """Locks other processes hold now: ``[{"host", "port", "pid", ...}]``."""
    out = []
    d = folder or lock_dir()
    if not d.is_dir():
        return out
    for p in sorted(d.glob("scope-*.lock")):
        try:
            fd = os.open(p, os.O_RDWR)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        except BlockingIOError:
            out.append(_read_lock_info(fd))
        finally:
            os.close(fd)
    return out


class Scope:
    """One TCP connection to the scope, opened on demand and closed when idle.

    Thread-safe: every exchange holds a lock, because the scope cannot tell
    interleaved replies apart.
    """

    def __init__(
        self,
        host: str,
        port: int = PORT,
        timeout: float = 10.0,
        idle_timeout: float | None = 30.0,
        readback_timeout: float = 1.0,
        handshake_timeout: float = 3.0,
        lock_wait_s: float = 2.0,
    ) -> None:
        self.addr = check_host(host)
        self.host = host
        self.port = port
        self.timeout = timeout
        self.idle_timeout = idle_timeout
        # A read-back query comes after *OPC?, so the setting is already in
        # place and the reply is quick; no reply means there is no query form.
        self.readback_timeout = readback_timeout
        self.handshake_timeout = handshake_timeout
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._lock = threading.RLock()
        self._idle_timer: threading.Timer | None = None
        self._no_query: set[str] = set()  # headers seen without a query form
        self._plock = ScopeLock(self.addr, port)
        # A short wait covers a process that is just letting go.
        self.lock_wait_s = lock_wait_s

    # connection management

    @property
    def connected(self) -> bool:
        return self._sock is not None

    def connect(self) -> None:
        with self._lock:
            if self._sock is not None:
                return
            self._plock.acquire(self.lock_wait_s)
            try:
                self._sock = socket.create_connection((self.addr, self.port), timeout=self.timeout)
            except OSError as e:
                self._sock = None
                self._plock.release()
                raise ScopeError(f"cannot connect to {self.addr}:{self.port}: {e}") from e
            self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._buf.clear()
            _audit.info("connect %s:%d", self.addr, self.port)
            # Bare numbers in replies (guide p. 24). CHDR is a global setting
            # that persists on the scope (measured), so set it on every connect.
            self._send("CHDR OFF")
            time.sleep(COMMAND_GAP_S)
            # The scope serves one client: a second one can connect but gets
            # no replies. *OPC? tells that apart from a scope that's working.
            try:
                self._opc(timeout=self.handshake_timeout)
            except ScopeError as e:
                self.close()
                raise ScopeError(
                    f"connected to {self.addr}:{self.port} but the scope doesn't answer ({e}). "
                    "It serves one client at a time, so another program probably holds the "
                    "connection: close it. If nothing else is connected, the scope's SCPI "
                    "service is stuck: power-cycle the scope (seen 2026-12-03)."
                ) from e

    def close(self) -> None:
        with self._lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
            if self._sock is not None:
                try:
                    self._sock.close()
                finally:
                    self._sock = None
                    self._buf.clear()
                    _audit.info("disconnect %s:%d", self.addr, self.port)
            self._plock.release()

    def __enter__(self) -> Scope:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _touch(self) -> None:
        """Restart the idle timer after an exchange."""
        if self.idle_timeout is None:
            return
        if self._idle_timer is not None:
            self._idle_timer.cancel()
        self._idle_timer = threading.Timer(self.idle_timeout, self._idle_close)
        self._idle_timer.daemon = True
        self._idle_timer.start()

    def _idle_close(self) -> None:
        # Don't block if an exchange is in progress; it will restart the timer.
        if self._lock.acquire(blocking=False):
            try:
                self.close()
            finally:
                self._lock.release()

    # low-level I/O

    def _send(self, cmd: str) -> None:
        assert self._sock is not None
        _audit.info("send %s", cmd)
        try:
            self._sock.sendall(cmd.encode("ascii") + b"\n")
        except OSError as e:
            self.close()
            raise ScopeError(f"send failed: {e}") from e

    def _fill(self, timeout: float | None = None) -> int:
        """Receive more bytes into the buffer. Returns how many arrived."""
        assert self._sock is not None
        self._sock.settimeout(self.timeout if timeout is None else timeout)
        try:
            chunk = self._sock.recv(1 << 20)
        except TimeoutError as e:
            raise ScopeError("timed out waiting for the scope") from e
        except OSError as e:
            raise ScopeError(f"receive failed: {e}") from e
        if not chunk:
            raise ScopeError("the scope closed the connection")
        self._buf += chunk
        return len(chunk)

    def _take(self, n: int) -> bytes:
        while len(self._buf) < n:
            self._fill()
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _read_line(self, timeout: float | None = None) -> str:
        """Read a text reply up to LF. Only for text replies, never for blocks."""
        while (i := self._buf.find(b"\n")) < 0:
            self._fill(timeout)
        line = bytes(self._buf[:i])
        del self._buf[: i + 1]
        return line.decode("ascii", errors="replace").strip()

    def _read_block(self) -> tuple[bytes, bytes]:
        """Read ``<prefix>#<d><d digits length><data>`` plus the ``0A 0A`` end.

        Returns ``(prefix, data)``. The length header decides how many bytes
        are read; LF inside the data is just data.
        """
        while (i := self._buf.find(b"#")) < 0:
            self._fill()
        prefix = bytes(self._buf[:i])
        del self._buf[:i]
        hdr = self._take(2)
        if not hdr[1:2].isdigit() or hdr[1:2] == b"0":
            raise ScopeError(f"bad block header {hdr!r}")
        ndigits = int(hdr[1:2])
        length_txt = self._take(ndigits)
        if not length_txt.isdigit():
            raise ScopeError(f"bad block length {length_txt!r}")
        data = self._take(int(length_txt))
        # The block ends with 0A 0A (guide p. 248; measured).
        end = self._take(2)
        if end != b"\n\n":
            raise ScopeError(f"block did not end with 0A 0A: {end!r}")
        return prefix, data

    def _exchange(self, fn):
        """Run one request/response under the lock; drop the link on errors.

        After a failed read the stream position is unknown, so the only safe
        recovery is a fresh connection.
        """
        with self._lock:
            self.connect()
            try:
                return fn()
            except ScopeError:
                self.close()
                raise
            finally:
                if self._sock is not None:
                    self._touch()

    # public I/O

    def _opc(self, timeout: float | None = None) -> None:
        """``*OPC?``: wait until the scope has finished the commands before it.

        Measured: it answers ``1`` once a command is done (0.62 s after a
        TDIV change). siglent-sds-mcp found that an SDS1202X-E drops a command
        that arrives while the previous one is still being applied.
        """
        self._send("*OPC?")
        reply = self._read_line(timeout)
        if reply != "1":
            raise ScopeError(f"unexpected reply to *OPC?: {reply!r}")

    def _command(self, cmd: str) -> None:
        """Send a command and wait for it to finish. Call inside an exchange."""
        self._send(cmd)
        time.sleep(COMMAND_GAP_S)  # see COMMAND_GAP_S: don't let *OPC? share its segment
        self._opc()

    def write(self, cmd: str, verify: bool = True) -> WriteResult:
        """Send a command, wait for it to finish, and check that it took.

        The scope sends no error for a command it refuses: it just ignores it
        (MSIZ while stopped, for one). So after ``*OPC?`` the setting is read
        back with ``<header>?`` and compared with the argument. The result is
        also added to the :func:`record_writes` journal of this thread.
        """
        cmd = check_command(cmd)
        parts = cmd.split(None, 1)
        header, arg = parts[0], (parts[1] if len(parts) > 1 else "")
        key = header.upper()

        def run() -> WriteResult:
            self._command(cmd)
            if not verify or not arg or key.split(":")[-1] in NO_READBACK:
                note = "action: nothing to read back" if not arg else None
                return WriteResult(cmd, "skipped", note=note)
            if key in self._no_query:
                return WriteResult(cmd, "unverified", note=f"{header}? gets no reply")
            self._send(f"{header}?")
            try:
                reply = self._read_line(self.readback_timeout)
            except ScopeError:
                # No query form. The stream position is unknown if a late
                # reply comes, so start a fresh connection next time.
                self._no_query.add(key)
                self.close()
                return WriteResult(cmd, "unverified", note=f"{header}? gets no reply")
            if values_match(header, arg, reply):
                return WriteResult(cmd, "confirmed", readback=reply)
            # Firmware 6.1.37R17 occasionally misreads a value even with the
            # COMMAND_GAP_S pause (1 in about 135 writes, measured 2026-12-03).
            # Setting commands are safe to repeat; a real clamp reads back the
            # same way twice.
            first = reply
            self._command(cmd)
            self._send(f"{header}?")
            reply = self._read_line(self.readback_timeout)
            if values_match(header, arg, reply):
                _audit.warning("retry %s: first read back %s, then confirmed", cmd, first)
                return WriteResult(cmd, "confirmed", readback=reply, note=f"took on the second try (first read back {first})")
            hint = HINTS.get(key.split(":")[-1])
            return WriteResult(cmd, "changed", readback=reply, note=hint)

        result = self._exchange(run)
        level = logging.INFO if result.status in ("confirmed", "skipped") else logging.WARNING
        _audit.log(level, "check %s: %s%s", cmd, result.status, f" ({result.readback})" if result.readback else "")
        items = getattr(_journal, "items", None)
        if items is not None:
            items.append(result)
        return result

    def command(self, cmd: str) -> None:
        """Send a command and wait for ``*OPC?``, without reading it back.

        For loops that check the result another way (the watch loop asks
        ``TRMD?`` and skips repeated frames). Use :meth:`write` otherwise.
        """
        cmd = check_command(cmd)
        self._exchange(lambda: self._command(cmd))

    def query(self, cmd: str) -> str:
        """Send a query and return its text reply (stripped)."""
        cmd = check_command(cmd)

        def run():
            self._send(cmd)
            return self._read_line()

        return self._exchange(run)

    def query_number(self, cmd: str) -> float:
        return parse_number(self.query(cmd))

    def read_block(self, cmd: str) -> bytes:
        """Send a query whose reply is a ``#9`` binary block; return the data."""
        cmd = check_command(cmd)

        def run():
            self._send(cmd)
            return self._read_block()[1]

        return self._exchange(run)

    # scope operations

    def idn(self) -> str:
        return self.query("*IDN?")

    def waveform_settings(self, channel: int | str) -> dict:
        """The scaling a record of ``channel`` needs, and ``WFSU`` set to the
        full record. Read once and pass to :meth:`read_waveform` to read many
        frames without asking again."""
        ch = _channel_name(channel)

        def run():
            settings = {}
            for key, cmd in (
                ("vdiv", f"{ch}:VDIV?"),
                ("ofst", f"{ch}:OFST?"),
                ("tdiv", "TDIV?"),
                ("sara", "SARA?"),
                ("trdl", "TRDL?"),
                ("attn", f"{ch}:ATTN?"),
            ):
                self._send(cmd)
                settings[key] = parse_number(self._read_line())
            self._command("WFSU SP,0,NP,0,FP,0")
            return settings

        settings = self._exchange(run)
        if settings["sara"] <= 0:
            raise ScopeError(f"bad sample rate {settings['sara']}")
        return settings

    def get_waveform(self, channel: int | str) -> Waveform:
        """Read the full record of one analog channel, scaled to volts and seconds."""
        with self._lock:
            return self.read_waveform(channel, self.waveform_settings(channel))

    def read_waveform(self, channel: int | str, settings: dict) -> Waveform:
        """Read one record with scaling from :meth:`waveform_settings`."""
        ch = _channel_name(channel)

        def run():
            stamp = datetime.now(timezone.utc).isoformat()
            self._send(f"{ch}:WF? DAT2")
            _, data = self._read_block()
            return stamp, data

        stamp, data = self._exchange(run)
        codes = decode_codes(data)
        return Waveform(
            channel=ch,
            t=sample_times(len(codes), settings["tdiv"], settings["sara"], settings["trdl"]),
            v=codes_to_volts(codes, settings["vdiv"], settings["ofst"]),
            codes=codes,
            settings=settings,
            timestamp=stamp,
        )

    def screenshot(self) -> bytes:
        """Return the screen as PNG bytes.

        ``SCDP`` replies with a bare BMP file (no ``#`` block header); the BMP
        header's file-size field says how many bytes to read. Measured: an
        800×480 16-bit BMP of 768066 bytes, followed by one LF.
        """

        def run():
            self._send("SCDP")
            head = self._take(6)
            if head[:2] != b"BM":
                raise ScopeError(f"screen dump is not a BMP: {head[:2]!r}")
            size = int.from_bytes(head[2:6], "little")
            if not 54 <= size <= 16 << 20:
                raise ScopeError(f"implausible BMP size {size}")
            body = head + self._take(size - 6)
            # Drop the trailing LF if it arrives promptly.
            if not self._buf:
                try:
                    self._fill(timeout=0.3)
                except ScopeError:
                    pass
            if self._buf[:1] == b"\n":
                del self._buf[:1]
            return body

        bmp = self._exchange(run)
        return bmp_to_png(bmp)


def bmp_to_png(bmp: bytes) -> bytes:
    import io

    from PIL import Image

    with Image.open(io.BytesIO(bmp)) as im:
        out = io.BytesIO()
        im.convert("RGB").save(out, format="PNG", optimize=True)
        return out.getvalue()


def _channel_name(channel: int | str) -> str:
    s = str(channel).strip().upper()
    if s.isdigit():
        s = "C" + s
    if s not in ("C1", "C2", "C3", "C4"):
        raise ValueError(f"channel must be 1–4 or C1–C4, got {channel!r}")
    return s


# --- discovery --------------------------------------------------------------


def local_ipv4() -> str:
    """The Mac's address on the interface that carries the default route.

    Connecting a UDP socket only picks a route; no packet is sent.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]


def subnet_hosts(ip: str | None = None) -> list[str]:
    """Every host address in the /24 around ``ip`` (default: :func:`local_ipv4`)."""
    ip = ip or local_ipv4()
    net = ipaddress.ip_network(f"{ip}/24", strict=False)
    return [str(h) for h in net.hosts() if str(h) != ip]


def probe_idn(host: str, port: int = PORT, timeout: float = 1.0) -> str | None:
    """Open a connection, ask ``*IDN?``, close. Returns the reply or None."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            s.sendall(b"*IDN?\n")
            buf = b""
            deadline = time.monotonic() + timeout * 2
            while b"\n" not in buf and time.monotonic() < deadline:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
            return buf.split(b"\n")[0].decode("ascii", errors="replace").strip() or None
    except OSError:
        return None


def discover(
    hosts: list[str] | None = None,
    port: int = PORT,
    connect_timeout: float = 0.5,
    workers: int = 64,
    silent: list[str] | None = None,
) -> tuple[str, str] | None:
    """Find a Siglent scope: scan ``hosts`` (default: the local /24) on ``port``.

    Returns ``(host, idn)`` for the first host whose ``*IDN?`` contains
    "Siglent", or None. Only private addresses are scanned. Hosts with the
    port open that send no reply at all are added to ``silent``: a scope that
    another client holds looks like that.
    """
    hosts = hosts if hosts is not None else subnet_hosts()
    candidates = []
    for h in hosts:
        try:
            candidates.append(check_host(h))
        except UnsafeCommand:
            continue

    def port_open(h: str) -> str | None:
        try:
            with socket.create_connection((h, port), timeout=connect_timeout):
                return h
        except OSError:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        open_hosts = [h for h in pool.map(port_open, candidates) if h]

    for h in open_hosts:
        idn = probe_idn(h, port)
        if idn is None and silent is not None:
            silent.append(h)
        if idn and "siglent" in idn.lower():
            _audit.info("discover found %s: %s", h, idn)
            return h, idn
    return None
