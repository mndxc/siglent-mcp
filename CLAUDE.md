# siglent-mcp — Agent Instructions

An MCP server (Python, stdio) that lets Claude control a **Siglent SDS1104X-E** oscilloscope over the LAN and read its waveforms. It is meant to be registered at **user scope**, so any project can use it.

If `CLAUDE.local.md` exists, it holds notes for one particular machine and scope (git-ignored). Read it as well.

## Where things are documented
- **What the scope actually does over SCPI:** `docs/HARDWARE_NOTES.md`. Read it before changing the driver. Where the scope differs from the programming guide, the notes win.
- **Command syntax:** Siglent's *SDS1000X-E Programming Guide* (EN02E, Nov 2025). Check against the notes above.
- **Tools:** `docs/TOOLS.md`. **Design:** `docs/ARCHITECTURE.md`. **Setup:** `README.md`. Keep these in step with the code: a new tool or argument goes in `docs/TOOLS.md`, and a design change in `docs/ARCHITECTURE.md`.
- When you find new hardware behaviour, add it to `docs/HARDWARE_NOTES.md` with the firmware version and date.

## Status
- All the tools in the README work against a real SDS1104X-E (firmware 8.3.6.1.37R8, then R17). `uv run pytest` runs 173 tests against a fake scope (`tests/fake_scope.py`), plus one read-only test against a real scope when `SIGLENT_HOST` is set.
- Not built yet: `check_*` tools for board bring-up.
- **Where the code differs from the original design:** `analyze` reports overshoot and undershoot but no separate ringing measure; `plot` uses Pillow, not matplotlib; watching uses stop-and-read, not history frames (faster at 14K); only EDGE triggers have a holdoff; `restore_setup` writes settings one by one instead of sending `PNSU`.
- **Things that bite:**
  - R17 misreads a command that shares a TCP segment with the next one. Keep `COMMAND_GAP_S` and the resend in `Scope.write`.
  - `MSIZ`, `ACQW` and `AVGA` are ignored while the scope is stopped.
  - `TRMD SINGLE` sent while already armed disarms the scope.
  - The scope serves one TCP client. Don't run a script against it within 30 s of an MCP tool call: the server still holds the connection, and the script gets silence that looks like the SCPI hang.

## Decisions (2026-12-03)
- **Default tier is `config`:** Claude may change scope settings.
  - `read` allows observing only.
  - `full` adds `scpi_command`, which is off otherwise.
  - Set with `SIGLENT_TIER`.
- **Captures are saved per project:** by default in `./scope-captures/` in the working directory of the Claude Code session. `SIGLENT_DATA_DIR` overrides it.
  - The server uses its working directory. Registered with `uv run --project`, that is the directory the client starts it in. Claude Code starts it in the project directory (checked).
- **The scope is found automatically:** scan the local /24 subnet on port 5025 and check the `*IDN?` reply for "Siglent". `SIGLENT_HOST` is optional.

## Hard rules
- **Waveform data never goes into the model's context.**
  - `capture` saves the full record (NPZ, with settings and a timestamp) and returns a summary plus the file path.
  - `analyze` returns numbers.
  - `plot` returns a PNG drawn with min/max reduction, never by keeping every Nth point.
- **Binary blocks:** parse the `#9<9 digits>` header and read exactly that many bytes. **Never stop reading at LF:** the data can contain 0x0A and 0x0D. The block ends with `0A 0A`.
- **Scaling:**
  - Bytes are signed int8: `V = code × VDIV/25 − OFST`.
  - Time: `t[i] = −TDIV × 14/2 − TRDL + i/SARA`, which puts the trigger at t = 0. The sign of TRDL was confirmed on the hardware on 2026-12-03: with TRDL = +2 µs, the edge sits at +2 µs before the correction.
- **LAN only.** USB reportedly loses long replies on this series. The scope accepts **one TCP client** on port 5025, so hold one connection and drop it after an idle timeout.
- **Safety:**
  - connect only to private-LAN addresses
  - reject newlines, control characters and `;` in commands passed through
  - `scpi_query` accepts only queries ending in `…?`
  - log every command sent to an audit log
- **Never send a `PNSU` block to the scope** (firmware R17 corrupts the setup; see `docs/HARDWARE_NOTES.md`). `PNSU?` (save) is fine, but slow (13 s) and followed by 1394 undeclared bytes.
- **Before an untested write to the scope** (a block write, a command no tool uses yet, anything that may change many settings): save the setup with `PNSU?` first and ask the user.
- **Credit:** design ideas come from siglent-sds-mcp (MIT) and hams_open `scope_mcp`, as listed in the README. Don't copy code without the MIT notice.
- **Specs are exact:** copy values from the guide or datasheet with their units, and don't round them.

## Layout
```
src/siglent_mcp/driver.py   SCPI over TCP: connect, query, read_block, get_waveform, screenshot, discover
src/siglent_mcp/server.py   MCP tools (listed in the README); entry point main()
src/siglent_mcp/captures.py NPZ capture format: save_capture, load_capture
src/siglent_mcp/analysis.py numbers from records (edges, timing, levels); no arrays out
src/siglent_mcp/plot.py     PNG plots, min/max per pixel column
src/siglent_mcp/watch.py    background watch for rare events (stop-and-read, saves matches as NPZ)
src/siglent_mcp/setups.py   saved setups: JSON format, names, differences (scope I/O is in server.py)
src/siglent_mcp/caveats.py  the sentences in every result's warnings list
tests/                      pytest; fake scope server with canned replies
```

## Commands
- `uv run pytest`: run the tests
- `uv run siglent-mcp`: run the server
- Register it: `claude mcp add --scope user siglent -- uv run --project <path-to-clone> siglent-mcp`. Use `--project`, **not** `--directory`: `--directory` changes the working directory, so every project's captures would end up in this repo.
- Cross-check when numbers look wrong: `npx -y siglent-sds-mcp` (`SIGLENT_IP=<ip>`) is a server already tested on the SDS1104X-E. Only one client can be connected at a time.
