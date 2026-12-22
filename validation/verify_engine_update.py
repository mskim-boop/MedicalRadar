"""Engine updates over the network (server/hub_engine.py), without hardware.

Signed engine packages from a fake GitHub, the self-test, the live switch of every module's engine
process with fake modules streaming recorded frames, the automatic roll-back when the new engine
stops, and the API the dashboard uses. Needs build/wifi/hrs-wifi-engine.exe and validation/samples.
"""
import hashlib
import io
import json
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ROOT / "validation"))
import hub as hubmod  # noqa: E402
import hub_engine  # noqa: E402
from hub_api import Api, serve  # noqa: E402
from verify_hub import PROFILE, SAMPLES, FakeModule, Store, packets, sign_build  # noqa: E402


def package(version, exe=None, kind="jcc-engine", extra=None, sha=None, note="시험 엔진"):
    exe = hubmod.ENGINE.read_bytes() if exe is None else exe
    meta = {"kind": kind, "version": version, "sha256": sha or hashlib.sha256(exe).hexdigest(), "note": note}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(hub_engine.EXE, exe)
        z.writestr(hub_engine.META, json.dumps(meta))
        if extra:
            z.writestr(extra, b"x")
    return buf.getvalue()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class PackageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = hub_engine.EngineStore(Path(self.tmp.name) / "engine", hubmod.ENGINE)

    def tearDown(self):
        self.tmp.cleanup()

    def test_signed_package_is_kept(self):
        data = package("v1")
        self.assertEqual(self.store.save(data, sign_build(data)), "v1")
        self.assertTrue(self.store.has("v1"))
        self.assertEqual(self.store.packages()[0]["version"], "v1")
        self.assertEqual(self.store.path(), hubmod.ENGINE)          # kept, not applied
        self.assertEqual(self.store.save(data, sign_build(data)), "v1")   # again: nothing changes

    def test_refuses_what_is_not_a_signed_engine(self):
        good = package("v2")
        cases = [(good, "", "not signed"), (good, sign_build(package("other")), "not signed"),
                 (package("v3", kind="dashboard"), None, "not a JcomsCare engine"),
                 (package("v4", sha="0" * 64), None, "does not match"),
                 (package("v5", exe=b"not an exe"), None, "does not match"),
                 (package("v6", extra="evil.dll"), None, "exactly"),
                 (b"not a zip", None, "not a zip")]
        for data, signature, why in cases:
            with self.assertRaises(ValueError, msg=why) as caught:
                self.store.save(data, sign_build(data) if signature is None else signature)
            self.assertIn(why, str(caught.exception))
        self.assertEqual(self.store.packages(), [])


class FeedTest(unittest.TestCase):
    """Engine packages the hub takes from the MedicalRadar GitHub releases (a fake GitHub here)."""

    def setUp(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.tmp = tempfile.TemporaryDirectory()
        self.releases, self.files, self.downloads = [], {}, []
        test = self

        class Fake(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                if self.path.startswith("/repos/o/r/releases?"):
                    body = json.dumps(test.releases).encode()
                elif self.path in test.files:
                    test.downloads.append(self.path)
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
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.store = hub_engine.EngineStore(Path(self.tmp.name) / "engine", hubmod.ENGINE)
        self.feed = hub_engine.GithubEngineFeed(self.store, "o/r", api=self.base)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def release(self, version, data=None, signature=None, tag=None):
        data = package(version) if data is None else data
        name = f"engine-{version}.zip"
        self.files[f"/d/{version}/{name}"] = data
        self.files[f"/d/{version}/{name}.sig"] = (sign_build(data) if signature is None else signature).encode()
        return {"id": len(self.releases) + 1, "tag_name": tag or f"engine-{version}", "body": f"엔진 {version}",
                "published_at": f"2026-12-21T0{len(self.releases)}:00:00Z", "draft": False, "prerelease": False,
                "assets": [{"name": name, "size": len(data), "browser_download_url": f"{self.base}/d/{version}/{name}",
                            "digest": "sha256:" + hashlib.sha256(data).hexdigest()},
                           {"name": name + ".sig", "size": 400, "browser_download_url": f"{self.base}/d/{version}/{name}.sig"}]}

    def test_newest_engine_release_is_downloaded_once(self):
        dashboard = {"id": 99, "tag_name": "hub-jcc-1", "draft": False, "prerelease": False,
                     "assets": [{"name": "kit.zip", "browser_download_url": f"{self.base}/x"}]}
        self.releases = [dashboard, self.release("bed03"), self.release("old1")]
        self.assertEqual(self.feed.check(), "bed03")
        self.assertTrue(self.store.has("bed03"))
        self.assertFalse(self.store.has("old1"))       # only the newest
        count = len(self.downloads)
        self.assertEqual(self.feed.check(), "bed03")
        self.assertEqual(len(self.downloads), count)    # not downloaded again
        self.assertEqual(self.store.packages()[0]["note"], "시험 엔진")      # engine.json's note comes first

    def test_forged_release_is_refused(self):
        self.releases = [self.release("evil", signature=sign_build(b"something else"))]
        with self.assertRaises(ValueError):
            self.feed.check()
        self.assertFalse(self.store.has("evil"))


class SwitchTest(unittest.TestCase):
    """A running hub switches its modules' engines, tests first, and rolls back when the new one stops."""

    @classmethod
    def setUpClass(cls):
        if not SAMPLES.is_dir() or not hubmod.ENGINE.is_file():
            raise unittest.SkipTest("samples or engine missing")
        cls.frames = packets(SAMPLES / "02_occupied" / "uart.bin")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "profiles").mkdir()
        self.key = secrets.token_bytes(32)
        self.hub = hubmod.Hub(root / "profiles", PROFILE, store=Store())
        self.store = hub_engine.EngineStore(root / "engine", hubmod.ENGINE)
        self.hub.engines = self.store
        # a recorded hour the self-test replays (the hub's raw recorder layout)
        hour = root / "raw" / "JCC-2026-0101" / "20261221_10"
        hour.mkdir(parents=True)
        (hour / "uart.bin").write_bytes(b"".join(self.frames) * 2)
        shutil.copy(PROFILE, hour / "profile-test.hrp2")
        self.logs = []
        self.updater = hub_engine.EngineUpdater(self.hub, self.store, log=self.logs.append, raw_root=root / "raw")
        self.port = free_port()
        threading.Thread(target=self.hub.listen, args=("127.0.0.1", self.port, self.key), daemon=True).start()
        time.sleep(.3)
        self.modules = [FakeModule(self.port, self.key, f"JCC-2026-01{i:02d}", self.frames * 3, fps=20,
                                   mac=f"00000000AA{i:02X}") for i in (1, 2)]
        for m in self.modules:
            m.start()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not all(d.frames > 20 for d in self.hub.devices.values()) \
                or len(self.hub.devices) < 2:
            time.sleep(.2)
            if time.monotonic() > deadline:
                break
        self.assertEqual(len(self.hub.devices), 2)

    def tearDown(self):
        self.updater.stop()
        for dev in list(self.hub.devices.values()):
            dev.close()
            dev.engine.wait(5)
        self.tmp.cleanup()

    def pids(self):
        return {s: d.engine.pid for s, d in self.hub.devices.items()}

    def add(self, version, exe=None):
        data = package(version, exe=exe)
        return self.store.save(data, sign_build(data))

    def test_apply_switches_every_module_and_frames_keep_flowing(self):
        self.add("bed03")
        before = self.pids()
        for d in self.hub.devices.values():
            d.fall_code = 0
        self.assertTrue(self.updater.apply("bed03"))
        after = self.pids()
        self.assertTrue(all(after[s] != before[s] for s in before), (before, after))
        self.assertEqual(self.store.state()["active"], "bed03")
        self.assertEqual(self.store.path(), self.store.exe("bed03"))
        lines = {s: d.presence for s, d in self.hub.devices.items()}
        frames = {s: d.frames for s, d in self.hub.devices.items()}
        time.sleep(3)
        for s, d in self.hub.devices.items():
            self.assertGreater(d.frames, frames[s])
            self.assertIsNone(d.engine.poll())
        history = self.store.state()["history"][-1]
        self.assertEqual((history["to"], history["result"]), ("bed03", "applied"))
        self.assertIn("self-test", history["detail"])
        self.assertIn(lines, [lines])

    def test_engine_that_fails_the_self_test_is_not_applied(self):
        broken = Path(r"C:\Windows\System32\where.exe").read_bytes()   # an exe that is no engine
        self.add("broken", exe=broken)
        before = self.pids()
        self.assertFalse(self.updater.apply("broken"))
        self.assertEqual(self.pids(), before)
        state = self.store.state()
        self.assertEqual((state["active"], state["failed"]), (None, ["broken"]))
        self.assertEqual(self.updater.status["state"], "failed")

    def test_new_engine_that_stops_is_rolled_back(self):
        self.add("bed03")
        self.assertTrue(self.updater.apply("bed03"))
        victim = next(iter(self.hub.devices.values()))
        victim.engine.kill()
        victim.engine.wait(5)
        self.updater.watchdog()
        state = self.store.state()
        self.assertEqual((state["active"], state["failed"]), (None, ["bed03"]))
        self.assertTrue(all(d.engine.poll() is None for d in self.hub.devices.values()))
        self.assertEqual(self.store.path(), hubmod.ENGINE)
        self.assertEqual(state["history"][-1]["result"], "rolled back")

    def test_engine_that_stops_later_is_restarted(self):
        victim = next(iter(self.hub.devices.values()))
        victim.engine.kill()
        victim.engine.wait(5)
        self.updater.watchdog()
        self.assertIsNone(victim.engine.poll())
        self.assertEqual(self.store.state()["active"], None)

    def test_auto_takes_the_feed_s_newest_engine(self):
        self.add("bed03")

        class Feed:
            def check(self):
                return "bed03"
        self.updater.feed = Feed()
        self.updater.set_auto(True)
        self.updater.interval = 3600
        self.updater.start()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and self.store.state()["active"] != "bed03":
            time.sleep(.2)
        self.assertEqual(self.store.state()["active"], "bed03")
        self.assertEqual(self.store.state()["history"][-1]["why"], "auto")

    def test_fall_level_reaches_every_engine_and_is_kept(self):
        path = Path(self.tmp.name) / "fall-level.json"
        self.hub.load_fall_level(path)
        self.assertEqual(self.hub.fall_level, 1)
        for bad in (0, 5, "2", True, None):
            with self.assertRaises(ValueError):
                self.hub.set_fall_level(bad)
        self.assertEqual(self.hub.set_fall_level(3), {"level": 3})
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and any(d.engine_level != 3 for d in self.hub.devices.values()):
            time.sleep(.1)
        self.assertEqual({d.engine_level for d in self.hub.devices.values()}, {3})
        # a restarted engine (engine update, watchdog) gets the level again
        dev = next(iter(self.hub.devices.values()))
        dev.engine_level = 0
        dev.restart_engine(hubmod.ENGINE)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and dev.engine_level != 3:
            time.sleep(.1)
        self.assertEqual(dev.engine_level, 3)
        frames = dev.frames
        time.sleep(2)
        self.assertGreater(dev.frames, frames)
        other = hubmod.Hub(Path(self.tmp.name) / "profiles", PROFILE, store=Store())
        other.load_fall_level(path)
        self.assertEqual(other.fall_level, 3)
        self.hub.set_fall_level(1)
        self.assertEqual(json.loads(path.read_text())["level"], 1)

    def test_dashboard_api(self):
        self.add("bed03")
        store = Store()
        store.path = Path(self.tmp.name) / "hub.db"
        api = Api(self.hub, store)
        api.engine = self.updater
        port = free_port()
        server = serve(api, port)
        try:
            def call(path, body=None):
                url = f"http://127.0.0.1:{port}{path}"
                req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode())
                if body is not None:
                    req.add_header("Content-Type", "application/json")
                    req.add_header("X-MedicalRadar-Action", path.rsplit("/", 1)[-1])
                try:
                    with urllib.request.urlopen(req, timeout=60) as r:
                        return r.status, json.loads(r.read())
                except urllib.error.HTTPError as e:
                    with e:
                        return e.code, json.loads(e.read())
            code, info = call("/api/engine")
            self.assertEqual((code, info["active"], info["auto"], info["packages"][0]["version"]),
                             (200, None, False, "bed03"))
            self.assertEqual(call("/api/engine/settings", {"auto": True})[1]["auto"], True)
            self.assertEqual(call("/api/engine/settings", {"auto": "yes"})[0], 400)
            self.assertEqual(call("/api/engine/apply", {"version": "nope"})[0], 404)
            self.assertEqual(call("/api/engine/apply", {"version": "bed03"}), (200, {"ok": True, "state": "testing"}))
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline and call("/api/engine")[1]["status"]["state"] != "watching":
                time.sleep(.3)
            self.assertEqual(call("/api/engine")[1]["active"], "bed03")
            self.assertEqual(call("/api/engine")[1]["status"]["state"], "watching")
            self.assertEqual(call("/api/engine/rollback", {})[0], 200)
            self.assertEqual(call("/api/fall-level"), (200, {"level": 1}))
            self.assertEqual(call("/api/fall-level", {"level": 2}), (200, {"level": 2}))
            self.assertEqual(call("/api/fall-level", {"level": 9})[0], 400)
            self.assertEqual(call("/api/fall-level"), (200, {"level": 2}))
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and call("/api/engine")[1]["active"] is not None:
                time.sleep(.3)
            info = call("/api/engine")[1]
            self.assertEqual((info["active"], info["failed"]), (None, []))   # a manual roll-back blames nothing
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
