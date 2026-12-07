"""Multi-module hub check with simulated HRS Wi-Fi bridges (no hardware).

Each fake module speaks the bridge protocol: TLS-PSK, answers C:serialStatus,
streams recorded TI packets as R8BR channel 3 + CRC32. Needs the local
validation/samples captures and build/wifi/hrs-wifi-engine.exe.
"""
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
    def __init__(self, port, key, serial, frames, fps=50, fall=0):
        super().__init__(daemon=True)
        self.port, self.key, self.serial, self.frames, self.fps, self.fall = port, key, serial, frames, fps, fall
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
            buf = b""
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
                    if line == b"C:serialStatus":
                        reply = (f"serialStatus\r\nserial={self.serial} provisional=0 time=host fall={self.fall} "
                                 f"mac=000000{i:06X}\nDone\nmmwDemo:/>\n").encode()
                        tls.sendall(record(1, reply, seq))
                        seq += 1
                try:
                    tls.sendall(record(3, packet + struct.pack("<I", zlib.crc32(packet)), seq))
                except OSError:
                    break
                seq += 1
                time.sleep(1 / self.fps)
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
        (profiles / "HRS-2026-0002.hrp2").write_bytes(PROFILE.read_bytes())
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
        a = FakeModule(self.port, self.key, "HRS-2026-0001", self.occupied)
        b = FakeModule(self.port, self.key, "HRS-2026-0002", self.fall)
        a.start(), b.start()
        a.closed.wait(30), b.closed.wait(30)
        time.sleep(4)
        serials = {r["serial"] for r in self.store.rows}
        self.assertEqual(serials, {"HRS-2026-0001", "HRS-2026-0002"})
        self.assertEqual(self.hub.devices["HRS-2026-0002"].profile.name, "HRS-2026-0002.hrp2")
        self.assertEqual(self.hub.devices["HRS-2026-0001"].frames, len(self.occupied))
        self.assertEqual(self.hub.devices["HRS-2026-0002"].frames, len(self.fall))
        kinds = [(s, k) for s, k, _ in self.store.events]
        self.assertIn(("HRS-2026-0002", "fall_suspected"), kinds)
        self.assertNotIn(("HRS-2026-0001", "fall_suspected"), kinds)
        self.assertIn(("HRS-2026-0001", "disconnected"), kinds)
        occupied = [r for r in self.store.rows if r["serial"] == "HRS-2026-0001"]
        self.assertTrue(any(r["presence"] == "재실" for r in occupied))
        b_cmds = next(m for m in (a, b) if m.serial == "HRS-2026-0002").commands
        self.assertIn("C:SET_FALL 1", b_cmds)  # latch mirrored into that module only
        self.assertNotIn("C:SET_FALL 1", a.commands)
        # no frames, no rows: nothing after both modules stopped
        count = len(self.store.rows)
        time.sleep(2.5)
        self.assertEqual(len(self.store.rows), count)

    def test_duplicate_serial_rejected(self):
        a = FakeModule(self.port, self.key, "HRS-2026-0009", self.occupied[:100], fps=20)
        a.start()
        time.sleep(1)
        b = FakeModule(self.port, self.key, "HRS-2026-0009", self.occupied[:100], fps=20)
        b.start()
        b.closed.wait(15)
        a.closed.wait(15)
        self.assertEqual(self.hub.devices["HRS-2026-0009"].sessions, 1)


class StoreApiTest(unittest.TestCase):
    """Real SQLite store + JSON API, two modules, assignment and history."""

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
            return e.code, json.loads(e.read())

    def test_store_and_api(self):
        frames = packets(SAMPLES / "02_occupied" / "uart.bin")[:300]
        fall = packets(SAMPLES / "03_fall" / "uart.bin")
        a = FakeModule(self.port, self.key, "HRS-2026-0001", frames, fps=40)
        b = FakeModule(self.port, self.key, "HRS-2026-0002", fall, fps=40)
        a.start(), b.start()
        time.sleep(3)
        code, live = self.call("/api/live")
        self.assertEqual(code, 200)
        self.assertEqual({r["serial"] for r in live if r["online"]}, {"HRS-2026-0001", "HRS-2026-0002"})
        # assignment, then moving another module onto the same bed
        self.assertEqual(self.call("/api/assign", {"serial": "HRS-2026-0001", "room": "302", "bedNo": 1}, "assign")[0], 200)
        self.assertEqual(self.call("/api/assign", {"serial": "HRS-2026-0002", "room": "302", "bedNo": 1}, "assign")[0], 200)
        devices = {d["serial"]: d for d in self.call("/api/devices")[1]}
        self.assertEqual(devices["HRS-2026-0002"]["label"], "302-1")
        self.assertIsNone(devices["HRS-2026-0001"]["label"])
        # POST guards
        self.assertEqual(self.call("/api/assign", {"serial": "HRS-2026-0001", "room": "302", "bedNo": 2})[0], 403)
        self.assertEqual(self.call("/api/assign", {"serial": "bad", "room": "302", "bedNo": 2}, "assign")[0], 400)
        a.closed.wait(30), b.closed.wait(30)
        time.sleep(1.5)
        code, hist = self.call("/api/history?label=302-1")
        self.assertEqual(code, 200)
        self.assertEqual(hist["serial"], "HRS-2026-0002")
        self.assertGreater(len(hist["rows"]), 3)
        self.assertTrue(any(r["fall"] for r in hist["rows"]))
        events = self.call("/api/events?serial=HRS-2026-0002")[1]
        kinds = {e["kind"] for e in events}
        self.assertTrue({"connected", "fall_suspected", "assigned", "disconnected"} <= kinds, kinds)
        self.assertEqual(self.call("/api/history?label=999-9")[0], 404)
        code, minutes = self.call("/api/history?label=302-1&step=60")
        self.assertEqual(code, 200)
        self.assertLessEqual(len(minutes["rows"]), 2)   # a few seconds of data -> 1-2 minute buckets
        self.assertTrue(any(r["fall"] for r in minutes["rows"]))
        self.assertTrue(all(r["ts"].endswith(":00") for r in minutes["rows"]))
        self.assertEqual(self.call("/api/history?label=302-1&step=5")[0], 400)
        live = {r["serial"]: r for r in self.call("/api/live")[1]}
        self.assertFalse(live["HRS-2026-0001"]["online"])   # stopped modules show offline, no stale values
        self.assertIsNone(live["HRS-2026-0001"]["heart"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
