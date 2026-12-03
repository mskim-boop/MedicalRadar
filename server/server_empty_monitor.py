"""Read four onboard outputs as JSONL. Send 'empty <request-id>' on stdin to learn."""
import argparse
import json
import queue
import re
import sys
import threading
import zlib

from serial.tools.list_ports import comports

from hrs_link import Link, command


def measurement(line):
    body, checksum = line.strip().rsplit(b"*", 1)
    if len(checksum) != 8 or int(checksum, 16) != zlib.crc32(body):
        raise ValueError("CRC mismatch")
    prefix, frame, heart, respiration, presence, fall = body.split(b",")
    if prefix != b"BM1" or not 0 <= int(frame) < 2**32:
        raise ValueError("Unexpected measurement format")
    hr, rr, presence, fall = map(int, (heart, respiration, presence, fall))
    if presence not in (-1, 0, 1) or fall not in (-1, 0, 1):
        raise ValueError("Invalid state")
    if (hr != -1 and not 300 <= hr <= 2200) or (rr != -1 and not 10 <= rr <= 600):
        raise ValueError("Invalid vital sign")
    return {"heart_bpm": hr/10 if hr > 0 else None,
            "respiration_per_min": rr/10 if rr > 0 else None,
            "presence": None if presence < 0 else bool(presence),
            "fall": None if fall < 0 else bool(fall)}


def find_port(device):
    ports = [p.device for p in comports() if p.serial_number == device
             and (p.vid, p.pid) == (0x1a86, 0x55d4)]
    if len(ports) != 1:
        raise RuntimeError("Expected one connected HRS with the specified device ID")
    return ports[0]


def issue(link, line):
    if line == "status":
        cmd = "emptyStatus"
    elif re.fullmatch(r"empty [0-9a-f]{32}", line):
        cmd = "emptyStart " + line.split()[1]
    else:
        raise ValueError("Use status or empty followed by a 32-character lowercase hex request ID")
    return command(link, cmd).decode("ascii", errors="replace").strip()


def read_commands(pending):
    for line in sys.stdin:
        pending.put(line.strip())


def monitor(device):
    link = Link(find_port(device), exclusive=True)
    try:
        status = issue(link, "status")
        if "SERVER_EMPTY_1 state=" not in status:
            raise RuntimeError("This device does not report the commanded-baseline firmware")
        print(status, file=sys.stderr, flush=True)
        pending = queue.Queue(maxsize=4)
        threading.Thread(target=read_commands, args=(pending,), daemon=True).start()
        while True:
            link.pump(.05)
            # The Link buffers transport diagnostics separately from measurements.
            link.status.clear()
            link.cli.clear()
            while b"\n" in link.data:
                line, _, rest = link.data.partition(b"\n")
                link.data = bytearray(rest)
                try:
                    row = measurement(line)
                except (ValueError, UnicodeError) as error:
                    print(f"Invalid measurement: {error}", file=sys.stderr, flush=True)
                    continue
                print(json.dumps(row, allow_nan=False), flush=True)
            if len(link.data) > 256:
                link.data.clear()
            try:
                line = pending.get_nowait()
            except queue.Empty:
                continue
            try:
                print(issue(link, line), file=sys.stderr, flush=True)
            except (RuntimeError, TimeoutError, ValueError) as error:
                print(error, file=sys.stderr, flush=True)
    finally:
        link.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", required=True, help="HRS USB serial number")
    monitor(parser.parse_args().device)
