"""Wireless firmware update of HRS modules through the hub (A/B slots).

The hub sends the image over the module's existing TLS-PSK session:
C:OTA_BEGIN <size> <sha256>, C:OTA_DATA <offset> <base64> per 1 KiB chunk
(each acknowledged with OTA_OK <next offset>), C:OTA_END. The module writes
the idle slot, checks the SHA-256 and the image, and reboots into it on trial.
The new image is kept only when it reconnects and confirms (OTA_CONFIRMED);
otherwise the module returns to the previous image by itself (ota=rolled_back).

  python -B server/hub_ota.py HRS-2026-0001 firmware/.pio/build/hrs_com3_wifi/firmware.bin
  python -B server/hub_ota.py HRS-2026-0001 --status

The hub must be running; this tool talks to its local API (127.0.0.1:8770).
"""
import argparse
import base64
import hashlib
import json
import queue
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

MARKER = b"HRS_OTA_V1"           # in every image that can confirm itself and take the next update
SLOT_BYTES = 0x1E0000            # app0 / app1 in firmware/partitions.csv
CHUNK = 1024
REPLY_TIMEOUT = 10.0
RECONNECT_TIMEOUT = 90.0
CONFIRM_TIMEOUT = 150.0          # the module gives up its trial after 120 s


class OtaError(Exception):
    pass


def check_image(data):
    """Refuse anything that is not a bridge image able to update again."""
    if len(data) < 1024 or data[0] != 0xE9:
        raise ValueError("not an ESP32 application image (.bin from the hrs_com3_wifi build)")
    if len(data) > SLOT_BYTES:
        raise ValueError(f"image is {len(data)} bytes; a slot holds {SLOT_BYTES}")
    if MARKER not in data:
        raise ValueError("image has no wireless-update support (HRS_OTA_V1); it could not be updated or "
                         "rolled back afterwards")


class OtaJob(threading.Thread):
    """One update of one module; progress is in .status() for the API."""

    def __init__(self, hub, dev, data, name):
        super().__init__(daemon=True, name=f"ota-{dev.serial}")
        self.hub, self.dev, self.data, self.name = hub, dev, data, name
        self.sha = hashlib.sha256(data).hexdigest()
        self.inbox = queue.Queue()
        self.state, self.error, self.sent, self.part = "starting", None, 0, None
        self.started, self.finished = datetime.now(), None
        self.from_build = dev.fields.get("build")
        self.build = None

    def status(self):
        return {"serial": self.dev.serial, "state": self.state, "error": self.error, "sent": self.sent,
                "total": len(self.data), "sha256": self.sha, "file": self.name, "part": self.part,
                "fromBuild": self.from_build, "build": self.build,
                "started": f"{self.started:%Y-%m-%d %H:%M:%S}",
                "finished": f"{self.finished:%Y-%m-%d %H:%M:%S}" if self.finished else None}

    @property
    def done(self):
        return self.state in ("confirmed", "rolled_back", "failed")

    # ---- messages from the session thread ----
    def on_record(self, channel, payload):
        text = payload.decode("ascii", errors="replace")
        if channel == 1:
            lines = text.split("\n")
            self.inbox.put(("reply", lines[0].strip(), lines[1].strip() if len(lines) > 1 else "",
                            len(lines) > 2 and lines[2].startswith("Done")))
        else:
            self.inbox.put(("note", text.strip()))

    def on_hello(self, fields):
        self.inbox.put(("hello", fields))

    def on_closed(self):
        self.inbox.put(("closed",))

    # ---- the update ----
    def wait(self, timeout, accept):
        deadline = time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0:
            try:
                item = self.inbox.get(timeout=left)
            except queue.Empty:
                break
            result = accept(item)
            if result is not None:
                return result
        return None

    def request(self, line, command):
        if not self.dev.command(line):
            raise OtaError("module disconnected")

        def accept(item):
            if item[0] == "closed":
                raise OtaError("module disconnected")
            if item[0] == "reply" and item[1] == command:
                if not item[3]:
                    raise OtaError(f"{command}: {item[2]}")
                return item[2]
            return None
        reply = self.wait(REPLY_TIMEOUT, accept)
        if reply is None:
            raise OtaError(f"{command}: no answer")
        return reply

    def run(self):
        try:
            self.transfer()
            self.trial()
        except OtaError as error:
            self.fail(str(error))
        except Exception as error:  # noqa: BLE001 - report instead of dying silently
            self.fail(f"{type(error).__name__}: {error}")
        finally:
            self.finished = datetime.now()
            self.dev.ota = None

    def fail(self, message):
        if self.state not in ("rebooting", "trial"):
            self.dev.command("C:OTA_ABORT")
        self.state, self.error = "failed", message
        self.hub.event(self.dev, "ota_failed", message)

    def transfer(self):
        self.hub.event(self.dev, "ota_started", f"{self.name} {len(self.data)} bytes sha256={self.sha[:16]}")
        self.state = "sending"
        ready = self.request(f"C:OTA_BEGIN {len(self.data)} {self.sha}", "OTA_BEGIN")
        self.part = ready.partition("part=")[2] or None
        for offset in range(0, len(self.data), CHUNK):
            chunk = self.data[offset:offset + CHUNK]
            answer = self.request(f"C:OTA_DATA {offset} {base64.b64encode(chunk).decode('ascii')}", "OTA_DATA")
            if answer != f"OTA_OK {offset + len(chunk)}":
                raise OtaError(f"OTA_DATA: {answer}")
            self.sent = offset + len(chunk)
        self.state = "verifying"
        answer = self.request("C:OTA_END", "OTA_END")
        self.part = answer.partition("part=")[2] or self.part
        self.state = "rebooting"

    def trial(self):
        def hello(item):
            return item[1] if item[0] == "hello" else None
        fields = self.wait(RECONNECT_TIMEOUT, hello)
        if fields is None:
            raise OtaError("module did not reconnect after the update")
        while True:
            running, state = fields.get("part"), fields.get("ota")
            if running != self.part or state == "rolled_back":
                self.state, self.error = "rolled_back", f"module is back on {running} (previous image)"
                self.hub.event(self.dev, "ota_rolled_back", f"{self.part} -> {running}")
                return
            self.build = fields.get("build")
            if state == "ok":
                return self.confirmed()
            self.state = "trial"

            def outcome(item):
                if item[0] == "note" and item[1].startswith("OTA_CONFIRMED"):
                    return ("confirmed", None)
                if item[0] == "hello":
                    return ("hello", item[1])
                return None
            result = self.wait(CONFIRM_TIMEOUT, outcome)
            if result is None:
                raise OtaError("no confirmation or rollback reported")
            if result[0] == "confirmed":
                return self.confirmed()
            fields = result[1]

    def confirmed(self):
        self.state = "confirmed"
        self.hub.event(self.dev, "ota_confirmed", f"{self.part} build={self.build} {self.name}")


# ---- command line: talks to the running hub's API ----
def call(api, method, path, body=None):
    request = urllib.request.Request(api + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json",
                                              "X-MedicalRadar-Action": path.rsplit("/", 1)[-1].split("?")[0]})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        raise SystemExit(f"hub: {json.loads(error.read()).get('error', error)}") from None
    except urllib.error.URLError as error:
        raise SystemExit(f"hub API {api} unreachable ({error.reason}); is server/hub.py running?") from None


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("serial")
    p.add_argument("firmware", nargs="?", type=Path, help="firmware.bin of the hrs_com3_wifi build")
    p.add_argument("--status", action="store_true", help="show the last update of this module")
    p.add_argument("--api", default="http://127.0.0.1:8770")
    args = p.parse_args(argv)
    if args.status or args.firmware is None:
        print(json.dumps(call(args.api, "GET", f"/api/ota?serial={args.serial}"), ensure_ascii=False, indent=1))
        return 0
    check_image(args.firmware.read_bytes())
    call(args.api, "POST", "/api/ota", {"serial": args.serial, "path": str(args.firmware.resolve())})
    last = None
    while True:
        s = call(args.api, "GET", f"/api/ota?serial={args.serial}")
        line = f"{s['state']:<11} {s['sent'] * 100 // max(1, s['total']):3d}%  {s['sent']}/{s['total']}"
        if line != last:
            print(line, flush=True)
            last = line
        if s["state"] in ("confirmed", "rolled_back", "failed"):
            detail = s.get("error") or f"{s['part']} build {s['fromBuild']} -> {s['build']}"
            print(f"{s['state']}: {detail}")
            return 0 if s["state"] == "confirmed" else 1
        time.sleep(0.5)


if __name__ == "__main__":
    raise SystemExit(main())
