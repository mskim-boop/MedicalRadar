"""Read HRS_GUI2 onboard measurements as JSONL, including v6 manual fall acknowledgement.

Legacy BM1/BP2 report a null fall_state. Type 'status' to query the device.
Type 'FALL_ACK' only after verifying the person's safety.
"""
import argparse
import json
import queue
import re
import sys
import threading
import time

from serial.tools.list_ports import comports

import csv
from datetime import datetime
from pathlib import Path

from hrs_link import Link, command
from radar_wire import FrameMerger, SUMMARY_COLUMNS, SUMMARY_FIELDS, decode


STATUS_PATTERN = re.compile(r"^HRS_GUI2[ \t]+state=([A-Z][A-Z0-9_]*)(?=[ \t]|$)")
WATCHDOG_SECONDS = 5.0
TIME_SYNC_SECONDS = 600.0
CSV_DIR = Path(r"C:\Users\JCOMS_Lab2\MedicalRadar_backups")
NEW_SERIAL = re.compile(r"^JCC-\d{4}-\d{4}$")


def local_epoch_ms(now=None):
    """Local wall-clock time as epoch milliseconds (the firmware formats it as-is)."""
    now = now or datetime.now()
    return int((now.replace(tzinfo=None) - datetime(1970, 1, 1)).total_seconds() * 1000)


class SummaryCsv:
    """One UTF-8 (BOM) CSV per module per day, header 날짜,시간,시리얼,재실,심박,호흡,낙상."""
    def __init__(self, directory):
        self.directory = Path(directory) if directory else None

    def write(self, row):
        if self.directory is None:
            return None
        values = dict(row)
        if not row["clock_synced"]:  # Fall back to the PC clock until SET_TIME is acknowledged.
            now = datetime.now()
            values["date"], values["time"] = now.strftime("%Y-%m-%d"), now.strftime("%H:%M:%S")
        path = self.directory / f"hrs_{values['serial']}_{values['date'].replace('-', '')}.csv"
        new = not path.exists()
        with path.open("a", encoding="utf-8-sig" if new else "utf-8", newline="") as stream:
            writer = csv.writer(stream)
            if new:
                writer.writerow(SUMMARY_COLUMNS)
            writer.writerow([values[key] for key in SUMMARY_FIELDS])
        return path


class ProfileNotReady(RuntimeError):
    """The current firmware status prevents streaming."""


def measurement(line):
    kind, row = decode(line)
    if kind != b"BM1":
        raise ValueError("Expected a legacy BM1 measurement")
    return row


def find_port(device):
    ports = [p.device for p in comports() if p.serial_number == device
             and (p.vid, p.pid) == (0x1a86, 0x55d4)]
    if len(ports) != 1:
        raise RuntimeError("Expected one connected HRS with the specified device ID")
    return ports[0]


class Monitor:
    def __init__(self, link, stdout, stderr, *, clock=time.monotonic, scene_events=False, installation_mode=False,
                 csv_dir=None):
        self.link = link
        self.stdout = stdout
        self.stderr = stderr
        self.clock = clock
        self.last_scene = None
        self.warned = False
        self.scene_events = scene_events
        self.installation_mode = installation_mode
        self.merger = FrameMerger()
        self.csv = SummaryCsv(csv_dir)
        self.last_time_sync = None
        self.wire = 0

    def sync_time(self):
        """SET_TIME and serialStatus are wire v7; skip them for older firmware."""
        if self.wire < 7:
            self.last_time_sync = None
            return
        try:
            command(self.link, f"SET_TIME {local_epoch_ms()}", timeout=1.5)
            self.log_serial()
        except (RuntimeError, TimeoutError) as error:
            self.log(f"Time sync unavailable ({error})")
        finally:
            self.last_time_sync = self.clock()
            self.forward_notes()

    def log_serial(self):
        text = command(self.link, "serialStatus", timeout=1.5).decode("ascii", errors="replace").strip()
        fields = dict(part.split("=", 1) for part in text.split() if "=" in part)
        self.log("SERIAL_JSON " + json.dumps({"serial": fields.get("serial"),
                                              "provisional": fields.get("provisional") == "1",
                                              "time": fields.get("time"), "mac": fields.get("mac")}))

    def set_serial(self, serial):
        if not NEW_SERIAL.match(serial):
            raise ValueError("Serial must look like JCC-2026-0001")
        result = command(self.link, f"SET_SERIAL {serial}", timeout=3).decode("ascii", errors="replace").strip()
        if result != serial:
            raise ValueError(f"Unexpected SET_SERIAL reply {result!r}")
        self.log_serial()

    def log(self, message):
        print(message, file=self.stderr, flush=True)

    def forward_notes(self):
        while self.link.notes:
            payload = self.link.notes.popleft()
            for line in payload.decode("ascii", errors="replace").splitlines():
                if line:
                    self.log(f"Firmware note {line}")

    def check_status(self):
        try:
            status = command(self.link, "profileStatus").decode("ascii", errors="replace").strip()
        finally:
            self.forward_notes()
        self.log(status)
        match = STATUS_PATTERN.match(status.splitlines()[0]) if status else None
        if not match:
            raise ProfileNotReady("Cannot stream without an HRS_GUI2 profile status")
        state = match[1]
        wire = re.search(r"(?:^|[ \t])wire=(\d+)(?=[ \t]|$)", status.splitlines()[0])
        self.wire = int(wire[1]) if wire else 0
        if state != "READY" and not (self.installation_mode and state in ("NEEDS_PROFILE", "PROFILE_INVALID")):
            raise ProfileNotReady(f"Cannot stream in HRS_GUI2 state={state}. "
                                  "Provision the site HRP2 calibration offline with server/provision_profile.py.")

    def start(self):
        self.check_status()
        if self.installation_mode:
            try:
                info = json.loads(command(self.link, "installationStatus", timeout=1.5))
                self.log("INSTALLATION_JSON " + json.dumps(info, allow_nan=False))
            except (RuntimeError, TimeoutError, ValueError):
                self.log("Installation setup is unavailable in the connected firmware.")
        self.sync_time()
        self.last_scene = self.clock()

    def output(self, row):
        if row.get("vitals_status") == "missing":
            self.log(f"Missing BV2 measurement for capture frame {row['frame']}")
        print(json.dumps(row, allow_nan=False), file=self.stdout, flush=True)

    def poll(self):
        self.link.pump(.05)
        self.forward_notes()
        self.link.cli.clear()
        while b"\n" in self.link.data:
            line, _, rest = self.link.data.partition(b"\n")
            self.link.data = bytearray(rest)
            try:
                kind, row = decode(line)
            except ValueError as error:
                self.log(f"Invalid measurement ({error})")
                continue
            now = self.clock()
            if kind == b"SUM1":
                try:
                    self.csv.write(row)
                except OSError as error:
                    self.log(f"Summary CSV write failed ({error})")
                self.log("SUMMARY_JSON " + json.dumps(row))
                continue
            if kind in (b"BP2", b"BM1"):
                self.last_scene = now
                self.warned = False
                if self.scene_events:
                    self.log("SCENE_JSON " + json.dumps(row, allow_nan=False))
            if kind == b"BM1":
                self.output(row)
            else:
                for complete in self.merger.accept(kind, row, now):
                    self.output(complete)
        for complete in self.merger.flush(self.clock()):
            self.output(complete)
        if len(self.link.data) > 256:
            self.link.data.clear()
        if self.last_time_sync is not None and self.clock() - self.last_time_sync > TIME_SYNC_SECONDS:
            self.sync_time()
        if not self.warned and self.clock() - self.last_scene > WATCHDOG_SECONDS:
            self.log("No valid BM1 or BP2 measurement for more than 5 seconds while connected")
            self.warned = True

    def handle_command(self, line):
        if line == "status":
            self.check_status()
        elif line.upper() == "FALL_ACK":
            try:
                result = command(self.link, "FALL_ACK").decode("ascii")
                if result not in ("CLEARED", "NOT_LATCHED"):
                    raise ValueError("unexpected firmware acknowledgement")
                ack = {"ok": True, "result": result}
            except (RuntimeError, TimeoutError, ValueError, OSError) as error:
                ack = {"ok": False, "result": str(error)}
            self.log("FALL_ACK_JSON " + json.dumps(ack, allow_nan=False))
        elif line.split(maxsplit=1)[:1] == ["serial"]:
            try:
                self.set_serial(line.split(maxsplit=1)[1].strip() if " " in line else "")
                self.log("SERIAL_SET_JSON " + json.dumps({"ok": True}))
            except (RuntimeError, TimeoutError, ValueError) as error:
                self.log("SERIAL_SET_JSON " + json.dumps({"ok": False, "result": str(error)}))
        elif line.split(maxsplit=1)[:1] == ["empty"]:
            self.log("Empty-room calibration is provisioned offline as HRP2. "
                     "Use server/provision_profile.py. No command was sent to the device.")
        elif line:
            self.log("Use status to query, or FALL_ACK after verifying the person's safety.")


def read_commands(pending):
    for line in sys.stdin:
        pending.put(line.strip())


def monitor(port, *, scene_events=False, installation_mode=False, csv_dir=CSV_DIR):
    link = Link(port, exclusive=True)
    try:
        session = Monitor(link, sys.stdout, sys.stderr, scene_events=scene_events, installation_mode=installation_mode,
                          csv_dir=csv_dir)
        session.start()
        pending = queue.Queue(maxsize=4)
        threading.Thread(target=read_commands, args=(pending,), daemon=True).start()
        while True:
            session.poll()
            try:
                line = pending.get_nowait()
            except queue.Empty:
                continue
            if line == "exit":
                break
            try:
                session.handle_command(line)
            except ProfileNotReady:
                raise
            except (RuntimeError, TimeoutError, ValueError) as error:
                session.log(error)
    finally:
        link.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    connection = parser.add_mutually_exclusive_group(required=True)
    connection.add_argument("--port", help="Serial port, for example COM3")
    connection.add_argument("--device", help="module USB serial number")
    args_group = parser.add_argument_group("dashboard feed")
    args_group.add_argument("--scene-events", action="store_true", help="put immediate scene events on stderr")
    args_group.add_argument("--installation-mode", action="store_true", help="report geometry and allow commissioning")
    args_group.add_argument("--csv-dir", default=str(CSV_DIR), help="daily 1 Hz summary CSV folder (empty to disable)")
    args = parser.parse_args(argv)
    try:
        monitor(args.port if args.port else find_port(args.device), scene_events=args.scene_events,
                installation_mode=args.installation_mode, csv_dir=args.csv_dir or None)
    except KeyboardInterrupt:
        return 0
    except (RuntimeError, OSError) as error:
        print(f"HRS monitor stopped. {error}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
