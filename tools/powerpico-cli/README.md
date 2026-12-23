# powerpico

Command line access to a PowerPico USB power meter, meant to be driven by
scripts and agents rather than by a person watching a window.

With `--json` every command writes exactly one JSON object to stdout, diagnostics
go to stderr, and the exit code is 0 or non-zero. That is the whole contract.

## Install

```bash
pip install pyserial
```

Run it as a module from this directory:

```bash
py -3 -m powerpico.cli read --json
```

The device is found automatically by USB VID:PID `0483:5740`. To give it a real
command name on PATH, `pip install -e .` from this directory.

## Commands

| Command | What it does |
| --- | --- |
| `ports` | list serial ports, flag PowerPico devices |
| `read` | one reading; `--packets N` averages N of the 1 ms packets |
| `monitor` | sample for `--seconds N`; `--stream` emits NDJSON, one line per sample |
| `range get` | read gate mode and the hardware range currently selected |
| `range set auto\|low\|mid\|high` | set gate mode |
| `cal get` | read the six calibration floats |
| `cal set <6 floats>` | write calibration: low_mult low_off mid_mult mid_off high_mult high_off |
| `cal reset` | restore factory calibration |
| `fw menu` | reboot into the bootloader, read its menu, resume the application |
| `fw update <image.bin> --yes` | reboot into the bootloader, flash an APP image, boot it |
| `fw resume` | kick a device stuck in the bootloader menu back into the application |

Global options (`--port`, `--json`, `--pretty`, `--timeout`, `--baud`) are
accepted either before or after the subcommand.

### Examples

```bash
py -3 -m powerpico.cli read --json
py -3 -m powerpico.cli monitor --seconds 5 --json
py -3 -m powerpico.cli monitor --seconds 2 --stream | jq -c '{v:.voltage_v,i:.current_ua}'
py -3 -m powerpico.cli range set mid --json
```

`read` output:

```json
{"ok": true, "samples": 10,
 "voltage_v": {"mean": 5.149451, "min": 5.068864, "max": 5.221978},
 "current_ua": {"mean": 0.2699, "min": -4.359, "max": 4.43},
 "ranges": ["low"],
 "latest": {"timestamp_us": 805619436, "range": "low", "voltage_v": 5.173626, ...},
 "port": "COM17", "calibration": {...}}
```

## Protocol

Two independent protocols share one USB CDC channel. The device streams
measurements continuously from the moment it boots; there is no command that
returns a voltage or current reading, so a client has to subscribe to the stream
and convert locally.

**Measurement stream** (device to host), fixed shape, no checksum:

```
0  2   magic 0xAA 0x55
2  8   timestamp, u64 LE, microseconds
10 1   data_count
11 7*N samples: range u8, vol_adc u16, cur_adc u16, ref_adc u16
```

**Command channel** (both directions):

```
0  2   magic 0xA5 0x5A
2  1   version (1)
3  1   type; a response uses request_type | 0x80
4  2   sequence, u16 LE
6  2   payload_length, u16 LE (<= 48)
8  N   payload
8+N 2  CRC16/CCITT-FALSE over bytes [2, 8+N)
```

Commands: `CAL_GET 0x10`, `RANGE_GET 0x11`, `RANGE_SET 0x12`, `CAL_SET 0x13`,
`CAL_RESET 0x14`, `FW_UPDATE 0x15`. A response payload begins with a status
byte; 0 is success.

Two things are easy to get wrong when demultiplexing:

* the measurement stream has no CRC, so `powerpico/device.py` also requires the
  bytes after a packet to begin another magic. Without that a stray `0xAA 0x55`
  inside a command payload would be accepted as a packet.
* `0xA5 0x5A` is checked by CRC, which makes a false positive need a 1-in-65536
  collision on top of the magic match.

## Conversion

`powerpico/convert.py` mirrors `User/user_AdcDataStrategy.c` exactly, including
two quirks that make readings disagree with the vendor client if you "fix" them:

* voltage divides by **4095**, current by **4096**
* the firmware subtracts a divider error current, `voltage_mv / 11`, expressed
  in units of 10 nA

## Firmware update

`fw update` performs the full IAP sequence:

1. send `CMD_FW_UPDATE` with payload `C3 3C`; the MCU writes an "update" marker
   into the I2C EEPROM and calls `NVIC_SystemReset()`, sending **no reply**
2. the device re-enumerates and the bootloader prints `##PICO_BOOT##` every
   500 ms; it only reacts to `0`, which opens `Main_Menu()`
3. send `1` to pick "Download Image To the STM32F4xx Internal Flash"
4. the bootloader **erases the application region**, then runs Ymodem_Receive
5. push the image as Ymodem, CRC mode, 1024-byte blocks

6. the bootloader then prints "Please reboot the device" and blocks in
   `Main_Menu()`; it does **not** jump on its own, so `fw update` sends `3`
   ("Execute The New Program") to leave the device running the new image

**The erase in step 4 happens before any data is sent.** An aborted update leaves
the application area blank. The bootloader lives in its own flash region and is
never touched, so recovery is: power-cycle, enter the menu, retry. `fw update`
refuses to run without `--yes` for this reason.

`fw menu` is the safe way to exercise the same path: it enters the bootloader,
captures the menu, and sends `3` to resume the application. No flash is written.

There is no way to read the current application back out first: menu option 2
("Upload Image From the STM32F4xx Internal Flash") is disabled in this
bootloader and answers "This function is disabled! Please Use 1". Keep a known
good `.bin` on hand before flashing anything.

Two quirks of this bootloader are worth knowing, because they cost time if
missed:

* `Bootloader_Main()` prints `##PICO_BOOT##` every 500 ms and reacts only to
  `0`; `1` and `3` do nothing there. The menu is a second, separate loop.
* `Main_Menu()` prints its text once and then blocks inside `GetKey()`. Waiting
  for the menu text after the fact will hang; send the key instead.

## Verification status

Checked against a live device (COM17, serial 397933953335):

| Area | Status |
| --- | --- |
| Measurement stream framing, rate, timestamps | verified: 81-byte packets, 1000 us cadence, exact |
| Command framing and CRC | verified: `RANGE_GET`, `CAL_GET` answered correctly |
| Conversion maths | produces plausible values (~5.15 V on USB power) |
| `range set` | verified: set to `mid`, read back as `mid`, restored to `auto` |
| `fw menu` bootloader handshake and resume | verified end to end |
| `fw update` end to end | verified: 402852-byte image, 394 blocks, device rebooted into the new image |
| `fw resume` | verified: recovered a device left in the bootloader menu |
| `cal set` | verified: wrote six floats, the device stored them (float32 rounding) and echoed them back |
| `cal reset` | verified: restored factory defaults, confirmed by read-back |
| `cal set` rejection | verified: an out-of-range multiplier and an over-range offset both return `invalid_parameter` without touching the stored calibration |

`CMD_CAL_RESET` will not accept an empty payload -- it wants the same `C3 3C`
confirmation token as `CMD_FW_UPDATE`, so that no stray frame can wipe a
calibration. Sending it without a payload returns `invalid_length`. The CLI
supplies the token; a hand-rolled client has to remember it.

The device held factory-default calibration before these tests and was reset back
to factory default afterwards.

`fw update` was exercised twice against a live device with the CI-built
`power_pico.bin`. After the second run the device came up on the new image and
answered `read`, `range get`, `cal get` and `monitor` normally. The image
currently on the device is therefore the CI build, not the vendor release.
