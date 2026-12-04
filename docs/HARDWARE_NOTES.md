# SDS1104X-E over LAN SCPI: notes from the hardware

These notes were measured on one **SDS1104X-E** while writing siglent-mcp, in December 2026. That was first on firmware 8.3.6.1.37R8, then on **8.3.6.1.37R17**; each section says which. The programming guide used was *SDS1000X-E Programming Guide EN02E* (Nov 2025). Places where the scope differs from that guide are marked **Differs from the guide**.

Other SDS1000X-E models and other firmware versions have not been tested.

## At a glance

The behaviour most likely to cost you time, if you write your own SCPI code for this scope:

| What happens | Details |
|---|---|
| Errors are never reported. Unknown queries get no reply at all | [Connection](#connection) |
| Firmware R17 misreads a command sent in the same TCP packet as the next one, with no error | [R17 bug](#firmware-r17-misreads-commands-that-share-a-tcp-segment) |
| The SCPI service can stop answering until a power cycle | [Known problem](#known-problem-scpi-stops-answering) |
| Plain `SANU?` gets no reply, though the guide documents it | [Waveforms](#waveforms-wf-dat2) |
| The record length follows `SANU?`, not the memory depth setting | [Waveforms](#waveforms-wf-dat2) |
| `SCDP` returns a BMP with no block header | [Screenshot](#screenshot-scdp) |
| Memory depth and acquire mode are ignored while stopped | [Acquisition](#acquisition-memory-depth-and-acquire-mode-msiz-acqw-avga) |
| `TRSE` reads every time value as seconds, whatever its unit suffix | [Trigger types](#trigger-types-trse) |
| `TRMD SINGLE` sent to an armed scope disarms it | [Single shot](#single-shot-and-run-state) |
| A V/div change scales the offset | [Channel settings](#channel-settings) |
| Restoring a panel setup with `PNSU` corrupts it | [PNSU](#panel-setup-over-scpi-pnsu-dont-send-it) |

## Connection
- Raw SCPI over TCP on port **5025**. The scope accepts **one client**: a second connection is accepted but gets no reply, which looks the same as the hang described below.
- `CHDR` (the command header in replies) is a global setting that stays set on the scope. Send `CHDR OFF` on every connect.
- **The scope ignores a malformed or unknown query and sends nothing back.** No error is queued. After a timeout the stream position is unknown, so siglent-mcp reconnects.
- **The scope reports no errors over SCPI**, so siglent-mcp checks every write: it sends `*OPC?`, waits for the `1`, then reads the setting back with `<header>?` and compares it with the request. Every command shape the tools use reads back correctly. A check takes 10–170 ms. `*OPC?` after a `TDIV` change answers after 0.62 s.
- `discover()` (a scan of the local /24 on port 5025, checking `*IDN?` for "Siglent") takes about 2 s.

## Firmware R17 misreads commands that share a TCP segment
- **Measured on R17; R8 parsed the same packets correctly.**
- When a command and the next command arrive in the same TCP segment, R17 can misread the first one, with no error: `TDIV 100US` followed at once by `*OPC?` sets 1 ns/div, and `C1:VDIV 1V` sets the minimum. A power cycle doesn't change this.
- How often the value came out wrong, by the gap before `*OPC?`:

  | Gap | Wrong |
  |---|---|
  | 0 ms | 17–24 of 30 |
  | 1 ms | 1–2 of 30 |
  | 10 ms | 1 of 300 |
  | 50 ms | 2 of 300 |
  | 500 ms | 0 of 300 |

  A pause alone doesn't fix it. siglent-mcp waits 50 ms before `*OPC?` (and after `CHDR OFF`) and resends a command once when the read-back differs. After that change, 14 writes through the tools were all right the first time.
- The R17 release notes list no socket fix. Updating from R8 to R17 reset C1 to ×1 probe attenuation and the memory depth to 14M.

## Known problem: SCPI stops answering
- **Seen once on R8:** the scope accepted TCP on 5025 and served its web page, but didn't answer `*IDN?`, even after a button press woke it from the screen saver. No other client held a connection. A power cycle fixed it.
- Other users on the EEVblog forum report the same lockup after 10–50 `WF? DAT2` reads on one socket.
- Stress tests on R17 didn't bring it back: 400 × 1.4 Mpt `WF?` plus 40 `SCDP` on one connection, 20 abandoned 14 Mpt transfers, and 300 reconnects.

## Waveforms (`WF? DAT2`)
- The reply is `DAT2,#9<9 digits><data>\n\n` (with `CHDR OFF`). Parse the `#9` header and read exactly that many bytes. **Don't stop reading at LF**: the data can contain 0x0A and 0x0D.
- Samples are signed int8: `V = code × VDIV/25 − OFST`.
- Time: `t[i] = −TDIV × 14/2 − TRDL + i/SARA`, which puts the trigger at t = 0. The sign of TRDL was checked: with TRDL = +2 µs, the edge sits at +2 µs before this correction.
- **The record length follows `SANU?`, not `MSIZ?`:** 28k points at 2 µs/div even with MSIZ 1.4M.
- **Differs from the guide:** plain `SANU?` (p. 36) gets no reply. Only `SANU? C1` and `SANU? C3` answer.
- Full-record read times over Wi-Fi, C4 at 1 ms/div (R8, three reads each; about one read in three takes about 0.09 s longer):

  | MSIZ | Points | Read time | Rate |
  |---|---|---|---|
  | 14K | 14 000 | 0.051–0.057 s | 0.24 MB/s |
  | 140K | 140 000 | 0.077–0.079 s | 1.8 MB/s |
  | 1.4M | 1 400 000 | 0.28–0.38 s | 5.0 MB/s |
  | 14M | 14 000 000 | 2.49–2.52 s | 5.6 MB/s |

## Screenshot (`SCDP`)
- `SCDP` returns a bare 800×480 16-bit BMP of 768066 bytes followed by one LF, with **no `#` block header**.

## Single shot and run state
- `SAST?` goes Arm → Ready → Stop, and `TRMD?` reads `STOP`, about 0.3 s after a trigger. With no trigger it stays `Ready`.
- `INR?` is no use for this: bit 0 is already set when the scope is armed.
- **`TRMD SINGLE` sent while already armed disarms the scope** (R17): `TRMD?` reads STOP, and `SAST?` then gets no reply at all until `TRMD AUTO`.

## Measurements (`PACU`, `PAVA?`)
- `PACU` adds a measurement to the end of the scope's list of 5 and skips one that's already there, so you can't predict its slot. siglent-mcp reads all five `PAVA? STATn` slots and matches them by source and parameter.
- The scope's FREQ std-dev can be wrong: 3.47E+06 with min 999.99 and max 1000. siglent-mcp flags any std-dev larger than half the min–max span.

## Acquisition: memory depth and acquire mode (`MSIZ`, `ACQW`, `AVGA`)
- **Measured on R17.**
- **All three are ignored while the scope is stopped.** There is no error, and the read-back shows the old value. The scope shows "please exit stop mode" for a moment. Set it running (`TRMD AUTO`) first.
- **The allowed depths depend on which channels are on.**
  - If no pair (C1/C2, C3/C4) has both channels on: 14K, 140K, 1.4M, 14M.
  - If any pair has both channels on: 7K, 70K, 700K, 7M.
  - A depth from the other set is ignored. C1+C3 counts as one channel per pair (14M); C1+C3+C4 gives 7M.
  - Turning C2 on changes 14M to 7M, and turning it off changes it back.
- **The record can be longer than `MSIZ`:**
  - 500 µs/div at 1.4M: 250 MSa/s, 1.75 Mpts.
  - 14K: 2 MSa/s, 14 Kpts.
  - 14M on one channel: 1 GSa/s, 7 Mpts.
  - 7M with C1+C2: 500 MSa/s, 3.5 Mpts.
- **AVERAGE and HIGH_RES cap the depth at 1.4M** (700K with both channels of a pair on). Entering either mode lowers `MSIZ` to the cap, and it stays lowered after going back to SAMPLING. PEAK_DETECT keeps 14M (7 Mpts at 1 GSa/s).
- **`AVGA n` switches the scope to AVERAGE.** Counts 4 to 1024 were accepted; 100 and 2048 were refused. `ACQW?` reads `AVERAGE,16` in average mode.
- `ACQW HIGH_RES` works on this model. Each write plus its read-back took 60–290 ms.

## Trigger types (`TRSE`)
- **Measured on R17.**
- **Differs from the guide: time values ignore their unit suffix.** "1US", "1uS" and "300US" are all read as seconds: 1 s, and 300 s clamped to 4.2 s. The guide's examples (1.43uS, 5nS, 2.8mS) would set 1.43 s and so on. Bare E-notation seconds work (`1.43E-06`).
- **Ranges (values outside are clamped):**
  - EDGE holdoff: 80 ns to 1.5 s (1E-08 → 8.00E-08; 1.6 and 2 → 1.5).
  - Other types: 2 ns to 4.2 s (1E-09 → 2E-09; 5 → 4.2).
  - An `HV` larger than `HV2` gets swapped.
- **Only EDGE has a holdoff** (`HT,TI` / `HT,OFF`). For the other types, `HT`/`HV` set the type's own condition:
  - GLIT, RUNT: `PS`, `PL`, `P2`, `P1`
  - SLEW, INTV: `IS`, `IL`, `I2`, `I1`
  - DROP: `TI`

  Holdoff for the non-edge types exists only on the front panel.
- **Partial commands:**
  - `SR` must be present: `TRSE GLIT,HV,3E-04` is ignored.
  - `HV` is accepted only with `HT`, and `HV2` only with `HV` (and `HT`). `HT` alone keeps the stored `HV`.
  - `TRSE <type>,SR,<src>` switches the type and brings back that type's stored condition. Changing the source keeps the holdoff.
- **Source:** it must be a channel that is on. An off channel, or `EX`/`EX5`, is ignored: the 4-channel model has no EXT input. Once, after a resent command, the source switched to LINE instead.
- **Level (`TRLV`, `TRLV2`), slope (`TRSL`) and coupling (`TRCP`) are stored per trigger type.** EDGE kept 1.5 V, POS, HFREJ while GLIT had 1.2 V, NEG, DC. Unused types default to 0 V, POS, DC.
- **A trigger type that isn't active keeps its level in divisions**, so a V/div change moves it: EDGE at 1.5 V read 3.0 V after C1 went from 0.5 to 1 V/div with GLIT active. The active type's level stays in volts.
- `TRLV2` (low) can't go above `TRLV` (high), and `TRLV` can't go below `TRLV2`; each is clamped to the other.
- Once, after `TRSE EDGE,...,HV,2` (holdoff then 1.5 s), the scope was silent for 3 s. This didn't happen again.
- **Checked on the probe-compensation signal** (1 kHz, 500 µs pulses), arming single shot once per value:
  - GLIT `PL` (wider than t): triggers below 500 µs and not above (490 µs triggers, 510 µs doesn't). INTV `IL` switches at 1 ms. Both exact.
  - GLIT `PS` and INTV `IS` (narrower than t) **always trigger with DC trigger coupling**, even `PS` 100 ns. *Inference:* noise on the ~1 µs edges makes ns-wide pulses (see the next section). With HFREJ, `PS` switches at 500 µs and `IS` at 1 ms, exactly.
  - SLEW `IS` 2 µs (levels 0.5 V and 2.5 V) triggers; `IS` 50 ns doesn't.
  - RUNT `PL` 1 µs with levels 2.5 V and 0.5 V: no trigger, because the signal makes the full swing. With the high level at 3.6 V (above the 3.06 V top): triggers; `PL` 400 µs triggers, 600 µs doesn't.
  - DROP `TI`: triggers below 500 µs and not above, for POS and NEG and for DC and HFREJ. It counts from an edge of the set slope until the level is crossed again in either direction, not until the next edge of the same slope.

## Trigger on the wrong edge
- With C1 on the probe-compensation signal, DC trigger coupling, rising edge at 1.50 V and AUTO, infinite persistence over 90 s showed a few inverted frames. Their edges were in the normal places, so they had triggered half a period off, not been forced.
- *Likely cause (inference):* noise of about ±0.1 V on the ~1 µs edge, so each edge crosses 1.5 V 3–6 times, and a falling edge has brief upward crossings.
- Measured with siglent-mcp's `watch_start` (condition `wrong_slope`; 14K, 2 MSa/s, 500 µs/div):
  - DC trigger coupling: **5 wrong-edge frames in 802** (189 s). The falling edge was at t = +0.15 to +0.47 µs.
  - HFREJ: **0 in 4065 frames** (900 s). The scope's frequency readout went from 1.02–1.03 kHz to 1.00000 kHz.
- HFREJ can stop the scope triggering on fast clocks or short pulses: use DC for those.

## History frames (`HSMD`, `FRAM`, `FTIM`)
- **Measured on R17.**
- `HSMD ON` stops the scope. `FRAM?` returns the number of frames recorded: 253 after about 3 s at 14K and 500 µs/div, with frames 8 ms apart (about 125 frames/s).
- Frames are numbered from 1. `FRAM 0` is refused (it stays at 1). `FTIM?` returns e.g. `01: 50: 43. 173525`. `HSLST?` reads OFF.
- `HSMD OFF` goes back to the previous run mode (AUTO).
- `C1:WF? DAT2` reads the frame selected with `FRAM`: the same frame read twice is identical, and neighbouring frames differ.
- **Reading history is slow.** At 14K over Wi-Fi, `WF?` takes 13 ms, but the scope takes about 80 ms to switch to a frame (`FRAM` + 50 ms + `FRAM?` = 129 ms; `*OPC?` takes the same). Reading only 1000 points doesn't help. That's 148–157 ms per frame.
- **Compared with stop-and-read** (run, stop, read), 60 frames, 3 rounds:

  | Points | Stop-and-read | History (incl. recording) |
  |---|---|---|
  | 14K | 6.39–6.53 frames/s | 5.09–5.27 frames/s (2 s recording) |
  | 140K | 204 ms/frame | 175 ms/frame |

  siglent-mcp's `watch_*` tools use stop-and-read. History would only win for deep records, or for events too close together for stop-and-read to catch.
- Once, right after `HSMD OFF` following an 11-frame history batch, a stop-and-read `WF?` returned 0 points. This didn't happen again.

## Channel settings
- Channels that are off still answer `VDIV?`, `ATTN?`, `OFST?` and `CPL?`.
- **A V/div change scales `OFST`** (−1.46 → −2.92 V at 0.5 → 1 V/div), so set V/div before the offset.

## Panel setup over SCPI (`PNSU`): don't send it
- **Measured on R17.** `PNSU <#9 block>` with the XML from `PNSU?` got no `*OPC?` reply and set 130 of 1368 settings to zero or their minimum (TDIV 1 ns, 50 µV/div, C1 off, probes reset). Resending the same bytes did the same. Settings reachable over SCPI could be put back; 94 front-panel-only values stayed changed.
- `PNSU?` (reading the setup) is safe, but slow (13 s), and it is followed by 1394 bytes that the block header doesn't count.
- siglent-mcp's `restore_setup` writes core settings one by one through checked SCPI writes instead.
