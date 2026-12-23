"""Probe the PowerPico USB CDC link and check the assumed wire protocol.

Reads the raw byte stream for a few seconds and reports whether the two
protocols we expect on the shared CDC channel are actually there:

  measurement stream : magic 0xAA 0x55, then u64 timestamp, u8 count, 7-byte samples
  command channel    : magic 0xA5 0x5A, 10-byte header + payload + CRC16

Nothing is written to the device here.
"""

from __future__ import annotations

import argparse
import statistics
import struct
import sys
import time

import serial
from serial.tools import list_ports

VID = 0x0483
PID = 0x5740
MAGIC_MEASURE = b"\xaa\x55"
MAGIC_COMMAND = b"\xa5\x5a"
MEASURE_HEADER = 11  # 2 magic + 8 timestamp + 1 count
SAMPLE_SIZE = 7  # u8 range + u16 vol + u16 cur + u16 ref


def find_device() -> tuple[str, str]:
    """Return (port, serial_number) for the first matching STM32 CDC device."""
    if list_ports is None:
        raise RuntimeError("pyserial list_ports unavailable")

    candidates = []
    for port in list_ports.comports():
        if port.vid == VID and port.pid == PID:
            candidates.append((port.device, port.serial_number or "?"))
    if not candidates:
        raise SystemExit(
            f"no device with VID:PID {VID:04x}:{PID:04x} found\n"
            + "ports seen: "
            + ", ".join(f"{p.device}({p.vid}:{p.pid})" for p in list_ports.comports())
        )
    return candidates[0]


def capture(port: str, seconds: float, baud: int) -> bytes:
    """Read raw bytes for `seconds`. CDC ignores baud but pyserial wants one."""
    chunks = bytearray()
    deadline = time.monotonic() + seconds
    with serial.Serial(port, baudrate=baud, timeout=0.2) as ser:
        while time.monotonic() < deadline:
            data = ser.read(4096)
            if data:
                chunks.extend(data)
    return bytes(chunks)


def offsets_of(haystack: bytes, needle: bytes) -> list[int]:
    found = []
    start = 0
    while True:
        i = haystack.find(needle, start)
        if i < 0:
            return found
        found.append(i)
        start = i + 1


def parse_measure_packet(buf: bytes, off: int) -> dict | None:
    """Parse one measurement packet anchored at `off`."""
    count = buf[off + 10]
    length = MEASURE_HEADER + SAMPLE_SIZE * count
    if off + length > len(buf) or count == 0:
        return None
    timestamp = struct.unpack_from("<Q", buf, off + 2)[0]
    samples = []
    for i in range(count):
        base = off + MEASURE_HEADER + i * SAMPLE_SIZE
        rng = buf[base]
        vol, cur, ref = struct.unpack_from("<HHH", buf, base + 1)
        samples.append({"range": rng, "vol": vol, "cur": cur, "ref": ref})
    return {"offset": off, "length": length, "count": count,
            "timestamp": timestamp, "samples": samples}


def analyse(buf: bytes) -> None:
    print(f"captured            : {len(buf)} bytes")

    meas = offsets_of(buf, MAGIC_MEASURE)
    cmd = offsets_of(buf, MAGIC_COMMAND)
    print(f"0xAA 0x55 hits      : {len(meas)}")
    print(f"0xA5 0x5A hits      : {len(cmd)}")

    if not meas:
        print("\n!! measurement magic not present -- protocol assumption is wrong")
        return

    # Intervals between consecutive measurement anchors.
    gaps = [b - a for a, b in zip(meas, meas[1:])]
    if gaps:
        print("\n-- gap between 0xAA55 anchors (bytes) --")
        print(f"  min/median/max    : {min(gaps)} / {statistics.median(gaps)} / {max(gaps)}")
        common = statistics.mode(gaps) if len(gaps) > 1 else gaps[0]
        print(f"  most common       : {common}")

    # Parse packets anchored at each hit and see how many are self-consistent.
    packets = []
    for off in meas:
        pkt = parse_measure_packet(buf, off)
        if pkt is not None:
            packets.append(pkt)

    if not packets:
        print("\n!! no packet parsed cleanly")
        return

    counts = {p["count"] for p in packets}
    lengths = {p["length"] for p in packets}
    print("\n-- packet shape --")
    print(f"  data_count values : {sorted(counts)}")
    print(f"  packet lengths    : {sorted(lengths)}")

    # How many anchors are followed by exactly one packet length?
    ok = sum(1 for a, b in zip(meas, meas[1:])
             if (b - a) == MEASURE_HEADER + SAMPLE_SIZE * buf[a + 10])
    print(f"  anchors matching  : {ok}/{max(len(meas) - 1, 1)} consecutive gaps "
          f"equal the header-declared length")

    # Timestamp continuity -- confirms the field is really a u64 microsecond counter.
    ts = [p["timestamp"] for p in packets]
    deltas = [b - a for a, b in zip(ts, ts[1:]) if b > a]
    if deltas:
        print("\n-- timestamp deltas (microseconds) --")
        print(f"  min/median/max    : {min(deltas)} / {statistics.median(deltas)} / {max(deltas)}")

    # Rate estimate from the capture window.
    if len(packets) > 1:
        span = (packets[-1]["offset"] - packets[0]["offset"])
        print("\n-- rate --")
        print(f"  packets parsed    : {len(packets)}")

    print("\n-- first 3 packets, raw --")
    for p in packets[:3]:
        print(f"  off={p['offset']:5d} len={p['length']} count={p['count']} ts={p['timestamp']}")
        for i, s in enumerate(p["samples"][:4]):
            print(f"    [{i}] range={s['range']} vol={s['vol']:5d} "
                  f"cur={s['cur']:5d} ref={s['ref']:5d}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", help="e.g. COM17; default: auto-detect by VID:PID")
    ap.add_argument("--seconds", type=float, default=3.0)
    ap.add_argument("--baud", type=int, default=115200,
                    help="CDC ignores this, pyserial still needs a value")
    args = ap.parse_args()

    if args.port:
        port, serial_no = args.port, "?"
    else:
        port, serial_no = find_device()
    print(f"port                : {port} (VID:PID {VID:04x}:{PID:04x}, sn={serial_no})")

    buf = capture(port, args.seconds, args.baud)
    analyse(buf)
    return 0


if __name__ == "__main__":
    sys.exit(main())
