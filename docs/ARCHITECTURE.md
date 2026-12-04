# Architecture

siglent-mcp is a Python MCP server that runs over stdio. Claude Code (or another MCP client) starts it, and it talks to the oscilloscope over raw SCPI on TCP port 5025. It is about 3,600 lines of Python in eight modules, plus 1,900 lines of tests.

```
 Claude ──MCP/stdio──▶ server.py ──▶ driver.py ──TCP 5025──▶ SDS1104X-E
                          │              │
                          │              ├─ audit log (every command)
                          │              └─ lock file (one process per scope)
                          ▼
                 captures.py ──▶ ./scope-captures/*.npz ◀── analysis.py, plot.py
```

## Modules

| Module | Lines | What it does |
|---|---|---|
| [`driver.py`](../src/siglent_mcp/driver.py) | 889 | The SCPI connection: discovery, safety checks, checked writes, binary block reads, waveform scaling, the screenshot, the per-scope lock. No MCP in it |
| [`server.py`](../src/siglent_mcp/server.py) | 1608 | The 19 MCP tools, the permission tiers, and the scope-specific rules for each setting |
| [`analysis.py`](../src/siglent_mcp/analysis.py) | 344 | Numbers from a record: levels, edges, timing, jitter, rise and fall, overshoot, glitches, delays, and the watch conditions. Takes arrays, returns plain numbers |
| [`captures.py`](../src/siglent_mcp/captures.py) | 128 | The capture file format: save and load |
| [`plot.py`](../src/siglent_mcp/plot.py) | 185 | PNG plots with Pillow, min/max per pixel column |
| [`watch.py`](../src/siglent_mcp/watch.py) | 254 | The background watch: a thread that takes, checks and saves frames |
| [`setups.py`](../src/siglent_mcp/setups.py) | 133 | Saved setups: the JSON format, names and differences |
| [`caveats.py`](../src/siglent_mcp/caveats.py) | 69 | The warning sentences results can carry |

## Waveforms never enter the model's context

This is the main design rule. A 1.4-million-point record is about 1.4 MB of samples; as text it would fill the model's context and still be useless to it.

1. `capture` reads each channel's record as a binary block and saves the raw signed 8-bit samples, the scaling settings and metadata in one compressed `.npz` file.
2. It returns the file path and a few numbers per channel.
3. `analyze` loads the file and returns measurements computed on every sample.
4. `plot` loads the file and returns a PNG. Each pixel column is drawn from the minimum to the maximum of its samples. Taking every Nth sample instead would hide a glitch one sample wide; min/max can't.

The raw codes are saved rather than volts: one byte per sample instead of four or eight, and exactly what the scope sent. Scaling is `V = code × VDIV/25 − OFST`, and time is `t = −TDIV × 7 − TRDL + i/SARA`, which puts the trigger at t = 0.

## Reading binary blocks

A waveform reply is `DAT2,#9<9-digit length><data>\n\n`. The driver parses the length and reads exactly that many bytes. It never reads up to a line feed, because the samples can contain any byte value, including 0x0A. The screenshot reply is different: a bare BMP with no length header, so its length is taken from the BMP's own header.

## Every write is checked

The scope never reports an error over SCPI. It silently ignores a command it doesn't accept, clamps or rounds a value out of range, and on firmware R17 sometimes misreads a command outright. So `Scope.write` treats every setting as unconfirmed until it has seen it:

1. Send the command, wait 50 ms, then send `*OPC?` and wait for the `1`.
2. Read the setting back with the same header and a `?`, and compare it with what was asked, allowing for unit suffixes and rounding.
3. Classify the result:
   - `confirmed`: it reads back as asked
   - `changed`: the scope refused, clamped or rounded it
   - `unverified`: the setting has no query form (remembered, so it isn't asked again)
   - `skipped`: an action with no value
4. If it reads back differently, resend once. A resend that fixes it is logged as a warning.

Each tool collects its write results. Anything not confirmed is added to the tool's result, both as data (`write_check`) and as a sentence in `warnings`, so Claude sees it without having to look.

The 50 ms gap and the resend come from measurements: with no gap, R17 misread more than half of the commands sent in the same TCP packet as `*OPC?`. A gap made it rare but didn't stop it, and the resend covers the rest. The data is in [HARDWARE_NOTES.md](HARDWARE_NOTES.md#firmware-r17-misreads-commands-that-share-a-tcp-segment).

## One connection, one process

The scope serves one TCP client. A second connection is accepted but gets no reply, which looks just like a hung scope.

- The server holds one connection and closes it after 30 s without a command.
- While connected, the driver holds an `flock` on a lock file for that scope's address and port. A second process (another server or a script that uses the driver) waits up to 2 s, then gets `ScopeBusy` with the other process's id and start time.
- Without `SIGLENT_HOST`, the server scans the local /24 subnet on port 5025 and keeps the host whose `*IDN?` reply contains "Siglent". If another process already holds a lock, it uses that address instead of scanning.
- On connect it sends `CHDR OFF`, because the scope keeps that setting from earlier sessions.

## Safety

- Connects only to private-network and loopback addresses.
- Rejects newlines, control characters and `;` in any command passed through, so one tool call is one command.
- `scpi_query` accepts only queries ending in `?`, and refuses binary-reply queries.
- `scpi_command` exists only at the `full` tier.
- Every command sent is written to an audit log.
- Never sends a panel setup block (`PNSU`): on R17 it corrupts the setup. `restore_setup` writes settings one at a time instead.

## Scope state the tools must manage

Several tools exist mainly to hide the scope's surprises from the caller:

- **Settings ignored while stopped.** Memory depth, acquire mode and average count are silently ignored when the scope is stopped, so `set_acquisition` sets it running, makes the change, checks it, and stops or re-arms it again.
- **Stale frames.** A stopped scope holds whatever frame it last took. `capture` refuses to read one unless the last `single_capture` triggered and no setting has changed since.
- **One acquisition for all channels.** A running scope is stopped for `capture`, so all channels come from the same trigger, and set running again afterwards.
- **Disarming by re-arming.** `TRMD SINGLE` sent while the scope is already armed disarms it, so `single_capture` checks before arming.
- **Restore order.** Changing V/div scales the offset and moves the level of a trigger type that isn't active. `restore_setup` writes the probe, then V/div, then the offset, and the trigger after the channels.

## Watching for rare events

`watch_start` runs a thread that repeats: set running, wait for a trigger, stop, read, check the condition, save the frame if it matches. Tools that would touch the scope are refused while it runs.

The scope also has a history buffer of past frames, which looked like the faster way. Measured, it wasn't: switching to each stored frame takes about 80 ms, so at 14K points stop-and-read gave 6.4–6.5 frames per second and history 5.1–5.3, including recording time. Stop-and-read is also simpler, and its matches are full captures like any other.

## Tests

`uv run pytest` runs 173 tests in about 30 s, with no scope needed.

- [`tests/fake_scope.py`](../tests/fake_scope.py) is a TCP server that behaves like the real scope in the ways that matter. It serves one client at a time, keeps settings, answers queries in the scope's formats, returns waveform blocks and a BMP screenshot, and stays silent on unknown queries. It can split replies into small chunks, record which commands arrived in the same packet, and misread a time base command the way R17 does.
- `tests/test_driver.py` covers parsing, scaling, block reads across chunk boundaries, safety checks, write checking and resends, discovery and locking.
- `tests/test_server.py` calls the MCP tools against the fake scope, through the same wrapper Claude uses.
- One test runs read-only against a real scope when `SIGLENT_HOST` is set.

CI runs the tests on Python 3.11, 3.12 and 3.13.

## Choices and trade-offs

| Choice | Why |
|---|---|
| LAN, not USB | USB is reported to lose long replies on this series, and LAN needs no driver |
| Raw sockets, not PyVISA | One dependency fewer, and full control of timing, which R17's packet bug needs |
| NPZ files | NumPy loads them in one line; compressed; holds samples and metadata together |
| Pillow, not matplotlib | A small dependency, and min/max drawing needs only lines |
| Checked writes on every command | The scope reports no errors, so this is the only way to know a setting took. It costs 10–170 ms per command |
| Stop-and-read for watching | Measured faster than history frames at shallow depths, and simpler |
| No `PNSU` restore | It corrupted the setup on R17 |
