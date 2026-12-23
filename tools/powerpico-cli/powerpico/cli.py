"""powerpico -- command line access to a PowerPico USB power meter.

Designed to be driven by scripts and agents: with --json every command writes
exactly one structured object to stdout and nothing else, diagnostics go to
stderr, and the exit code is 0 or non-zero.

    powerpico read --json
    powerpico monitor --seconds 5 --json
    powerpico range set mid --json
    powerpico cal get --json
"""

from __future__ import annotations

import argparse
import json
import queue
import statistics
import sys
import time

from . import protocol as proto
from .convert import Calibration, convert_sample
from .device import DeviceError, PowerPico, find_port

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2

# Wire order of the six floats in a calibration payload.
CAL_FIELD_NAMES = (
    "low_scale_multiplier", "low_offset_ua",
    "mid_scale_multiplier", "mid_offset_ua",
    "high_scale_multiplier", "high_offset_ua",
)


def emit(obj, as_json: bool, pretty: bool = False) -> None:
    """Machine-readable payload. Always stdout, always alone.

    Flushed on every call: a consumer reading this over a pipe would otherwise
    see nothing until 8 KiB accumulated, and anything still buffered is lost if
    the process is killed (which is exactly how a streaming monitor ends).
    """
    if as_json:
        print(json.dumps(obj, indent=2 if pretty else None,
                         ensure_ascii=False, default=str), flush=True)
    else:
        print_human(obj)


def print_human(obj) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(value, dict):
                print(f"{key}:")
                for k2, v2 in value.items():
                    print(f"  {k2:<18} {v2}")
            else:
                print(f"{key:<20} {value}")
    else:
        print(obj)


def fail(message: str, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"ok": False, "error": message}, ensure_ascii=False))
    else:
        print(f"error: {message}", file=sys.stderr)
    return EXIT_ERROR


def read_calibration(dev: PowerPico) -> Calibration:
    frame = dev.send_command(proto.CMD_CAL_GET)
    return Calibration.from_payload(proto.unpack_floats(frame.data))


def collect(dev: PowerPico, cal: Calibration, seconds: float,
            on_sample=None) -> list:
    """Consume converted readings for `seconds`, or forever if seconds <= 0.

    Packets arrive on the reader thread and are handed over through a queue, so
    all 1000 packets/s survive. Polling `latest()` instead captures only a
    fraction of them, which silently biases a monitor's min/max.

    With `on_sample` set the readings are not accumulated -- a streaming run is
    unbounded and would otherwise grow without limit. Returns the list only when
    no callback was given; `dropped` in that case is always 0.
    """
    packets: queue.Queue = queue.Queue(maxsize=8192)
    drops = {"count": 0}

    def enqueue(packet):
        try:
            packets.put_nowait(packet)
        except queue.Full:
            drops["count"] += 1

    dev.set_on_measure(enqueue)
    readings: list = []
    deadline = None if seconds <= 0 else time.monotonic() + seconds
    keep = on_sample is None

    try:
        while deadline is None or time.monotonic() < deadline:
            try:
                packet = packets.get(timeout=0.2)
            except queue.Empty:
                continue
            for i, sample in enumerate(packet.samples):
                reading = convert_sample(sample, packet.timestamp, i, cal)
                if keep:
                    readings.append(reading)
                if on_sample is not None:
                    on_sample(reading)
    finally:
        dev.set_on_measure(None)

    if drops["count"]:
        print(f"warning: {drops['count']} packets dropped by the consumer queue",
              file=sys.stderr)
    return readings


def summarise(readings: list) -> dict:
    if not readings:
        return {"ok": True, "samples": 0}
    volts = [r.voltage_v for r in readings]
    amps = [r.current_ua for r in readings]
    ranges = sorted({r.range for r in readings})
    return {
        "ok": True,
        "samples": len(readings),
        "voltage_v": {
            "mean": round(statistics.fmean(volts), 6),
            "min": round(min(volts), 6),
            "max": round(max(volts), 6),
        },
        "current_ua": {
            "mean": round(statistics.fmean(amps), 4),
            "min": round(min(amps), 4),
            "max": round(max(amps), 4),
        },
        "ranges": ranges,
    }


# --- command handlers -----------------------------------------------------

def cmd_ports(args) -> int:
    from serial.tools import list_ports

    found = []
    for p in list_ports.comports():
        entry = {"device": p.device, "description": p.description,
                 "vid": f"{p.vid:04x}" if p.vid else None,
                 "pid": f"{p.pid:04x}" if p.pid else None,
                 "serial_number": p.serial_number,
                 "is_powerpico": bool(p.vid == 0x0483 and p.pid == 0x5740)}
        found.append(entry)
    payload = {"ok": True, "ports": found,
               "powerpico": [e["device"] for e in found if e["is_powerpico"]]}
    if args.json:
        emit(payload, True, args.pretty)
    else:
        for e in found:
            mark = " <-- PowerPico" if e["is_powerpico"] else ""
            print(f"{e['device']:<10} {e['vid']}:{e['pid']}  "
                  f"{e['serial_number'] or '-'}  {e['description']}{mark}")
    return EXIT_OK


def cmd_read(args) -> int:
    with PowerPico(args.port, args.baud) as dev:
        cal = read_calibration(dev)
        readings = []
        packets = 0
        last_ts = None
        while packets < args.packets:
            packet = dev.wait_for_reading(timeout=2.0)
            if packet.timestamp == last_ts:
                continue
            last_ts = packet.timestamp
            packets += 1
            for i, sample in enumerate(packet.samples):
                readings.append(convert_sample(sample, packet.timestamp, i, cal))

        result = summarise(readings)
        # the freshest single sample, for callers that want "the" value
        last = readings[-1].as_dict() if readings else None
        result["latest"] = last
        result["port"] = dev.port
        result["calibration"] = {
            "low_scale_multiplier": cal.low_scale_multiplier,
            "low_offset_ua": cal.low_offset_ua,
            "mid_scale_multiplier": cal.mid_scale_multiplier,
            "mid_offset_ua": cal.mid_offset_ua,
            "high_scale_multiplier": cal.high_scale_multiplier,
            "high_offset_ua": cal.high_offset_ua,
        }
        emit(result, args.json, args.pretty)
    return EXIT_OK


def cmd_monitor(args) -> int:
    if not args.stream and args.seconds <= 0:
        return fail("aggregate mode needs --seconds > 0; use --stream to run "
                    "indefinitely", args.json)
    with PowerPico(args.port, args.baud) as dev:
        cal = read_calibration(dev)
        if args.stream:
            interval = (args.interval_ms or 0) / 1000.0

            if interval > 0:
                # Emitting one JSON line per sample caps the output at a few
                # hundred lines per second, well under the device's 1000
                # packets/s, so the pipe silently decimates. An explicit window
                # makes that trade visible instead of accidental.
                #
                # The window is closed on the device's own microsecond clock,
                # not the host clock. The consumer drains the queue in bursts,
                # so a wall-clock window catches however many samples happened
                # to be queued: a nominal 100 ms window measured 152 ms of
                # device time and reported a 15.2 kHz rate the device cannot
                # produce. Device time keeps the x-axis spacing honest too.
                window: list = []
                interval_us = int(interval * 1_000_000)
                state = {"start": None}

                def on_sample(reading):
                    if state["start"] is None:
                        state["start"] = reading.timestamp
                    window.append(reading)
                    if reading.timestamp - state["start"] >= interval_us:
                        payload = summarise(window)
                        elapsed_us = reading.timestamp - state["start"]
                        payload["timestamp_us"] = reading.timestamp
                        payload["window_ms"] = int(interval * 1000)
                        payload["window_actual_ms"] = round(elapsed_us / 1000.0, 1)
                        emit(payload, True)
                        window.clear()
                        state["start"] = None
            else:
                def on_sample(reading):  # noqa: F811
                    emit(reading.as_dict(), True)

            collect(dev, cal, args.seconds, on_sample=on_sample)
            if interval > 0 and window:
                payload = summarise(window)
                payload["window_ms"] = int(interval * 1000)
                payload["partial"] = True
                emit(payload, True)
            return EXIT_OK
        readings = collect(dev, cal, args.seconds)
        result = summarise(readings)
        result["seconds"] = args.seconds
        result["port"] = dev.port
        emit(result, args.json, args.pretty)
    return EXIT_OK


def cmd_range(args) -> int:
    with PowerPico(args.port, args.baud) as dev:
        if args.action == "get":
            frame = dev.send_command(proto.CMD_RANGE_GET)
            mode, hw = frame.data[0], frame.data[1]
            emit({"ok": True,
                  "mode": proto.MODE_NAMES.get(mode, mode),
                  "mode_code": mode,
                  "hardware_range": proto.RANGE_NAMES.get(hw, hw),
                  "hardware_range_code": hw}, args.json, args.pretty)
        else:
            if args.value not in proto.MODE_CODES:
                return fail("mode must be one of "
                            f"{sorted(proto.MODE_CODES)}", args.json)
            mode = proto.MODE_CODES[args.value]
            dev.send_command(proto.CMD_RANGE_SET, bytes([mode]))
            frame = dev.send_command(proto.CMD_RANGE_GET)
            emit({"ok": True, "requested": proto.MODE_NAMES[mode],
                  "mode": proto.MODE_NAMES.get(frame.data[0], frame.data[0]),
                  "hardware_range": proto.RANGE_NAMES.get(frame.data[1],
                                                          frame.data[1])},
                 args.json, args.pretty)
    return EXIT_OK


def cmd_cal(args) -> int:
    with PowerPico(args.port, args.baud) as dev:
        if args.action == "get":
            cal = read_calibration(dev)
            emit({"ok": True, **dict(zip(CAL_FIELD_NAMES, cal.as_payload()))},
                 args.json, args.pretty)

        elif args.action == "set":
            payload = proto.pack_floats(*args.values)
            frame = dev.send_command_raw(proto.CMD_CAL_SET, payload)
            ok = frame.status == 0
            result = {"ok": ok, "status": proto.STATUS_NAMES.get(frame.status),
                      "requested": args.values}
            # the device echoes what it actually stored, which differs from what
            # was asked for by float32 rounding
            if ok and len(frame.data) == 24:
                result["stored"] = dict(zip(CAL_FIELD_NAMES,
                                            proto.unpack_floats(frame.data)))
            emit(result, args.json, args.pretty)
            return EXIT_OK if ok else EXIT_ERROR

        elif args.action == "reset":
            # CMD_CAL_RESET carries the same C3 3C confirmation token as
            # CMD_FW_UPDATE, so that a stray frame cannot wipe a calibration.
            # Sending it without a payload gets invalid_length back.
            frame = dev.send_command_raw(proto.CMD_CAL_RESET, b"\xc3\x3c")
            ok = frame.status == 0
            result = {"ok": ok, "status": proto.STATUS_NAMES.get(frame.status)}
            if ok and len(frame.data) == 24:
                result.update(dict(zip(CAL_FIELD_NAMES,
                                       proto.unpack_floats(frame.data))))
            emit(result, args.json, args.pretty)
            return EXIT_OK if ok else EXIT_ERROR
    return EXIT_OK


def cmd_fw(args) -> int:
    from .firmware import (reboot_to_bootloader, resume_from_menu, send_image,
                           wait_for_menu)

    if args.action == "resume":
        # Recovery hatch: a device left in the bootloader menu is doing nothing
        # useful until it is told to jump to the application.
        result = resume_from_menu(args.port, args.baud, args.timeout,
                                  verbose=not args.json)
        emit(result, args.json, args.pretty)
        return EXIT_OK if result.get("ok") else EXIT_ERROR

    if args.action == "menu":
        # Non-destructive: enters the bootloader and immediately resumes the
        # application. No flash is touched, so this is safe to probe with.
        with PowerPico(args.port, args.baud) as dev:
            print("rebooting into bootloader ...", file=sys.stderr)
            reboot_to_bootloader(dev)
        time.sleep(2.0)
        menu = wait_for_menu(args.port, args.baud, timeout=args.timeout,
                             verbose=not args.json, restore=not args.stay)
        emit({"ok": True, "port": menu["port"],
              "resumed_application": menu.get("resumed_application"),
              "menu": menu["text"]}, args.json, args.pretty)
        return EXIT_OK

    # update
    if not args.yes:
        return fail("fw update erases the application area before sending; "
                    "pass --yes to confirm", args.json)

    import os
    if not os.path.isfile(args.image):
        return fail(f"image not found: {args.image}", args.json)
    size = os.path.getsize(args.image)
    if size <= 0 or size > 448 * 1024:
        return fail(f"image size {size} outside the 448 KiB application region",
                    args.json)

    with PowerPico(args.port, args.baud) as dev:
        print(f"rebooting into bootloader, will send {args.image} ({size} bytes)",
              file=sys.stderr)
        reboot_to_bootloader(dev)
    time.sleep(2.0)
    result = send_image(args.image, args.port, args.baud, timeout=args.timeout,
                        verbose=not args.json)
    emit(result, args.json, args.pretty)
    return EXIT_OK if result.get("ok") else EXIT_ERROR


# --- argument parsing -----------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    # Shared options are declared twice: on the top-level parser with real
    # defaults, and on each subparser with SUPPRESS so that writing
    # "powerpico read --json" does not clobber the value with a default.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--port", default=argparse.SUPPRESS,
                        help="serial port, e.g. COM17 (default: auto-detect)")
    common.add_argument("--baud", type=int, default=argparse.SUPPRESS,
                        help="ignored by CDC")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="machine-readable stdout")
    common.add_argument("--pretty", action="store_true", default=argparse.SUPPRESS,
                        help="indent JSON output")
    common.add_argument("--timeout", type=float, default=argparse.SUPPRESS,
                        help="per-operation timeout in seconds")

    ap = argparse.ArgumentParser(prog="powerpico", description=__doc__,
                                 parents=[common],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    # Deliberately no set_defaults here: parents=[common] shares the action
    # objects with every subparser, so setting a default on the top-level
    # parser also rewrites the subparsers' defaults and the subparser then
    # clobbers values given before the subcommand. Defaults are filled in
    # after parsing instead, in _apply_defaults.

    sub = ap.add_subparsers(dest="group", required=True)

    sub.add_parser("ports", parents=[common],
                   help="list serial ports and flag PowerPico devices")

    p_read = sub.add_parser("read", parents=[common], help="take a reading")
    p_read.add_argument("--packets", type=int, default=1,
                        help="how many 1 ms packets to average (default 1)")

    p_mon = sub.add_parser("monitor", parents=[common], help="sample for a while")
    p_mon.add_argument("--seconds", type=float, default=3.0,
                       help="0 or negative with --stream runs until interrupted")
    p_mon.add_argument("--stream", action="store_true",
                       help="emit one JSON object per sample (NDJSON)")
    p_mon.add_argument("--interval-ms", type=int, default=0,
                       help="with --stream, emit one aggregated line per "
                            "window instead of one line per sample")

    p_range = sub.add_parser("range", parents=[common],
                             help="current range / gate mode")
    p_range.add_argument("action", choices=["get", "set"])
    p_range.add_argument("value", nargs="?", help="auto|low|mid|high (for set)")

    p_cal = sub.add_parser("cal", parents=[common], help="current calibration")
    p_cal.add_argument("action", choices=["get", "set", "reset"])
    p_cal.add_argument("values", nargs="*", type=float,
                       help="six floats for set: low_mult low_off mid_mult "
                            "mid_off high_mult high_off")

    p_fw = sub.add_parser("fw", parents=[common],
                          help="firmware update via the bootloader")
    p_fw.add_argument("action", choices=["menu", "update", "resume"])
    p_fw.add_argument("image", nargs="?", help="APP .bin for update")
    p_fw.add_argument("--yes", action="store_true",
                      help="confirm the destructive erase")
    p_fw.add_argument("--stay", action="store_true",
                      help="for 'menu': leave the device in the bootloader "
                           "instead of resuming the application")

    return ap


_DEFAULTS = {"port": None, "baud": 115200, "json": False, "pretty": False,
             "timeout": 10.0}


def _apply_defaults(args) -> None:
    """Fill in shared options the user did not supply, wherever they put them."""
    for name, default in _DEFAULTS.items():
        if not hasattr(args, name):
            setattr(args, name, default)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _apply_defaults(args)

    if args.group == "cal" and args.action == "set" and len(args.values) != 6:
        return fail("cal set needs exactly six floats", args.json)
    if args.group == "range" and args.action == "set" and args.value is None:
        return fail("range set needs a value", args.json)
    if args.group == "fw" and args.action == "update" and args.image is None:
        return fail("fw update needs an image path", args.json)

    handler = {
        "ports": cmd_ports, "read": cmd_read, "monitor": cmd_monitor,
        "range": cmd_range, "cal": cmd_cal, "fw": cmd_fw,
    }[args.group]

    try:
        return handler(args)
    except DeviceError as exc:
        return fail(str(exc), args.json)
    except KeyboardInterrupt:
        return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
