"""A fake SDS1104X-E on 127.0.0.1 for driver tests.

Replies follow what the real scope sent on 2026-12-03 (firmware
8.3.6.1.37R8): with ``CHDR OFF`` numbers come back bare (``1.00E+09``),
``C<n>:WF? DAT2`` returns ``DAT2,#9<len><data>\\n\\n``, and ``SCDP`` returns a
bare BMP followed by one LF.

Like the real scope, it serves one client at a time.
"""

from __future__ import annotations

import io
import re
import socket
import threading
import time

IDN = "Siglent Technologies,SDS1104X-E,SDSFAKE0000001,8.3.6.1.37R8"


def _fmt(x: float) -> str:
    return f"{x:.2E}"


class FakeScope:
    def __init__(self, chunk: int | None = None, chunk_delay: float = 0.0) -> None:
        """``chunk`` splits every reply into pieces of that many bytes."""
        self.chunk = chunk
        self.chunk_delay = chunk_delay
        self.commands: list[str] = []
        # Lines that arrived in one recv() call, per call (to check pacing).
        self.segments: list[list[str]] = []
        # How many more TDIV commands to misread as 1 ns, as R17 sometimes does.
        self.misread_tdiv = 0
        self.connections = 0
        self.chdr = "SHORT"
        self.state = {
            "tdiv": 2e-6,
            "sara": 1e9,
            "trdl": 0.0,
            "C1": {"vdiv": 1.0, "ofst": 0.0, "attn": 10.0, "data": bytes(range(256))},
            "C2": {"vdiv": 0.5, "ofst": -0.5, "attn": 1.0, "data": b"\x02" * 70},
            "C3": {"vdiv": 1.0, "ofst": 0.0, "attn": 1.0, "data": b""},
            "C4": {"vdiv": 5.0, "ofst": -14.6, "attn": 10.0, "data": b"\x00" * 10},
        }
        # Text-valued settings, as the real scope reports them (CHDR OFF).
        self.text = {
            "C1:TRA": "ON", "C2:TRA": "OFF", "C3:TRA": "OFF", "C4:TRA": "ON",
            "C1:CPL": "D1M", "C2:CPL": "D1M", "C3:CPL": "D1M", "C4:CPL": "D1M",
            "TRMD": "AUTO", "SAST": "Trig'd", "MSIZ": "1.4M", "ACQW": "SAMPLING", "AVGA": "16",
            "PASTAT": "OFF",
        }
        # Trigger: the scope keeps the condition, and each source's level,
        # slope and coupling, per trigger type (measured on R17).
        self.trig_type = "EDGE"
        self.trig_source = "C1"
        self.trse = {
            t: {"HT": ht, "HV": 2e-9, "HV2": 3e-9}
            for t, ht in (("EDGE", "OFF"), ("GLIT", "PS"), ("RUNT", "PS"), ("SLEW", "IS"), ("INTV", "IS"), ("DROP", "TI"))
        }
        self.trse["EDGE"]["HV"] = 80e-9
        self.trig = {
            (t, c): {"TRLV": 0.0, "TRLV2": 0.0, "TRSL": "POS", "TRCP": "DC"}
            for t in self.trse for c in ("C1", "C2", "C3", "C4")
        }
        self.trig[("EDGE", "C1")]["TRLV"] = 0.5
        self.trig[("EDGE", "C4")]["TRLV"] = 1.5
        self.bwl = {"C1": "OFF", "C2": "OFF", "C3": "OFF", "C4": "OFF"}
        self.pava = {("C1", "FREQ"): "1.000000E+06", ("C1", "PKPK"): "3.060000E+00", ("C1", "RISE"): "****"}
        self.pacu: list[tuple[str, str]] = []
        # What happens after TRMD SINGLE: "trigger" stops ~0.2 s later; "never" stays Ready.
        self.single = "trigger"
        self._single_at: float | None = None
        self.sast_silent = False
        # Called on each STOP of a running scope with the stop count; returns
        # {channel: bytes} for the new frame (a watch test's signal).
        self.frame_source = None
        self.stops = 0
        # When True, SARA? and SANU? follow TDIV and MSIZ the way the real scope
        # does (measured); when False, SANU? is the length of the longest record.
        self.model_record = False
        self.bmp = _make_bmp()
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(1)
        self.port = self._srv.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._srv.close()
        self._thread.join(timeout=2)

    def __enter__(self) -> FakeScope:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # server

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            self.connections += 1
            with conn:
                self._handle(conn)

    def _handle(self, conn: socket.socket) -> None:
        buf = b""
        while not self._stop.is_set():
            try:
                data = conn.recv(4096)
            except OSError:
                return
            if not data:
                return
            buf += data
            segment: list[str] = []
            self.segments.append(segment)
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                cmd = line.decode().strip()
                self.commands.append(cmd)
                segment.append(cmd)
                reply = self.reply(cmd)
                if reply is not None:
                    self._send(conn, reply)

    def _send(self, conn: socket.socket, data: bytes) -> None:
        if not self.chunk:
            conn.sendall(data)
            return
        for i in range(0, len(data), self.chunk):
            conn.sendall(data[i : i + self.chunk])
            if self.chunk_delay:
                time.sleep(self.chunk_delay)

    # command table

    def _num(self, header: str, value: float, unit: str) -> bytes:
        if self.chdr == "OFF":
            return (_fmt(value) + "\n").encode()
        return f"{header} {_fmt(value)}{unit}\n".encode()

    def _txt(self, key: str, value: str) -> bytes:
        return (value + "\n").encode() if self.chdr == "OFF" else f"{key} {value}\n".encode()

    def _status(self) -> str:
        if self._single_at is not None:
            dt = time.monotonic() - self._single_at
            if dt < 0.05:
                return "Arm"
            if self.single == "trigger" and dt > 0.2:
                self._single_at = None
                self.text["SAST"] = "Stop"
                self.text["TRMD"] = "STOP"
                return "Stop"
            return "Ready"
        return self.text["SAST"]

    def pair_shared(self) -> bool:
        on = {c for c in ("C1", "C2", "C3", "C4") if self.text[f"{c}:TRA"] == "ON"}
        return {"C1", "C2"} <= on or {"C3", "C4"} <= on

    def _acquire(self, up: str) -> None:
        """MSIZ, ACQW and AVGA as measured on firmware 6.1.37R17 (2026-12-03)."""
        if self.text["TRMD"] == "STOP":  # all three are ignored while stopped
            return
        head, arg = up.split(None, 1)
        if head == "MSIZ":
            allowed = DEPTHS_SHARED if self.pair_shared() else DEPTHS_ONE
            averaging = self.text["ACQW"] in ("AVERAGE", "HIGH_RES")
            limit = 7e5 if self.pair_shared() else 1.4e6
            if arg in allowed and not (averaging and _DEPTH_VALUE[arg] > limit):
                self.text["MSIZ"] = arg
            return
        if head == "AVGA":  # also selects AVERAGE mode
            if arg not in AVERAGE_COUNTS:
                return
            self.text["AVGA"] = arg
            mode = "AVERAGE"
        else:
            parts = arg.split(",")
            mode = parts[0]
            if mode not in ("SAMPLING", "PEAK_DETECT", "AVERAGE", "HIGH_RES"):
                return
            if mode == "AVERAGE" and len(parts) > 1:
                if parts[1] not in AVERAGE_COUNTS:
                    return
                self.text["AVGA"] = parts[1]
        self.text["ACQW"] = mode
        if mode in ("AVERAGE", "HIGH_RES") and _DEPTH_VALUE[self.text["MSIZ"]] > 1.4e6:
            self.text["MSIZ"] = "1.4M" if self.text["MSIZ"] == "14M" else "700K"

    def _record(self) -> tuple[float, float]:
        """(sample rate, points) for the time base and depth: the slowest rate
        that fills the depth, capped at 1 GSa/s (500 MSa/s with both channels
        of a pair on). The scope's full set of rates is not known. Measured at
        500 us/div: 14K gives 2 MSa/s and 14 Kpts, 1.4M gives 250 MSa/s and
        1.75 Mpts (not 200 MSa/s), 14M gives 1 GSa/s and 7 Mpts."""
        window = self.state["tdiv"] * 14
        need = _DEPTH_VALUE[self.text["MSIZ"]] / window
        cap = 5e8 if self.pair_shared() else 1e9
        rates = sorted(m * 10.0**k for k in range(0, 10) for m in (1, 2, 2.5, 5) if m * 10.0**k != 2e8)
        rate = min(cap, next((r for r in rates if r >= need * (1 - 1e-9)), cap))
        return rate, round(rate * window)

    def _trse_reply(self) -> str:
        t = self.trig_type
        c = self.trse[t]
        out = f"{t},SR,{self.trig_source},HT,{c['HT']}"
        if c["HT"] != "OFF":
            out += f",HV,{_fmt(c['HV'])}s"
            if c["HT"] in ("P2", "P1", "I2", "I1"):
                out += f",HV2,{_fmt(c['HV2'])}s"
        return out

    def _trse(self, arg: str) -> None:
        """TRSE as measured on R17: SR must be given and must be a channel
        that is on (or LINE for EDGE); HV only with HT, HV2 only with HV;
        unit suffixes are ignored (1US is read as 1 s); values are clamped."""
        parts = arg.split(",")
        t, pairs = parts[0], dict(zip(parts[1::2], parts[2::2]))
        if t not in self.trse or "SR" not in pairs:
            return
        src = pairs["SR"]
        ok_src = (src in ("C1", "C2", "C3", "C4") and self.text[f"{src}:TRA"] == "ON") or (src == "LINE" and t == "EDGE")
        if not ok_src:
            return
        if ("HV" in pairs and "HT" not in pairs) or ("HV2" in pairs and "HV" not in pairs):
            return
        valid_ht = {"EDGE": ("OFF", "TI"), "DROP": ("TI",), "GLIT": ("PS", "PL", "P2", "P1"), "RUNT": ("PS", "PL", "P2", "P1"),
                    "SLEW": ("IS", "IL", "I2", "I1"), "INTV": ("IS", "IL", "I2", "I1")}[t]
        if "HT" in pairs and pairs["HT"] not in valid_ht:
            return
        self.trig_type, self.trig_source = t, src
        c = self.trse[t]
        if "HT" in pairs:
            c["HT"] = pairs["HT"]
        lo, hi = (80e-9, 1.5) if t == "EDGE" else (2e-9, 4.2)
        for k in ("HV", "HV2"):
            if k in pairs:
                c[k] = max(lo, min(hi, float(re.match(r"[-+0-9.E]+", pairs[k]).group(0))))
        if c["HV"] > c["HV2"] and "HV2" in pairs:
            c["HV"], c["HV2"] = c["HV2"], c["HV"]

    def _trig_setting(self, ch: str, rest: str) -> bytes | None:
        st = self.trig[(self.trig_type, ch)]
        head = rest.split()[0]
        if head.endswith("?"):
            key = head[:-1]
            if key in ("TRLV", "TRLV2"):
                return self._num(f"{ch}:{key}", st[key], "V")
            return self._txt(f"{ch}:{key}", st[key])
        val = rest.split(None, 1)[1]
        if head in ("TRLV", "TRLV2"):
            # Clamped to ±4.5 div; the upper level can't go below the lower one (measured).
            lim = 4.5 * self.state[ch]["vdiv"]
            x = max(-lim, min(lim, float(val)))
            if head == "TRLV2":
                x = min(x, st["TRLV"])
            elif self.trig_type in ("SLEW", "RUNT"):
                x = max(x, st["TRLV2"])
            st[head] = x
        elif head == "TRSL" and (val in ("POS", "NEG") or (val == "WINDOW" and self.trig_type == "EDGE")):
            st[head] = val
        elif head == "TRCP" and val in ("DC", "AC", "HFREJ", "LFREJ"):
            st[head] = val
        return None

    def reply(self, cmd: str) -> bytes | None:
        up = cmd.upper()
        if up == "*IDN?":
            return (IDN + "\n").encode()
        if up == "*OPC?":  # measured: "1" once the commands before it are done
            return b"1\n"
        if up.startswith(("MSIZ ", "ACQW ", "AVGA ")):
            self._acquire(up)
            return None
        if up == "ACQW?":
            mode = self.text["ACQW"]
            return self._txt("ACQW", f"AVERAGE,{self.text['AVGA']}" if mode == "AVERAGE" else mode)
        if up == "SARA?" and self.model_record:
            return self._num("SARA", self._record()[0], "Sa/s")
        if up.startswith("CHDR "):
            self.chdr = up.split()[1]
            return None
        if up == "TDIV?":
            return self._num("TDIV", self.state["tdiv"], "S")
        if up == "SARA?":
            return self._num("SARA", self.state["sara"], "Sa/s")
        if up == "TRDL?":
            return self._num("TRDL", self.state["trdl"], "S")
        if up.startswith("WFSU "):
            return None
        if up == "SCDP":
            return self.bmp + b"\n"
        if up in ("SANU? C1", "SANU? C3"):  # the real firmware ignores the other forms
            n = self._record()[1] if self.model_record else max(len(self.state[c]["data"]) for c in ("C1", "C2", "C3", "C4"))
            return self._num("SANU", n, "pts")
        if up == "SAST?":
            if self.sast_silent:  # measured on R17 after TRMD SINGLE re-sent to an armed scope
                return None
            return self._txt("SAST", self._status())
        if up == "TRMD?":
            self._status()
            return self._txt("TRMD", self.text["TRMD"])
        if up.startswith("TRMD "):
            mode = up.split()[1]
            self._status()
            if mode == "SINGLE" and self.text["TRMD"] == "SINGLE":
                # Measured on R17: SINGLE sent to a scope already armed in
                # SINGLE disarms it; TRMD? reads STOP and SAST? stops answering
                # until the scope is set running again.
                self._single_at = None
                self.text["TRMD"] = "STOP"
                self.sast_silent = True
                return None
            self.sast_silent = False
            self.text["TRMD"] = mode
            if mode == "SINGLE":
                self._single_at = time.monotonic()
            else:
                self._single_at = None
                self.text["SAST"] = "Trig'd"
            return None
        if up == "STOP":
            if self.frame_source is not None and self.text["TRMD"] in ("AUTO", "NORM"):
                self.stops += 1
                for ch, data in self.frame_source(self.stops).items():
                    self.state[ch]["data"] = data
            self._single_at = None
            self.text["TRMD"] = "STOP"
            self.text["SAST"] = "Stop"
            return None
        if up.startswith("TDIV "):
            if self.misread_tdiv > 0:  # R17: value misread as the minimum
                self.misread_tdiv -= 1
                self.state["tdiv"] = 1e-9
                return None
            self.state["tdiv"] = _parse_time(up.split()[1])
            return None
        if up.startswith("TRDL "):
            self.state["trdl"] = float(up.split()[1])
            return None
        if up == "BWL?":
            return self._txt("BWL", ",".join(f"{c},{v}" for c, v in self.bwl.items()))
        if up.startswith("BWL "):
            parts = up.split(None, 1)[1].split(",")
            for c, v in zip(parts[0::2], parts[1::2]):
                self.bwl[c] = v
            return None
        if up == "TRSE?":
            return self._txt("TRSE", self._trse_reply())
        if up.startswith("TRSE "):
            self._trse(up.split(None, 1)[1])
            return None
        if up.startswith("PACU "):
            p, c = up.split(None, 1)[1].split(",")
            if (c, p) not in self.pacu:  # the real scope appends and skips duplicates
                self.pacu = (self.pacu + [(c, p)])[-5:]
            return None
        if up.startswith("PASTAT "):
            self.text["PASTAT"] = up.split()[1]
            return None
        if up.startswith("PAVA? STAT"):
            i = int(up[len("PAVA? STAT"):]) - 1
            if i >= len(self.pacu):
                return self._txt("PAVA", f"STAT{i + 1} OFF")
            c, p = self.pacu[i]
            return self._txt("PAVA", f"STAT{i + 1} {c} {p}:cur,1.00E+06,mean,1.00E+06,min,9.99E+05,max,1.00E+06,std-dev,1.20E+02,count,42")
        if up.endswith("?") and up[:-1] in self.text:
            return self._txt(up[:-1], self.text[up[:-1]])
        if ":" in up:
            ch, rest = up.split(":", 1)
            st = self.state.get(ch)
            if rest.startswith("PAVA? "):
                p = rest.split()[1]
                return self._txt(f"{ch}:PAVA", f"{p},{self.pava.get((ch, p), '****')}")
            head = rest.split()[0]
            if head.rstrip("?") in ("TRLV", "TRLV2", "TRSL", "TRCP") and ch in ("C1", "C2", "C3", "C4"):
                return self._trig_setting(ch, rest)
            key = f"{ch}:{rest.split()[0]}"
            if rest.startswith("TRA ") and key in self.text:
                before = self.pair_shared()
                self.text[key] = rest.split()[1]
                if self.pair_shared() != before:  # the scope swaps 14M <-> 7M etc. (measured)
                    swap = dict(zip(DEPTHS_ONE, DEPTHS_SHARED)) if self.pair_shared() else dict(zip(DEPTHS_SHARED, DEPTHS_ONE))
                    self.text["MSIZ"] = swap.get(self.text["MSIZ"], self.text["MSIZ"])
                return None
            if " " in rest and key in self.text:
                self.text[key] = rest.split(None, 1)[1]
                return None
            if st is not None:
                if rest == "VDIV?":
                    return self._num(f"{ch}:VDIV", st["vdiv"], "V")
                if rest == "OFST?":
                    return self._num(f"{ch}:OFST", st["ofst"], "V")
                if rest == "ATTN?":
                    return self._num(f"{ch}:ATTN", st["attn"], "")
                for k in ("VDIV", "OFST", "ATTN"):
                    if rest.startswith(k + " "):
                        st[k.lower()] = float(rest.split()[1])
                        return None
                if rest == "WF? DAT2":
                    d = st["data"]
                    head = b"DAT2," if self.chdr == "OFF" else f"{ch}:WF DAT2,".encode()
                    return head + b"#9" + f"{len(d):09d}".encode() + d + b"\n\n"
        return None  # unknown commands get no reply, like the real scope


DEPTHS_ONE = ("14K", "140K", "1.4M", "14M")
DEPTHS_SHARED = ("7K", "70K", "700K", "7M")
_DEPTH_VALUE = {"7K": 7e3, "14K": 14e3, "70K": 7e4, "140K": 14e4, "700K": 7e5, "1.4M": 1.4e6, "7M": 7e6, "14M": 14e6}
AVERAGE_COUNTS = ("4", "16", "32", "64", "128", "256", "512", "1024")


def _parse_time(tok: str) -> float:
    for suffix, scale in (("NS", 1e-9), ("US", 1e-6), ("MS", 1e-3), ("S", 1.0)):
        if tok.endswith(suffix):
            return float(tok[: -len(suffix)]) * scale
    return float(tok)


def _make_bmp() -> bytes:
    from PIL import Image

    im = Image.new("RGB", (80, 48), (0, 200, 0))
    out = io.BytesIO()
    im.save(out, format="BMP")
    return out.getvalue()
