# tools

Host-side tooling for PowerPico. None of this is firmware; the firmware lives in
`../software/`.

| | |
| --- | --- |
| `powerpico-cli/` | Python library and CLI that talks to the device over its USB CDC protocol |
| `powerpico-vscode/` | A VSCode extension that shells out to the CLI |

The split is deliberate. The CLI owns every piece of protocol knowledge -- packet
framing, CRC-16, raw ADC to volts and microamps, the bootloader handshake,
Ymodem -- because it is the artefact scripts and agents can call. The extension
adds a status bar, a chart and command palette entries on top; it does not
reimplement anything. If a protocol detail needs changing, it changes in
`powerpico-cli/` and both consumers get it.

## Quick start

```bash
pip install pyserial
cd powerpico-cli
py -3 -m powerpico.cli read --json
```

The device is found automatically by USB VID:PID `0483:5740`. Each command prints
exactly one JSON object to stdout with `--json`, which is what makes it
scriptable.

For the extension: open `powerpico-vscode/` in VSCode and press F5. It locates
`powerpico-cli/` as its own sibling, so no configuration is needed.

See each subdirectory's README for the protocol notes, the conversion formulas
and what has and has not been verified against hardware.
