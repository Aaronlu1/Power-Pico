"""PowerPico wire protocol.

Two independent protocols share one USB CDC channel:

measurement stream (device -> host, continuous)
    0  2  magic 0xAA 0x55
    2  8  timestamp, u64 LE, microseconds
   10  1  data_count
   11  7*N  samples: range u8, vol_adc u16, cur_adc u16, ref_adc u16

command channel (host -> device / device -> host)
    0  2  magic 0xA5 0x5A
    2  1  protocol version (1)
    3  1  type; a response uses (request type | 0x80)
    4  2  sequence, u16 LE
    6  2  payload_length, u16 LE (<= 48)
    8  N  payload
    8+N 2  CRC16/CCITT-FALSE over bytes [2, 8+N)

All multi-byte fields are little endian; floats are IEEE-754 little endian.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

MAGIC_MEASURE = b"\xaa\x55"
MAGIC_COMMAND = b"\xa5\x5a"

MEASURE_HEADER = 11
SAMPLE_SIZE = 7

CMD_VERSION = 1
CMD_OVERHEAD = 10
CMD_MAX_PAYLOAD = 48
RESPONSE_MASK = 0x80

# --- command identifiers ---------------------------------------------------
CMD_CAL_GET = 0x10
CMD_RANGE_GET = 0x11
CMD_RANGE_SET = 0x12
CMD_CAL_SET = 0x13
CMD_CAL_RESET = 0x14
CMD_FW_UPDATE = 0x15

CMD_NAMES = {
    CMD_CAL_GET: "cal_get",
    CMD_RANGE_GET: "range_get",
    CMD_RANGE_SET: "range_set",
    CMD_CAL_SET: "cal_set",
    CMD_CAL_RESET: "cal_reset",
    CMD_FW_UPDATE: "fw_update",
}

STATUS_NAMES = {
    0: "ok",
    1: "unsupported_version",
    2: "unsupported_command",
    3: "invalid_length",
    4: "invalid_parameter",
    5: "eeprom_error",
    6: "busy",
    7: "crc_error",
}

# gate modes / ranges, from BSP/GATE/gate.h
GATE_MODE_AUTO = 0
GATE_MODE_LOW = 1
GATE_MODE_MID = 2
GATE_MODE_HIGH = 3
RANGE_NAMES = {1: "low", 2: "mid", 3: "high"}
MODE_NAMES = {0: "auto", 1: "low", 2: "mid", 3: "high"}
MODE_CODES = {name: code for code, name in MODE_NAMES.items()}


def crc16(data: bytes) -> int:
    """CRC-16/CCITT-FALSE: init 0xFFFF, poly 0x1021, no reflection, no xorout."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def encode_command(cmd_type: int, sequence: int, payload: bytes = b"") -> bytes:
    """Build a host -> device command frame."""
    if len(payload) > CMD_MAX_PAYLOAD:
        raise ValueError(f"payload {len(payload)} exceeds {CMD_MAX_PAYLOAD}")
    body = struct.pack("<BBHH", CMD_VERSION, cmd_type, sequence, len(payload)) + payload
    return MAGIC_COMMAND + body + struct.pack("<H", crc16(body))


@dataclass
class Sample:
    range: int
    vol_adc: int
    cur_adc: int
    ref_adc: int


@dataclass
class MeasurePacket:
    timestamp: int
    samples: list[Sample] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.samples)


@dataclass
class CommandFrame:
    version: int
    type: int
    sequence: int
    payload: bytes

    @property
    def is_response(self) -> bool:
        return bool(self.type & RESPONSE_MASK)

    @property
    def request_type(self) -> int:
        return self.type & ~RESPONSE_MASK

    @property
    def status(self) -> int | None:
        return self.payload[0] if self.payload else None

    @property
    def data(self) -> bytes:
        return self.payload[1:]


def try_parse_measure(buf: bytes, off: int) -> MeasurePacket | None:
    """Parse a measurement packet anchored at `off`, or return None."""
    if off + MEASURE_HEADER > len(buf):
        return None
    if buf[off:off + 2] != MAGIC_MEASURE:
        return None
    count = buf[off + 10]
    if count == 0:
        return None
    length = MEASURE_HEADER + SAMPLE_SIZE * count
    if off + length > len(buf):
        return None
    timestamp = struct.unpack_from("<Q", buf, off + 2)[0]
    samples = []
    for i in range(count):
        base = off + MEASURE_HEADER + i * SAMPLE_SIZE
        rng = buf[base]
        vol, cur, ref = struct.unpack_from("<HHH", buf, base + 1)
        samples.append(Sample(rng, vol, cur, ref))
    return MeasurePacket(timestamp, samples)


def measure_length(buf: bytes, off: int) -> int | None:
    """Declared byte length of a measurement packet, without parsing samples."""
    if off + MEASURE_HEADER > len(buf) or buf[off:off + 2] != MAGIC_MEASURE:
        return None
    count = buf[off + 10]
    if count == 0:
        return None
    return MEASURE_HEADER + SAMPLE_SIZE * count


def try_parse_command(buf: bytes, off: int) -> tuple[CommandFrame, int] | None:
    """Parse a command frame at `off`. Returns (frame, byte_length) or None.

    CRC is checked, so a false positive needs a 1-in-65536 collision on top of
    the magic match -- good enough to demultiplex against the measurement stream.
    """
    if off + CMD_OVERHEAD > len(buf):
        return None
    if buf[off:off + 2] != MAGIC_COMMAND:
        return None
    version = buf[off + 2]
    if version != CMD_VERSION:
        return None
    cmd_type = buf[off + 3]
    sequence = struct.unpack_from("<H", buf, off + 4)[0]
    payload_length = struct.unpack_from("<H", buf, off + 6)[0]
    if payload_length > CMD_MAX_PAYLOAD:
        return None
    frame_length = CMD_OVERHEAD + payload_length
    if off + frame_length > len(buf):
        return None
    expected = struct.unpack_from("<H", buf, off + frame_length - 2)[0]
    actual = crc16(buf[off + 2:off + 8 + payload_length])
    if expected != actual:
        return None
    payload = buf[off + 8:off + 8 + payload_length]
    return CommandFrame(version, cmd_type, sequence, payload), frame_length


def pack_floats(*values: float) -> bytes:
    return b"".join(struct.pack("<f", v) for v in values)


def unpack_floats(data: bytes) -> list[float]:
    return list(struct.unpack(f"<{len(data) // 4}f", data[:len(data) // 4 * 4]))
