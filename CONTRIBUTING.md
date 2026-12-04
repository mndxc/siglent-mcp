# Contributing

Bug reports, results from other SDS1000X-E models or firmware versions, and pull requests are welcome.

## Running the tests

```sh
uv run pytest
```

The tests run against a simulated scope (`tests/fake_scope.py`) and need no hardware. With a scope on the LAN, `SIGLENT_HOST=<address> uv run pytest` also runs one read-only test against it. Don't run scripts against the scope while an MCP server is connected to it: the scope serves one client, and the second gets silence.

## Rules a change must keep

- **No waveform data in tool results.** Records go to files; results carry numbers, paths and images.
- **Read binary blocks by their declared length**, never up to a line feed: samples can contain any byte.
- **Check every write.** Use `Scope.write`, which reads the setting back. Don't add a path that sends settings unchecked.
- **Keep the safety checks:** private addresses only, one command per call, queries end in `?`, everything to the audit log.
- **Never send a `PNSU` block** to the scope; see [docs/HARDWARE_NOTES.md](docs/HARDWARE_NOTES.md#panel-setup-over-scpi-pnsu-dont-send-it).
- **Give the fake scope the real scope's behaviour** when a test depends on it, and say where it was measured.

## Reporting hardware behaviour

If the scope does something the notes don't describe, please open an issue with the model, the firmware version (from `*IDN?`), the exact commands sent, and what came back. Confirmed findings go into [docs/HARDWARE_NOTES.md](docs/HARDWARE_NOTES.md) with the firmware version and date.
