import io
import logging
import os
import socket
import threading
import time

import numpy as np
import pytest
from PIL import Image

from fake_scope import IDN, FakeScope
from siglent_mcp import driver
from siglent_mcp.driver import (
    Scope,
    ScopeError,
    UnsafeCommand,
    check_command,
    check_host,
    check_query,
    codes_to_volts,
    decode_codes,
    discover,
    parse_number,
    sample_times,
)


@pytest.fixture
def fake():
    with FakeScope() as f:
        yield f


def scope_for(fake, **kw) -> Scope:
    return Scope("127.0.0.1", port=fake.port, timeout=2.0, **kw)


# --- pure functions ---------------------------------------------------------


def test_signed_byte_edges():
    codes = decode_codes(bytes([0x00, 0x01, 0x7F, 0x80, 0xFC, 0xFF]))
    assert codes.tolist() == [0, 1, 127, -128, -4, -1]


def test_volts_guide_example():
    # Guide p. 249: code 0x02, VDIV 0.5 V, OFST −0.5 V → 0.54 V.
    v = codes_to_volts(decode_codes(b"\x02"), vdiv=0.5, ofst=-0.5)
    assert v[0] == pytest.approx(0.54)


def test_volts_measured_square_wave():
    # Measured 2026-12-03 on C4: 5 V/div, OFST −14.6 V, codes −73…77 → 0…30 V.
    v = codes_to_volts(np.array([-73, 77], dtype=np.int8), vdiv=5.0, ofst=-14.6)
    assert v.tolist() == pytest.approx([0.0, 30.0])


def test_times_guide_example():
    # Guide p. 249: TDIV 5 ns, SARA 1 GSa/s → −35 ns, −34 ns.
    t = sample_times(2, tdiv=5e-9, sara=1e9, trdl=0.0)
    assert t.tolist() == pytest.approx([-35e-9, -34e-9])


def test_times_trigger_delay_sign():
    # Measured 2026-12-03: at 200 µs/div, 500 MSa/s, TRDL +2 µs, the trigger
    # edge was at index 700999; it must come out at t ≈ 0.
    t = sample_times(1_400_000, tdiv=2e-4, sara=5e8, trdl=2e-6)
    assert abs(t[700_999]) < 1e-8
    t = sample_times(1_400_000, tdiv=2e-4, sara=5e8, trdl=-2e-6)
    assert abs(t[699_002]) < 1e-8


@pytest.mark.parametrize(
    "text,value",
    [
        ("1.00E+09", 1e9),
        ("-0.00E+00", 0.0),
        ("1.00E+01V", 10.0),
        ("1.00E+09Sa/s", 1e9),
        ("2.00E-06S", 2e-6),
        ("1.4M", 1.4e6),
        ("14k", 14e3),
        ("500mV", 0.5),
    ],
)
def test_parse_number(text, value):
    assert parse_number(text) == pytest.approx(value)


def test_parse_number_rejects_text():
    with pytest.raises(ScopeError):
        parse_number("OFF")


# --- safety -----------------------------------------------------------------


@pytest.mark.parametrize("cmd", ["C1:VDIV 1V\n*RST", "TDIV 1US;*RST", "A\rB", "x\x00", "", "  ", "TDIV 1µS"])
def test_check_command_rejects(cmd):
    with pytest.raises(UnsafeCommand):
        check_command(cmd)


def test_check_query_requires_question_mark():
    assert check_query(" C1:VDIV? ") == "C1:VDIV?"
    with pytest.raises(UnsafeCommand):
        check_query("C1:VDIV 1V")


@pytest.mark.parametrize("host", ["192.168.0.10", "10.1.2.3", "172.16.0.1", "127.0.0.1"])
def test_check_host_private_ok(host):
    assert check_host(host) == host


@pytest.mark.parametrize("host", ["8.8.8.8", "100.122.253.10", "224.0.0.1", "0.0.0.0"])
def test_check_host_public_rejected(host):
    with pytest.raises(UnsafeCommand):
        check_host(host)


def test_scope_refuses_public_host():
    with pytest.raises(UnsafeCommand):
        Scope("8.8.8.8")


def test_unsafe_command_not_sent(fake):
    with scope_for(fake) as s:
        with pytest.raises(UnsafeCommand):
            s.write("TDIV 1US;*RST")
    assert not any("RST" in c for c in fake.commands)


# --- connection and text replies -------------------------------------------


def test_connect_sends_chdr_off_first(fake):
    with scope_for(fake) as s:
        assert s.idn() == IDN
    assert fake.commands[:3] == ["CHDR OFF", "*OPC?", "*IDN?"]


def test_query_number(fake):
    with scope_for(fake) as s:
        assert s.query_number("SARA?") == 1e9
        assert s.query_number("C2:OFST?") == -0.5


def test_audit_log(fake, caplog):
    caplog.set_level(logging.INFO, logger=driver.AUDIT_LOGGER)
    with scope_for(fake) as s:
        s.query("TDIV?")
    msgs = [r.getMessage() for r in caplog.records]
    assert "send CHDR OFF" in msgs
    assert "send TDIV?" in msgs


def test_idle_timeout_closes_and_reconnects(fake):
    s = scope_for(fake, idle_timeout=0.2)
    try:
        s.idn()
        assert s.connected
        time.sleep(0.5)
        assert not s.connected
        assert s.idn() == IDN
        assert fake.connections == 2
        # CHDR OFF is sent again on the new connection.
        assert fake.commands.count("CHDR OFF") == 2
    finally:
        s.close()


def test_timeout_drops_connection(fake):
    with Scope("127.0.0.1", port=fake.port, timeout=0.3) as s:
        with pytest.raises(ScopeError):
            s.query("NOSUCH?")  # the fake, like the scope, doesn't answer
        assert not s.connected
        assert s.idn() == IDN  # a fresh connection works


# --- binary blocks ----------------------------------------------------------


def test_block_containing_lf_and_cr(fake):
    # Every byte value, including 0x0A and 0x0D, must survive.
    with scope_for(fake) as s:
        data = s.read_block("C1:WF? DAT2")
    assert data == bytes(range(256))


def test_block_split_across_many_reads():
    with FakeScope(chunk=3, chunk_delay=0.0005) as f:
        f.state["C1"]["data"] = bytes([0x0A, 0x0A, 0x0D, 0x0A] * 50) + b"#9"
        with Scope("127.0.0.1", port=f.port, timeout=2.0) as s:
            data = s.read_block("C1:WF? DAT2")
            assert data == f.state["C1"]["data"]
            # Nothing left over: the next text reply is clean.
            assert s.idn() == IDN


def test_empty_block(fake):
    with scope_for(fake) as s:
        assert s.read_block("C3:WF? DAT2") == b""
        assert s.idn() == IDN


def test_bad_block_end_raises():
    with FakeScope() as f:
        real = f.reply

        def broken(cmd):
            r = real(cmd)
            return r[:-2] + b"XX" if cmd.endswith("WF? DAT2") else r

        f.reply = broken
        with Scope("127.0.0.1", port=f.port, timeout=1.0) as s:
            with pytest.raises(ScopeError, match="0A 0A"):
                s.read_block("C1:WF? DAT2")
            assert not s.connected


# --- waveform ---------------------------------------------------------------


def test_get_waveform_guide_example(fake):
    with scope_for(fake) as s:
        wf = s.get_waveform(2)
    assert wf.channel == "C2"
    assert wf.n == 70
    assert wf.v[0] == pytest.approx(0.54)
    assert wf.t[0] == pytest.approx(-14e-6)  # −2 µs × 7
    assert wf.t[1] - wf.t[0] == pytest.approx(1e-9)
    assert wf.settings == {"vdiv": 0.5, "ofst": -0.5, "tdiv": 2e-6, "sara": 1e9, "trdl": 0.0, "attn": 1.0}
    assert wf.timestamp
    assert "WFSU SP,0,NP,0,FP,0" in fake.commands


def test_get_waveform_all_codes_and_delay(fake):
    fake.state["trdl"] = 1e-6
    with scope_for(fake) as s:
        wf = s.get_waveform("c1")
    assert wf.codes[0x7F] == 127 and wf.codes[0x80] == -128
    assert wf.v[0x7F] == pytest.approx(127 / 25)
    assert wf.v[0x80] == pytest.approx(-128 / 25)
    assert wf.t[0] == pytest.approx(-14e-6 - 1e-6)


@pytest.mark.parametrize("bad", [0, 5, "C5", "MATH", "x"])
def test_get_waveform_bad_channel(fake, bad):
    with scope_for(fake) as s:
        with pytest.raises(ValueError):
            s.get_waveform(bad)


# --- screenshot -------------------------------------------------------------


def test_screenshot_png_and_trailing_lf(fake):
    with scope_for(fake) as s:
        png = s.screenshot()
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
        with Image.open(io.BytesIO(png)) as im:
            assert im.size == (80, 48)
        # The LF after the BMP was consumed.
        assert s.idn() == IDN


def test_screenshot_split_reads():
    with FakeScope(chunk=1000) as f:
        with Scope("127.0.0.1", port=f.port, timeout=2.0) as s:
            assert s.screenshot()[:4] == b"\x89PNG"
            assert s.idn() == IDN


# --- discovery --------------------------------------------------------------


def test_discover_finds_fake(fake):
    found = discover(hosts=["127.0.0.2", "127.0.0.1", "8.8.8.8"], port=fake.port, connect_timeout=0.3)
    assert found == ("127.0.0.1", IDN)


def test_discover_nothing(fake):
    assert discover(hosts=["127.0.0.2"], port=fake.port, connect_timeout=0.2) is None


def test_subnet_hosts():
    hosts = driver.subnet_hosts("192.168.0.42")
    assert len(hosts) == 253
    assert "192.168.0.42" not in hosts
    assert hosts[0] == "192.168.0.1" and hosts[-1] == "192.168.0.254"


# --- real hardware (opt-in) -------------------------------------------------


@pytest.mark.skipif(not os.environ.get("SIGLENT_HOST"), reason="set SIGLENT_HOST to test the real scope")
def test_real_scope_read_only():
    """Read-only: IDN, one waveform from the first enabled channel, a screenshot."""
    with Scope(os.environ["SIGLENT_HOST"], timeout=15.0) as s:
        assert "SDS1104X-E" in s.idn()
        on = [c for c in (1, 2, 3, 4) if s.query(f"C{c}:TRA?") == "ON"]
        if on:
            wf = s.get_waveform(on[0])
            # Guide p. 36 gives plain "SANU?", but firmware 8.3.6.1.37R8 answers
            # only "SANU? C1" or "SANU? C3" (measured 2026-12-03); the others
            # get no reply. C1 covers the C1/C2 pair, C3 the C3/C4 pair.
            pair = "C1" if on[0] in (1, 2) else "C3"
            assert wf.n == int(s.query_number(f"SANU? {pair}"))
        assert s.screenshot()[:4] == b"\x89PNG"


# --- write verification -----------------------------------------------------


@pytest.mark.parametrize(
    "token,value",
    [
        ("5.00E-05", 5e-5),
        ("50US", 50e-6),
        ("1MS", 1e-3),
        ("500NS", 500e-9),
        ("100S", 100.0),
        ("100MV", 0.1),
        ("1.5V", 1.5),
        ("1.4M", 1.4e6),
        ("14K", 14e3),
        ("-0.00E+00", 0.0),
        ("10", 10.0),
    ],
)
def test_parse_value(token, value):
    assert driver.parse_value(token) == pytest.approx(value)


@pytest.mark.parametrize("token", ["ON", "D1M", "EDGE", "1.5XYZ", ""])
def test_parse_value_not_a_number(token):
    assert driver.parse_value(token) is None


@pytest.mark.parametrize(
    "header,requested,reply,ok",
    [
        ("TDIV", "50US", "5.00E-05", True),
        ("C1:VDIV", "1.234567E-01", "1.23E-01", True),  # 3 significant figures in the reply
        ("C1:TRLV", "1.5", "1.20E+00", False),
        ("C1:CPL", "a1m", "A1M", True),
        ("MSIZ", "14K", "1.4M", False),
        ("MSIZ", "14M", "14M", True),
        ("BWL", "C4,ON", "C1,OFF,C2,OFF,C3,OFF,C4,ON", True),
        ("BWL", "C4,ON", "C1,OFF,C2,OFF,C3,OFF,C4,OFF", False),
        ("TRSE", "EDGE,SR,C4,HT,OFF", "EDGE,SR,C4,HT,OFF", True),
        ("TRSE", "EDGE,SR,C4", "EDGE,SR,C4,HT,OFF", True),
        ("TRSE", "EDGE,SR,C4", "EDGE,SR,C1,HT,OFF", False),
        ("TRMD", "SINGLE", "STOP", True),  # SINGLE reads STOP once it has triggered
        ("TRMD", "AUTO", "STOP", False),
    ],
)
def test_values_match(header, requested, reply, ok):
    assert driver.values_match(header, requested, reply) is ok


def test_write_paces_and_confirms(fake):
    with scope_for(fake) as s:
        r = s.write("TDIV 50US")
    assert r.status == "confirmed" and r.readback == "5.00E-05"
    i = fake.commands.index("TDIV 50US")
    assert fake.commands[i : i + 3] == ["TDIV 50US", "*OPC?", "TDIV?"]


def test_command_and_opc_arrive_separately(fake):
    # Firmware 6.1.37R17 misreads a command's value when *OPC? shares its
    # TCP segment (measured 2026-12-03), so the driver pauses between them.
    with scope_for(fake) as s:
        s.write("TDIV 50US")
        s.write("TDIV 1MS")
    for cmd in ("CHDR OFF", "TDIV 50US", "TDIV 1MS"):
        seg = next(seg for seg in fake.segments if cmd in seg)
        assert "*OPC?" not in seg, (cmd, seg)


def test_write_reports_ignored_setting(fake):
    with scope_for(fake) as s:
        s.write("STOP")
        r = s.write("MSIZ 14K")
    assert r.status == "changed" and r.readback == "1.4M"
    assert "stopped" in r.note


def test_write_reports_clamped_value(fake):
    with scope_for(fake) as s:
        r = s.write("C1:TRLV 9.0")  # C1 is 1 V/div: the fake clamps to ±4.5 V
    assert r.status == "changed" and driver.parse_value(r.readback) == pytest.approx(4.5)


def test_write_retries_a_misread_value(fake):
    fake.misread_tdiv = 1
    with scope_for(fake) as s:
        r = s.write("TDIV 50US")
    assert r.status == "confirmed" and r.readback == "5.00E-05"
    assert "second try" in r.note
    assert fake.commands.count("TDIV 50US") == 2


def test_write_reports_change_after_retry(fake):
    fake.misread_tdiv = 2
    with scope_for(fake) as s:
        r = s.write("TDIV 50US")
    assert r.status == "changed" and r.readback == "1.00E-09"


def test_action_is_skipped(fake):
    with scope_for(fake) as s:
        r = s.write("STOP")
    assert r.status == "skipped"
    assert "STOP?" not in fake.commands


def test_no_query_form_is_unverified_and_remembered(fake):
    with scope_for(fake, readback_timeout=0.2) as s:
        t = time.monotonic()
        r = s.write("ZZZ 1")
        assert time.monotonic() - t < 1.0
        assert r.status == "unverified"
        assert s.idn() == IDN  # reconnected after the missing reply
        r2 = s.write("ZZZ 2")
    assert r2.status == "unverified"
    assert fake.commands.count("ZZZ?") == 1


def test_no_readback_list(fake):
    with scope_for(fake) as s:
        r = s.write("PACU FREQ,C1")
    assert r.status == "skipped" and "PACU?" not in fake.commands


def test_verify_false(fake):
    with scope_for(fake) as s:
        r = s.write("TDIV 1MS", verify=False)
    assert r.status == "skipped" and "TDIV?" not in fake.commands and "*OPC?" in fake.commands


def test_record_writes(fake):
    with scope_for(fake) as s, driver.record_writes() as writes:
        s.write("TDIV 1MS")
        s.write("STOP")
    assert [w.status for w in writes] == ["confirmed", "skipped"]


def _silent_server():
    """Accepts connections and never answers: a scope held by another client."""
    import socket
    import threading

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    held = []

    def run():
        while True:
            try:
                held.append(srv.accept()[0])
            except OSError:
                return

    threading.Thread(target=run, daemon=True).start()
    return srv, held


def test_busy_scope_message():
    srv, held = _silent_server()
    try:
        s = Scope("127.0.0.1", port=srv.getsockname()[1], timeout=1.0, handshake_timeout=0.3)
        with pytest.raises(ScopeError, match="another program"):
            s.idn()
        assert not s.connected
    finally:
        srv.close()
        for c in held:
            c.close()


def test_discover_reports_silent_hosts():
    srv, held = _silent_server()
    try:
        silent = []
        assert discover(["127.0.0.1"], port=srv.getsockname()[1], silent=silent) is None
        assert silent == ["127.0.0.1"]
    finally:
        srv.close()
        for c in held:
            c.close()


# --- one process per scope (Phase 6 item 5) -------------------------------------


def test_second_holder_gets_busy_message(fake):
    from siglent_mcp.driver import ScopeBusy, lock_holders

    a = Scope("127.0.0.1", port=fake.port, timeout=2.0, idle_timeout=None)
    b = Scope("127.0.0.1", port=fake.port, timeout=2.0, idle_timeout=None, lock_wait_s=0.2)
    try:
        assert a.idn() == IDN
        held = lock_holders()
        assert [(h["host"], h["port"], h["pid"]) for h in held] == [("127.0.0.1", fake.port, os.getpid())]
        n = fake.connections
        with pytest.raises(ScopeBusy, match=f"in use by pid {os.getpid()}"):
            b.idn()
        assert fake.connections == n  # never reached the scope
        a.close()
        assert lock_holders() == []
        assert b.idn() == IDN  # free once the first lets go
    finally:
        a.close()
        b.close()


def test_lock_released_when_connect_fails(tmp_path):
    from siglent_mcp.driver import lock_holders

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.close()  # nothing listens
    s = Scope("127.0.0.1", port=port, timeout=0.5)
    with pytest.raises(ScopeError, match="cannot connect"):
        s.idn()
    assert lock_holders() == []


def test_lock_waits_for_a_holder_letting_go(fake):
    a = Scope("127.0.0.1", port=fake.port, timeout=2.0, idle_timeout=None)
    b = Scope("127.0.0.1", port=fake.port, timeout=2.0, idle_timeout=None, lock_wait_s=2.0)
    try:
        a.idn()
        threading.Timer(0.3, a.close).start()
        assert b.idn() == IDN
    finally:
        a.close()
        b.close()
