#!/usr/bin/env python3
"""Inspect, flash, and provision a UT-AV VESC controller over USB serial.

Uses only Python stdlib (`termios`/`select`) so it runs identically both on the
Orin host and inside the `ut_automata` Airfield container during plan bringup.
Reference FW 3.62 (`hw 410`) firmware and config blobs live in `hw410_fw3.62/`.
"""

import argparse
import hashlib
import os
import re
import select
import socket
import struct
import subprocess
import sys
import termios
import time
from datetime import datetime
from pathlib import Path

EXPECTED_HW = {"410", "411", "412"}
TARGET_FW = (3, 62)
FW_SHA256 = "219f765bbe0da9edb2d6c01aa9c2e538e9965ccd5d7898ca9a4248723d82845a"
MCCONF_LEN = 403
MCCONF_SIG = 0x1DFFE636
APPCONF_LEN = 331
APPCONF_SIG = 0x2EAC42B0

COMM_FW_VERSION = 0
COMM_JUMP_TO_BOOTLOADER = 1
COMM_ERASE_NEW_APP = 2
COMM_WRITE_NEW_APP_DATA = 3
COMM_GET_VALUES = 4
COMM_SET_MCCONF = 13
COMM_GET_MCCONF = 14
COMM_SET_APPCONF = 16
COMM_GET_APPCONF = 17

DEFAULT_ASSETS_DIR = Path(__file__).resolve().parent / "hw410_fw3.62"
DEFAULT_PORT = "/dev/ttyACM0"
MIN_SAFE_VIN = 9.5
APP_CHUNK_SIZE = 200
MAX_RETRIES = 5

BAUD_MAP = {
    9600: termios.B9600,
    19200: termios.B19200,
    38400: termios.B38400,
    57600: termios.B57600,
    115200: termios.B115200,
    230400: termios.B230400,
    460800: termios.B460800,
    921600: termios.B921600,
}


def crc16(data: bytes) -> int:
    """Compute VESC CRC-16/CCITT (poly 0x1021, init 0)."""
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def make_packet(payload: bytes) -> bytes:
    """Wrap a VESC command payload in a short (<=255 B) or long UART frame."""
    length = len(payload)
    checksum = struct.pack(">H", crc16(payload))
    if length <= 255:
        header = bytes([2, length])
    else:
        header = bytes([3]) + struct.pack(">H", length)
    return header + payload + checksum + bytes([3])


def find_packet(buf: bytearray) -> tuple[bytes | None, int]:
    """Return (payload, bytes_used) for the first valid packet in buf, or (None, drop_n)."""
    keep = None
    buf_len = len(buf)
    for i in range(buf_len):
        if buf[i] == 2:
            head = 2
        elif buf[i] == 3:
            head = 3
        else:
            continue

        if buf_len < i + head:
            keep = i if keep is None else keep
            continue

        length = buf[i + 1] if head == 2 else (buf[i + 1] << 8) | buf[i + 2]
        if length == 0 or length > 4096:
            continue

        end = i + head + length + 3
        if buf_len < end:
            keep = i if keep is None else keep
            continue

        payload = bytes(buf[i + head : i + head + length])
        rx_crc = (buf[end - 3] << 8) | buf[end - 2]
        if buf[end - 1] == 3 and rx_crc == crc16(payload):
            return payload, end

    return None, buf_len if keep is None else keep


class VescSerial:
    """Raw termios USB CDC serial connection to a VESC."""

    def __init__(self, port: str, baud: int = 115200):
        if baud not in BAUD_MAP:
            raise ValueError(f"Unsupported baud rate: {baud}")
        self.fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            attrs = termios.tcgetattr(self.fd)
            attrs[0] = 0  # iflag: raw
            attrs[1] = 0  # oflag: raw
            attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
            attrs[3] = 0  # lflag: raw
            attrs[4] = BAUD_MAP[baud]
            attrs[5] = BAUD_MAP[baud]
            attrs[6][termios.VMIN] = 0
            attrs[6][termios.VTIME] = 0
            termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        except Exception:
            os.close(self.fd)
            raise

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def write_all(self, data: bytes, timeout: float = 2.0) -> None:
        """Write full buffer on a non-blocking fd without truncation."""
        view = memoryview(data)
        sent = 0
        deadline = time.monotonic() + timeout
        while sent < len(data):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out writing to serial port ({sent}/{len(data)} bytes)")
            _, writable, _ = select.select([], [self.fd], [], min(0.05, remaining))
            if not writable:
                continue
            try:
                n = os.write(self.fd, view[sent:])
            except BlockingIOError:
                continue
            if n <= 0:
                raise OSError("Short/zero write to serial port")
            sent += n

    def read_packet(self, timeout: float = 2.0, expected_cmd: int | None = None) -> bytes | None:
        """Read a valid CRC-verified VESC response packet before timeout."""
        deadline = time.monotonic() + timeout
        buf = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            ready, _, _ = select.select([self.fd], [], [], min(0.05, remaining))
            if not ready:
                continue
            try:
                chunk = os.read(self.fd, 4096)
            except BlockingIOError:
                continue
            if not chunk:
                continue
            buf.extend(chunk)
            while True:
                payload, used = find_packet(buf)
                del buf[:used]
                if payload is None:
                    break
                if expected_cmd is None or (payload and payload[0] == expected_cmd):
                    return payload

    def send_and_wait(
        self,
        payload: bytes,
        expected_cmd: int,
        timeout: float = 2.5,
        retries: int = 1,
        expected_status: int | None = None,
    ) -> bytes | None:
        """Send a packet with retries until matching reply (and optional status byte) arrives."""
        frame = make_packet(payload)
        for attempt in range(retries):
            termios.tcflush(self.fd, termios.TCIOFLUSH)
            self.write_all(frame, timeout=max(1.0, timeout))
            reply = self.read_packet(timeout=timeout, expected_cmd=expected_cmd)
            if reply is not None:
                if expected_status is None or (len(reply) >= 2 and reply[1] == expected_status):
                    return reply
            if attempt + 1 < retries:
                time.sleep(0.05)
        return None


def parse_fw_version(payload: bytes) -> tuple[int, int, str, bytes]:
    """Decode COMM_FW_VERSION reply into (major, minor, hw_name, uuid_bytes)."""
    if len(payload) < 4 or payload[0] != COMM_FW_VERSION:
        raise ValueError(f"Invalid COMM_FW_VERSION reply: {payload!r}")
    major, minor = payload[1], payload[2]
    rest = payload[3:]
    if b"\x00" in rest:
        hw_raw, tail = rest.split(b"\x00", 1)
    else:
        hw_raw, tail = rest, b""
    hw = hw_raw.decode("ascii", errors="replace")
    uuid_bytes = tail[:12]
    return major, minor, hw, uuid_bytes


def parse_values(payload: bytes) -> dict:
    """Decode essential telemetry fields from COMM_GET_VALUES."""
    if len(payload) < 55 or payload[0] != COMM_GET_VALUES:
        raise ValueError(f"Unexpected COMM_GET_VALUES length: {len(payload)}")
    t_fet, t_mot = struct.unpack(">hh", payload[1:5])
    i_mot, i_in = struct.unpack(">ii", payload[5:13])
    duty, = struct.unpack(">h", payload[21:23])
    rpm, = struct.unpack(">i", payload[23:27])
    v_in, = struct.unpack(">h", payload[27:29])
    fault = payload[53]
    return {
        "v_in": v_in / 10.0,
        "t_fet": t_fet / 10.0,
        "t_mot": t_mot / 10.0,
        "i_mot": i_mot / 100.0,
        "i_in": i_in / 100.0,
        "duty": duty / 1000.0,
        "rpm": rpm,
        "fault": fault,
    }


def open_serial(port: str, baud: int = 115200) -> VescSerial:
    """Open the VESC USB CDC serial device."""
    return VescSerial(port, baud=baud)


def check_vesc_driver_not_running() -> None:
    """Abort if ROS vesc_driver is currently holding the serial port."""
    try:
        res = subprocess.run(
            ["pgrep", "-x", "vesc_driver"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            check=False,
        )
        pids = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    except FileNotFoundError:
        pids = []
    if pids:
        raise RuntimeError(
            f"vesc_driver is running (PIDs: {', '.join(pids)}). "
            "Stop teleop/vesc_driver before accessing the VESC directly, or pass --force."
        )


def query_vesc_state(ser: VescSerial, include_values: bool = True, fast: bool = False) -> dict:
    """Read firmware version, optional telemetry values, MCCONF, and APPCONF."""
    fw_timeout = 0.6 if fast else 2.0
    cfg_timeout = 0.8 if fast else 2.5
    fw_tries = 2 if fast else 3
    cfg_tries = 2

    fw_pkt = ser.send_and_wait(bytes([COMM_FW_VERSION]), COMM_FW_VERSION, timeout=fw_timeout, retries=fw_tries)
    if fw_pkt is None:
        raise RuntimeError("Timed out reading COMM_FW_VERSION from VESC")
    major, minor, hw, uuid_bytes = parse_fw_version(fw_pkt)

    vals = None
    if include_values:
        vals_pkt = ser.send_and_wait(bytes([COMM_GET_VALUES]), COMM_GET_VALUES, timeout=2.0, retries=2)
        vals = parse_values(vals_pkt) if vals_pkt is not None else None

    mc_pkt = ser.send_and_wait(bytes([COMM_GET_MCCONF]), COMM_GET_MCCONF, timeout=cfg_timeout, retries=cfg_tries)
    if mc_pkt is None or len(mc_pkt) < 5:
        raise RuntimeError("Timed out reading COMM_GET_MCCONF from VESC")
    mc_raw = mc_pkt[1:]

    ac_pkt = ser.send_and_wait(bytes([COMM_GET_APPCONF]), COMM_GET_APPCONF, timeout=cfg_timeout, retries=cfg_tries)
    if ac_pkt is None or len(ac_pkt) < 5:
        raise RuntimeError("Timed out reading COMM_GET_APPCONF from VESC")
    ac_raw = ac_pkt[1:]

    return {
        "fw": (major, minor),
        "hw": hw,
        "uuid": " ".join(f"{b:02X}" for b in uuid_bytes),
        "values": vals,
        "mcconf": mc_raw,
        "appconf": ac_raw,
    }


def backup_vesc_state(state: dict, backup_dir: Path) -> Path:
    """Save pre-change firmware metadata and raw config blobs to disk."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    major, minor = state["fw"]
    mc = state["mcconf"]
    ac = state["appconf"]
    mc_sig = struct.unpack(">I", mc[:4])[0]
    ac_sig = struct.unpack(">I", ac[:4])[0]

    info_lines = [
        f"timestamp={datetime.now().isoformat()}",
        f"host={socket.gethostname()}",
        f"fw={major}.{minor}",
        f"hw={state['hw']}",
        f"uuid={state['uuid']}",
        f"mcconf_len={len(mc)} sig=0x{mc_sig:08x} sha256={hashlib.sha256(mc).hexdigest()}",
        f"appconf_len={len(ac)} sig=0x{ac_sig:08x} sha256={hashlib.sha256(ac).hexdigest()}",
    ]
    if state["values"] is not None:
        info_lines.append(f"values={state['values']}")

    (backup_dir / "info.txt").write_text("\n".join(info_lines) + "\n")
    (backup_dir / "mcconf.bin").write_bytes(mc)
    (backup_dir / "appconf.bin").write_bytes(ac)
    return backup_dir


def resolve_controller_id(default_id: int, explicit_id: int | None) -> int:
    """Determine VESC controller_id from --controller-id, utavNN hostname, or reference."""
    if explicit_id is not None:
        if not 0 <= explicit_id <= 254:
            raise ValueError(f"--controller-id out of range [0, 254]: {explicit_id}")
        return explicit_id
    match = re.search(r"utav0*([0-9]+)$", socket.gethostname())
    if match:
        cid = int(match.group(1))
        if 0 <= cid <= 254:
            return cid
    return default_id


def check_parity(state: dict, assets_dir: Path) -> bool:
    """Compare live VESC state against pinned FW 3.62 and reference config blobs."""
    ref_mc = (assets_dir / "mcconf.bin").read_bytes()
    ref_ac = (assets_dir / "appconf.bin").read_bytes()

    fw_ok = state["fw"] == TARGET_FW
    hw_ok = state["hw"] in EXPECTED_HW
    mc = state["mcconf"]
    ac = state["appconf"]
    mc_sig = struct.unpack(">I", mc[:4])[0]
    ac_sig = struct.unpack(">I", ac[:4])[0]
    mc_ok = mc == ref_mc
    ac_ok = len(ac) == len(ref_ac) and ac[:4] == ref_ac[:4] and ac[5:] == ref_ac[5:]
    vals = state["values"]
    fault_ok = vals is not None and vals["fault"] == 0

    print(f"Host:        {socket.gethostname()}")
    print(f"Firmware:    {state['fw'][0]}.{state['fw'][1]} (expected {TARGET_FW[0]}.{TARGET_FW[1]}) -> {'OK' if fw_ok else 'MISMATCH'}")
    print(f"Hardware:    {state['hw']!r} (expected one of {sorted(EXPECTED_HW)}) -> {'OK' if hw_ok else 'MISMATCH'}")
    if state["uuid"]:
        print(f"Board UUID:  {state['uuid']}")
    if vals is not None:
        print(
            f"Telemetry:   v_in={vals['v_in']:.2f}V t_fet={vals['t_fet']:.1f}C "
            f"t_mot={vals['t_mot']:.1f}C fault={vals['fault']} -> {'OK' if fault_ok else 'FAULT'}"
        )
    else:
        print("Telemetry:   UNAVAILABLE -> FAIL")
    print(
        f"MCCONF:      len={len(mc)} sig=0x{mc_sig:08x} sha256={hashlib.sha256(mc).hexdigest()[:16]} "
        f"-> {'OK (exact match)' if mc_ok else 'MISMATCH'}"
    )
    print(
        f"APPCONF:     len={len(ac)} sig=0x{ac_sig:08x} controller_id={ac[4]} "
        f"sha256={hashlib.sha256(ac).hexdigest()[:16]} "
        f"-> {'OK (parity match ignoring controller_id)' if ac_ok else 'MISMATCH'}"
    )
    return fw_ok and hw_ok and mc_ok and ac_ok and fault_ok


def print_bringup_error(mismatches: list[str]) -> None:
    """Print a clear actionable error banner to stderr for tmux pane visibility."""
    border = "=" * 72
    lines = [
        border,
        "ERROR: VESC FIRMWARE OR CONFIGURATION DOES NOT MATCH UT-AV PARITY",
        border,
        *mismatches,
        "",
        "To bring this car's VESC to FW 3.62 parity before driving:",
        "  1. Stop this Airfield plan (tmux / `airfield project down`).",
        "  2. On the car host (outside containers, with battery connected), run:",
        "       ~/roboracer_ws/scripts/vesc_provision.py --all",
        border,
    ]
    print("\n".join(lines), file=sys.stderr, flush=True)


def run_bringup_check(port: str, baud: int, assets_dir: Path) -> int:
    """Fast VESC firmware/config verification run immediately before vesc_driver."""
    if not os.path.exists(port):
        print(
            f"[vesc-check] WARNING: {port} not found "
            "(VESC unpowered, USB unplugged, or missing firmware).",
            file=sys.stderr,
            flush=True,
        )
        return 0

    try:
        ref_mc = (assets_dir / "mcconf.bin").read_bytes()
        ref_ac = (assets_dir / "appconf.bin").read_bytes()
        with open_serial(port, baud) as ser:
            state = query_vesc_state(ser, include_values=False, fast=True)
    except Exception as exc:
        print_bringup_error([f"  - VESC query failed on {port}: {exc}"])
        return 1

    mismatches = []
    fw = state["fw"]
    hw = state["hw"]
    mc = state["mcconf"]
    ac = state["appconf"]

    if fw != TARGET_FW:
        mismatches.append(f"  - Firmware: {fw[0]}.{fw[1]} (expected {TARGET_FW[0]}.{TARGET_FW[1]})")
    if hw not in EXPECTED_HW:
        mismatches.append(f"  - Hardware: {hw!r} (expected one of {sorted(EXPECTED_HW)})")
    if mc != ref_mc:
        mc_sig = struct.unpack(">I", mc[:4])[0]
        mismatches.append(
            f"  - MCCONF mismatch: len={len(mc)} sig=0x{mc_sig:08x} "
            f"sha256={hashlib.sha256(mc).hexdigest()[:16]}"
        )
    if not (len(ac) == len(ref_ac) and ac[:4] == ref_ac[:4] and ac[5:] == ref_ac[5:]):
        ac_sig = struct.unpack(">I", ac[:4])[0]
        mismatches.append(
            f"  - APPCONF mismatch: len={len(ac)} sig=0x{ac_sig:08x} "
            f"sha256={hashlib.sha256(ac).hexdigest()[:16]}"
        )

    if mismatches:
        print_bringup_error(mismatches)
        return 1

    print(f"[vesc-check] OK (fw={fw[0]}.{fw[1]}, hw={hw!r}, mcconf+appconf match)", flush=True)
    return 0


def wait_for_vesc_reboot(port: str, baud: int, wait_secs: float = 35.0) -> tuple[int, int, str, bytes]:
    """Wait for VESC USB CDC port to disappear/re-enumerate after bootloader flash."""
    time.sleep(4.0)
    deadline = time.monotonic() + wait_secs
    last_err = None
    while time.monotonic() < deadline:
        if os.path.exists(port):
            try:
                with open_serial(port, baud) as ser:
                    reply = ser.send_and_wait(
                        bytes([COMM_FW_VERSION]), COMM_FW_VERSION, timeout=1.5, retries=2
                    )
                    if reply is not None:
                        return parse_fw_version(reply)
            except (OSError, ValueError, Exception) as exc:
                last_err = exc
        time.sleep(0.5)
    raise RuntimeError(f"VESC did not return on {port} within {wait_secs:.0f}s (last error: {last_err})")


def flash_firmware(
    port: str,
    baud: int,
    assets_dir: Path,
    state: dict,
    force_fw: bool,
    ignore_voltage: bool,
) -> None:
    """Stage VESC_servoout.bin in secondary flash and trigger bootloader update."""
    fw_path = assets_dir / "VESC_servoout.bin"
    fw_bytes = fw_path.read_bytes()
    actual_sha = hashlib.sha256(fw_bytes).hexdigest()
    if actual_sha != FW_SHA256:
        raise RuntimeError(f"Firmware SHA-256 mismatch at {fw_path}: {actual_sha} != {FW_SHA256}")

    if state["hw"] not in EXPECTED_HW:
        raise RuntimeError(f"Refusing to flash hw={state['hw']!r}; expected one of {sorted(EXPECTED_HW)}")

    if state["fw"] == TARGET_FW and not force_fw:
        print(f"Firmware already at {TARGET_FW[0]}.{TARGET_FW[1]}; skipping flash (pass --force-fw to reflash).")
        return

    vals = state["values"]
    if not ignore_voltage:
        if vals is None:
            raise RuntimeError("Cannot read live battery voltage; aborting flash (pass --ignore-voltage to override).")
        if vals["v_in"] < MIN_SAFE_VIN:
            raise RuntimeError(
                f"Battery voltage too low to flash safely ({vals['v_in']:.2f}V < {MIN_SAFE_VIN:.1f}V)."
            )

    print(f"Flashing {fw_path.name} ({len(fw_bytes)} bytes, sha256={actual_sha[:12]}...) onto {port}...")
    with open_serial(port, baud) as ser:
        time.sleep(0.1)
        print("  [1/4] Erasing staging flash (COMM_ERASE_NEW_APP)...")
        erase_payload = bytes([COMM_ERASE_NEW_APP]) + struct.pack(">I", len(fw_bytes))
        reply = ser.send_and_wait(erase_payload, COMM_ERASE_NEW_APP, timeout=20.0, retries=1)
        if reply is None or len(reply) < 2 or reply[1] != 1:
            raise RuntimeError(f"COMM_ERASE_NEW_APP failed (reply={reply!r})")

        print("  [2/4] Writing firmware size and CRC16 header...")
        fw_crc = crc16(fw_bytes)
        hdr_payload = bytes([COMM_WRITE_NEW_APP_DATA]) + struct.pack(">IIH", 0, len(fw_bytes), fw_crc)
        reply = ser.send_and_wait(
            hdr_payload, COMM_WRITE_NEW_APP_DATA, timeout=3.0, retries=MAX_RETRIES, expected_status=1
        )
        if reply is None:
            raise RuntimeError("COMM_WRITE_NEW_APP_DATA header failed or timed out")

        print("  [3/4] Uploading firmware payload in 200-byte chunks...")
        total = len(fw_bytes)
        next_pct = 10
        for offset in range(0, total, APP_CHUNK_SIZE):
            chunk = fw_bytes[offset : offset + APP_CHUNK_SIZE]
            data_payload = bytes([COMM_WRITE_NEW_APP_DATA]) + struct.pack(">I", offset + 6) + chunk
            reply = ser.send_and_wait(
                data_payload, COMM_WRITE_NEW_APP_DATA, timeout=3.0, retries=MAX_RETRIES, expected_status=1
            )
            if reply is None:
                raise RuntimeError(f"COMM_WRITE_NEW_APP_DATA failed at offset {offset}")
            pct = int(((offset + len(chunk)) * 100) / total)
            if pct >= next_pct:
                print(f"    upload {pct}% ({offset + len(chunk)}/{total} bytes)")
                next_pct += 10

        print("  [4/4] Jumping to bootloader (COMM_JUMP_TO_BOOTLOADER)...")
        print("  WARNING: Do NOT disconnect battery power for ~15 seconds while the VESC copies firmware!")
        ser.write_all(make_packet(bytes([COMM_JUMP_TO_BOOTLOADER])))

    major, minor, hw, _ = wait_for_vesc_reboot(port, baud, wait_secs=35.0)
    print(f"  Reboot complete: live firmware is now {major}.{minor} (hw={hw!r}).")
    if (major, minor) != TARGET_FW or hw not in EXPECTED_HW:
        raise RuntimeError(f"Post-flash firmware mismatch: got {major}.{minor} hw={hw!r}, expected {TARGET_FW}")


def apply_configs(port: str, baud: int, assets_dir: Path, controller_id: int | None) -> None:
    """Write pinned MCCONF and APPCONF blobs to FW 3.62 VESC and verify readback."""
    ref_mc = (assets_dir / "mcconf.bin").read_bytes()
    ref_ac = bytearray((assets_dir / "appconf.bin").read_bytes())

    if len(ref_mc) != MCCONF_LEN or struct.unpack(">I", ref_mc[:4])[0] != MCCONF_SIG:
        raise RuntimeError("Reference mcconf.bin failed length/signature check")
    if len(ref_ac) != APPCONF_LEN or struct.unpack(">I", ref_ac[:4])[0] != APPCONF_SIG:
        raise RuntimeError("Reference appconf.bin failed length/signature check")

    cid = resolve_controller_id(ref_ac[4], controller_id)
    ref_ac[4] = cid
    target_ac = bytes(ref_ac)

    with open_serial(port, baud) as ser:
        fw_pkt = ser.send_and_wait(bytes([COMM_FW_VERSION]), COMM_FW_VERSION, timeout=2.0, retries=3)
        if fw_pkt is None:
            raise RuntimeError("Timed out reading COMM_FW_VERSION before applying config")
        major, minor, hw, _ = parse_fw_version(fw_pkt)
        if (major, minor) != TARGET_FW or hw not in EXPECTED_HW:
            raise RuntimeError(
                f"Refusing to apply 3.62 config structs to FW {major}.{minor} hw={hw!r}"
            )

        print(f"Writing MCCONF ({len(ref_mc)} B, sig=0x{MCCONF_SIG:08x})...")
        mc_ack = ser.send_and_wait(bytes([COMM_SET_MCCONF]) + ref_mc, COMM_SET_MCCONF, timeout=5.0, retries=2)
        if mc_ack is None:
            raise RuntimeError("COMM_SET_MCCONF ACK timed out")

        print(f"Writing APPCONF ({len(target_ac)} B, sig=0x{APPCONF_SIG:08x}, controller_id={cid})...")
        ac_ack = ser.send_and_wait(bytes([COMM_SET_APPCONF]) + target_ac, COMM_SET_APPCONF, timeout=5.0, retries=2)
        if ac_ack is None:
            raise RuntimeError("COMM_SET_APPCONF ACK timed out")

        time.sleep(0.5)
        mc_read = ser.send_and_wait(bytes([COMM_GET_MCCONF]), COMM_GET_MCCONF, timeout=2.5, retries=2)
        ac_read = ser.send_and_wait(bytes([COMM_GET_APPCONF]), COMM_GET_APPCONF, timeout=2.5, retries=2)
        if mc_read is None or mc_read[1:] != ref_mc:
            raise RuntimeError("MCCONF readback verification failed")
        if ac_read is None or ac_read[1:] != target_ac:
            raise RuntimeError("APPCONF readback verification failed")
        print("Config write and byte-for-byte readback verified.")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Check, flash FW 3.62, and apply UT-AV parity configs on a VESC over USB."
    )
    parser.add_argument("--port", default=DEFAULT_PORT, help=f"VESC serial port (default: {DEFAULT_PORT})")
    parser.add_argument("--baud", type=int, default=115200, help="Serial baud rate (default: 115200)")
    parser.add_argument(
        "--assets-dir",
        type=Path,
        default=DEFAULT_ASSETS_DIR,
        help=f"Directory with VESC_servoout.bin, mcconf.bin, appconf.bin (default: {DEFAULT_ASSETS_DIR})",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=None,
        help="Backup directory (default: ~/vesc_backups/<host>_<timestamp>/)",
    )
    parser.add_argument("--controller-id", type=int, default=None, help="Override APPCONF controller_id (0-254)")
    parser.add_argument("--check", action="store_true", help="Read-only parity check (default if no action given)")
    parser.add_argument(
        "--bringup",
        action="store_true",
        help="Fast container bringup check before vesc_driver (warns+allows absent port; fails loudly on mismatch)",
    )
    parser.add_argument("--flash-fw", action="store_true", help="Flash FW 3.62 if not already present")
    parser.add_argument("--apply-config", action="store_true", help="Apply parity MCCONF/APPCONF blobs")
    parser.add_argument("--all", action="store_true", help="Flash FW 3.62 (if needed), apply configs, and check")
    parser.add_argument("--force", action="store_true", help="Bypass vesc_driver running check")
    parser.add_argument("--force-fw", action="store_true", help="Flash FW 3.62 even if already running 3.62")
    parser.add_argument("--ignore-voltage", action="store_true", help="Skip minimum battery voltage guard before flash")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.bringup:
        if args.flash_fw or args.apply_config or args.all:
            raise RuntimeError("--bringup may only be combined with --check")
        return run_bringup_check(args.port, args.baud, args.assets_dir)

    do_flash = args.flash_fw or args.all
    do_config = args.apply_config or args.all
    do_check = args.check or args.all or (not do_flash and not do_config)

    if not args.force:
        check_vesc_driver_not_running()

    with open_serial(args.port, args.baud) as ser:
        initial_state = query_vesc_state(ser)

    if do_flash or do_config:
        backup_dir = args.backup_dir
        if backup_dir is None:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_dir = Path.home() / "vesc_backups" / f"{socket.gethostname()}_{stamp}"
        saved = backup_vesc_state(initial_state, backup_dir)
        print(f"Backed up pre-change VESC state to {saved}")

    if do_flash:
        flash_firmware(
            args.port,
            args.baud,
            args.assets_dir,
            initial_state,
            force_fw=args.force_fw,
            ignore_voltage=args.ignore_voltage,
        )

    if do_config:
        apply_configs(args.port, args.baud, args.assets_dir, args.controller_id)

    if do_check:
        with open_serial(args.port, args.baud) as ser:
            final_state = query_vesc_state(ser)
        ok = check_parity(final_state, args.assets_dir)
        return 0 if ok else 1

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(2)
