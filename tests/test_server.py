import importlib
import io
import json

import anyio
import numpy as np
import pytest
from PIL import Image

from fake_scope import FakeScope
from siglent_mcp import analysis, captures, plot
from siglent_mcp.driver import Scope

N = 20_000  # samples per channel in the fake records
PERIOD = 1000  # samples → 1 MHz at 1 GSa/s
EDGE = 10  # samples per edge


def square_codes(shift: int = 0, glitch_at: int | None = None) -> bytes:
    """±50-code square wave with linear 10-sample edges, as raw bytes."""
    i = (np.arange(N) - shift) % PERIOD
    x = np.where(i < PERIOD // 2, 50.0, -50.0)
    up = i < EDGE
    x[up] = -50 + 100 * i[up] / EDGE
    dn = (i >= PERIOD // 2) & (i < PERIOD // 2 + EDGE)
    x[dn] = 50 - 100 * (i[dn] - PERIOD // 2) / EDGE
    c = np.round(x).astype(np.int8)
    if glitch_at is not None:
        c[glitch_at] = 50 if c[glitch_at] < 0 else -50
    return c.tobytes()


@pytest.fixture
def srv(tmp_path, monkeypatch):
    monkeypatch.setenv("SIGLENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SIGLENT_TIER", "config")
    from siglent_mcp import server

    server = importlib.reload(server)
    with FakeScope() as fake:
        fake.state["C1"]["data"] = square_codes()
        fake.state["C4"]["data"] = square_codes(shift=100)
        fake.state["C4"].update(vdiv=1.0, ofst=0.0)
        server.STATE.scope = Scope("127.0.0.1", port=fake.port, timeout=2.0, idle_timeout=None)
        server.STATE.discovered = False
        yield server, fake
        server.STATE.reset()


class _Err:
    """What the protocol layer sends for a ToolError: is_error plus the message."""

    is_error = True

    def __init__(self, msg: str) -> None:
        self.content = [type("T", (), {"type": "text", "text": msg})()]


def call(server, name, **args):
    """Call a tool through the MCP layer, as a client would."""
    from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

    try:
        return anyio.run(lambda: server.mcp.call_tool(name, args))
    except UnexpectedToolError:
        raise  # a crash, not an anticipated failure: let the test fail loudly
    except ToolError as e:
        return _Err(str(e))


def text_of(result):
    return "".join(getattr(c, "text", "") for c in result.content)


# --- analysis (pure) --------------------------------------------------------


def test_analyze_square_wave():
    v = np.frombuffer(square_codes(), np.int8) * 0.04  # 1 V/div
    a = analysis.analyze_channel(v, t0=-10e-6, dt=1e-9, volts_per_code=0.04)
    assert a["kind"] == "edges"
    assert a["frequency_hz"] == pytest.approx(1e6, rel=1e-6)
    assert a["duty_cycle_pct"] == pytest.approx(50, abs=0.2)
    assert a["period_jitter_rms_s"] == pytest.approx(0, abs=1e-12)
    # Linear 10-sample edge: 10–90 % takes 8 samples.
    assert a["rise_time_10_90_s"]["mean"] == pytest.approx(8e-9, rel=0.02)
    assert a["fall_time_90_10_s"]["mean"] == pytest.approx(8e-9, rel=0.02)
    assert a["levels"]["amplitude_v"] == pytest.approx(4.0)
    # First rising mid-crossing: 5 samples into the edge at index 0.
    assert a["edges"]["first_rising_s"][0] == pytest.approx(-10e-6 + 5e-9, abs=1e-10)


def test_analyze_finds_glitch():
    v = np.frombuffer(square_codes(glitch_at=5_250), np.int8) * 0.04
    a = analysis.analyze_channel(v, 0.0, 1e-9, 0.04, glitch_width=20e-9)
    assert a["glitches"]["count"] >= 1
    assert a["narrowest_pulse_s"] < 2e-9
    assert any(abs(t - 5_250e-9) < 2e-9 for t in a["glitches"]["first_at_s"])


def test_analyze_dc_rail():
    rng = np.random.default_rng(0)
    codes = np.clip(np.round(rng.normal(0, 1, N)), -3, 3).astype(np.int8)
    v = codes * 0.004 + 3.3
    a = analysis.analyze_channel(v, 0.0, 1e-9, 0.004)
    assert a["kind"] == "dc"
    assert a["dc"]["mean_v"] == pytest.approx(3.3, abs=0.001)


def test_channel_delay():
    ref = np.arange(5) * 1e-6
    d = analysis.channel_delay(ref, ref + 100e-9)
    assert d["mean"] == pytest.approx(100e-9)
    assert d["count"] == 5


def test_minmax_keeps_single_sample_spike():
    v = np.zeros(1_000_000)
    v[123_457] = 5.0
    lo, hi, _ = plot.minmax_columns(v, 1000)
    assert hi.max() == 5.0
    # Keeping every Nth point would have missed it.
    assert v[::1000].max() == 0.0


# --- tools against the fake scope ------------------------------------------


def test_identify(srv):
    server, fake = srv
    out = server.identify()
    assert out["idn"].startswith("Siglent")
    assert out["channels"]["C1"]["on"] and not out["channels"]["C2"]["on"]
    assert out["channels"]["C4"]["probe_attenuation"] == 10
    assert out["trigger"] == {
        "type": "EDGE", "source": "C1", "holdoff_s": None, "level_v": 0.5, "slope": "POS", "coupling": "DC"
    }
    assert out["acquisition"] == {
        "mode": "SAMPLING", "memory_depth_setting": "1.4M", "sample_rate_sa_s": 1e9, "record_points": N
    }


def test_measure(srv):
    server, _ = srv
    out = server.measure(1, ["FREQ", "pkpk", "RISE"])
    m = out["measurements"]
    assert m["FREQ"] == {"value": 1e6, "unit": "Hz"}
    assert m["PKPK"]["value"] == 3.06
    assert m["RISE"]["value"] is None  # **** on screen


def test_measure_statistics(srv):
    server, fake = srv
    # Slots already in use, as on the real scope: FREQ lands in slot 3.
    fake.pacu = [("C2", "PKPK"), ("C3", "PKPK")]
    out = server.measure(1, ["FREQ"], statistics=True, settle_s=0)
    assert fake.pacu[-1] == ("C1", "FREQ")
    assert fake.text["PASTAT"] == "ON"
    st = out["statistics"]["FREQ"]
    assert st["mean"] == 1e6 and st["count"] == 42 and st["std_dev"] == 120 and st["unit"] == "Hz"


def test_parse_stat_flags_impossible_std_dev():
    from siglent_mcp import server

    # Real reply, 2026-12-03.
    st = server._parse_stat(
        "STAT5 C4 FREQ:cur,1.000000E+03,mean,1.000000E+03,min,9.999900E+02,max,1.000000E+03,"
        "std-dev,3.470000E+06,count,75", "Hz")
    assert st["count"] == 75 and st["min"] == 999.99
    assert "std_dev_note" in st
    ok = server._parse_stat("STAT4 C4 PKPK:cur,3.08E+00,mean,3.06E+00,min,3.06E+00,max,3.08E+00,std-dev,4.99E-03,count,75", "V")
    assert "std_dev_note" not in ok


def test_measure_rejects_unknown(srv):
    server, _ = srv
    r = call(server, "measure", channel=1, parameters=["BOGUS"])
    assert r.is_error and "unknown measurement" in text_of(r)


def test_configure_channel_order_and_readback(srv):
    server, fake = srv
    out = server.configure_channel(2, enabled=True, probe_attenuation=10, volts_per_div=0.5, coupling="ac", bandwidth_limit=True)
    cmds = [c for c in fake.commands if c.startswith("C2:") and not c.endswith("?")]
    assert cmds.index("C2:ATTN 10") < cmds.index("C2:VDIV 5.000000E-01")
    assert out["on"] and out["coupling"] == "A1M" and out["bandwidth_limit_20mhz"]
    assert out["volts_per_div"] == 0.5


def test_configure_channel_validation(srv):
    server, _ = srv
    with pytest.raises(ValueError):
        server.configure_channel(1, coupling="50ohm")
    with pytest.raises(ValueError):
        server.configure_channel(1, probe_attenuation=3)


def test_set_timebase(srv):
    server, fake = srv
    out = server.set_timebase(500e-6, trigger_delay_s=-1e-6)
    assert "TDIV 500US" in fake.commands
    assert out["time_per_div_s"] == pytest.approx(500e-6)
    assert out["trigger_delay_s"] == pytest.approx(-1e-6)
    with pytest.raises(ValueError, match="1-2-5"):
        server.set_timebase(3e-6)


# --- acquisition (Phase 6 item 1) --------------------------------------------


def test_set_acquisition_stopped_scope_runs_then_stops(srv):
    server, fake = srv
    fake.model_record = True
    fake.state["tdiv"] = 500e-6
    fake.text.update(TRMD="STOP", SAST="Stop")
    out = server.set_acquisition(memory_depth="14M")
    cmds = fake.commands
    assert cmds.index("TRMD AUTO") < cmds.index("MSIZ 14M") < cmds.index("STOP")
    assert fake.text["TRMD"] == "STOP"
    assert out["memory_depth_setting"] == "14M"
    assert out["record_points"] == 7e6 and out["sample_rate_sa_s"] == 1e9
    assert "stopped again" in out["run_state"]
    assert "write_check" not in out


def test_set_acquisition_running_scope_untouched(srv):
    server, fake = srv
    fake.model_record = True
    fake.state["tdiv"] = 500e-6
    out = server.set_acquisition(memory_depth="1.4 Mpts")
    assert "TRMD AUTO" not in fake.commands and "STOP" not in fake.commands
    assert out["record_points"] == 1.75e6  # more than the setting, as measured
    assert "run_state" not in out


def test_set_acquisition_depth_family(srv):
    server, fake = srv
    # C1 and C4 on: one channel per pair, so the 7K…7M set is refused.
    with pytest.raises(ValueError, match="14K, 140K, 1.4M, 14M"):
        server.set_acquisition(memory_depth="7M")
    server.configure_channel(2, enabled=True)
    assert fake.text["MSIZ"] == "700K"  # the scope swaps the set itself
    out = server.set_acquisition(memory_depth=7_000_000)
    assert out["memory_depth_setting"] == "7M"
    with pytest.raises(ValueError, match="7K, 70K, 700K, 7M"):
        server.set_acquisition(memory_depth="14M")
    out = server.set_acquisition(mode="average")
    assert out["memory_depth_setting"] == "700K"  # measured limit with a pair on
    with pytest.raises(ValueError, match="at most 700K"):
        server.set_acquisition(memory_depth="7M")
    with pytest.raises(ValueError, match="memory_depth must be"):
        server.set_acquisition(memory_depth="2M")


def test_set_acquisition_modes(srv):
    server, fake = srv
    server.set_acquisition(memory_depth="14M")
    with pytest.raises(ValueError, match="at most 1.4M"):
        server.set_acquisition(mode="average", memory_depth="14M")
    out = server.set_acquisition(average_count=64)
    assert "ACQW AVERAGE,64" in fake.commands
    assert out["mode"] == "AVERAGE" and out["average_count"] == 64
    assert out["memory_depth_setting"] == "1.4M"  # lowered by the scope
    out = server.set_acquisition(mode="eres")
    assert out["mode"] == "HIGH_RES" and "average_count" not in out
    out = server.set_acquisition(mode="normal", memory_depth="14M")
    assert fake.commands.index("ACQW SAMPLING") < fake.commands.index("MSIZ 14M", fake.commands.index("ACQW SAMPLING") - 1)
    assert out == {**out, "mode": "SAMPLING", "memory_depth_setting": "14M"}
    assert server.identify()["acquisition"]["mode"] == "SAMPLING"
    with pytest.raises(ValueError, match="average_count"):
        server.set_acquisition(average_count=100)
    with pytest.raises(ValueError, match="needs mode AVERAGE"):
        server.set_acquisition(mode="peak", average_count=16)
    with pytest.raises(ValueError, match="mode must be"):
        server.set_acquisition(mode="envelope")


def test_set_acquisition_reports_ignored_write(srv):
    server, fake = srv
    fake._acquire = lambda up: None  # the scope ignores MSIZ for a reason the tool can't see
    out = call(server, "set_acquisition", memory_depth="14M")
    check = json.loads(text_of(out))["write_check"]
    assert check[0]["command"] == "MSIZ 14M" and check[0]["status"] == "changed"
    assert "both channels of a pair" in check[0]["note"]


def test_depth_token():
    from siglent_mcp import server

    assert server._depth_token("1.4m") == "1.4M"
    assert server._depth_token(14000) == "14K"
    assert server._depth_token("14 Mpts") == "14M"
    assert server._depth_token("700kpts") == "700K"


def test_tdiv_tokens():
    from siglent_mcp import server

    assert server._tdiv_token(1e-9) == "1NS"
    assert server._tdiv_token(0.2) == "200MS"
    assert server._tdiv_token(100) == "100S"
    assert len(server._TDIV_TOKENS) == 34  # guide p. 175 lists 34 values


def test_set_trigger(srv):
    server, fake = srv
    out = server.set_trigger(source=4, level_v=1.25, slope="falling", mode="normal")
    assert "TRSE EDGE,SR,C4" in fake.commands
    assert out == {
        "type": "EDGE", "source": "C4", "holdoff_s": None, "mode": "NORM", "level_v": 1.25, "slope": "NEG", "coupling": "DC"
    }


# --- trigger types (Phase 6 item 2) --------------------------------------------


def test_set_trigger_source_change_keeps_holdoff(srv):
    server, fake = srv
    out = server.set_trigger(holdoff_s=1.43e-6)
    assert "TRSE EDGE,SR,C1,HT,TI,HV,1.430000E-06" in fake.commands
    assert out["holdoff_s"] == pytest.approx(1.43e-6)
    out = server.set_trigger(source=4)
    assert out["source"] == "C4" and out["holdoff_s"] == pytest.approx(1.43e-6)
    assert not any("HT,OFF" in c for c in fake.commands)
    out = server.set_trigger(holdoff_s=0)
    assert out["holdoff_s"] is None and "TRSE EDGE,SR,C4,HT,OFF" in fake.commands


def test_set_trigger_glitch_and_back(srv):
    server, fake = srv
    out = server.set_trigger(type="glitch", condition="narrower", time_s=300e-6, level_v=1.2, slope="negative")
    assert fake.commands.index("TRSE GLIT,SR,C1") < fake.commands.index("TRSE GLIT,SR,C1,HT,PS,HV,3.000000E-04")
    assert out["type"] == "GLIT" and out["condition"] == "less_than" and out["time_s"] == pytest.approx(3e-4)
    assert out["meaning"] == "pulse width < 0.0003 s"
    assert out["level_v"] == 1.2 and out["slope"] == "NEG" and "holdoff_s" not in out
    # Only the width: the condition is kept.
    out = server.set_trigger(time_s=100e-6)
    assert out["condition"] == "less_than" and out["time_s"] == pytest.approx(1e-4)
    out = server.set_trigger(condition="inside", time_s=10e-9, time2_s=1e-6)
    assert "TRSE GLIT,SR,C1,HT,P2,HV,1.000000E-08,HV2,1.000000E-06" in fake.commands
    assert out["time2_s"] == pytest.approx(1e-6)
    # Back to EDGE: the edge level, slope and coupling come back (kept per type).
    out = server.set_trigger(type="edge")
    assert out["level_v"] == 0.5 and out["slope"] == "POS" and "condition" not in out
    assert server.identify()["trigger"]["type"] == "EDGE"
    out = server.set_trigger(type="glitch")
    assert out["condition"] == "inside" and out["level_v"] == 1.2


def test_set_trigger_runt_levels_order(srv):
    server, fake = srv
    out = server.set_trigger(type="runt", condition="greater_than", time_s=1e-6, level_v=2.5, level2_v=0.5)
    assert out["level_high_v"] == 2.5 and out["level_low_v"] == 0.5
    # Moving both below the current low level: low first, or the high level would be refused.
    out = server.set_trigger(level_v=0.3, level2_v=-0.5)
    assert out["level_high_v"] == 0.3 and out["level_low_v"] == -0.5
    assert "write_check" not in out
    out = server.set_trigger(type="slew", condition="less_than", time_s=2e-6)
    assert out["meaning"].startswith("transition time between the levels < 2e-06")


def test_single_capture_never_rearms_an_armed_scope(srv):
    server, fake = srv
    fake.single = "never"
    assert server.single_capture(timeout_s=0.5)["triggered"] is False
    n = fake.commands.count("TRMD SINGLE")
    out = server.single_capture(timeout_s=0.5)  # still armed: watched, not re-sent
    assert fake.commands.count("TRMD SINGLE") == n and out["status"] == "Ready"
    out = server.set_trigger(mode="single")
    assert fake.commands.count("TRMD SINGLE") == n and out["mode"] == "SINGLE"
    assert not fake.sast_silent


def test_stopped_scope_is_not_asked_sast(srv):
    server, fake = srv
    fake.text.update(TRMD="STOP", SAST="Stop")
    fake.sast_silent = True  # the state a second TRMD SINGLE leaves on R17
    out = server.identify()
    assert out["status"] == "Stop" and "SAST?" not in fake.commands
    server.set_acquisition(memory_depth="14M")
    assert "SAST?" not in fake.commands[: fake.commands.index("TRMD AUTO")]


def test_set_trigger_dropout_and_interval(srv):
    server, fake = srv
    out = server.set_trigger(type="dropout", time_s=600e-6)
    assert "TRSE DROP,SR,C1,HT,TI,HV,6.000000E-04" in fake.commands
    assert out["time_s"] == pytest.approx(6e-4) and "doesn't cross the level again" in out["meaning"]
    out = server.set_trigger(type="interval", condition="outside", time_s=0.9e-3, time2_s=1.1e-3)
    assert out["condition"] == "outside" and out["meaning"].startswith("interval between edges")


@pytest.mark.parametrize(
    "kw, msg",
    [
        (dict(type="glitch", holdoff_s=1e-6), "EDGE only"),
        (dict(holdoff_s=2.0), "between 8e-08 s and 1.5 s"),
        (dict(holdoff_s=10e-9), "between 8e-08 s and 1.5 s"),
        (dict(type="glitch", condition="less_than", time_s=5.0), "between 2e-09 s and 4.2 s"),
        (dict(source=2), "C2 is off"),
        (dict(source="EX"), "no external trigger input"),
        (dict(type="glitch", source="LINE"), "EDGE trigger"),
        (dict(condition="less_than", time_s=1e-6), "EDGE trigger has no condition"),
        (dict(type="glitch", condition="inside", time_s=1e-6), "time2_s"),
        (dict(type="glitch", condition="inside", time_s=1e-6, time2_s=1e-7), "larger than"),
        (dict(type="glitch", condition="less_than", time_s=1e-6, time2_s=2e-6), "only for inside"),
        (dict(level2_v=0.1), "SLEW and RUNT only"),
        (dict(type="glitch", slope="either"), "EDGE only"),
        (dict(type="video"), "type must be"),
        (dict(type="glitch", condition="sideways"), "condition must be"),
    ],
)
def test_set_trigger_rejects(srv, kw, msg):
    server, fake = srv
    with pytest.raises(ValueError, match=msg):
        server.set_trigger(**kw)
    assert not any(c.startswith("TRSE ") and "GLIT" not in c for c in fake.commands)


def test_set_trigger_coupling(srv):
    server, fake = srv
    out = server.set_trigger(coupling="hf reject")
    assert "C1:TRCP HFREJ" in fake.commands
    assert out["coupling"] == "HFREJ"
    assert server.identify()["trigger"]["coupling"] == "HFREJ"
    with pytest.raises(ValueError):
        server.set_trigger(coupling="noise")


def test_capture_running_stops_and_resumes(srv):
    server, fake = srv
    out = server.capture(label="probe comp/test")
    assert set(out["channels"]) == {"C1", "C4"}
    assert out["samples"] == N
    assert out["channels"]["C1"]["frequency_hz"] == pytest.approx(1e6, rel=1e-6)
    assert fake.commands.index("STOP") < fake.commands.index("TRMD AUTO")
    assert fake.text["TRMD"] == "AUTO"  # running again
    assert "probe-comp-test" in out["path"]
    assert not out["stale"]
    # Saved file round-trips.
    cap = captures.load_capture(out["path"])
    assert list(cap.channels) == ["C1", "C4"]
    assert cap.n == N and cap.dt == 1e-9
    assert cap.meta["settings"]["C4"]["vdiv"] == 1.0
    v = cap.channels["C1"].volts
    assert v.max() == pytest.approx(50 * 1.0 / 25)


def test_capture_refuses_stale_then_allows(srv):
    server, fake = srv
    fake.text["TRMD"], fake.text["SAST"] = "STOP", "Stop"
    with pytest.raises(ValueError, match="old"):
        server.capture()
    assert server.capture(allow_stale=True)["stale"] is True


def test_single_capture_then_capture_is_fresh(srv):
    server, fake = srv
    out = server.single_capture(timeout_s=3)
    assert out["triggered"] and out["status"] == "Stop"
    cap = server.capture([1])
    assert cap["stale"] is False
    # A settings change makes the held frame stale again.
    server.set_trigger(level_v=0.2)
    with pytest.raises(ValueError, match="old"):
        server.capture([1])


def test_single_capture_timeout(srv):
    server, fake = srv
    fake.single = "never"
    out = server.single_capture(timeout_s=0.6)
    assert out["triggered"] is False and out["status"] == "Ready"
    with pytest.raises(ValueError, match="armed"):
        server.capture()


def test_capture_off_channel(srv):
    server, _ = srv
    r = call(server, "capture", channels=[2])
    assert r.is_error and "C2 is off" in text_of(r)


def test_analyze_and_plot_tools(srv):
    server, _ = srv
    path = server.capture()["path"]
    a = server.analyze(path, reference_channel=1)
    assert a["channels"]["C4"]["frequency_hz"] == pytest.approx(1e6, rel=1e-6)
    d = a["delay_from_C1_rising_s"]["C4"]
    assert d["mean"] == pytest.approx(100e-9, abs=1e-10)
    # Windowed.
    w = server.analyze(path, channels=[1], t_start=0, t_end=2e-6)
    assert w["channels"]["C1"]["samples"] == 2001
    # Plot through MCP: image content plus a text line.
    r = call(server, "plot", path=path, t_start=-1e-6, t_end=1e-6)
    kinds = [c.type for c in r.content]
    assert kinds == ["image", "text"]
    import base64

    png = base64.b64decode(r.content[0].data)
    with Image.open(io.BytesIO(png)) as im:
        assert im.size[0] == 1200


def test_analyze_relative_path(srv, tmp_path):
    server, _ = srv
    path = server.capture()["path"]
    name = path.rsplit("/", 1)[1]
    assert server.analyze(name)["path"].endswith(name)
    r = call(server, "analyze", path="nope.npz")
    assert r.is_error and "no such capture" in text_of(r)


def test_screenshot_tool(srv, tmp_path):
    server, _ = srv
    r = call(server, "screenshot", save=True)
    assert r.content[0].type == "image"
    assert list(tmp_path.glob("*_screen.png"))


def test_scpi_query_guards(srv):
    server, _ = srv
    assert server.scpi_query("TDIV?") == "2.00E-06"
    for bad in ["TDIV 1US", "TDIV?;*RST", "C1:WF? DAT2", "SCDP?", "C1:WAVEFORM? DAT2"]:
        r = call(server, "scpi_query", query=bad)
        assert r.is_error, bad


def test_structured_results_are_json(srv):
    server, _ = srv
    r = call(server, "identify")
    assert not r.is_error
    assert json.loads(text_of(r))["idn"].startswith("Siglent")


# --- tiers ------------------------------------------------------------------


@pytest.mark.parametrize(
    "tier,present,absent",
    [
        ("read", {"identify", "measure", "screenshot", "scpi_query", "analyze", "plot"}, {"capture", "configure_channel", "scpi_command"}),
        ("config", {"capture", "configure_channel", "set_timebase", "set_trigger", "single_capture"}, {"scpi_command"}),
        ("full", {"scpi_command", "capture"}, set()),
    ],
)
def test_tiers(monkeypatch, tier, present, absent):
    monkeypatch.setenv("SIGLENT_TIER", tier)
    from siglent_mcp import server

    server = importlib.reload(server)
    names = {t.name for t in anyio.run(server.mcp.list_tools)}
    assert present <= names
    assert not (absent & names)


def test_read_tier_blocks_statistics(monkeypatch):
    monkeypatch.setenv("SIGLENT_TIER", "read")
    from siglent_mcp import server

    server = importlib.reload(server)
    with pytest.raises(ValueError, match="config tier"):
        server.measure(1, ["FREQ"], statistics=True)


def test_bad_tier(monkeypatch):
    monkeypatch.setenv("SIGLENT_TIER", "admin")
    from siglent_mcp import server

    with pytest.raises(SystemExit):
        importlib.reload(server)
    monkeypatch.setenv("SIGLENT_TIER", "config")
    importlib.reload(server)


def test_write_check_reported_by_any_tool(srv):
    server, fake = srv
    res = call(server, "set_trigger", source=1, level_v=9.0)  # C1 is 1 V/div: clamped to 4.5 V
    data = json.loads(text_of(res))
    checks = data["write_check"]
    assert [c["command"] for c in checks] == ["C1:TRLV 9.000000E+00"]
    assert checks[0]["status"] == "changed"
    assert data["level_v"] == pytest.approx(4.5)


def test_no_write_check_when_all_confirmed(srv):
    server, fake = srv
    data = json.loads(text_of(call(server, "set_timebase", time_per_div_s=1e-3)))
    assert "write_check" not in data
    assert "TDIV?" in fake.commands  # read back by the driver as well as by the tool


def test_scpi_command_reports_check(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGLENT_TIER", "full")
    monkeypatch.setenv("SIGLENT_DATA_DIR", str(tmp_path))
    from siglent_mcp import server

    server = importlib.reload(server)
    try:
        with FakeScope() as fake:
            server.STATE.scope = Scope("127.0.0.1", port=fake.port, timeout=2.0, idle_timeout=None)
            server.STATE.discovered = False
            assert server.scpi_command("STOP").startswith("sent: STOP; skipped")
            out = server.scpi_command("MSIZ 14K")
            assert "changed, reads back 1.4M" in out and "TRMD AUTO" in out
            server.STATE.reset()
    finally:
        monkeypatch.setenv("SIGLENT_TIER", "config")
        importlib.reload(server)


# --- watching for rare events (Phase 6 item 3) ----------------------------------


def _frames(odd_every: int | None = None, repeat_every: int | None = None):
    """Frame source: a 1 MHz square wave rising at t = 0, shifted half a period
    (falling at t = 0) on every odd_every-th stop; every repeat_every-th stop
    returns the previous frame again (no new trigger)."""
    last = {}

    def source(n):
        if repeat_every and n % repeat_every == 0 and last:
            return dict(last)
        shift = PERIOD // 2 if odd_every and n % odd_every == 0 else 0
        c = np.frombuffer(square_codes(shift=shift), np.int8).copy()
        c[:10] = n % 40  # make each frame different, away from t = 0
        last["C1"] = c.tobytes()
        last["C4"] = c.tobytes()
        return dict(last)

    return source


def test_check_condition_wrong_slope():
    v = np.frombuffer(square_codes(), np.int8) * 0.04
    t0, dt = -14e-6, 1e-9  # t = 0 at index 14000, a rising edge
    cond = {"type": "wrong_slope", "slope": "rising", "window_s": 100e-9}
    assert analysis.check_condition(v, t0, dt, 0.04, cond) is None
    odd = np.frombuffer(square_codes(shift=PERIOD // 2), np.int8) * 0.04
    assert "falling edge" in analysis.check_condition(odd, t0, dt, 0.04, cond)
    late = np.frombuffer(square_codes(shift=300), np.int8) * 0.04
    assert "no edge within" in analysis.check_condition(late, t0, dt, 0.04, cond)
    assert "flat" in analysis.check_condition(np.zeros(1000), t0, dt, 0.04, cond)


def test_check_condition_others():
    v = np.frombuffer(square_codes(glitch_at=14_250), np.int8) * 0.04  # 1 V/div, ±2 V
    t0, dt = -14e-6, 1e-9
    assert analysis.check_condition(v, t0, dt, 0.04, {"type": "voltage_outside", "max_v": 2.5}) is None
    assert "below -1.5 V" in analysis.check_condition(v, t0, dt, 0.04, {"type": "voltage_outside", "min_v": -1.5})
    msg = analysis.check_condition(v, t0, dt, 0.04, {"type": "pulse_width", "narrower_than_s": 100e-9})
    assert "narrower than 1e-07" in msg
    clean = np.frombuffer(square_codes(), np.int8) * 0.04
    assert analysis.check_condition(clean, t0, dt, 0.04, {"type": "pulse_width", "narrower_than_s": 100e-9}) is None
    assert "wider than" in analysis.check_condition(clean, t0, dt, 0.04, {"type": "pulse_width", "wider_than_s": 400e-9})
    f = {"type": "frequency_outside", "min_hz": 0.9e6, "max_hz": 1.1e6}
    assert analysis.check_condition(clean, t0, dt, 0.04, f) is None
    assert "above" in analysis.check_condition(clean, t0, dt, 0.04, {**f, "max_hz": 0.5e6})
    assert "fewer than 2" in analysis.check_condition(np.zeros(20_000), t0, dt, 0.04, f)


@pytest.fixture
def fast(monkeypatch):
    from siglent_mcp import driver, watch

    monkeypatch.setattr(driver, "COMMAND_GAP_S", 0.001)
    monkeypatch.setattr(watch, "MIN_DWELL_S", 0.0)


def _wait(server, wid, timeout=20):
    import time

    t = time.monotonic()
    while time.monotonic() - t < timeout:
        out = server.watch_status(wid)
        if out["state"] not in ("starting", "running"):
            return out
        time.sleep(0.05)
    raise AssertionError("watch did not end")


def test_watch_catches_wrong_edges(srv, fast, tmp_path):
    server, fake = srv
    fake.frame_source = _frames(odd_every=7, repeat_every=5)
    out = call(server, "watch_start", condition="wrong_slope", channels=[1, 4], max_frames=30)
    start = json.loads(text_of(out))
    assert start["check_channel"] == "C1" and start["condition"]["slope"] == "rising"
    assert start["run_mode"] == "AUTO"
    end = _wait(server, start["id"])
    assert end["state"] == "finished" and end["stop_reason"] == "max_frames (30)"
    assert end["frames_checked"] == 30 and end["repeated_frames_skipped"] >= 5
    # Stops 7, 14, 21, 28, 35 are odd; 35 is also a repeat, so it is skipped.
    assert end["matches"] >= 4
    m = end["recent_matches"][0]
    assert "falling edge" in m["reason"] and m["path"].endswith(".npz")
    cap = captures.load_capture(m["path"])
    assert set(cap.channels) == {"C1", "C4"} and cap.meta["reason"] == m["reason"]
    summary = json.loads((tmp_path / f"watch-{start['id']}" / "summary.json").read_text())
    assert summary["matches"] == end["matches"] and len(summary["all_matches"]) == end["matches"]
    assert end["restore"]["run_state"].startswith("set back to AUTO")  # visible as soon as it has ended
    assert end["restore"]["settings_unchanged"] is True
    assert fake.text["TRMD"] == "AUTO"
    assert len(json.dumps(end)) < 10_000  # numbers and paths only, never samples


def test_watch_blocks_other_tools_and_stops(srv, fast):
    server, fake = srv
    fake.frame_source = _frames()
    fake.text.update(TRMD="STOP", SAST="Stop")
    start = server.watch_start(condition="voltage_outside", max_v=10.0, max_frames=100_000, max_duration_s=30)
    assert start["run_mode"] == "NORM"
    out = call(server, "identify")
    assert out.is_error and "watch_stop" in text_of(out)
    end = server.watch_stop(start["id"])
    assert end["state"] == "stopped" and end["stop_reason"] == "watch_stop"
    assert end["restore"]["run_state"].startswith("left stopped")
    assert fake.text["TRMD"] == "STOP"
    assert server.identify()["trigger_mode"] == "STOP"  # the scope is free again


def test_watch_max_matches_and_failure(srv, fast):
    server, fake = srv
    fake.frame_source = _frames()
    start = server.watch_start(condition="frequency_outside", max_hz=0.5e6, max_matches=3)
    end = _wait(server, start["id"])
    assert end["stop_reason"] == "max_matches (3)" and end["matches"] == 3

    def broken(n):
        raise_at = 3
        if n >= raise_at:
            fake.text["C1:TRA"] = "ON"
            fake.state["C1"]["data"] = b""  # empty frame
        return {}

    fake.frame_source = broken
    start = server.watch_start(condition="voltage_outside", min_v=-10, max_frames=5, max_duration_s=2)
    end = _wait(server, start["id"])
    assert end["empty_frames_skipped"] > 0


def test_watch_validation(srv):
    server, fake = srv
    for kw, msg in [
        (dict(condition="sideways"), "condition must be"),
        (dict(condition="voltage_outside"), "min_v and/or max_v"),
        (dict(condition="pulse_width"), "narrower_than_s"),
        (dict(condition="frequency_outside"), "min_hz"),
        (dict(condition="wrong_slope", max_duration_s=4000), "max_duration_s"),
        (dict(condition="wrong_slope", max_frames=0), "max_frames"),
        (dict(condition="wrong_slope", max_matches=101), "max_matches"),
        (dict(condition="wrong_slope", channel=2), "C2 is off"),
        (dict(condition="wrong_slope", slope="sideways"), "RISING or FALLING"),
    ]:
        with pytest.raises(ValueError, match=msg):
            server.watch_start(**kw)
    server.set_trigger(slope="either")
    with pytest.raises(ValueError, match="give slope"):
        server.watch_start(condition="wrong_slope")
    with pytest.raises(ValueError, match="no watch"):
        server.watch_status("nope")


# --- saved setups (Phase 6 item 4) ---------------------------------------------


def test_setup_save_compare_restore_undo(srv, tmp_path):
    server, fake = srv
    saved = server.save_setup("bench", note="probe comp")
    assert saved["path"].endswith("setups/bench.json")
    assert saved["channels"]["C2"] == {**saved["channels"]["C2"], "on": False}
    assert server.restore_setup("bench")["differences"] == []
    with pytest.raises(ValueError, match="overwrite"):
        server.save_setup("bench")

    # Change things across every stage.
    server.configure_channel(1, volts_per_div=2.0, offset_v=0.5, bandwidth_limit=True)
    server.configure_channel(2, enabled=True)  # pair shared: 1.4M becomes 700K
    server.set_acquisition(memory_depth="7M")
    server.set_timebase(1e-3, trigger_delay_s=1e-4)
    server.set_trigger(type="glitch", condition="less_than", time_s=1e-6, level_v=0.2, slope="falling")
    server.set_trigger(mode="normal")

    n = len(fake.commands)
    preview = server.restore_setup("bench")
    assert preview["applied"] is False
    assert not any(c.split()[0] in ("TDIV", "MSIZ", "TRSE", "C1:VDIV") and " " in c for c in fake.commands[n:])
    changed = {d["setting"] for d in preview["differences"]}
    assert {"channels.C1.volts_per_div", "channels.C2.on", "timebase.time_per_div_s", "acquisition.memory_depth",
            "trigger.type", "trigger.mode", "channels.C1.bandwidth_limit_20mhz"} <= changed
    # C2 is off in the setup: its other settings are not written.
    assert all(d["restore"] for d in preview["differences"])

    out = server.restore_setup("bench", apply=True)
    assert out["undo"].startswith("undo-")
    assert [d for d in out["differences_left"] if d["restore"]] == []
    assert "warnings" not in out
    cmds = out["commands"]
    # Channels first, the trigger after the time base and acquisition, the run mode last.
    assert cmds[0] == "C2:TRA OFF"
    assert cmds.index("TDIV 2US") < cmds.index("MSIZ 1.4M") < cmds.index("TRSE EDGE,SR,C1") < cmds.index("TRMD AUTO")
    assert cmds[-1] == "TRMD AUTO"
    assert fake.text["MSIZ"] == "1.4M" and fake.text["C2:TRA"] == "OFF"
    assert fake.trig_type == "EDGE" and fake.state["tdiv"] == pytest.approx(2e-6)
    assert fake.state["C1"]["vdiv"] == pytest.approx(1.0) and fake.bwl["C1"] == "OFF"
    # Nothing left to do: a second restore sends no setting command.
    again = server.restore_setup("bench", apply=True)
    assert again["commands"] == [] and again["undo"] is None

    # The undo snapshot brings the changed state back.
    back = server.restore_setup(out["undo"], apply=True)
    assert [d for d in back["differences_left"] if d["restore"]] == []
    assert fake.trig_type == "GLIT" and fake.text["MSIZ"] == "7M" and fake.text["TRMD"] == "NORM"
    names = [x["name"] for x in server.list_setups()["setups"]]
    assert "bench" in names and out["undo"] in names


def test_setup_names_and_checks(srv, tmp_path):
    server, fake = srv
    for bad in ("", "../x", "a b", "-x", "x" * 65):
        with pytest.raises(ValueError, match="setup name"):
            server.save_setup(bad)
    with pytest.raises(FileNotFoundError, match="no setup"):
        server.restore_setup("nothing")
    p = server.save_setup("one.json")["path"]
    assert p.endswith("one.json")
    data = json.loads(open(p).read())
    data["idn"] = "Siglent Technologies,SDS2104X Plus,X,1"
    open(p, "w").write(json.dumps(data))
    with pytest.raises(ValueError, match="not this scope"):
        server.restore_setup(p)


def test_setup_leaves_stop_and_off_channels(srv):
    server, fake = srv
    fake.text.update(TRMD="STOP", SAST="Stop")
    server.save_setup("stopped")
    fake.text.update(TRMD="AUTO", SAST="Trig'd")
    fake.state["C2"]["vdiv"] = 5.0  # C2 is off in the setup
    out = server.restore_setup("stopped", apply=True)
    left = {d["setting"]: d for d in out["differences_left"]}
    assert not left["trigger.mode"]["restore"] and "STOP/SINGLE" in left["trigger.mode"]["why_not"]
    assert not left["channels.C2.volts_per_div"]["restore"]
    assert out["commands"] == [] and fake.text["TRMD"] == "AUTO"


def test_scope_held_by_another_process_skips_discovery(srv, monkeypatch):
    server, fake = srv
    server.STATE.reset()
    other = Scope("127.0.0.1", port=fake.port, idle_timeout=None)  # stands in for another server
    try:
        other.idn()
        monkeypatch.delenv("SIGLENT_HOST", raising=False)
        monkeypatch.setattr(server.driver, "discover", lambda **k: pytest.fail("scanned the subnet"))
        monkeypatch.setattr(server.os, "getpid", lambda: -1)  # so the lock isn't ours
        server.STATE.scope = None
        res = call(server, "identify")
        assert res.is_error and "is in use by pid" in text_of(res)
        other.close()
        assert server.identify()["idn"].startswith("Siglent")  # same address, now free
    finally:
        other.close()


# --- warnings (Phase 6 item 5) ---------------------------------------------------


def test_caveats_checks(monkeypatch):
    from siglent_mcp import caveats

    assert caveats.probe("C1", 10.0) is None
    assert "×1, not the usual ×10" in caveats.probe("C1", 1.0)
    monkeypatch.setenv("SIGLENT_PROBE_ATTN", "1")
    assert caveats.probe("C1", 1.0) is None and caveats.probe("C1", 10.0)
    monkeypatch.setenv("SIGLENT_PROBE_ATTN", "any")
    assert caveats.probe("C1", 100.0) is None
    assert caveats.sampling("C1", 1e6, 1e9) is None
    assert "coarse" in caveats.sampling("C1", 1e6, 5e6)
    assert "aliased" in caveats.sampling("C1", 1e6, 2e6)
    assert caveats.sampling("C1", None, 1e9) is None
    assert caveats.clipped("C1", 0.0) is None and "12.5 %" in caveats.clipped("C1", 0.125)


def test_warnings_in_results(srv):
    server, fake = srv
    fake.state["C4"]["attn"] = 1.0
    w = server.identify()["warnings"]
    assert len(w) == 1 and w[0].startswith("C4 probe setting is ×1")
    # C1 driven off-screen; C4 a square wave of 6 samples per period.
    fake.state["C1"]["data"] = (np.frombuffer(square_codes(), np.int8) * 2.4).astype(np.int8).tobytes()
    fake.state["C4"]["data"] = np.tile(np.array([50, 50, 50, -50, -50, -50], np.int8), N // 6 + 1)[:N].tobytes()
    out = server.capture(channels=[1, 4])
    text = " | ".join(out["warnings"])
    assert "C1: 98.2 % of samples are off-screen" in text
    assert "C4 probe setting" in text and "C4: only 6 samples per period" in text
    assert "C1: only" not in text
    res = server.analyze(out["path"], channels=[4])
    assert [x[:12] for x in res["warnings"]] == ["C4 probe set", "C4: only 6 s", "C4: edges ta"]


def test_write_issue_becomes_a_warning(srv):
    server, fake = srv
    data = json.loads(text_of(call(server, "set_trigger", source=1, level_v=9.0)))
    assert data["warnings"] == [f"C1:TRLV 9.000000E+00: changed, the scope reads back {data['write_check'][0]['readback']}"]


def test_measure_warns_on_undersampling(srv):
    server, fake = srv
    fake.state["sara"] = 2e6  # FREQ is 1 MHz in the fake
    out = server.measure(1, ["FREQ"])
    assert any("aliased" in w for w in out["warnings"])
