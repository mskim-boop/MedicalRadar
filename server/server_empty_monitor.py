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

from hrs_link import Link, command
from radar_wire import FrameMerger, decode


STATUS_PATTERN = re.compile(r"^HRS_GUI2[ \t]+state=([A-Z][A-Z0-9_]*)(?=[ \t]|$)")
WATCHDOG_SECONDS = 5.0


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
    def __init__(self, link, stdout, stderr, *, clock=time.monotonic, scene_events=False, installation_mode=False):
        self.link = link
        self.stdout = stdout
        self.stderr = stderr
        self.clock = clock
        self.last_scene = None
        self.warned = False
        self.scene_events = scene_events
        self.installation_mode = installation_mode
        self.merger = FrameMerger()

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
        elif line.split(maxsplit=1)[:1] == ["empty"]:
            self.log("Empty-room calibration is provisioned offline as HRP2. "
                     "Use server/provision_profile.py. No command was sent to the device.")
        elif line:
            self.log("Use status to query, or FALL_ACK after verifying the person's safety.")


def read_commands(pending):
    for line in sys.stdin:
        pending.put(line.strip())


def monitor(port, *, scene_events=False, installation_mode=False):
    link = Link(port, exclusive=True)
    try:
        session = Monitor(link, sys.stdout, sys.stderr, scene_events=scene_events, installation_mode=installation_mode)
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
    connection.add_argument("--device", help="HRS USB serial number")
    args_group = parser.add_argument_group("dashboard feed")
    args_group.add_argument("--scene-events", action="store_true", help="put immediate scene events on stderr")
    args_group.add_argument("--installation-mode", action="store_true", help="report geometry and allow commissioning")
    args = parser.parse_args(argv)
    try:
        monitor(args.port if args.port else find_port(args.device), scene_events=args.scene_events,
                installation_mode=args.installation_mode)
    except KeyboardInterrupt:
        return 0
    except (RuntimeError, OSError) as error:
        print(f"HRS monitor stopped. {error}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
