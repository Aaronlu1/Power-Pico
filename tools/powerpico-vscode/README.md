# PowerPico for VSCode

Live voltage and current from a PowerPico USB power meter inside the editor.

This extension is a **shell**. Everything protocol-shaped -- packet framing, CRC,
raw-ADC to engineering units, the bootloader handshake, Ymodem -- lives in the
`powerpico` Python CLI, which this extension spawns and reads. That is
deliberate: the CLI is the artefact scripts and agents can call, and the
extension should not be a second implementation of the same protocol that drifts
away from the first.

Written in plain JavaScript with **no build step and no `node_modules`**. Open the
folder and press F5.

## Running it

1. Open this folder in VSCode.
2. Press F5. A second editor window opens with the extension loaded.
3. Run **PowerPico: Start monitoring** from the command palette.

The extension finds the CLI itself by looking for `powerpico-cli` in the
workspace. If yours lives elsewhere, set `powerpico.cliDir`.

## Commands

| Command | What it does |
| --- | --- |
| `PowerPico: Start monitoring` | open the port and stream readings; a status bar item appears |
| `PowerPico: Stop monitoring` | close the stream and the port |
| `PowerPico: Show chart` | open the chart panel beside the editor |
| `PowerPico: Take a reading` | one-shot; averages 3 ms of data and shows a notification |
| `PowerPico: Show current range` | gate mode and the hardware range currently selected |
| `PowerPico: Set current range` | pick auto / low / mid / high |
| `PowerPico: Show calibration` | dump the six calibration floats to the output channel |
| `PowerPico: Enter bootloader menu` | reboot into the bootloader, read the menu, resume the app |

`Enter bootloader menu` writes **no flash** -- it is the safe way to confirm the
bootloader path works. Flashing is not exposed in the extension on purpose: it
erases the application region, and that deserves a terminal where the risk is
visible. Use `powerpico fw update <image> --yes` for that.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `powerpico.pythonPath` | `py` | launcher used to run the CLI |
| `powerpico.pythonArgs` | `["-3"]` | args before `-m`; use `[]` for a plain `python` |
| `powerpico.cliDir` | *(auto)* | folder containing the `powerpico` package |
| `powerpico.port` | *(auto)* | e.g. `COM17`; empty auto-detects by USB VID:PID |
| `powerpico.windowMs` | `100` | aggregation window, and therefore the chart's sample interval |
| `powerpico.chartPoints` | `300` | how many windows the chart keeps |

![The chart panel in dark mode](images/chart-dark.png)

## About the chart

Two stacked charts rather than one with two y-axes: volts and microamps do not
share a scale, and a second y-axis invites reading a crossing as a relationship
that is not there. Each chart holds one series, so there is no legend; the number
at the right edge is the direct label.

The palette is categorical slots 1 (blue, voltage) and 2 (orange, current) from a
validated set. On the light surface slot 2 measures 2.88:1, under the 3:1 line,
so the direct label and the table view are not decoration -- they are what keeps
that series readable. Both modes were checked with the palette validator rather
than by eye, and the rendered chart was screenshotted and inspected in both.

The caption says what the chart actually plots. The device samples at 10 kHz, but
a chart cannot draw ten thousand points per second, so the CLI emits one point
per aggregation window and the caption names that window. Per-sample min/max
survive inside each window's table row, and the point count is shown per window
so a window that covers more than its nominal span is visible rather than
hidden.

## Development

```bash
node --check extension.js          # parse check
node _test/harness.js              # run against a stubbed vscode + a live device
```

`_test/harness.js` stubs the `vscode` module and drives the real commands. It
exists because `node --check` only proves the file parses: a stray identifier
such as an object-shorthand property that was never defined passes that check and
fails at runtime. It needs a PowerPico plugged in.
