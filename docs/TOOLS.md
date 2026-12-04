# Tools

The server offers 19 tools. Each belongs to a permission tier, set with `SIGLENT_TIER`:

- **`read`**: observe only. Nothing on the scope changes.
- **`config`** (default): also change settings, capture and watch.
- **`full`**: also send raw SCPI commands.

Units are SI throughout: volts, seconds, hertz. Times in results are seconds from the trigger (t = 0). Volts are at the probe tip, using the channel's probe setting.

Each tool's full description, as Claude sees it, is its docstring in [`src/siglent_mcp/server.py`](../src/siglent_mcp/server.py).

## At a glance

| Tool | Tier | What it does |
|---|---|---|
| [`identify`](#identify) | read | Model, run state, time base, trigger and every channel's setup |
| [`measure`](#measure) | read | The scope's own measurements, optionally with statistics |
| [`screenshot`](#screenshot) | read | The scope's screen as a PNG |
| [`scpi_query`](#scpi_query) | read | Any one SCPI query |
| [`analyze`](#analyze) | read | Numbers from a saved capture |
| [`plot`](#plot) | read | A PNG of a saved capture |
| [`configure_channel`](#configure_channel) | config | On/off, V/div, offset, coupling, probe, bandwidth limit |
| [`set_timebase`](#set_timebase) | config | Time per division and trigger delay |
| [`set_acquisition`](#set_acquisition) | config | Memory depth, acquire mode, average count |
| [`set_trigger`](#set_trigger) | config | Trigger type, source, levels, slope, coupling, holdoff or condition, mode |
| [`single_capture`](#single_capture) | config | Arm once and wait for the trigger |
| [`capture`](#capture) | config | Save full records to a file |
| [`watch_start`](#watch_start-watch_status-watch_stop) | config | Start a background watch for a rare event |
| [`watch_status`](#watch_start-watch_status-watch_stop) | read | Progress and matches of a watch |
| [`watch_stop`](#watch_start-watch_status-watch_stop) | config | End a watch early |
| [`save_setup`](#save_setup-list_setups-restore_setup) | read | Save the core settings to a file |
| [`list_setups`](#save_setup-list_setups-restore_setup) | read | List saved setups |
| [`restore_setup`](#save_setup-list_setups-restore_setup) | config | Show differences from a saved setup, or put it back |
| [`scpi_command`](#scpi_command) | full | Any one SCPI command |

## Observing

### `identify`
No arguments. Returns the `*IDN?` reply, the permission tier, the data directory, the run state, the time base, the acquisition (memory depth, acquire mode, record length), the trigger (type, source, level, slope, coupling, mode) and each channel's on/off, V/div, offset, coupling, probe setting and 20 MHz bandwidth limit. Call it first.

### `measure`
`measure(channel, parameters=None, statistics=False, settle_s=1.0)`

The scope's automatic measurements on one channel. `parameters` can be any of `PKPK MAX MIN AMPL TOP BASE CMEAN MEAN STDEV VSTD RMS CRMS OVSN FPRE OVSP RPRE LEVELX PER FREQ PWID NWID RISE FALL WID DUTY NDUTY`. A value of `null` means the scope couldn't measure it (`****` on its screen).

With `statistics=true` (config tier, at most 5 parameters), the parameters become the scope's on-screen measurements, statistics are turned on, and after `settle_s` each one comes back with current, mean, min, max, std-dev and count. The scope's std-dev is sometimes wrong (see [HARDWARE_NOTES.md](HARDWARE_NOTES.md#measurements-pacu-pava)); such a value is flagged.

### `screenshot`
`screenshot(save=False)`

The scope's 800 × 480 screen as a PNG. `save=true` also writes it to the data directory.

### `scpi_query`
`scpi_query(query)`

One SCPI query, which must end in `?`. Replies have no header. Binary replies (`WF?`, `SCDP`) are refused: use `capture` or `screenshot`. A query the scope doesn't understand gets no reply and times out.

## Working with captures

### `analyze`
`analyze(path, channels=None, t_start=None, t_end=None, hysteresis=0.1, glitch_width_s=None, reference_channel=None)`

Numbers from a saved capture, computed on every sample. For each channel:

- DC statistics: min, max, peak-to-peak, mean, RMS, standard deviation
- for switching signals: base, top and amplitude levels; rising and falling edge counts and the first edge times; period statistics and RMS period jitter; frequency; high and low widths; duty cycle; 10–90 % rise and fall times; overshoot and undershoot; the narrowest pulse

`t_start`/`t_end` select a window. `hysteresis` is the edge threshold band, as a fraction of the amplitude. `glitch_width_s` reports pulses narrower than that. `reference_channel` adds the delay from each of its rising edges to the next rising edge on every other channel.

### `plot`
`plot(path, channels=None, t_start=None, t_end=None, width=1200, panel_height=200)`

A PNG of a saved capture or a window of it, one panel per channel. Each pixel column is drawn from the minimum to the maximum of its samples, never by skipping samples, so a pulse one sample wide still shows.

## Setting up the scope

Every setting below is written, waited for (`*OPC?`), read back and compared. Only the arguments given are changed. The reply reads back what the scope actually set.

### `configure_channel`
`configure_channel(channel, enabled=None, volts_per_div=None, offset_v=None, coupling=None, probe_attenuation=None, bandwidth_limit=None)`

`volts_per_div` and `offset_v` are at the probe tip. `coupling` is `DC`, `AC` or `GND` (1 MΩ). `probe_attenuation` is one of 0.1 to 10000 in 1-2-5 steps; set it before V/div. `bandwidth_limit` is the 20 MHz filter.

### `set_timebase`
`set_timebase(time_per_div_s=None, trigger_delay_s=None)`

### `set_acquisition`
`set_acquisition(memory_depth=None, mode=None, average_count=None)`

- `memory_depth`: 14K, 140K, 1.4M or 14M while at most one channel of each pair (C1/C2, C3/C4) is on; 7K, 70K, 700K or 7M while both channels of a pair are on. A full 1.4 Mpt read takes about 0.3 s over Wi-Fi, 14 Mpts about 2.5 s per channel.
- `mode`: `SAMPLING`, `PEAK_DETECT`, `AVERAGE` or `HIGH_RES`. Average and high-res allow at most 1.4M.
- `average_count`: 4 to 1024 in powers of two; selects average mode.

The scope ignores these settings while it is stopped, so a stopped or armed scope is set running for the change and then put back.

### `set_trigger`
`set_trigger(type=None, source=None, level_v=None, level2_v=None, slope=None, mode=None, coupling=None, holdoff_s=None, condition=None, time_s=None, time2_s=None)`

- `type`: `EDGE`, `SLEW`, `GLITCH`, `INTERVAL`, `RUNT` or `DROPOUT`. The scope stores each type's own condition, levels, slope and coupling, and switching type brings them back.
- `source`: channel 1–4 (it must be on), or `LINE` (edge only).
- `level_v`: the trigger level; for slew and runt the high level, with `level2_v` the low one.
- `slope`: `RISING` or `FALLING` (for glitch and runt, the pulse polarity); `EITHER` for edge only.
- `mode`: `AUTO`, `NORMAL` or `SINGLE` (prefer `single_capture`).
- `coupling`: `DC`, `AC`, `HFREJ` or `LFREJ`. `HFREJ` stops noise on a slow edge from triggering on the wrong edge, but can miss fast clocks and short pulses.
- `holdoff_s`: edge only, 80 ns to 1.5 s, or 0 for off.
- `condition` with `time_s`/`time2_s`, for glitch, runt, slew and interval: `less_than`, `greater_than`, `inside` or `outside`, 2 ns to 4.2 s. For dropout, `time_s` is the time after an edge with no crossing of the level.

The reply includes a `meaning` line that spells out the condition in words.

## Capturing

### `single_capture`
`single_capture(timeout_s=10.0)`

Arms one acquisition and waits for the trigger. If it triggers, the scope stops and holds that frame; follow with `capture`. If not, the scope stays armed and will capture when the trigger comes.

### `capture`
`capture(channels=None, label=None, allow_stale=False)`

Reads the full record of the given channels (default: all that are on) and saves them in one file in the data directory. Returns the path and a short summary per channel: the number of samples, DC statistics, the frequency if the signal is switching, and the share of samples off-screen. Nothing else of the waveform comes back.

If the scope is running, it is stopped for the read so all channels come from the same acquisition, then set running again. A stopped scope may be holding an old frame, so reading it is refused unless the last `single_capture` triggered (and no setting changed since), or `allow_stale=true`.

### `watch_start`, `watch_status`, `watch_stop`
`watch_start(condition, channel=None, channels=None, slope=None, window_s=None, min_v=None, max_v=None, narrower_than_s=None, wider_than_s=None, min_hz=None, max_hz=None, max_duration_s=60, max_frames=1000, max_matches=10, mode=None, label=None)`

Watches for a rare event in the background. It takes frame after frame (run, stop, read) and saves each frame that meets the condition as a capture in `<data_dir>/watch-<id>/`, with a `summary.json`. It returns at once with an id. About 6 frames per second at 14K points.

| `condition` | A frame matches when |
|---|---|
| `wrong_slope` | the edge nearest t = 0 isn't `slope`, or there is no edge within `window_s` of t = 0 |
| `voltage_outside` | a sample is below `min_v` or above `max_v` |
| `pulse_width` | a high or low pulse is narrower than `narrower_than_s` or wider than `wider_than_s` |
| `frequency_outside` | the frequency is below `min_hz` or above `max_hz` |

The watch ends at `max_duration_s` (up to 3600), `max_frames` (up to 100 000) or `max_matches` (up to 100), whichever comes first. While it runs, the other scope tools are refused; `analyze` and `plot` still work on saved files. Afterwards the run state is put back as it was.

`watch_status(watch_id=None)` reports frames taken, matches and their files. `watch_stop(watch_id=None, timeout_s=30)` ends it early.

## Saved setups

### `save_setup`, `list_setups`, `restore_setup`
`save_setup(name, note=None, overwrite=False)` saves the core settings to `<data_dir>/setups/<name>.json`: each channel, the time base, the acquisition and the trigger. Display, cursors, measurements, math and decode are not included.

`list_setups()` lists saved setups, newest first.

`restore_setup(name, apply=False)` compares the scope with a saved setup and lists the differences. With `apply=true` it first saves the current settings as `undo-<time>`, then writes only the settings that differ, in an order that avoids the scope's side effects (channels on first; per channel the probe, then V/div, then the offset; then time base, acquisition and trigger; the run mode last), and reports anything that still differs.

The scope has its own setup save and restore (`PNSU`), but restoring with it corrupts the setup on firmware R17, so it is never used. See [HARDWARE_NOTES.md](HARDWARE_NOTES.md#panel-setup-over-scpi-pnsu-dont-send-it).

## Raw SCPI

### `scpi_command`
`scpi_command(command)`

Full tier only. One command with no reply; no `;` chaining, newlines or control characters. It is read back and checked like any other write.

## Warnings

Any result can carry a `warnings` list of plain sentences, for example:

- a write the scope didn't take as asked (details in `write_check`)
- a channel's probe setting isn't the usual one (`SIGLENT_PROBE_ATTN`), so every volt may be off by 10×
- samples off-screen, which may be clipped
- fewer than 10 samples per period, so timing is coarse; below 2.5, the signal may be aliased
- edges faster than 3 samples, so rise and fall times are limited by the sample rate
- a capture of a frame that may be old

## Capture files

Each capture is one compressed NumPy file (`.npz`) holding every channel's raw signed 8-bit samples and the settings needed to scale them, plus metadata (the scope's identity, time of capture, run state and settings). Load it with `siglent_mcp.captures.load_capture(path)`, or with plain NumPy:

```python
import numpy as np

z = np.load(path)
v = z["C1_codes"] * (z["C1_vdiv"] / 25) - z["C1_ofst"]   # volts at the probe tip
t = z["t0"] + np.arange(len(v)) * z["dt"]                 # seconds from the trigger
```

The metadata includes the scope's serial number and IP address, so check before sharing a capture file publicly.
