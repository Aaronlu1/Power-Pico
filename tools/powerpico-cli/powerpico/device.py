"""Serial transport and demultiplexer for PowerPico.

One background thread owns the port and splits the single byte stream into the
two protocols running on it. Command replies are handed back to the caller by
sequence number; measurement packets land in a latest-value slot plus an
optional callback.

The measurement stream carries no checksum, so a bare magic match is not enough
to trust it. Every accepted packet must also be followed by another magic, which
makes a stray 0xAA 0x55 inside command payload essentially harmless.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable

import serial
from serial.tools import list_ports

from . import protocol as proto

VID = 0x0483
PID = 0x5740
DEFAULT_BAUD = 115200  # CDC ignores baud rate; pyserial insists on a value


class DeviceError(RuntimeError):
    pass


@dataclass
class Stats:
    measure_packets: int = 0
    command_frames: int = 0
    resync_drops: int = 0
    bytes_read: int = 0
    first_timestamp: int | None = None
    last_timestamp: int | None = None
    gaps: list[int] = field(default_factory=list)

    def as_dict(self) -> dict:
        gaps = self.gaps
        return {
            "measure_packets": self.measure_packets,
            "command_frames": self.command_frames,
            "resync_drops": self.resync_drops,
            "bytes_read": self.bytes_read,
            "timestamp_span_us": (
                self.last_timestamp - self.first_timestamp
                if self.first_timestamp is not None and self.last_timestamp is not None
                else None
            ),
            "gap_us": {
                "min": min(gaps) if gaps else None,
                "max": max(gaps) if gaps else None,
                "mean": round(sum(gaps) / len(gaps), 2) if gaps else None,
            },
        }


def find_port(explicit: str | None = None) -> tuple[str, str]:
    """Locate the device. Returns (port, serial_number)."""
    if explicit:
        return explicit, "?"

    matches = [p for p in list_ports.comports() if p.vid == VID and p.pid == PID]
    if not matches:
        seen = ", ".join(f"{p.device}({p.vid:04x}:{p.pid:04x})"
                         for p in list_ports.comports() if p.vid is not None)
        raise DeviceError(
            f"no PowerPico found (looking for VID:PID {VID:04x}:{PID:04x}); "
            f"serial ports seen: {seen or 'none'}"
        )
    if len(matches) > 1:
        raise DeviceError(
            f"{len(matches)} PowerPico devices present "
            f"({', '.join(p.device for p in matches)}); pass --port explicitly"
        )
    return matches[0].device, matches[0].serial_number or "?"


class PowerPico:
    """Owns the serial port for the lifetime of the object."""

    def __init__(self, port: str | None = None, baud: int = DEFAULT_BAUD,
                 on_measure: Callable[[proto.MeasurePacket], None] | None = None):
        self.port, self.serial_number = find_port(port)
        self.stats = Stats()
        self._on_measure = on_measure

        try:
            self._ser = serial.Serial(self.port, baudrate=baud, timeout=0.1)
        except serial.SerialException as exc:
            # pyserial's own error type would escape as a traceback; the CLI
            # contract is one JSON object and a non-zero exit code instead.
            raise DeviceError(f"could not open {self.port}: {exc}") from exc
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._pending: dict[int, tuple[threading.Event, list]] = {}
        self._next_seq = 1
        self._stop = threading.Event()
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._latest: proto.MeasurePacket | None = None
        self._latest_lock = threading.Lock()
        self._reader.start()

    # --- lifecycle ---------------------------------------------------------
    def close(self) -> None:
        self._stop.set()
        self._reader.join(timeout=1.0)
        try:
            self._ser.close()
        except Exception:
            pass

    def __enter__(self) -> "PowerPico":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # --- reading -----------------------------------------------------------
    def _read_loop(self) -> None:
        while not self._stop.is_set():
            try:
                data = self._ser.read(4096)
            except serial.SerialException:
                break
            if data:
                self.stats.bytes_read += len(data)
                with self._lock:
                    self._buf.extend(data)
                self._parse()

    def _parse(self) -> None:
        """Consume as much of the buffer as possible, resyncing on junk."""
        with self._lock:
            while True:
                if len(self._buf) < 2:
                    return
                head = bytes(self._buf[:2])

                if head == proto.MAGIC_COMMAND:
                    outcome = self._consume_command()
                elif head == proto.MAGIC_MEASURE:
                    outcome = self._consume_measure()
                else:
                    outcome = "drop"

                if outcome == "wait":
                    return
                if outcome == "drop":
                    del self._buf[0]
                    self.stats.resync_drops += 1

    def _consume_command(self) -> str:
        """Returns 'ok' (consumed), 'wait' (incomplete), 'drop' (bad)."""
        parsed = proto.try_parse_command(self._buf, 0)
        if parsed is not None:
            frame, length = parsed
            del self._buf[:length]
            self.stats.command_frames += 1
            self._dispatch_command(frame)
            return "ok"

        # Not a valid frame. Decide whether it might still complete later.
        if len(self._buf) < proto.CMD_OVERHEAD:
            return "wait"
        payload_length = int.from_bytes(self._buf[6:8], "little")
        if payload_length <= proto.CMD_MAX_PAYLOAD:
            if len(self._buf) < proto.CMD_OVERHEAD + payload_length:
                return "wait"
        return "drop"

    def _consume_measure(self) -> str:
        if len(self._buf) < proto.MEASURE_HEADER:
            return "wait"
        count = self._buf[10]
        if count == 0:
            return "drop"
        needed = proto.MEASURE_HEADER + proto.SAMPLE_SIZE * count
        if len(self._buf) < needed:
            return "wait"

        # Structural check: the very next bytes must begin another frame. Only
        # possible once the packet is fully present plus two bytes of lookahead.
        if len(self._buf) >= needed + 2:
            nxt = bytes(self._buf[needed:needed + 2])
            if nxt != proto.MAGIC_MEASURE and nxt != proto.MAGIC_COMMAND:
                return "drop"

        packet = proto.try_parse_measure(self._buf, 0)
        if packet is None:
            return "drop"
        del self._buf[:needed]
        self._record_measure(packet)
        return "ok"

    def _record_measure(self, packet: proto.MeasurePacket) -> None:
        self.stats.measure_packets += 1
        if self.stats.first_timestamp is None:
            self.stats.first_timestamp = packet.timestamp
        elif self.stats.last_timestamp is not None:
            gap = packet.timestamp - self.stats.last_timestamp
            # negative or wild jumps mean the field wrapped or is not what we think
            if 0 < gap < 1_000_000:
                self.stats.gaps.append(gap)
        self.stats.last_timestamp = packet.timestamp

        with self._latest_lock:
            self._latest = packet
        if self._on_measure is not None:
            self._on_measure(packet)

    # --- commands ----------------------------------------------------------
    def _dispatch_command(self, frame: proto.CommandFrame) -> None:
        waiter = self._pending.get(frame.sequence)
        if waiter is None:
            return
        event, slot = waiter
        slot.append(frame)
        event.set()

    def send_command(self, cmd_type: int, payload: bytes = b"",
                     timeout: float = 1.0) -> proto.CommandFrame:
        """Send a command and wait for its response. Raises on timeout."""
        with self._lock:
            sequence = self._next_seq
            self._next_seq = (self._next_seq + 1) & 0xFFFF
            event = threading.Event()
            slot: list = []
            self._pending[sequence] = (event, slot)
            raw = proto.encode_command(cmd_type, sequence, payload)
            try:
                self._ser.write(raw)
            except serial.SerialException as exc:
                del self._pending[sequence]
                raise DeviceError(f"write failed: {exc}") from exc

        try:
            if not event.wait(timeout):
                raise DeviceError(
                    f"no response to {proto.CMD_NAMES.get(cmd_type, hex(cmd_type))} "
                    f"(sequence {sequence}) within {timeout}s"
                )
        finally:
            self._pending.pop(sequence, None)

        frame = slot[0]
        status = frame.status
        if status not in (0, None):
            raise DeviceError(
                f"device returned {proto.STATUS_NAMES.get(status, status)} "
                f"for {proto.CMD_NAMES.get(cmd_type, hex(cmd_type))}"
            )
        return frame

    def send_command_raw(self, cmd_type: int, payload: bytes = b"",
                         timeout: float = 1.0) -> proto.CommandFrame:
        """Like send_command but returns the frame even on a non-zero status."""
        with self._lock:
            sequence = self._next_seq
            self._next_seq = (self._next_seq + 1) & 0xFFFF
            event = threading.Event()
            slot: list = []
            self._pending[sequence] = (event, slot)
            self._ser.write(proto.encode_command(cmd_type, sequence, payload))
        try:
            if not event.wait(timeout):
                raise DeviceError(f"no response within {timeout}s")
        finally:
            self._pending.pop(sequence, None)
        return slot[0]

    def set_on_measure(self, callback) -> None:
        """Install a callback fired from the reader thread for every packet.

        Polling `latest()` instead loses most of the stream: the device emits
        1000 packets/s and a polling loop can only manage a few hundred. Use
        this with a queue so nothing is dropped silently.
        """
        self._on_measure = callback

    def write_raw(self, data: bytes) -> None:
        """Write bytes without waiting for a reply.

        CMD_FW_UPDATE resets the MCU and deliberately sends no response, so the
        usual request/response helper cannot be used for it.
        """
        self._ser.write(data)

    def encode_and_write(self, cmd_type: int, payload: bytes = b"") -> int:
        """Build a command frame, send it, and return the sequence used."""
        with self._lock:
            sequence = self._next_seq
            self._next_seq = (self._next_seq + 1) & 0xFFFF
            self._ser.write(proto.encode_command(cmd_type, sequence, payload))
        return sequence

    # --- convenience -------------------------------------------------------
    def latest(self) -> proto.MeasurePacket | None:
        with self._latest_lock:
            return self._latest

    def wait_for_reading(self, timeout: float = 1.0) -> proto.MeasurePacket:
        """Block until a measurement packet newer than entry arrives."""
        deadline = time.monotonic() + timeout
        with self._latest_lock:
            baseline = self._latest
        while time.monotonic() < deadline:
            with self._latest_lock:
                current = self._latest
            if current is not None and current is not baseline:
                return current
            time.sleep(0.002)
        raise DeviceError(f"no measurement packet within {timeout}s")
