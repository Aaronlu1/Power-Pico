"""Firmware update through the PowerPico IAP bootloader.

Flow, taken from software/bootloader/Ymodem/menu.c and ymodem.c:

  1. send CMD_FW_UPDATE with payload C3 3C -- the MCU calls NVIC_SystemReset
     and deliberately sends no reply, so this write must not wait
  2. the device re-enumerates as the bootloader and prints a text menu on the
     same CDC port; the port may take a moment to come back
  3. send the byte '1' to pick "Download Image To the STM32F4xx Internal Flash"
  4. the bootloader erases the application region, then runs Ymodem_Receive

Note the erase happens before any image data is transferred, so an interrupted
update leaves the application area blank until it is retried. The bootloader
itself is in a separate flash region and is not touched.
"""

from __future__ import annotations

import os
import time

import serial

from . import protocol as proto

SOH = 0x01
STX = 0x02
EOT = 0x04
ACK = 0x06
NAK = 0x15
CA = 0x18
CRC_REQ = 0x43  # 'C'

BLOCK_1K = 1024
# Bootloader_Main() loops printing this every 500 ms and only reacts to '0',
# so '0' is what actually gets us into Main_Menu().
BOOT_MARKER = b"##PICO_BOOT##"
MENU_MARKER = b"Main Menu"
DOWNLOAD_MARKER = b"Starting Ymodem Receive"
ENTER_MENU_KEY = b"0"
DOWNLOAD_KEY = b"1"
RESUME_KEY = b"3"

# Mirrors USER_FLASH_SIZE in the bootloader: the application region is 448 KiB.
MAX_IMAGE_SIZE = 448 * 1024


def reboot_to_bootloader(dev) -> None:
    """Ask the running application to reset into the bootloader.

    No response is expected; CMD_FW_UPDATE reboots the MCU instead of replying.
    """
    dev.encode_and_write(proto.CMD_FW_UPDATE, b"\xc3\x3c")


def _read_until(ser: serial.Serial, marker: bytes, timeout: float,
                verbose: bool) -> tuple[bool, str]:
    """Read until `marker` appears. Returns (found, everything_read)."""
    deadline = time.monotonic() + timeout
    buf = bytearray()
    while time.monotonic() < deadline:
        chunk = ser.read(256)
        if not chunk:
            continue
        buf.extend(chunk)
        if verbose:
            printable = chunk.decode("utf-8", errors="replace")
            print(printable, end="", flush=True)
        if marker in buf:
            return True, bytes(buf).decode("utf-8", errors="replace")
    return False, bytes(buf).decode("utf-8", errors="replace")


def open_when_ready(port: str | None, baud: int, timeout: float) -> serial.Serial:
    """Open the port, retrying while it re-enumerates after the reset."""
    from .device import find_port

    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            name = port or find_port()[0]
            return serial.Serial(name, baudrate=baud, timeout=0.2,
                                 write_timeout=2.0)
        except Exception as exc:  # port may still be dropping off the bus
            last_error = exc
            time.sleep(0.5)
    raise RuntimeError(f"could not open the bootloader port within {timeout}s: "
                       f"{last_error}")


def _enter_menu(ser: serial.Serial, timeout: float, verbose: bool) -> str:
    """Drive the bootloader from its banner into Main_Menu(), return its text."""
    found, text = _read_until(ser, BOOT_MARKER, timeout, verbose)
    if not found:
        raise RuntimeError("bootloader banner (##PICO_BOOT##) never appeared; "
                           "the device may still be running the application")
    ser.write(ENTER_MENU_KEY)

    found, menu_text = _read_until(ser, MENU_MARKER, timeout, verbose)
    if not found:
        raise RuntimeError("bootloader did not open the menu after '0'")
    return text + menu_text


def wait_for_menu(port: str | None, baud: int, timeout: float,
                  verbose: bool, restore: bool = True) -> dict:
    """Enter the bootloader menu, then optionally resume the application.

    Neither loop inside the bootloader has a timeout: Bootloader_Main() only
    leaves on '0' and Main_Menu() only on '1', '3' or a reset. So a device left
    sitting in the menu would never return to the application by itself, and
    clear_up lands on '3' ("Execute The New Program").
    """
    ser = open_when_ready(port, baud, timeout)
    try:
        text = _enter_menu(ser, timeout, verbose)
        time.sleep(0.2)
        text += ser.read(4096).decode("utf-8", errors="replace")

        result = {"port": ser.port, "text": text}
        if restore:
            ser.write(RESUME_KEY)
            resumed, _ = _read_until(ser, b"execute the user application",
                                     timeout, verbose)
            result["resumed_application"] = bool(resumed)
        else:
            result["resumed_application"] = False
        return result
    finally:
        ser.close()


def application_is_running(ser: serial.Serial, seconds: float = 1.0) -> bool:
    """True if the measurement stream is flowing, which only the app produces."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        chunk = ser.read(512)
        if not chunk:
            continue
        # one magic could be a coincidence inside text; two means a real stream
        if chunk.count(proto.MAGIC_MEASURE) >= 2:
            return True
    return False


def resume_from_menu(port: str | None, baud: int, timeout: float,
                     verbose: bool) -> dict:
    """Kick a device that is sitting in the bootloader menu back into the app.

    Main_Menu prints its text once and then blocks inside GetKey(), so there is
    no banner to wait for -- the only reliable move is to send '3' and watch for
    the jump message. If the application is already running, '3' arrives as
    noise on the command channel and is discarded, so check for the
    measurement stream first to tell "already fine" from "just recovered".
    """
    ser = open_when_ready(port, baud, timeout)
    try:
        if application_is_running(ser):
            return {"ok": True, "port": ser.port, "booted_application": True,
                    "already_running": True}

        ser.write(RESUME_KEY)
        found, text = _read_until(ser, b"execute the user application",
                                  timeout, verbose)
        return {"ok": bool(found), "port": ser.port,
                "booted_application": bool(found), "already_running": False,
                "text": text}
    finally:
        ser.close()


def _crc16(data: bytes) -> int:
    return proto.crc16(data)


def _wait_for_byte(ser: serial.Serial, wanted: set[int], timeout: float) -> int | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        b = ser.read(1)
        if b and b[0] in wanted:
            return b[0]
    return None


def _send_block(ser: serial.Serial, seq: int, data: bytes,
                timeout: float) -> bool:
    """Send one ymodem block and wait for its ACK. Retries on NAK."""
    head = STX if len(data) > 128 else SOH
    for _ in range(10):
        frame = (bytes([head, seq & 0xFF, (~seq) & 0xFF]) + data
                 + _crc16(data).to_bytes(2, "big"))
        ser.write(frame)
        reply = _wait_for_byte(ser, {ACK, NAK, CA}, timeout)
        if reply == ACK:
            return True
        if reply == CA:
            raise RuntimeError("bootloader aborted the transfer (CA)")
        # NAK or silence -> resend
    return False


def ymodem_send(ser: serial.Serial, image: str, timeout: float,
                verbose: bool) -> dict:
    """Send `image` to a bootloader already sitting in Ymodem_Receive."""
    name = os.path.basename(image)
    size = os.path.getsize(image)
    if size > MAX_IMAGE_SIZE:
        raise RuntimeError(f"image is {size} bytes, larger than the "
                           f"{MAX_IMAGE_SIZE} byte application region")

    # the bootloader opens by sending 'C' to request CRC mode
    if _wait_for_byte(ser, {CRC_REQ}, timeout) is None:
        raise RuntimeError("bootloader never sent the 'C' handshake")

    # header block: filename NUL size SPACE, padded to 128 bytes.
    # ymodem.c scans the size field until it meets a literal space.
    header = f"{name}\0{size} ".encode("ascii").ljust(128, b"\0")
    if not _send_block(ser, 0, header, timeout):
        raise RuntimeError("bootloader did not acknowledge the file header")
    if verbose:
        print(f"\nheader accepted ({name}, {size} bytes)", flush=True)

    # after the header the bootloader erases and asks for data with another 'C'
    if _wait_for_byte(ser, {CRC_REQ}, timeout) is None:
        raise RuntimeError("no 'C' after the header; erase may have failed")

    with open(image, "rb") as handle:
        seq = 1
        blocks = 0
        sent = 0
        while True:
            chunk = handle.read(BLOCK_1K)
            if not chunk:
                break
            if len(chunk) < BLOCK_1K:
                chunk = chunk.ljust(BLOCK_1K, b"\0")
            if not _send_block(ser, seq, chunk, timeout):
                raise RuntimeError(f"block {seq} was not acknowledged")
            sent += BLOCK_1K
            blocks += 1
            seq = (seq + 1) & 0xFF  # the sequence byte itself wraps at 256
            if verbose and blocks % 32 == 0:
                pct = min(100, sent * 100 // size)
                print(f"\r  {pct:3d}%  {min(sent, size)}/{size} bytes",
                      end="", flush=True)

    # EOT, then the empty header block that closes the session
    for _ in range(10):
        ser.write(bytes([EOT]))
        if _wait_for_byte(ser, {ACK, NAK}, timeout) == ACK:
            break
    else:
        raise RuntimeError("no ACK for EOT")

    _send_block(ser, 0, b"\0" * 128, timeout)

    if verbose:
        print(f"\r  100%  {size}/{size} bytes", flush=True)
    return {"ok": True, "filename": name, "bytes": size, "blocks": blocks}


def send_image(image: str, port: str | None, baud: int, timeout: float,
               verbose: bool) -> dict:
    """Select download mode on the bootloader and push the image."""
    ser = open_when_ready(port, baud, timeout)
    try:
        _enter_menu(ser, timeout, verbose)

        ser.write(DOWNLOAD_KEY)
        found, _ = _read_until(ser, DOWNLOAD_MARKER, timeout, verbose)
        if not found:
            raise RuntimeError("bootloader did not enter download mode")

        result = ymodem_send(ser, image, timeout, verbose)

        # The bootloader prints "Please reboot the device." and then blocks in
        # Main_Menu waiting for a key; it never jumps on its own. Send '3'
        # ("Execute The New Program") so the device ends up running what we
        # just wrote rather than sitting in the bootloader.
        ser.write(RESUME_KEY)
        booted, _ = _read_until(ser, b"execute the user application",
                                timeout, verbose)
        result["booted_new_application"] = bool(booted)
        result["port"] = ser.port
        return result
    finally:
        ser.close()
