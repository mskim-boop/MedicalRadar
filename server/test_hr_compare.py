"""Coverage for the comparison data path and its loopback web application."""

import base64
import csv
import hashlib
import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import call, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

if __package__:
    from .hr_compare import HubClient, State, create_server, parse_hr
else:
    from hr_compare import HubClient, State, create_server, parse_hr


SERIAL = "HRS-2026-0042"
OTHER_SERIAL = "HRS-2026-00421"  # A prefix match would select the wrong module.
ADDRESS = "AA:BB:CC:DD:EE:01"
OTHER_ADDRESS = "AA:BB:CC:DD:EE:02"


class ComparisonFixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.out_dir = Path(directory.name)
        self.clock = time.monotonic()
        self.wall = datetime.now().replace(microsecond=0)
        self.state = State(self.out_dir)
        self.state.update_garmin_devices([
            {"address": ADDRESS, "name": "Garmin HRM 200"},
            {"address": OTHER_ADDRESS, "name": "Other heart monitor"},
        ])

    def row(self, serial, heart, offset=0, *, online=True, ts=True, label="201-1"):
        stamp = (self.wall + timedelta(seconds=offset)).strftime("%Y-%m-%d %H:%M:%S") if ts else None
        return {"serial": serial, "heart": heart, "ts": stamp, "label": label,
                "online": online, "presence": "재실"}

    def hub(self, *rows, offset=0):
        self.state.update_hub(list(rows), now=self.clock + offset)

    def garmin(self, value, offset=0, address=ADDRESS):
        self.state.update_garmin(value, now=self.clock + offset, address=address)

    def tick(self, offset=0):
        return self.state.tick(now=self.clock + offset, wall=self.wall + timedelta(seconds=offset))

    def select(self, heart=75):
        self.hub(self.row(SERIAL, heart), self.row(OTHER_SERIAL, 140, label="201-2"))
        self.state.select_serial(SERIAL)
        self.state.select_garmin(ADDRESS.lower())


class TestComparisonState(ComparisonFixture):
    def test_no_selection_does_not_read_first_online_and_selection_is_exact(self):
        rows = (self.row(OTHER_SERIAL, 140), self.row(SERIAL, 81))
        self.hub(*rows)
        self.assertIsNone(self.tick()["hrs"])
        self.assertEqual({r["serial"] for r in self.state.snapshot()["modules"]},
                         {SERIAL, OTHER_SERIAL})
        self.state.select_serial(SERIAL)
        self.hub(*rows)
        self.assertEqual(self.tick()["hrs"], 81)
        self.state.select_serial("")
        self.hub(*rows)
        self.assertIsNone(self.tick()["hrs"])

    def test_hub_offline_missing_and_unavailable_never_reuse_previous_reading(self):
        self.select()
        for sec, failure in enumerate(("offline", "missing", "unavailable"), 1):
            with self.subTest(failure=failure):
                self.hub(self.row(SERIAL, 75, sec), offset=sec)
                self.garmin(70, sec)
                self.assertEqual(self.tick(sec)["hrs"], 75)
                if failure == "unavailable":
                    self.state.hub_unavailable("허브 연결 실패")
                    self.assertEqual(self.state.snapshot()["modules"], [])
                else:
                    rows = [self.row(OTHER_SERIAL, 150, sec)]
                    if failure == "offline":
                        rows.append(self.row(SERIAL, 75, sec, online=False))
                    self.hub(*rows, offset=sec)
                point = self.tick(sec)
                self.assertIsNone(point["hrs"])
                self.assertIsNone(point["diff"])
                self.assertEqual(point["garmin"], 70)

    def test_duplicates_and_stale_readings_are_not_counted(self):
        self.select()
        row = self.row(SERIAL, 76, 1)
        self.hub(row, offset=1)
        self.garmin(71, 1)
        self.assertEqual(self.tick(1)["diff"], 5)
        self.assertEqual(self.state.snapshot()["stats"]["n"], 1)
        self.hub(row, offset=2)
        self.garmin(72, 2)
        self.tick(2)
        self.assertEqual(self.state.snapshot()["stats"]["n"], 1)
        self.hub(row, offset=7)
        self.assertIsNone(self.tick(7)["hrs"])
        self.assertIsNone(self.tick(8)["garmin"])
        self.assertEqual(self.state.snapshot()["stats"]["n"], 1)

    def test_switch_clears_old_comparison_and_address_mismatch_is_ignored(self):
        self.select()
        self.hub(self.row(SERIAL, 75), self.row(OTHER_SERIAL, 90))
        self.garmin(71, address=ADDRESS.lower())
        self.garmin(120, address=OTHER_ADDRESS)
        self.assertEqual(self.tick()["diff"], 4)
        self.assertEqual(self.state.snapshot()["stats"]["n"], 1)
        self.state.select_serial(OTHER_SERIAL)
        self.assertEqual(self.state.snapshot()["stats"]["n"], 0)
        self.assertEqual(self.state.snapshot()["history"], [])
        self.hub(self.row(SERIAL, 77, 1), self.row(OTHER_SERIAL, 90, 1), offset=1)
        self.garmin(72, 1)
        self.assertEqual(self.tick(1)["hrs"], 90)
        self.state.select_garmin(OTHER_ADDRESS)
        self.garmin(110, 2, address=ADDRESS)
        self.assertIsNone(self.tick(2)["garmin"])
        self.garmin(88, 3, address=OTHER_ADDRESS)
        self.state.garmin_unavailable("기존 장치 끊김", address=ADDRESS)
        self.assertEqual(self.tick(3)["garmin"], 88)
        self.state.garmin_unavailable("현재 장치 끊김", address=OTHER_ADDRESS)
        self.assertIsNone(self.tick(3)["garmin"])

    def test_numeric_and_timestamp_validation(self):
        self.select()
        values = (float("nan"), float("inf"), float("-inf"), 0, -1, True, "not BPM", 1e300, 10**400)
        for sec, value in enumerate(values, 1):
            with self.subTest(value=value):
                self.hub(self.row(SERIAL, value, sec), offset=sec)
                self.garmin(value, sec)
                point = self.tick(sec)
                for key in ("hrs", "garmin", "diff", "acc"):
                    self.assertIsNone(point[key])
                json.dumps(self.state.snapshot(), allow_nan=False)
        self.hub(self.row(SERIAL, 75, ts=False), offset=10)
        self.assertIsNone(self.tick(10)["hrs"])
        self.assertEqual(self.state.snapshot()["stats"]["n"], 0)

    def test_stats_use_only_valid_pairs(self):
        self.select()
        for sec, (hrs, garmin) in enumerate(((72, 70), (78, 80), (99, None)), 1):
            self.hub(self.row(SERIAL, hrs, sec), offset=sec)
            if garmin is None:
                self.state.garmin_unavailable("연결 끊김", address=ADDRESS)
            else:
                self.garmin(garmin, sec)
            self.tick(sec)
        stats = self.state.snapshot()["stats"]
        self.assertEqual(stats["n"], 2)
        self.assertEqual(stats["bias"], 0)
        self.assertEqual(stats["mae"], 2)
        self.assertEqual(stats["rmse"], 2)
        self.assertEqual(stats["good"], 100)
        self.assertAlmostEqual(stats["r"], 1)

    def test_visible_readings_outside_the_pair_window_are_not_compared(self):
        self.select()
        self.garmin(71)
        self.hub(self.row(SERIAL, 78, 3), offset=3)
        point = self.tick(3)
        self.assertEqual((point["hrs"], point["garmin"]), (78, 71))
        self.assertIsNone(point["diff"])
        self.assertEqual(self.state.snapshot()["stats"]["n"], 0)
        self.garmin(74, 3)
        self.assertEqual(self.tick(3)["diff"], 4)
        self.assertEqual(self.state.snapshot()["stats"]["n"], 1)

    def test_ble_heart_rate_measurement(self):
        self.assertEqual(parse_hr(b"\x00\x48"), 72)
        self.assertEqual(parse_hr(b"\x01\x01\x01"), 257)
        for payload in (b"", b"\x00", b"\x01", b"\x01\x70"):
            with self.subTest(payload=payload):
                self.assertIsNone(parse_hr(payload))


class TestComparisonHTTP(ComparisonFixture):
    def setUp(self):
        super().setUp()
        server = create_server(self.state, port=0)
        self.addCleanup(server.server_close)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        host, port = server.server_address
        self.assertEqual(host, "127.0.0.1")
        self.base = f"http://{host}:{port}"

    def request(self, path, data=None, *, action=None, content_type="application/json", origin=None):
        headers = {}
        if action:
            headers["X-HR-Compare"] = action
        if origin:
            headers["Origin"] = origin
        if data is not None:
            headers["Content-Type"] = content_type
            if not isinstance(data, bytes):
                data = json.dumps(data).encode("utf-8")
        request = Request(self.base + path, data, headers)
        try:
            with urlopen(request, timeout=3) as response:
                return response.status, response.headers, response.read()
        except HTTPError as response:
            with response:
                return response.code, response.headers, response.read()

    def test_home_state_and_explicit_device_selection(self):
        code, headers, page = self.request("/")
        self.assertEqual(code, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn(b"Garmin", page)
        self.hub(self.row(SERIAL, 75), self.row(OTHER_SERIAL, 88))
        code, headers, raw = self.request("/state")
        self.assertEqual(code, 200)
        self.assertIn("no-store", headers["Cache-Control"])
        before = json.loads(raw)
        self.assertFalse(before["serial"])
        self.assertEqual({r["serial"] for r in before["modules"]}, {SERIAL, OTHER_SERIAL})
        self.assertEqual(self.request("/select", {"serial": SERIAL})[0], 403)
        self.assertEqual(self.request("/state", origin="https://other.test")[0], 403)
        self.assertLess(self.request("/select", {"serial": SERIAL}, action="select")[0], 300)
        self.assertLess(self.request("/select", {"garmin_address": ADDRESS.lower()}, action="select")[0], 300)
        for invalid in ({"serial": SERIAL[:-1]}, {"garmin_address": "not a sensor"},
                        {"serial": SERIAL, "garmin_address": ADDRESS}, {"serial": [SERIAL]}, b"{"):
            with self.subTest(invalid=invalid):
                self.assertGreaterEqual(self.request("/select", invalid, action="select")[0], 400)
        _, _, raw = self.request("/state")
        after = json.loads(raw)
        self.assertEqual(after["serial"], SERIAL)
        self.assertEqual(after["garmin_address"], ADDRESS)
        self.assertLess(self.request("/select", {"garmin_address": ""}, action="select")[0], 300)
        after_clear = json.loads(self.request("/state")[2])
        self.assertEqual(after_clear["serial"], SERIAL)
        self.assertEqual(after_clear["garmin_address"], "")

    def test_save_and_reset(self):
        self.select()
        self.hub(self.row(SERIAL, 75, 1), offset=1)
        self.garmin(73, 1)
        self.tick(1)
        code, _, raw = self.request("/save", b"", action="save", content_type="text/plain")
        self.assertEqual(code, 200, raw)
        result = json.loads(raw)
        folder = Path(result["folder"])
        self.assertTrue(folder.is_relative_to(self.out_dir))
        self.assertEqual(result["rows"], 1)
        with (folder / "data.csv").open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        self.assertEqual(len(rows), 2)
        self.assertEqual(json.loads((folder / "summary.json").read_text(encoding="utf-8-sig"))["n"], 1)
        self.assertLess(self.request("/reset", b"", action="reset", content_type="text/plain")[0], 300)
        self.assertEqual(self.state.snapshot()["stats"]["n"], 0)

    def test_save_with_chart(self):
        self.select()
        self.hub(self.row(SERIAL, 75, 1), offset=1)
        self.garmin(73, 1)
        self.tick(1)
        chart = b"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNgYGBgAAAABQABpfZFQAAAAABJRU5ErkJggg=="
        code, _, raw = self.request("/save", b"data:image/png;base64," + chart,
                                    action="save", content_type="text/plain")
        self.assertEqual(code, 200, raw)
        folder = Path(json.loads(raw)["folder"])
        self.assertEqual((folder / "chart.png").read_bytes(), base64.b64decode(chart))


class TestHubClient(unittest.TestCase):
    def test_reads_live_json_from_local_hub(self):
        calls = []
        rows = [{"serial": SERIAL, "heart": 73, "online": True}]
        payload = json.dumps(rows).encode("utf-8")

        class HubFixtureHandler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                calls.append((self.path, self.headers.get("Authorization")))
                self.send_response(200 if self.path == "/api/live" else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        with ThreadingHTTPServer(("127.0.0.1", 0), HubFixtureHandler) as hub:
            worker = threading.Thread(target=hub.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
            worker.start()
            try:
                self.assertEqual(HubClient(f"http://127.0.0.1:{hub.server_port}/").read(), rows)
            finally:
                hub.shutdown()
                worker.join(2)
        self.assertEqual(calls, [("/api/live", None)])

    def test_bearer_is_sent_only_after_a_correct_certificate_pin(self):
        leaf = b"synthetic DER bytes for a mocked TLS socket"
        pin = hashlib.sha256(leaf).hexdigest()
        code = f"synthetic_test_token_only.{pin}"
        with self.assertRaises(ValueError):
            HubClient("http://hub.test:8770", code)
        with patch("http.client.HTTPSConnection") as https:
            connection = https.return_value
            connection.sock.getpeercert.return_value = b"different leaf"
            client = HubClient("https://hub.test:8770", code)
            with self.assertRaises(ValueError):
                client.read()
            connection.request.assert_not_called()
            connection.close.assert_called_once()
            connection.reset_mock()
            connection.sock.getpeercert.return_value = leaf
            connection.getresponse.return_value.status = 200
            connection.getresponse.return_value.read.return_value = b"[]"
            self.assertEqual(client.read(), [])
            request = call.request("GET", "/api/live", headers={"Accept": "application/json",
                                                                "Authorization": "Bearer synthetic_test_token_only"})
            self.assertEqual(connection.mock_calls[:3], [call.connect(), call.sock.getpeercert(binary_form=True), request])
            connection.request.assert_called_once()
            connection.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
