"""Multi-module hub check with simulated HRS Wi-Fi bridges (no hardware).

Each fake module speaks the bridge protocol: TLS-PSK, answers C:serialStatus,
streams recorded TI packets as R8BR channel 3 + CRC32. Needs the local
validation/samples captures and build/wifi/hrs-wifi-engine.exe.
"""
import base64
import hashlib
import json
import secrets
import socket
import ssl
import struct
import sys
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
import hub as hubmod  # noqa: E402
from wifi_gateway import CIPHER, IDENTITY, read_record, record  # noqa: E402

SAMPLES = ROOT / "validation" / "samples" / "bandicam_20261204"
PROFILE = ROOT / "releases" / "medicalradar-com3-refactor-11" / "bandicam-20261204.hrp2"
MAGIC = bytes([2, 1, 4, 3, 6, 5, 8, 7])


def packets(path):
    data, out, pos = path.read_bytes(), [], 0
    while (i := data.find(MAGIC, pos)) >= 0 and len(data) - i >= 40:
        total = struct.unpack_from("<I", data, i + 12)[0]
        if total < 40 or total > 16384 or len(data) - i < total:
            pos = i + 1
            continue
        out.append(data[i:i + total])
        pos = i + total
    return out


class FakeModule(threading.Thread):
    def __init__(self, port, key, serial, frames, fps=50, fall=0, stall=None, mac=None, hello_delay=0):
        super().__init__(daemon=True)
        self.mac = mac
        self.hello_delay = hello_delay  # answer serialStatus this many seconds late (a stale attempt)
        self.port, self.key, self.serial, self.frames, self.fps, self.fall = port, key, serial, frames, fps, fall
        self.stall = stall  # (frame index, seconds): stop sending like a Wi-Fi stall, then go on
        self.commands = []
        self.closed = threading.Event()

    def run(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_ciphers(CIPHER)
        ctx.set_psk_client_callback(lambda hint: (IDENTITY, self.key))
        seq = 0
        with socket.create_connection(("127.0.0.1", self.port)) as raw, ctx.wrap_socket(raw) as tls:
            tls.settimeout(0.01)
            buf, asked, opened = b"", False, time.monotonic()
            for i, packet in enumerate(self.frames):
                try:
                    buf += tls.recv(1024)
                except (TimeoutError, ssl.SSLWantReadError, socket.timeout):
                    pass
                except OSError:
                    break
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    self.commands.append(line.decode())
                    asked |= line == b"C:serialStatus"
                if asked and time.monotonic() - opened >= self.hello_delay:
                    asked = False
                    reply = (f"serialStatus\r\nserial={self.serial} provisional=0 time=host fall={self.fall} "
                             f"mac={self.mac or f'000000{i:06X}'}\nDone\nmmwDemo:/>\n").encode()
                    tls.sendall(record(1, reply, seq))
                    seq += 1
                try:
                    tls.sendall(record(3, packet + struct.pack("<I", zlib.crc32(packet)), seq))
                except OSError:
                    break
                seq += 1
                time.sleep(1 / self.fps)
                if self.stall and i == self.stall[0]:
                    time.sleep(self.stall[1])
        self.closed.set()


class Store:
    def __init__(self):
        self.rows, self.events, self.seen = [], [], []

    def measurements(self, rows):
        self.rows.extend(rows)

    def event(self, serial, kind, detail):
        self.events.append((serial, kind, detail))

    def device_seen(self, serial, *rest):
        self.seen.append(serial)

    def touch(self, serials):
        pass


class HubTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not SAMPLES.is_dir() or not hubmod.ENGINE.is_file():
            raise unittest.SkipTest("samples or engine missing")
        cls.key = secrets.token_bytes(32)
        cls.tmp = tempfile.TemporaryDirectory()
        profiles = Path(cls.tmp.name)
        (profiles / "HRS-2026-0002.hrp2").write_bytes(PROFILE.read_bytes())   # renamed to JCC-2026-0002.hrp2 by the hub
        cls.store = Store()
        cls.hub = hubmod.Hub(profiles, PROFILE, store=cls.store)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            cls.port = s.getsockname()[1]
        threading.Thread(target=cls.hub.listen, args=("127.0.0.1", cls.port, cls.key), daemon=True).start()
        time.sleep(.3)
        cls.occupied = packets(SAMPLES / "02_occupied" / "uart.bin")[:200]
        cls.fall = packets(SAMPLES / "03_fall" / "uart.bin")

    @classmethod
    def tearDownClass(cls):
        for dev in cls.hub.devices.values():
            dev.close()
            dev.engine.wait(5)
        cls.tmp.cleanup()

    def test_concurrent_modules_and_fall(self):
        a = FakeModule(self.port, self.key, "JCC-2026-0001", self.occupied)
        b = FakeModule(self.port, self.key, "JCC-2026-0002", self.fall)
        a.start(), b.start()
        a.closed.wait(30), b.closed.wait(30)
        time.sleep(4)
        serials = {r["serial"] for r in self.store.rows}
        self.assertEqual(serials, {"JCC-2026-0001", "JCC-2026-0002"})
        self.assertEqual(self.hub.devices["JCC-2026-0002"].profile.name, "JCC-2026-0002.hrp2")
        self.assertEqual(self.hub.devices["JCC-2026-0001"].frames, len(self.occupied))
        self.assertEqual(self.hub.devices["JCC-2026-0002"].frames, len(self.fall))
        kinds = [(s, k) for s, k, _ in self.store.events]
        self.assertIn(("JCC-2026-0002", "fall_suspected"), kinds)
        self.assertNotIn(("JCC-2026-0001", "fall_suspected"), kinds)
        self.assertIn(("JCC-2026-0001", "disconnected"), kinds)
        occupied = [r for r in self.store.rows if r["serial"] == "JCC-2026-0001"]
        self.assertTrue(any(r["presence"] == "재실" for r in occupied))
        b_cmds = next(m for m in (a, b) if m.serial == "JCC-2026-0002").commands
        self.assertIn("C:SET_FALL 1", b_cmds)  # latch mirrored into that module only
        self.assertNotIn("C:SET_FALL 1", a.commands)
        # a stopped module keeps its row for SHOW_HOLD (a Wi-Fi stall), then no frames, no rows
        time.sleep(max(0, hubmod.SHOW_HOLD - 4) + 1)
        count = len(self.store.rows)
        time.sleep(2.5)
        self.assertEqual(len(self.store.rows), count)

    def test_wifi_stall_keeps_the_session_and_the_bed(self):
        # 4 s without data: more than the old 3 s read timeout, less than LINK_IDLE and the
        # 5 s SHOW_HOLD. The session stays open and the bed keeps its row the whole time.
        m = FakeModule(self.port, self.key, "JCC-2026-0003", self.occupied[:200], stall=(100, 4))
        m.start()
        time.sleep(2.5)
        start = len([e for e in self.store.events if e[0] == "JCC-2026-0003"])
        seen = []
        while not m.closed.is_set():
            seen.append(self.hub.devices["JCC-2026-0003"].online())
            time.sleep(0.25)
        kinds = [k for s, k, _ in self.store.events[start:] if s == "JCC-2026-0003"]
        self.assertNotIn("disconnected", kinds[:-1] if kinds and kinds[-1] == "disconnected" else kinds)
        self.assertGreater(len(seen), 12)   # the stall happened while we watched
        self.assertTrue(all(seen), seen)
        self.assertEqual(self.hub.devices["JCC-2026-0003"].gaps, 0)

    def test_same_module_reconnect_replaces_its_stalled_session(self):
        # The module gives up on a stalled link and connects again while the hub still holds the old
        # session (LINK_IDLE). The same module (same MAC) takes over at once; the bed stays shown.
        a = FakeModule(self.port, self.key, "JCC-2026-0011", self.occupied[:60], mac="0000000000C3",
                       stall=(50, 8))
        a.start()
        time.sleep(1.5)
        b = FakeModule(self.port, self.key, "JCC-2026-0011", self.occupied[:150], mac="0000000000C3")
        b.start()
        seen = []
        while not b.closed.is_set():
            seen.append(self.hub.devices["JCC-2026-0011"].online())
            time.sleep(0.25)
        a.closed.wait(15)
        dev = self.hub.devices["JCC-2026-0011"]
        self.assertEqual(dev.sessions, 2)
        self.assertTrue(all(seen), seen)
        self.assertGreaterEqual(dev.frames, 50 + 120)   # b's frames before the hello are not counted

    def test_late_answer_of_an_older_attempt_keeps_the_newer_session(self):
        # The module gave up on attempt a and opened b; a's hello arrives only after b took over.
        # a must not end b (2026-12-15: 9 times the stale attempt ended the fresh session).
        a = FakeModule(self.port, self.key, "JCC-2026-0013", self.occupied[:150], mac="0000000000D4",
                       hello_delay=2.5)
        a.start()
        time.sleep(0.5)
        b = FakeModule(self.port, self.key, "JCC-2026-0013", self.occupied[:200], mac="0000000000D4")
        b.start()
        b.closed.wait(20), a.closed.wait(20)
        time.sleep(0.5)
        dev = self.hub.devices["JCC-2026-0013"]
        self.assertEqual(dev.sessions, 1)
        self.assertGreaterEqual(dev.frames, 195)          # b was never cut off

    def test_reconnect_wait_lets_a_command_reach_its_module(self):
        a = FakeModule(self.port, self.key, "JCC-2026-0014", self.occupied[:40], mac="0000000000E5")
        a.start()
        a.closed.wait(15)
        time.sleep(0.5)
        self.assertIsNone(self.hub.connected("JCC-2026-0014", wait=0.5))      # gone, nobody comes back
        b = FakeModule(self.port, self.key, "JCC-2026-0014", self.occupied[:150], mac="0000000000E5")
        threading.Timer(1.5, b.start).start()
        started = time.monotonic()
        dev = self.hub.connected("JCC-2026-0014")                              # back within the wait
        self.assertIsNotNone(dev)
        self.assertGreater(time.monotonic() - started, 1.0)
        b.closed.wait(15)

    def test_old_hrs_number_is_the_jcc_module_and_gets_stored(self):
        # Modules numbered before 2026-12-15 report HRS-...: the hub uses the JCC name and asks the
        # module to store it; the profile file HRS-2026-0002.hrp2 was renamed when the hub started.
        self.assertTrue((self.hub.profiles / "JCC-2026-0002.hrp2").is_file())
        self.assertFalse((self.hub.profiles / "HRS-2026-0002.hrp2").exists())
        a = FakeModule(self.port, self.key, "HRS-2026-0015", self.occupied[:100], mac="0000000000F6")
        a.start()
        a.closed.wait(15)
        self.assertIn("JCC-2026-0015", self.hub.devices)
        self.assertNotIn("HRS-2026-0015", self.hub.devices)
        self.assertIn("C:SET_SERIAL JCC-2026-0015", a.commands)
        b = FakeModule(self.port, self.key, "JCC-2026-0016", self.occupied[:60], mac="0000000000F7")
        b.start()
        b.closed.wait(15)
        self.assertFalse([c for c in b.commands if c.startswith("C:SET_SERIAL")])   # already JCC

    def test_duplicate_serial_rejected(self):
        a = FakeModule(self.port, self.key, "JCC-2026-0009", self.occupied[:100], fps=20, mac="0000000000A1")
        a.start()
        time.sleep(1)
        b = FakeModule(self.port, self.key, "JCC-2026-0009", self.occupied[:100], fps=20, mac="0000000000B2")
        b.start()
        b.closed.wait(15)
        a.closed.wait(15)
        self.assertEqual(self.hub.devices["JCC-2026-0009"].sessions, 1)


class ApiHarness(unittest.TestCase):
    """Real SQLite store + JSON API on free ports (no tests of its own)."""

    @classmethod
    def setUpClass(cls):
        if not SAMPLES.is_dir() or not hubmod.ENGINE.is_file():
            raise unittest.SkipTest("samples or engine missing")
        from hub_api import Api, serve
        from hub_store import Store as SqlStore
        cls.key = secrets.token_bytes(32)
        cls.tmp = tempfile.TemporaryDirectory()
        cls.store = SqlStore(Path(cls.tmp.name) / "t.db")
        cls.hub = hubmod.Hub(None, PROFILE, store=cls.store)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            cls.port = s.getsockname()[1]
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            cls.api_port = s.getsockname()[1]
        cls.server = serve(Api(cls.hub, cls.store), cls.api_port)
        threading.Thread(target=cls.hub.listen, args=("127.0.0.1", cls.port, cls.key), daemon=True).start()
        time.sleep(.3)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        for dev in cls.hub.devices.values():
            dev.close()
            dev.engine.wait(5)
        cls.store.close()
        cls.tmp.cleanup()

    def call(self, path, body=None, action=None):
        import json
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{self.api_port}{path}",
                                     data=None if body is None else json.dumps(body).encode())
        if body is not None:
            req.add_header("Content-Type", "application/json")
            if action:
                req.add_header("X-MedicalRadar-Action", action)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())


class StoreApiTest(ApiHarness):
    """Two modules, assignment and history."""

    def test_store_and_api(self):
        frames = packets(SAMPLES / "02_occupied" / "uart.bin")[:300]
        fall = packets(SAMPLES / "03_fall" / "uart.bin")
        a = FakeModule(self.port, self.key, "JCC-2026-0001", frames, fps=40)
        b = FakeModule(self.port, self.key, "JCC-2026-0002", fall, fps=40)
        a.start(), b.start()
        time.sleep(3)
        code, live = self.call("/api/live")
        self.assertEqual(code, 200)
        self.assertEqual({r["serial"] for r in live if r["online"]}, {"JCC-2026-0001", "JCC-2026-0002"})
        # assignment, then moving another module onto the same bed
        self.assertEqual(self.call("/api/assign", {"serial": "JCC-2026-0001", "room": "302", "bedNo": 1}, "assign")[0], 200)
        self.assertEqual(self.call("/api/assign", {"serial": "JCC-2026-0002", "room": "302", "bedNo": 1}, "assign")[0], 200)
        devices = {d["serial"]: d for d in self.call("/api/devices")[1]}
        self.assertEqual(devices["JCC-2026-0002"]["label"], "302-1")
        self.assertIsNone(devices["JCC-2026-0001"]["label"])
        # POST guards
        self.assertEqual(self.call("/api/assign", {"serial": "JCC-2026-0001", "room": "302", "bedNo": 2})[0], 403)
        self.assertEqual(self.call("/api/assign", {"serial": "bad", "room": "302", "bedNo": 2}, "assign")[0], 400)
        a.closed.wait(30), b.closed.wait(30)
        time.sleep(1.5)
        code, hist = self.call("/api/history?label=302-1")
        self.assertEqual(code, 200)
        self.assertEqual(hist["serial"], "JCC-2026-0002")
        self.assertGreater(len(hist["rows"]), 3)
        self.assertTrue(any(r["fall"] for r in hist["rows"]))
        events = self.call("/api/events?serial=JCC-2026-0002")[1]
        kinds = {e["kind"] for e in events}
        self.assertTrue({"connected", "fall_suspected", "installed", "disconnected"} <= kinds, kinds)
        moved = {e["kind"] for e in self.call("/api/events?serial=JCC-2026-0001")[1]}
        self.assertIn("uninstalled", moved)          # 0001 was moved off 302-1 by 0002's installation
        self.assertEqual(self.call("/api/history?label=999-9")[0], 404)
        code, minutes = self.call("/api/history?label=302-1&step=60")
        self.assertEqual(code, 200)
        self.assertLessEqual(len(minutes["rows"]), 2)   # a few seconds of data -> 1-2 minute buckets
        self.assertTrue(any(r["fall"] for r in minutes["rows"]))
        self.assertTrue(all(r["ts"].endswith(":00") for r in minutes["rows"]))
        self.assertEqual(self.call("/api/history?label=302-1&step=5")[0], 400)
        # stopped modules show offline, with no stale values, once SHOW_HOLD has passed
        deadline = time.monotonic() + hubmod.SHOW_HOLD + 3
        while True:
            live = {r["serial"]: r for r in self.call("/api/live")[1]}
            if not live["JCC-2026-0001"]["online"] or time.monotonic() > deadline:
                break
            time.sleep(0.5)
        self.assertFalse(live["JCC-2026-0001"]["online"])
        self.assertIsNone(live["JCC-2026-0001"]["heart"])



class OtaFakeModule(threading.Thread):
    """Bridge stand-in for the wireless update: A/B slots, trial, confirm or roll back."""

    def __init__(self, port, key, serial, frames, outcome="confirm"):
        super().__init__(daemon=True)
        self.port, self.key, self.serial, self.frames, self.outcome = port, key, serial, frames, outcome
        self.part, self.ota, self.build = 1, "none", "0ld0b1d0"
        self.image = None
        self.commands = []
        self.finished = threading.Event()

    def run(self):
        while self.session() == "reboot":
            if self.outcome == "confirm":
                self.part, self.ota, self.build = 1 - self.part, "trial", "new0b1d0"
            else:                      # the new image never confirms: the previous slot boots again
                self.ota = "rolled_back"
        self.finished.set()

    def session(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_ciphers(CIPHER)
        ctx.set_psk_client_callback(lambda hint: (IDENTITY, self.key))
        seq, buf, sent, image, sha = 0, b"", 0, b"", ""
        with socket.create_connection(("127.0.0.1", self.port)) as raw, ctx.wrap_socket(raw) as tls:
            tls.settimeout(0.01)

            def send(channel, text):
                nonlocal seq
                tls.sendall(record(channel, text.encode(), seq))
                seq += 1

            def reply(cmd, line, ok=True):
                send(1, f"{cmd}\r\n{line}\n{'Done' if ok else 'Error -1'}\nmmwDemo:/>\n")

            for packet in self.frames:
                tls.settimeout(0.01)          # poll for commands, then send without a short timeout
                try:
                    buf += tls.recv(8192)
                except (TimeoutError, ssl.SSLWantReadError, socket.timeout):
                    pass
                tls.settimeout(5)
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    cmd = line.decode()
                    self.commands.append(cmd[:40])
                    if cmd == "C:serialStatus":
                        reply("serialStatus", f"serial={self.serial} provisional=0 time=host fall=0 mac=000000000001 "
                                              f"part=app{self.part} ota={self.ota} build={self.build} proto=HRS_OTA_V1")
                    elif cmd.startswith("C:OTA_BEGIN "):
                        _, size, sha = cmd.split()
                        image = b""
                        reply("OTA_BEGIN", f"OTA_READY part=app{1 - self.part}")
                    elif cmd.startswith("C:OTA_DATA "):
                        _, offset, data = cmd.split()
                        if int(offset) != len(image):
                            reply("OTA_DATA", f"OTA_OFFSET expected={len(image)}", False)
                            continue
                        image += base64.b64decode(data)
                        reply("OTA_DATA", f"OTA_OK {len(image)}")
                    elif cmd == "C:OTA_END":
                        if hashlib.sha256(image).hexdigest() != sha:
                            reply("OTA_END", "OTA_SHA_MISMATCH", False)
                            continue
                        self.image = image
                        reply("OTA_END", f"OTA_REBOOT part=app{1 - self.part}")
                        time.sleep(0.2)
                        return "reboot"
                tls.sendall(record(3, packet + struct.pack("<I", zlib.crc32(packet)), seq))
                seq += 1
                sent += 1
                if self.ota == "trial" and sent == 30:
                    self.ota = "ok"
                    send(0, f"OTA_CONFIRMED part=app{self.part}")
                time.sleep(0.02)
        return "end"


class OtaTest(ApiHarness):
    """Wireless update through POST /api/ota and the module's TLS session."""

    def update(self, serial, image, action="ota"):
        path = Path(self.tmp.name) / f"{serial}.bin"
        path.write_bytes(image)
        return self.call("/api/ota", {"serial": serial, "path": str(path)}, action)

    def finish(self, serial, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = self.call(f"/api/ota?serial={serial}")[1]
            if status.get("state") in ("confirmed", "rolled_back", "failed"):
                return status
            time.sleep(0.2)
        self.fail("update did not finish")

    def wait_connected(self, serial):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            dev = self.hub.devices.get(serial)
            if dev is not None and dev.tls is not None and dev.fields:
                return
            time.sleep(0.1)
        self.fail(f"{serial} did not connect")

    def test_update_confirmed_and_rolled_back(self):
        image = b"\xe9" + secrets.token_bytes(20_000) + b"HRS_OTA_V1" + secrets.token_bytes(3_000)
        frames = packets(SAMPLES / "02_occupied" / "uart.bin")[:200] * 3
        good = OtaFakeModule(self.port, self.key, "JCC-2026-0011", frames)
        bad = OtaFakeModule(self.port, self.key, "JCC-2026-0012", frames, outcome="rollback")
        good.start(), bad.start()
        self.wait_connected("JCC-2026-0011"), self.wait_connected("JCC-2026-0012")
        # refused: no wireless-update marker, not an app image, missing action header
        self.assertEqual(self.update("JCC-2026-0011", b"\xe9" + bytes(5000))[0], 400)
        self.assertEqual(self.update("JCC-2026-0011", b"PK" + bytes(5000) + b"HRS_OTA_V1")[0], 400)
        self.assertEqual(self.update("JCC-2026-0011", image, action=None)[0], 403)
        self.assertEqual(self.call("/api/ota?serial=JCC-2026-0011")[0], 404)

        self.assertEqual(self.update("JCC-2026-0011", image)[0], 200)
        self.assertEqual(self.update("JCC-2026-0011", image)[0], 400)      # one update at a time
        self.assertEqual(self.update("JCC-2026-0012", image)[0], 200)
        ok, back = self.finish("JCC-2026-0011"), self.finish("JCC-2026-0012")
        self.assertEqual(ok["state"], "confirmed", ok)
        self.assertEqual((ok["part"], ok["fromBuild"], ok["build"], ok["sent"]), ("app0", "0ld0b1d0", "new0b1d0", len(image)))
        self.assertEqual(good.image, image)
        self.assertEqual(good.part, 0)
        self.assertEqual(back["state"], "rolled_back", back)
        self.assertEqual(bad.part, 1)
        kinds = {(e["serial"], e["kind"]) for e in self.call("/api/events?kind=")[1]}
        self.assertTrue({("JCC-2026-0011", "ota_started"), ("JCC-2026-0011", "ota_confirmed"),
                         ("JCC-2026-0012", "ota_rolled_back")} <= kinds, kinds)
        good.finished.wait(30), bad.finished.wait(30)

    def test_module_without_update_support_is_refused(self):
        plain = FakeModule(self.port, self.key, "JCC-2026-0013", packets(SAMPLES / "02_occupied" / "uart.bin")[:150], fps=20)
        plain.start()
        self.wait_connected("JCC-2026-0013")
        code, body = self.update("JCC-2026-0013", b"\xe9" + bytes(5000) + b"HRS_OTA_V1")
        self.assertEqual(code, 400)
        self.assertIn("cable", body["error"])
        plain.closed.wait(30)



class InstallationTest(ApiHarness):
    """Beds, installation history, profiles in the DB, bed history across a module swap, migration."""

    def test_install_values_profile_and_bed_history(self):
        store = self.store
        bad = {"serial": "JCC-2026-0031", "room": "401", "bedNo": 2}
        self.assertEqual(self.call("/api/install", {**bad, "mount": "floor"}, "install")[0], 400)
        self.assertEqual(self.call("/api/install", {**bad, "heightCm": "high"}, "install")[0], 400)
        self.assertEqual(self.call("/api/install", {**bad, "profilePath": __file__}, "install")[0], 400)   # not HRP2
        self.assertEqual(self.call("/api/beds", {"room": "401", "bedNo": 2, "floor": 4, "ward": "4W"}, "beds")[0], 200)
        code, body = self.call("/api/install", {**bad, "heightCm": 210, "tiltDeg": -30, "distanceCm": 150,
                                                "mount": "wall", "position": "headboard wall", "installer": "lab",
                                                "note": "first", "profilePath": str(PROFILE)}, "install")
        self.assertEqual(code, 200, body)
        first = body["installation"]
        self.assertEqual((first["label"], first["heightCm"], first["mount"], first["removedAt"]), ("401-2", 210, "wall", None))
        self.assertEqual(first["profileSha"], hubmod.hrp2_sha(PROFILE.read_bytes()))
        # the hub now takes the engine profile from the DB
        cache = self.hub.profile_for("JCC-2026-0031")
        self.assertEqual(cache.read_bytes(), PROFILE.read_bytes())
        self.assertEqual(cache.parent.name, "profile-cache")
        bed = next(b for b in self.call("/api/beds")[1] if b["label"] == "401-2")
        self.assertEqual((bed["floor"], bed["ward"], bed["installation"]["serial"], bed["installation"]["tiltDeg"]),
                         (4, "4W", "JCC-2026-0031", -30))
        # module swap on the same bed: rows of each module only within its own installation
        store.measurements([{"serial": "JCC-2026-0031", "date": "2026-12-01", "time": f"10:00:{s:02d}", "presence": "재실",
                             "heart_bpm": 70.0, "respiration_per_min": 15.0, "fall": False} for s in range(30)])
        code, body = self.call("/api/install", {"serial": "JCC-2026-0032", "room": "401", "bedNo": 2,
                                                "heightCm": 200}, "install")
        self.assertEqual(code, 200, body)
        bed_id = store.bed_id("401", 2)
        with store.lock:
            store.db.execute("UPDATE installations SET installed_at='2026-12-01 09:00:00', "
                             "removed_at='2026-12-01 10:00:20' WHERE serial='JCC-2026-0031'")
            store.db.execute("UPDATE installations SET installed_at='2026-12-01 10:00:20' WHERE serial='JCC-2026-0032'")
        store.measurements([{"serial": "JCC-2026-0032", "date": "2026-12-01", "time": f"10:00:{s:02d}", "presence": "재실",
                             "heart_bpm": 80.0, "respiration_per_min": 16.0, "fall": s == 40} for s in range(20, 50)])
        rows = store.bed_history(bed_id, "2026-12-01", "2026-12-01 23:59:59", 1000)
        self.assertEqual(len(rows), 50)                                  # 20 s of 0031, then 30 s of 0032
        self.assertEqual({r["serial"] for r in rows[:20]}, {"JCC-2026-0031"})
        self.assertEqual({r["serial"] for r in rows[20:]}, {"JCC-2026-0032"})
        code, hist = self.call("/api/history?label=401-2&from=2026-12-01&to=2026-12-01&step=60")
        self.assertEqual(code, 200)
        self.assertEqual((hist["serial"], len(hist["rows"]), hist["rows"][0]["fall"]), ("JCC-2026-0032", 1, 1))
        self.assertAlmostEqual(hist["rows"][0]["heart"], 76.0)            # (20*70 + 30*80) / 50
        history = self.call("/api/installations?label=401-2")[1]
        self.assertEqual([h["serial"] for h in history], ["JCC-2026-0032", "JCC-2026-0031"])
        self.assertEqual(history[1]["removedAt"], "2026-12-01 10:00:20")
        # uninstall, then deactivating a bed ends its installation too
        self.assertEqual(self.call("/api/uninstall", {"serial": "JCC-2026-0032"}, "uninstall")[1]["ended"], 1)
        self.assertEqual(self.call("/api/installations?label=401-2&current=1")[1], [])
        self.call("/api/install", {"serial": "JCC-2026-0033", "room": "402", "bedNo": 1}, "install")
        self.call("/api/beds", {"room": "402", "bedNo": 1, "active": False}, "beds")
        bed = next(b for b in self.call("/api/beds")[1] if b["label"] == "402-1")
        self.assertEqual((bed["active"], bed["installation"]), (False, None))
        kinds = [e["kind"] for e in self.call("/api/events?serial=JCC-2026-0031&from=2026-01-01")[1]]
        self.assertIn("installed", kinds)
        self.assertIn("uninstalled", kinds)

    def test_first_layout_database_is_migrated(self):
        import sqlite3
        from hub_store import Store as SqlStore
        path = Path(self.tmp.name) / "v1.db"
        db = sqlite3.connect(path)
        db.executescript("""
            CREATE TABLE devices (serial TEXT PRIMARY KEY, mac TEXT, room TEXT, bed_no INTEGER, last_ip TEXT,
                profile_path TEXT, profile_sha TEXT, first_seen TEXT, last_seen TEXT, UNIQUE (room, bed_no));
            CREATE TABLE measurements (serial TEXT NOT NULL, ts TEXT NOT NULL, presence TEXT NOT NULL,
                heart REAL, breath REAL, fall INTEGER NOT NULL, PRIMARY KEY (serial, ts)) WITHOUT ROWID;
            CREATE TABLE events (id INTEGER PRIMARY KEY, serial TEXT NOT NULL, ts TEXT NOT NULL, kind TEXT NOT NULL,
                detail TEXT);
            CREATE TABLE calibrations (serial TEXT NOT NULL, profile_sha TEXT NOT NULL, profile_path TEXT,
                first_seen TEXT, PRIMARY KEY (serial, profile_sha));""")
        sha = hubmod.hrp2_sha(PROFILE.read_bytes())
        db.execute("INSERT INTO devices VALUES ('JCC-2026-0001','4C7525DA887C','302',1,'192.168.0.9',?,?,"
                   "'2026-12-07 15:18:00','2026-12-07 18:00:00')", (str(PROFILE), sha))
        db.execute("INSERT INTO devices VALUES ('JCC-2026-0002',NULL,NULL,NULL,NULL,NULL,NULL,'2026-12-07 15:00:00',NULL)")
        db.execute("INSERT INTO events (serial, ts, kind, detail) VALUES ('JCC-2026-0001','2026-12-07 17:55:30',"
                   "'assigned','302-1')")
        db.execute("INSERT INTO measurements VALUES ('JCC-2026-0001','2026-12-07 17:56:00','재실',84.7,9.2,0)")
        db.execute("INSERT INTO calibrations VALUES ('JCC-2026-0001',?,?,'2026-12-07 15:18:00')", (sha, str(PROFILE)))
        db.commit()
        db.close()
        store = SqlStore(path)
        try:
            self.assertTrue(store.migrated_backup.is_file())
            columns = {r["name"] for r in store.db.execute("PRAGMA table_info(devices)")}
            self.assertNotIn("room", columns)
            self.assertIsNone(store.db.execute("SELECT 1 FROM sqlite_master WHERE name='calibrations'").fetchone())
            self.assertEqual(store.db.execute("PRAGMA user_version").fetchone()[0], 2)
            [inst] = store.installations()
            self.assertEqual((inst["serial"], inst["room"], inst["bed_no"], inst["installed_at"], inst["profile_sha"]),
                             ("JCC-2026-0001", "302", 1, "2026-12-07 17:55:30", sha))
            self.assertEqual(store.installation_profile("JCC-2026-0001"), (sha, PROFILE.read_bytes()))
            self.assertEqual(len(store.devices()), 2)
            self.assertEqual(len(store.bed_history(store.bed_id("302", 1), "2026-12-07", "2026-12-07 23:59:59", 10)), 1)
        finally:
            store.close()
        reopened = SqlStore(path)          # second open: nothing left to migrate
        self.assertFalse(hasattr(reopened, "migrated_backup"))
        reopened.close()


class RolloutTest(ApiHarness):
    """Hospital-wide update through POST /api/ota/all: one module after another, stop at a failure."""

    def rollout(self, image, name="fw.bin"):
        path = Path(self.tmp.name) / name
        path.write_bytes(image)
        return self.call("/api/ota/all", {"path": str(path)}, "all")

    def finish(self, timeout=120):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = self.call("/api/ota/all")[1]
            if status.get("state") != "running":
                return status
            time.sleep(0.2)
        self.fail("rollout did not finish")

    def test_update_every_module_then_stop_at_a_roll_back(self):
        image = b"\xe9" + secrets.token_bytes(20_000) + b"HRS_OTA_V1" + secrets.token_bytes(3_000)
        frames = packets(SAMPLES / "02_occupied" / "uart.bin")[:200] * 3
        self.assertEqual(self.call("/api/ota/all")[0], 404)
        self.assertEqual(self.rollout(image)[0], 400)                 # no modules registered yet
        first = OtaFakeModule(self.port, self.key, "JCC-2026-0021", frames)
        plain = FakeModule(self.port, self.key, "JCC-2026-0022", packets(SAMPLES / "02_occupied" / "uart.bin")[:200] * 4,
                           fps=20)
        last = OtaFakeModule(self.port, self.key, "JCC-2026-0023", frames)
        for m in (first, plain, last):
            m.start()
            OtaTest.wait_connected(self, m.serial)
        self.assertEqual(self.rollout(b"\xe9" + bytes(5000))[0], 400)   # refused before any module is touched
        self.assertEqual(self.call("/api/ota/all", {"path": "x"}, None)[0], 403)
        code, started = self.rollout(image)
        self.assertEqual(code, 200, started)
        self.assertEqual(self.rollout(image)[0], 400)                   # one rollout at a time
        done = self.finish()
        states = {m["serial"]: (m["state"], m["reason"]) for m in done["modules"]}
        self.assertEqual(done["state"], "done", done)
        self.assertEqual(states, {"JCC-2026-0021": ("confirmed", None),
                                  "JCC-2026-0022": ("skipped", "no_wireless_update"),
                                  "JCC-2026-0023": ("confirmed", None)})
        self.assertEqual((first.image, last.image), (image, image))
        self.assertEqual(done["counts"], {"confirmed": 2, "skipped": 1})
        for m in (first, last):
            m.finished.wait(60)
        plain.closed.wait(60)

        # the modules above are offline now; a roll-back stops the rollout before the next module
        bad = OtaFakeModule(self.port, self.key, "JCC-2026-0029", frames, outcome="rollback")
        spare = OtaFakeModule(self.port, self.key, "JCC-2026-0030", frames)
        for m in (bad, spare):
            m.start()
            OtaTest.wait_connected(self, m.serial)
        self.assertEqual(self.rollout(image)[0], 200)
        stopped = self.finish()
        states = {m["serial"]: m["state"] for m in stopped["modules"]}
        self.assertEqual(stopped["state"], "stopped", stopped)
        self.assertEqual(states, {"JCC-2026-0021": "skipped", "JCC-2026-0022": "skipped",
                                  "JCC-2026-0023": "skipped", "JCC-2026-0029": "rolled_back",
                                  "JCC-2026-0030": "not_started"})
        self.assertTrue(all(m["reason"] == "offline" for m in stopped["modules"] if m["state"] == "skipped"))
        self.assertIsNone(spare.image)
        bad.finished.wait(60)


class RemoteDashboardTest(ApiHarness):
    """Firmware upload for dashboards on other PCs, and the API address allow-list."""

    def upload(self, data, name="fw.bin", action="firmware", ctype="application/octet-stream"):
        import json
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{self.api_port}/api/firmware", data=data)
        req.add_header("Content-Type", ctype)
        req.add_header("X-File-Name", name)
        if action:
            req.add_header("X-MedicalRadar-Action", action)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_upload_keeps_the_image_on_the_hub(self):
        image = b"\xe9" + secrets.token_bytes(300_000) + b"HRS_OTA_V1" + secrets.token_bytes(1_000)
        code, body = self.upload(image, name="../../evil name.bin")
        self.assertEqual(code, 200, body)
        saved = Path(body["path"])
        self.assertEqual(saved.parent, Path(self.tmp.name) / "firmware")   # never outside, whatever the name
        self.assertEqual(saved.read_bytes(), image)
        self.assertEqual((body["size"], body["sha256"]), (len(image), hashlib.sha256(image).hexdigest()))
        self.assertEqual(self.upload(image)[1]["sha256"], body["sha256"])
        self.assertEqual(self.upload(b"\xe9" + bytes(5000))[0], 400)              # no HRS_OTA_V1 marker
        self.assertEqual(self.upload(image, action=None)[0], 403)
        self.assertEqual(self.upload(image, ctype="application/json")[0], 403)
        # the saved path is what /api/ota/all takes (no modules here, so it stops at that check)
        code, body = self.call("/api/ota/all", {"path": str(saved)}, "all")
        self.assertEqual((code, body["error"]), (400, "no modules are registered in the hub yet"))

    def test_other_pcs_need_to_be_allowed(self):
        from hub_api import Api, serve
        with self.assertRaises(ValueError):
            serve(Api(self.hub, self.store), 0, "0.0.0.0")                  # open to the LAN without a list
        try:
            lan = socket.gethostbyname(socket.gethostname())
        except OSError:
            lan = None
        if not lan or lan.startswith("127."):
            self.skipTest("no LAN address on this PC")
        import json
        import urllib.request

        def health(server):
            url = f"http://{lan}:{server.server_address[1]}/api/health"
            try:
                with urllib.request.urlopen(url, timeout=5) as r:
                    return r.status
            except urllib.error.HTTPError as e:
                with e:
                    json.loads(e.read())
                    return e.code
        for allow, expected in ((["192.0.2.99"], 403), ([lan], 200)):
            server = serve(Api(self.hub, self.store), 0, "0.0.0.0", allow)
            try:
                self.assertEqual(health(server), expected, allow)
            finally:
                server.shutdown()
                server.server_close()


class WifiFakeModule(threading.Thread):
    """Bridge stand-in for Wi-Fi lists: reboots on C:WIFI_NETS, keeps a reachable list, reverts otherwise.

    A network is reachable unless its SSID starts with NOPE; "*" keeps the password of a known SSID.
    C:HUB_ADDR: an address in `elsewhere` is another hub (the module moves there and does not come back);
    any other address is unreachable (the module comes back and reports it as failed).
    """

    def __init__(self, port, key, serial, frames, lists=True):
        super().__init__(daemon=True)
        self.port, self.key, self.serial, self.frames, self.lists = port, key, serial, frames, lists
        self.nets = {"id": "-", "list": [("office", "officepass")]}
        self.state, self.failed, self.index = "none", "-", 0
        self.pending = None
        self.received = []          # C:WIFI_NETS and C:HUB_ADDR lines
        self.hub_addr = f"127.0.0.1:{port}"
        self.hub_state, self.hub_failed, self.hub_next = "none", "-", None
        self.elsewhere = set()      # addresses where another hub runs
        self.stop = threading.Event()
        self.finished = threading.Event()

    def run(self):
        while not self.stop.is_set():
            outcome = self.session()
            if outcome == "hub":
                target, self.hub_next = self.hub_next, None
                if target in self.elsewhere:
                    self.hub_addr, self.hub_state = target, "confirmed"
                    break               # talking to the other hub now
                time.sleep(0.5)         # 120 s on the module: nothing answers there
                self.hub_state, self.hub_failed = "reverted", target
                continue
            if outcome != "reboot":
                break
            nets, self.pending = self.pending, None
            reachable = [i for i, (ssid, _) in enumerate(nets["list"]) if not ssid.startswith("NOPE")]
            if reachable:
                self.nets, self.state, self.index = nets, "confirmed", reachable[0]
            else:
                time.sleep(0.5)     # 120 s on the module: no hub with that list
                self.state, self.failed = "reverted", nets["id"]
        self.finished.set()

    def apply(self, line):
        parts = line.split()[1:]
        nets_id, count, rest = parts[0], int(parts[1]), parts[2:]
        known = dict(self.nets["list"])
        out = []
        for i in range(count):
            ssid = base64.b64decode(rest[2 * i]).decode()
            pw = rest[2 * i + 1]
            if pw == "*":
                if ssid not in known:
                    return "WIFI_NETS_UNKNOWN_PASSWORD"
                pw = known[ssid]
            elif pw == "-":
                pw = ""
            else:
                pw = base64.b64decode(pw).decode()
            out.append((ssid, pw))
        self.pending = {"id": nets_id, "list": out}
        return None

    def status(self):
        ssid = self.nets["list"][self.index][0]
        base = f"HRS_WIFI1 state=BRIDGE radar=RUN configured=1 wifi=1 tls=1 ip=10.0.0.9 rssi=-48"
        if not self.lists:
            return base
        return (f"{base} nets_id={self.nets['id']} nets_state={self.state} nets_failed={self.failed} "
                f"net={self.index + 1}/{len(self.nets['list'])} ssid_b64={base64.b64encode(ssid.encode()).decode()} "
                f"hub={self.hub_addr} hub_state={self.hub_state} hub_failed={self.hub_failed}")

    def session(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_ciphers(CIPHER)
        ctx.set_psk_client_callback(lambda hint: (IDENTITY, self.key))
        seq, buf = 0, b""
        with socket.create_connection(("127.0.0.1", self.port)) as raw, ctx.wrap_socket(raw) as tls:
            def send(channel, text):
                nonlocal seq
                tls.sendall(record(channel, text.encode(), seq))
                seq += 1

            def reply(cmd, line, ok=True):
                send(1, f"{cmd}\r\n{line}\n{'Done' if ok else 'Error -1'}\nmmwDemo:/>\n")

            for packet in self.frames:
                if self.stop.is_set():
                    return "end"
                tls.settimeout(0.01)
                try:
                    buf += tls.recv(8192)
                except (TimeoutError, ssl.SSLWantReadError, socket.timeout):
                    pass
                tls.settimeout(5)
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    cmd = line.decode()
                    if cmd == "C:serialStatus":
                        reply("serialStatus", f"serial={self.serial} provisional=0 time=host fall=0 "
                                              f"mac=000000000002 part=app0 ota=ok build=b1d0b1d0 proto=HRS_OTA_V1")
                    elif cmd == "C:WIFI_STATUS":
                        reply("WIFI_STATUS", self.status())
                    elif cmd == "C:WIFI_SCAN" and self.lists:
                        b = lambda s: base64.b64encode(s.encode()).decode()  # noqa: E731
                        reply("WIFI_SCAN", f"WIFI_SCAN n=3 s={b('office')},r=-48,c=6,a=1 "
                                           f"s={b('병동 3층')},r=-61,c=11,a=1 s={b('guest')},r=-80,c=1,a=0")
                    elif cmd.startswith("C:HUB_ADDR "):
                        self.received.append(cmd)
                        if not self.lists:
                            reply("unsupported", "WIFI_BRIDGE", False)
                            continue
                        host, port = cmd.split()[1:]
                        self.hub_next = f"{host}:{port}"
                        reply("HUB_ADDR", "HUB_ADDR_TRIAL_REBOOT")
                        time.sleep(0.2)
                        return "hub"
                    elif cmd.startswith("C:WIFI_NETS "):
                        self.received.append(cmd)
                        if not self.lists:
                            reply("unsupported", "WIFI_BRIDGE", False)
                            continue
                        error = self.apply(cmd)
                        if error:
                            reply("WIFI_NETS", error, False)
                            continue
                        reply("WIFI_NETS", "WIFI_NETS_TRIAL_REBOOT")
                        time.sleep(0.2)
                        return "reboot"
                tls.sendall(record(3, packet + struct.pack("<I", zlib.crc32(packet)), seq))
                seq += 1
                time.sleep(0.02)
        return "end"


_TEST_KEY = []


def sign_build(data):
    """Base64 signature of [data] by a test key that the hub's dashboard_store is switched to."""
    import base64
    import dashboard_store
    import hub_crypto
    if not _TEST_KEY:
        _TEST_KEY.extend(hub_crypto.new_key(1024)[:3])
    n, e, d = _TEST_KEY
    dashboard_store.PUBLIC_N, dashboard_store.PUBLIC_E = n, e
    return base64.b64encode(hub_crypto.sign(n, d, data)).decode()


class DashboardReleaseTest(ApiHarness):
    """Dashboard builds uploaded by the development PC and fetched by every dashboard PC."""

    @staticmethod
    def release(version="abc1234", extra=(), exe=True):
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            if exe:
                z.writestr("rhc_monitor_v2.exe", b"MZ" + secrets.token_bytes(2000))
            z.writestr("data/app.so", secrets.token_bytes(5000))
            if version is not None:
                z.writestr("version.txt", version + "\r\n")
            for name in extra:
                z.writestr(name, b"x")
        return buf.getvalue()

    def upload(self, data, action="dashboard", note="개발 PC", signature=True):
        import json
        import urllib.parse
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{self.api_port}/api/dashboard", data=data)
        req.add_header("Content-Type", "application/octet-stream")
        req.add_header("X-Note", urllib.parse.quote(note))
        if signature:
            req.add_header("X-Signature", sign_build(data) if signature is True else signature)
        if action:
            req.add_header("X-MedicalRadar-Action", action)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def download(self):
        import urllib.request
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.api_port}/api/dashboard/file", timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read()

    def test_upload_then_fetch_latest(self):
        import shutil
        shutil.rmtree(Path(self.tmp.name) / "dashboard", ignore_errors=True)
        self.assertEqual(self.call("/api/dashboard"), (200, {}))
        self.assertEqual(self.download()[0], 404)
        first = self.release("e6da388")
        code, body = self.upload(first)
        self.assertEqual(code, 200, body)
        self.assertEqual((body["version"], body["size"], body["sha256"], body["note"], body["signature"]),
                         ("e6da388", len(first), hashlib.sha256(first).hexdigest(), "개발 PC", sign_build(first)))
        code, info = self.call("/api/dashboard")
        self.assertEqual((code, info["version"], info["sha256"], info["signature"]),
                         (200, "e6da388", body["sha256"], body["signature"]))
        self.assertEqual(self.download(), (200, first))
        # newer builds replace it as the latest; only the newest three zips stay on the hub
        for n in range(4):
            time.sleep(.02)
            newest = self.release(f"build{n}")
            self.assertEqual(self.upload(newest)[0], 200)
        self.assertEqual(self.call("/api/dashboard")[1]["version"], "build3")
        self.assertEqual(self.download(), (200, newest))
        folder = Path(self.tmp.name) / "dashboard"
        self.assertEqual(len(list(folder.glob("dashboard-*.zip"))), 3)
        self.assertEqual(len(list(folder.glob("dashboard-*.zip.sig"))), 3)

    def test_refuses_what_is_not_a_release(self):
        before = self.call("/api/dashboard")[1]
        for data, why in [(b"not a zip", "not a zip"),
                          (self.release(exe=False), "rhc_monitor_v2.exe missing"),
                          (self.release(version=None), "version.txt missing"),
                          (self.release("bad version!"), "bad version"),
                          (self.release(extra=["../evil.dll"]), "unsafe path"),
                          (self.release(extra=["records/DATA/patient info.xlsx"]), "patient data")]:
            code, body = self.upload(data)
            self.assertEqual(code, 400, why)
            self.assertIn(why, body["error"])
        self.assertEqual(self.upload(self.release(), action=None)[0], 403)
        self.assertEqual(self.call("/api/dashboard")[1], before)        # the latest build is untouched

    def test_refuses_unsigned_or_foreign_builds(self):
        before = self.call("/api/dashboard")[1]
        build = self.release("evil1")
        code, body = self.upload(build, signature=False)
        self.assertEqual((code, "unsigned" in body["error"]), (400, True))
        other = self.release("other")
        for forged in (sign_build(other), "bm90IGEgc2lnbmF0dXJl", "!!"):   # another zip's, junk, not base64
            code, body = self.upload(build, signature=forged)
            self.assertEqual(code, 400, forged)
        self.assertEqual(self.call("/api/dashboard")[1], before)


class DashboardFeedTest(unittest.TestCase):
    """Dashboard builds the hub takes from the latest GitHub release (a fake GitHub here)."""

    def setUp(self):
        import json
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.tmp = tempfile.TemporaryDirectory()
        self.releases = {}                 # what /releases/latest answers
        self.files = {}                    # download path -> bytes
        test = self

        class Fake(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                if self.path == "/repos/o/r/releases/latest":
                    body = json.dumps(test.releases).encode()
                elif self.path in test.files:
                    body = test.files[self.path]
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def publish(self, release_id, version, data=None, digest=True, signature=True):
        data = data or DashboardReleaseTest.release(version)
        name = f"dashboard-{version}.zip"
        self.files[f"/dl/{release_id}/{name}"] = data
        asset = {"name": name, "size": len(data), "browser_download_url": f"{self.base}/dl/{release_id}/{name}"}
        if digest:
            asset["digest"] = "sha256:" + hashlib.sha256(data).hexdigest()
        assets = [{"name": "notes.txt", "size": 1, "browser_download_url": "x"}, asset]
        if signature:
            sig = (sign_build(data) if signature is True else signature).encode()
            self.files[f"/dl/{release_id}/{name}.sig"] = sig
            assets.append({"name": name + ".sig", "size": len(sig),
                           "browser_download_url": f"{self.base}/dl/{release_id}/{name}.sig"})
        self.releases = {"id": release_id, "name": f"대시보드 {version}", "body": "알림 창 개선\n세부",
                         "assets": assets}
        return data

    def test_takes_each_new_release_once(self):
        import dashboard_feed
        import dashboard_store
        folder = Path(self.tmp.name) / "dashboard"
        feed = dashboard_feed.GithubFeed(folder, "o/r", api=self.base, log=lambda _: None)
        self.assertIsNone(feed.check())                                   # no release yet
        first = self.publish(1, "7d8b3c2")
        self.assertEqual(feed.check(), "7d8b3c2")
        info = dashboard_store.latest(folder)
        self.assertEqual((info["version"], info["note"], info["signature"]),
                         ("7d8b3c2", "알림 창 개선", sign_build(first)))
        self.assertEqual(dashboard_store.latest_file(folder).read_bytes(), first)
        self.assertIsNone(feed.check())                                   # same release: nothing to do
        # a LAN upload stays the latest until GitHub has a new release
        lan = DashboardReleaseTest.release("lan1")
        dashboard_store.save(folder, lan, signature=sign_build(lan))
        self.assertIsNone(feed.check())
        self.assertEqual(dashboard_store.latest(folder)["version"], "lan1")
        self.publish(2, "8e9f001")
        self.assertEqual(feed.check(), "8e9f001")
        self.assertEqual(dashboard_store.latest(folder)["version"], "8e9f001")

    def test_refuses_a_damaged_wrong_or_unsigned_download(self):
        import dashboard_feed
        import dashboard_store
        folder = Path(self.tmp.name) / "dashboard"
        feed = dashboard_feed.GithubFeed(folder, "o/r", api=self.base, log=lambda _: None)
        self.publish(1, "7d8b3c2")
        self.files[next(iter(self.files))] += b"tampered"
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            feed.check()
        self.publish(2, "7d8b3c2", data=DashboardReleaseTest.release("other"), digest=False)
        with self.assertRaisesRegex(ValueError, "holds version other"):
            feed.check()
        self.publish(3, "abc", data=b"not a zip", digest=False)
        with self.assertRaisesRegex(ValueError, "not a zip"):
            feed.check()
        self.publish(4, "nosig1", signature=False)
        with self.assertRaisesRegex(ValueError, "sig missing"):
            feed.check()
        self.publish(5, "forged1", digest=False, signature=sign_build(b"something else"))
        with self.assertRaisesRegex(ValueError, "signature does not match"):
            feed.check()
        self.assertEqual(dashboard_store.latest(folder), {})              # none of them was kept


class ApiHttpsTest(ApiHarness):
    """Dashboards on other PCs: HTTPS with the hub's own certificate and the access token."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from hub_api import Api, serve
        from hub_crypto import api_identity
        cert, key, cls.token, cls.fp = api_identity(Path(cls.tmp.name) / "api-tls")
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            cls.tls_port = s.getsockname()[1]
        # trust_loopback=False: this test's 127.0.0.1 client stands for another PC
        cls.tls_server = serve(Api(cls.hub, cls.store), cls.tls_port, tls=ctx, token=cls.token,
                               trust_loopback=False)

    @classmethod
    def tearDownClass(cls):
        cls.tls_server.shutdown()
        super().tearDownClass()

    def get(self, scheme, token=None, path="/api/health"):
        import urllib.request
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        req = urllib.request.Request(f"{scheme}://127.0.0.1:{self.tls_port}{path}")
        if token is not None:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=10, context=ctx) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_other_pcs_need_https_and_the_access_code(self):
        self.assertEqual(self.get("http", self.token)[0], 403)            # plain HTTP: refused
        self.assertEqual(self.get("https")[0], 401)                       # no code
        self.assertEqual(self.get("https", self.token + "x")[0], 401)     # wrong code
        code, body = self.get("https", self.token)
        self.assertEqual(code, 200, body)
        code, info = self.get("https", self.token, "/api/dashboard")
        self.assertEqual(code, 200)
        # the certificate a client sees is the one in the access code
        with socket.create_connection(("127.0.0.1", self.tls_port)) as raw:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            with ctx.wrap_socket(raw) as tls:
                self.assertEqual(hashlib.sha256(tls.getpeercert(True)).hexdigest(), self.fp)
        code_file = (Path(self.tmp.name) / "api-tls" / "dashboard-access-code.txt").read_text(encoding="utf-8")
        self.assertIn(f"{self.token}.{self.fp}", code_file)
        # the same files on the next start: same certificate and code
        from hub_crypto import api_identity
        self.assertEqual(api_identity(Path(self.tmp.name) / "api-tls")[2:], (self.token, self.fp))

    def test_this_pc_keeps_plain_http(self):
        self.assertEqual(self.call("/api/health")[0], 200)                # the first server: loopback trusted


class WifiTest(ApiHarness):
    """Wi-Fi lists per module: database, sync on connect, trial outcome, refusals."""

    def wifi(self, serial):
        return self.call(f"/api/wifi?serial={serial}")[1]

    def until(self, serial, check, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self.wifi(serial)
            if check(state):
                return state
            time.sleep(0.1)
        self.fail(f"{serial}: {state}")

    def test_lists_reach_the_module_or_fail_safely(self):
        frames = packets(SAMPLES / "02_occupied" / "uart.bin")[:200] * 6
        mod = WifiFakeModule(self.port, self.key, "JCC-2026-0041", frames)
        old = WifiFakeModule(self.port, self.key, "JCC-2026-0042", frames, lists=False)
        mod.start(), old.start()
        OtaTest.wait_connected(self, mod.serial), OtaTest.wait_connected(self, old.serial)
        first = self.until(mod.serial, lambda s: s["module"] is not None)
        self.assertIsNone(first["wanted"])
        self.assertEqual((first["module"]["ssid"], first["module"]["rssi"], first["module"]["listId"]),
                         ("office", -48, None))

        # networks the module sees, strongest first; refused for old firmware and unknown modules
        code, scan = self.call("/api/wifi/scan", {"serial": mod.serial}, "scan")
        self.assertEqual(code, 200, scan)
        self.assertEqual([(n["ssid"], n["rssi"], n["secured"]) for n in scan["networks"]],
                         [("office", -48, True), ("병동 3층", -61, True), ("guest", -80, False)])
        OtaTest.wait_connected(self, old.serial)
        self.until(old.serial, lambda s: s["module"] is not None)
        code, body = self.call("/api/wifi/scan", {"serial": old.serial}, "scan")
        self.assertEqual((code, body.get("error")), (400, "firmware has no Wi-Fi list support"))
        self.assertEqual(self.call("/api/wifi/scan", {"serial": "JCC-2026-0999"}, "scan")[0], 404)

        # refused requests change nothing
        for body in ({"serials": [mod.serial], "networks": []},
                     {"serials": [mod.serial], "networks": [{"ssid": "a", "password": "short"}]},
                     {"serials": [mod.serial], "networks": [{"ssid": f"n{i}"} for i in range(4)]},
                     {"serials": [mod.serial], "networks": [{"ssid": "a"}, {"ssid": "a"}]},
                     {"serials": [], "networks": [{"ssid": "a"}]}):
            self.assertEqual(self.call("/api/wifi", body, "wifi")[0], 400, body)
        self.assertEqual(self.call("/api/wifi", {"serials": ["JCC-2026-0999"], "networks": [{"ssid": "a"}]},
                                   "wifi")[0], 404)
        self.assertIsNone(self.wifi(mod.serial)["wanted"])

        # a backup network first, the USB-provisioned one kept by name: the module moves to the one that works
        code, body = self.call("/api/wifi", {"serials": [mod.serial], "networks": [
            {"ssid": "NOPE-new", "password": "newpass123"}, {"ssid": "office"}]}, "wifi")
        self.assertEqual(code, 200, body)
        self.assertEqual(body[0]["wanted"]["networks"], [{"ssid": "NOPE-new", "password": "set"},
                                                         {"ssid": "office", "password": "keep"}])
        self.assertNotIn("newpass123", json.dumps(body))
        applied = self.until(mod.serial, lambda s: s["wanted"]["state"] == "applied")
        self.assertEqual(applied["module"]["listId"], applied["wanted"]["id"])
        self.assertEqual((applied["module"]["ssid"], applied["module"]["network"], applied["module"]["count"]),
                         ("office", 2, 2))
        self.assertEqual(mod.nets["list"], [("NOPE-new", "newpass123"), ("office", "officepass")])
        self.assertTrue(mod.received[0].endswith(base64.b64encode(b"office").decode() + " *"), mod.received)

        # a list without a reachable network: the module goes back to the previous list, no second try
        kept = applied["wanted"]["id"]
        self.call("/api/wifi", {"serials": [mod.serial], "networks": [{"ssid": "NOPE-only", "password": "abcdefgh"}]},
                  "wifi")
        failed = self.until(mod.serial, lambda s: s["wanted"]["state"] == "failed")
        self.assertEqual((failed["wanted"]["detail"], failed["module"]["listId"]), ("reverted", kept))
        sent = len(mod.received)
        self.hub.devices[mod.serial].command("C:WIFI_STATUS")
        time.sleep(1)
        self.assertEqual(len(mod.received), sent)

        # a password the module does not know is refused by the module
        self.call("/api/wifi", {"serials": [mod.serial], "networks": [{"ssid": "ghost"}]}, "wifi")
        refused = self.until(mod.serial, lambda s: s["wanted"]["state"] == "failed")
        self.assertEqual(refused["wanted"]["detail"], "WIFI_NETS_UNKNOWN_PASSWORD")

        # an edited list reuses the password stored for the same SSID
        self.call("/api/wifi", {"serials": [mod.serial], "networks": [{"ssid": "office"}, {"ssid": "NOPE-new"}]},
                  "wifi")
        again = self.until(mod.serial, lambda s: s["wanted"]["state"] == "applied")
        self.assertEqual(mod.nets["list"], [("office", "officepass"), ("NOPE-new", "newpass123")])
        self.assertEqual(again["module"]["network"], 1)

        # firmware without Wi-Fi lists: marked, nothing sent
        self.call("/api/wifi", {"serials": [old.serial], "networks": [{"ssid": "office"}]}, "wifi")
        stale = self.until(old.serial, lambda s: s["wanted"]["state"] == "failed")
        self.assertIn("firmware", stale["wanted"]["detail"])
        self.assertEqual(old.received, [])

        # a change on its way blocks updates and learning of that module
        dev = self.hub.devices[mod.serial]
        dev.wifi_push = ("deadbeef", time.monotonic())
        self.assertIn("Wi-Fi", self.call("/api/learn", {"serial": mod.serial}, "learn")[1]["error"])
        dev.wifi_push = None
        devices = {d["serial"]: d for d in self.call("/api/devices")[1]}
        self.assertEqual(devices[mod.serial]["wifi"]["rssi"], -48)
        kinds = [e["kind"] for e in self.call(f"/api/events?serial={mod.serial}&kind=")[1]]
        self.assertTrue({"wifi_sent", "wifi_applied", "wifi_reverted", "wifi_failed"} <= set(kinds), kinds)
        mod.stop.set(), old.stop.set()
        mod.finished.wait(30), old.finished.wait(30)


class HubAddressTest(ApiHarness):
    """Moving modules to another hub address: checks, trial outcome, modules that moved away."""

    def address(self, serial):
        return self.call(f"/api/hub-address?serial={serial}")[1]

    def until(self, serial, check, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self.address(serial)
            if check(state):
                return state
            time.sleep(0.1)
        self.fail(f"{serial}: {state}")

    def test_move_revert_and_checks(self):
        import hub_wifi
        frames = packets(SAMPLES / "02_occupied" / "uart.bin")[:200] * 6
        mod = WifiFakeModule(self.port, self.key, "JCC-2026-0051", frames)
        old = WifiFakeModule(self.port, self.key, "JCC-2026-0052", frames, lists=False)
        other = socket.create_server(("127.0.0.1", 0))   # stands in for a hub on another address
        elsewhere = f"127.0.0.1:{other.getsockname()[1]}"
        mod.elsewhere.add(elsewhere)
        mod.start(), old.start()
        OtaTest.wait_connected(self, mod.serial), OtaTest.wait_connected(self, old.serial)
        here = self.until(mod.serial, lambda s: s["module"] is not None and s["module"]["hub"])
        self.assertEqual((here["wanted"], here["module"]["hub"]), (None, f"127.0.0.1:{self.port}"))

        # bad input; an address where nothing answers is refused unless forced
        for body in ({"serials": [mod.serial], "address": "300.1.1.1", "port": 55011},
                     {"serials": [mod.serial], "address": "0.1.1.1", "port": 55011},
                     {"serials": [mod.serial], "address": "192.168.0.4", "port": 0},
                     {"serials": [], "address": "192.168.0.4", "port": 55011}):
            self.assertEqual(self.call("/api/hub-address", body, "hub-address")[0], 400, body)
        sock = socket.create_server(("127.0.0.1", 0))
        closed = sock.getsockname()[1]
        sock.close()
        code, body = self.call("/api/hub-address", {"serials": [mod.serial], "address": "10.255.255.1",
                                                    "port": closed}, "hub-address")
        self.assertEqual(code, 400)
        self.assertIn("nothing answers", body["error"])
        self.assertIsNone(self.address(mod.serial)["wanted"])

        # forced to an address with no hub: the module comes back and reports it; no second try
        nowhere = f"10.255.255.1:{closed}"
        self.call("/api/hub-address", {"serials": [mod.serial], "address": "10.255.255.1", "port": closed,
                                       "force": True}, "hub-address")
        failed = self.until(mod.serial, lambda s: s["wanted"]["state"] == "failed")
        self.assertEqual((failed["wanted"]["detail"], failed["module"]["hubFailed"]), ("reverted", nowhere))
        sent = len(mod.received)
        self.hub.devices[mod.serial].command("C:WIFI_STATUS")
        time.sleep(1)
        self.assertEqual(len(mod.received), sent)

        # firmware without remote hub addresses: marked, nothing sent
        self.call("/api/hub-address", {"serials": [old.serial], "address": "127.0.0.1", "port": int(
            elsewhere.split(":")[1])}, "hub-address")
        stale = self.until(old.serial, lambda s: s["wanted"] and s["wanted"]["state"] == "failed")
        self.assertIn("firmware", stale["wanted"]["detail"])
        self.assertEqual(old.received, [])

        # a hub at the new address: the module goes there and does not come back -> moved
        saved = hub_wifi.PUSH_WAIT
        hub_wifi.PUSH_WAIT = 1
        try:
            code, body = self.call("/api/hub-address", {"serials": [mod.serial], "address": "127.0.0.1",
                                                        "port": int(elsewhere.split(":")[1])}, "hub-address")
            self.assertEqual((code, body[0]["wanted"]["address"]), (200, elsewhere))
            self.assertTrue(mod.finished.wait(20))
            dev = self.hub.devices[mod.serial]
            deadline = time.monotonic() + 20
            while dev.tls is not None and time.monotonic() < deadline:
                time.sleep(0.1)
            time.sleep(1.2)
            self.hub.wifi.moved(list(self.hub.devices.values()))
        finally:
            hub_wifi.PUSH_WAIT = saved
        moved = self.address(mod.serial)
        self.assertEqual(moved["wanted"]["state"], "moved")
        self.assertEqual(mod.hub_addr, elsewhere)

        # forgetting a stored change
        self.call("/api/hub-address", {"serials": [old.serial], "address": None}, "hub-address")
        self.assertIsNone(self.address(old.serial)["wanted"])
        kinds = [e["kind"] for e in self.call(f"/api/events?serial={mod.serial}&kind=")[1]]
        self.assertTrue({"hub_sent", "hub_reverted", "hub_moved"} <= set(kinds), kinds)
        old.stop.set()
        old.finished.wait(30)
        other.close()
        sock.close()


class LearnTest(ApiHarness):
    """Empty-room learning over Wi-Fi: record on the hub, learn, keep the HRP2 as a new installation."""

    def wait_connected(self, serial):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            dev = self.hub.devices.get(serial)
            if dev is not None and dev.tls is not None and dev.frames:
                return dev
            time.sleep(.05)
        self.fail(f"{serial} did not connect")

    def wait_job(self, serial, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            code, body = self.call(f"/api/learn?serial={serial}")
            self.assertEqual(code, 200, body)
            if body["job"] and not body["job"]["running"]:
                return body["job"]
            time.sleep(.5)
        self.fail("learning did not finish")

    def test_learn_empty_room_and_use_the_new_profile(self):
        serial = "JCC-2026-0041"
        self.assertEqual(self.call("/api/learn", {"serial": serial}, "learn")[0], 404)         # not connected
        empty = packets(SAMPLES / "01_empty" / "uart.bin")
        module = FakeModule(self.port, self.key, serial, empty, fps=10)
        module.start()
        dev = self.wait_connected(serial)
        self.assertEqual(self.call("/api/learn", {"serial": serial}, "learn")[0], 400)         # not installed
        code, body = self.call("/api/install", {"serial": serial, "room": "403", "bedNo": 1, "heightCm": 290,
                                                "mount": "ceiling"}, "install")
        self.assertEqual(code, 200, body)
        old_sha = dev.profile_sha
        code, body = self.call(f"/api/learn?serial={serial}")
        self.assertEqual((body["job"], body["geometry"]["height"]), (None, 2.9))                 # from the profile
        self.assertEqual(self.call("/api/learn", {"serial": serial, "geometry": {"tilt": 1}}, "learn")[0], 400)
        self.assertEqual(self.call("/api/learn", {"serial": serial, "geometry": {"height": True}}, "learn")[0], 400)
        code, body = self.call("/api/learn", {"serial": serial, "geometry": {"height": 2.9, "margin": .8}}, "learn")
        self.assertEqual(code, 200, body)
        self.assertEqual((body["state"], body["totalFrames"]), ("preparing", 180))
        self.assertEqual(self.call("/api/learn", {"serial": serial}, "learn")[0], 400)         # already running
        job = self.wait_job(serial, 60)
        self.assertEqual(job["state"], "done", job)
        result = job["result"]
        self.assertEqual(result["frames"], 180)
        self.assertNotEqual(result["profileSha"], old_sha)
        [current] = self.call(f"/api/installations?serial={serial}&current=1")[1]
        self.assertEqual((current["label"], current["heightCm"], current["mount"], current["profileSha"]),
                         ("403-1", 290, "ceiling", result["profileSha"]))                     # same values, new profile
        self.assertEqual(self.hub.profile_for(serial).read_bytes()[:44], (self.store.path.parent / "learn" /
                         result["session"] / "learned.hrp2").read_bytes()[:44])
        kinds = [e["kind"] for e in self.call(f"/api/events?serial={serial}&from=2026-01-01")[1]]
        self.assertIn("learn_started", kinds)
        self.assertIn("learned", kinds)
        self.assertTrue(result["reconnected"])
        module.closed.wait(10)                                    # the hub dropped the session ...
        again = FakeModule(self.port, self.key, serial, empty[:30], fps=20)
        again.start()                                             # ... and the reconnect runs the new profile
        self.assertEqual(self.wait_connected(serial).profile_sha, result["profileSha"])
        self.assertIn("profile_changed", [e["kind"] for e in
                                          self.call(f"/api/events?serial={serial}&from=2026-01-01")[1]])
        again.join(10)

    def test_learning_fails_when_the_module_disconnects(self):
        serial = "JCC-2026-0042"
        self.call("/api/install", {"serial": serial, "room": "403", "bedNo": 2}, "install")
        module = FakeModule(self.port, self.key, serial, packets(SAMPLES / "01_empty" / "uart.bin")[:60], fps=10)
        module.start()
        self.wait_connected(serial)
        self.assertEqual(self.call("/api/learn", {"serial": serial}, "learn")[0], 200)
        job = self.wait_job(serial, 30)
        self.assertEqual(job["state"], "failed")
        self.assertIn("연결이 끊겼습니다", job["error"])
        self.assertEqual(len(self.call(f"/api/installations?serial={serial}")[1]), 1)           # nothing installed
        self.assertIsNone(self.hub.devices[serial].learn)


class RecorderTest(ApiHarness):
    """Rolling raw recording: what the hub receives can be replayed, and an alarm's hour is kept."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from hub_record import Recorder
        cls.hub.recorder = Recorder(Path(cls.tmp.name) / "raw", 6)

    @classmethod
    def tearDownClass(cls):
        for dev in list(cls.hub.devices.values()):
            cls.hub.recorder.close(dev)
        super().tearDownClass()

    def test_frames_are_kept_around_a_fall_and_replay_to_the_same_alarm(self):
        serial = "JCC-2026-0050"
        fall = packets(SAMPLES / "03_fall" / "uart.bin")
        module = FakeModule(self.port, self.key, serial, fall)
        module.start()
        module.closed.wait(60)
        time.sleep(3)
        self.assertIn("fall_suspected", [e["kind"] for e in self.call(f"/api/events?serial={serial}&from=2026-01-01")[1]])
        status, listing = self.call(f"/api/record?serial={serial}")
        self.assertEqual(status, 200)
        rows = listing["recordings"]
        self.assertTrue(rows and all(r["serial"] == serial for r in rows))
        self.assertTrue(any(r["kept"] and any("fall_suspected" in why for why in r["reasons"]) for r in rows))
        folders = [Path(self.tmp.name) / "raw" / serial / r["hour"] for r in rows]
        self.hub.recorder.close(self.hub.devices[serial])
        raw = b"".join((f / "uart.bin").read_bytes() for f in sorted(folders))
        self.assertEqual(raw, b"".join(fall))                                          # every packet, in order
        frames = [line for f in sorted(folders) for line in (f / "frames.csv").read_text().splitlines()[1:]
                  if not line.startswith("gap,")]
        self.assertEqual(len(frames), len(fall))
        engine = "".join((f / "engine.csv").read_text() for f in folders)
        self.assertIn(",FC,", engine)
        profile = next(folders[0].glob("profile-*.hrp2"))
        self.assertEqual(profile.read_bytes(), PROFILE.read_bytes())
        import urllib.error
        import urllib.request
        base = f"http://127.0.0.1:{self.api_port}/api/record/file?serial={serial}&hour={folders[0].name}"
        with urllib.request.urlopen(f"{base}&name=uart.bin", timeout=10) as r:
            self.assertEqual(r.read(), (folders[0] / "uart.bin").read_bytes())         # copied to another PC
        for name, code in (("..%5Ct.db", 400), ("keep.txt", 200), ("frames.csv", 200)):
            try:
                with urllib.request.urlopen(f"{base}&name={name}", timeout=10) as r:
                    self.assertEqual(code, r.status)
            except urllib.error.HTTPError as e:
                with e:
                    self.assertEqual(code, e.code)
        with self.assertRaises(urllib.error.HTTPError) as missing:
            urllib.request.urlopen(base.replace(folders[0].name, "20200101_00") + "&name=uart.bin", timeout=10)
        self.assertEqual(missing.exception.code, 404)
        missing.exception.close()
        if len(folders) == 1:                       # (a run across the turn of an hour is two files)
            import csv
            import subprocess
            sys.path.insert(0, str(ROOT / "validation"))
            from gui_parity import build
            replay = Path(self.tmp.name) / "replay.exe"
            build(replay)
            out = subprocess.run([str(replay), str(profile), str(folders[0] / "uart.bin"), "--fall-state"],
                                 capture_output=True, text=True, check=True).stdout
            states = {row["fall_state"] for row in csv.DictReader(out.splitlines())}
            self.assertIn("1", states)                                                   # the alarm replays

    def test_marks_keep_the_hour_and_go_to_the_events(self):
        serial = "JCC-2026-0051"
        module = FakeModule(self.port, self.key, serial, packets(SAMPLES / "02_occupied" / "uart.bin")[:80], fps=20)
        module.start()
        deadline = time.time() + 10
        while time.time() < deadline and serial not in self.hub.devices:
            time.sleep(.1)
        time.sleep(1)
        self.assertEqual(self.call("/api/record/mark", {"serial": serial, "note": "a\nb"}, "mark")[0], 400)
        status, body = self.call("/api/record/mark", {"serial": serial, "note": "lying still"}, "mark")
        self.assertEqual(status, 200)
        self.assertTrue(body["kept"])
        module.closed.wait(15)
        rows = self.call(f"/api/record?serial={serial}")[1]["recordings"]
        self.assertTrue(any("mark lying still" in why for r in rows for why in r["reasons"]))
        events = self.call(f"/api/events?serial={serial}&from=2026-01-01")[1]
        self.assertIn(("record_mark", "lying still"), [(e["kind"], e["detail"]) for e in events])
        self.assertEqual(self.call("/api/record/mark", {"serial": "JCC-2026-0999", "note": ""}, "mark")[0], 404)

    def test_old_hours_are_pruned_unless_kept(self):
        from datetime import datetime
        from hub_record import Recorder
        root = Path(self.tmp.name) / "prune"
        rec = Recorder(root, 2)
        for name, keep in (("20261201_08", False), ("20261201_09", True), ("20261201_11", False)):
            folder = root / "JCC-2026-0060" / name
            folder.mkdir(parents=True)
            (folder / "uart.bin").write_bytes(b"x")
            if keep:
                (folder / "keep.txt").write_text("2026-12-01 09:10:00 fall_suspected\n")
        rec._prune(datetime(2026, 12, 1, 12, 30))
        left = sorted(p.name for p in (root / "JCC-2026-0060").iterdir())
        self.assertEqual(left, ["20261201_09", "20261201_11"])


class StarterProfile(unittest.TestCase):
    """A new module with no profile of its own gets a starter one, so it can connect and learn its room."""

    def test_default_then_newest_profile(self):
        import os
        from hub import Hub
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            hub = Hub.__new__(Hub)
            hub.profiles, hub.default_profile, hub.store = d, None, None
            self.assertIsNone(hub.profile_for("JCC-2026-0009"))
            (d / "JCC-2026-0001.hrp2").write_bytes(b"a")
            (d / "JCC-2026-0002.hrp2").write_bytes(b"b")
            os.utime(d / "JCC-2026-0001.hrp2", (1, 1))
            self.assertEqual(hub.profile_for("JCC-2026-0009").name, "JCC-2026-0002.hrp2")
            (d / "default.hrp2").write_bytes(b"c")
            self.assertEqual(hub.profile_for("JCC-2026-0009").name, "default.hrp2")
            self.assertEqual(hub.profile_for("JCC-2026-0001").name, "JCC-2026-0001.hrp2")  # its own wins


class Discovery(unittest.TestCase):
    """A module that lost its hub address asks the network; the hub answers with its module port."""

    def test_answers_a_module_and_ignores_other_datagrams(self):
        from hub_discovery import Responder
        logged = []
        responder = Responder(55011, bind="127.0.0.1", port=0, log=lambda text, **_: logged.append(text)).start()
        self.addCleanup(responder.close)
        module = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(module.close)
        module.settimeout(2)
        module.sendto(b"hello", ("127.0.0.1", responder.port))
        module.sendto(b"MRHUB? JCC-2026-0001\n", ("127.0.0.1", responder.port))
        data, sender = module.recvfrom(64)
        self.assertEqual(data, b"MRHUB 55011\n")
        self.assertEqual(sender[1], responder.port)
        module.settimeout(0.3)
        with self.assertRaises(socket.timeout):
            module.recvfrom(64)  # nothing for the stray datagram
        module.sendto(b"MRHUB? JCC-2026-0001\n", ("127.0.0.1", responder.port))
        module.settimeout(2)
        self.assertEqual(module.recvfrom(64)[0], b"MRHUB 55011\n")
        self.assertEqual(len(logged), 1)  # each module is logged once
        self.assertIn("JCC-2026-0001", logged[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
