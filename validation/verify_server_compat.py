"""Exercise HRS_GUI2 monitoring and provisioning without accessing serial hardware."""
import contextlib
import http.client
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "server")]

import hrs_link
import server_empty_monitor as monitor
from server import dashboard, provision_profile


def packet(channel, payload):
    return b"R8BR" + struct.pack("<BHI", channel, len(payload), 0) + payload


def profile_reply(state, radar="RUN"):
    return packet(1, f"profileStatus\r\nHRS_GUI2 state={state} radar={radar} frames=4\n"
                     "Done\nmmwDemo:/>\n".encode("ascii"))


def bm1(frame):
    return record(f"BM1,{frame},731,151,1,0")


def record(text):
    body = text.encode("ascii")
    return body + f"*{zlib.crc32(body):08x}\n".encode("ascii")



def without_time_sync(writes):
    """Wire v7 monitors send one SET_TIME after the first status; older firmware ignores it."""
    synced = [w for w in writes if w.startswith(b"C:SET_TIME ")]
    assert len(synced) <= 1 and all(w[11:-1].isdigit() for w in synced), synced
    return [w for w in writes if not w.startswith(b"C:SET_TIME ")]

class SimulatedSerial:
    """Only in-memory bytes, with short reads to split the R8BR envelopes."""
    def __init__(self, data=b""):
        self.data = bytearray(data)
        self.writes = []
        self.opened = False

    @property
    def in_waiting(self):
        return len(self.data)

    def read(self, size):
        size = min(size, 7)
        result = bytes(self.data[:size])
        del self.data[:size]
        return result

    def write(self, data):
        self.writes.append(data)

    def open(self):
        self.opened = True

    def close(self):
        self.opened = False


class MonitorCases(unittest.TestCase):
    def session(self, data, **kwargs):
        sim = SimulatedSerial(data)
        with patch.object(hrs_link.serial, "Serial", return_value=sim):
            link = hrs_link.Link("SIMULATED", exclusive=True)
        self.addCleanup(link.close)
        self.now = 0.0
        stdout, stderr = io.StringIO(), io.StringIO()
        return sim, monitor.Monitor(link, stdout, stderr, clock=lambda: self.now, **kwargs), stdout, stderr

    def test_split_progress_precedes_vitals_and_jsonl_joins_by_capture(self):
        sim, session, stdout, stderr = self.session(profile_reply("READY"), scene_events=True)
        session.start()
        sim.data.extend(packet(2, record("BP2,4294967295,1,1,12345,12")))
        sim.data.extend(packet(2, record("BP2,0,-1,0,25900,13")))
        session.poll()
        self.assertEqual(stdout.getvalue(), "")
        scene = [json.loads(line.removeprefix("SCENE_JSON ")) for line in stderr.getvalue().splitlines()
                 if line.startswith("SCENE_JSON ")]
        self.assertEqual(scene, [{"frame": 4294967295, "presence": True, "fall": True,
                                  "fall_state": None, "fall_clear_reason": None,
                                  "scene_latency_ms": 12.345, "vitals_queue_depth": 12},
                                 {"frame": 0, "presence": None, "fall": False,
                                  "fall_state": None, "fall_clear_reason": None,
                                  "scene_latency_ms": 25.9, "vitals_queue_depth": 13}])
        sim.data.extend(packet(2, record("BV2,0,721,151,192000,0")))
        session.poll()
        self.assertEqual(stdout.getvalue(), "")
        sim.data.extend(packet(2, record("BV2,4294967295,733,162,604500,0")))
        session.poll()
        rows = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], {**scene[0], "heart_bpm": 73.3, "respiration_per_min": 16.2,
                                   "vitals_latency_ms": 604.5, "vitals_status": "ok"})
        self.assertEqual(rows[1], {**scene[1], "heart_bpm": 72.1, "respiration_per_min": 15.1,
                                   "vitals_latency_ms": 192.0, "vitals_status": "ok"})

    def test_missing_or_dropped_vitals_do_not_hide_scene(self):
        sim, session, stdout, stderr = self.session(profile_reply("READY"), scene_events=True)
        session.start()
        sim.data.extend(packet(2, record("BP2,21,1,0,23000,20")))
        session.poll()
        self.now = 4.0
        sim.data.extend(packet(2, record("BP2,22,1,1,23500,20")))
        sim.data.extend(packet(2, record("BV2,22,-1,-1,24000,1")))
        sim.data.extend(packet(0, b"RADAR_VITALS_QUEUE_FULL"))
        session.poll()
        self.assertEqual(stdout.getvalue(), "")
        self.now = 5.1
        session.poll()
        result = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual([(r["frame"], r["vitals_status"], r["fall"]) for r in result],
                         [(21, "missing", False), (22, "dropped", True)])
        self.assertIn("Missing BV2 measurement for capture frame 21", stderr.getvalue())
        self.assertIn("RADAR_VITALS_QUEUE_FULL", stderr.getvalue())
        self.assertNotIn("No valid", stderr.getvalue())

    def test_v3_jsonl_preserves_latch_through_unknown_and_joins_clear_reason(self):
        sim, session, stdout, stderr = self.session(profile_reply("READY"), scene_events=True)
        session.start()
        for frame, (presence, event, state, reason) in enumerate([
                (0, 1, 1, 0), (-1, 0, 1, 0), (0, 0, 1, 0), (0, 0, 0, 2), (0, 0, 0, 2)], 101):
            sim.data.extend(packet(2, record(f"BP2,{frame},{presence},{event},12345,1,{state},{reason}")))
            sim.data.extend(packet(2, record(f"BV2,{frame},-1,-1,20000,0")))
        session.poll()
        rows = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual([r["fall_state"] for r in rows], [1, 1, 1, 0, 0])
        self.assertEqual([r["fall"] for r in rows], [True, False, False, False, False])
        self.assertEqual([r["fall_clear_reason"] for r in rows], [None]*3 + ["floor_quiet"]*2)
        self.assertEqual(sum(l.startswith("SCENE_JSON ") for l in stderr.getvalue().splitlines()), 5)

    def test_v4_floor_diagnostics_are_immediate_and_in_joined_jsonl(self):
        sim, session, stdout, stderr = self.session(profile_reply("READY"), scene_events=True)
        session.start()
        sim.data.extend(packet(2, record("BP2,106,0,0,22345,1,1,0,7318,6")))
        session.poll()
        self.assertFalse(stdout.getvalue())
        scene = json.loads(next(l.removeprefix("SCENE_JSON ") for l in stderr.getvalue().splitlines()
                                if l.startswith("SCENE_JSON ")))
        self.assertEqual((scene["floor_raw_db"], scene["floor_spread_5s_db"]), (73.18, .06))
        sim.data.extend(packet(2, record("BV2,106,-1,-1,25000,0")))
        session.poll()
        row = json.loads(stdout.getvalue())
        self.assertEqual((row["floor_raw_db"], row["floor_spread_5s_db"]), (73.18, .06))

    def test_v5_departure_clear_and_evidence_reach_dashboard_and_jsonl(self):
        sim, session, stdout, stderr = self.session(profile_reply("READY"), scene_events=True)
        session.start()
        sim.data.extend(packet(2, record("BP2,170,0,0,26750,1,0,3,7169,2,3834,2264,73,2,0,0")))
        sim.data.extend(packet(2, record("BV2,170,-1,-1,29000,0")))
        session.poll()
        scene = json.loads(next(l.removeprefix("SCENE_JSON ") for l in stderr.getvalue().splitlines()
                                if l.startswith("SCENE_JSON ")))
        joined = json.loads(stdout.getvalue())
        for row in (scene, joined):
            self.assertEqual((row["fall_state"], row["fall_clear_reason"], row["floor_shape_bp"]),
                             (0, "floor_departure", 3834))
            self.assertFalse(row["floor_standing"])
        display = dashboard.FallDisplay()
        display.accept({"frame": 169, "at": 1., "fall_state": 1, "fall": False})
        self.assertIn("기립 후 바닥 공실 확인", display.accept({**scene, "at": 2.})["log"])

    def test_manual_ack_uses_one_fixed_serial_command_and_reads_device_reply(self):
        sim, session, stdout, stderr = self.session(profile_reply("READY"), scene_events=True)
        session.start()
        sim.data.extend(packet(1, b"FALL_ACK\r\nCLEARED\nDone\nmmwDemo:/>\n"))
        session.handle_command("FALL_ACK")
        self.assertEqual(without_time_sync(sim.writes), [b"C:profileStatus\n", b"C:FALL_ACK\n"])
        ack = json.loads(stderr.getvalue().splitlines()[-1].removeprefix("FALL_ACK_JSON "))
        self.assertEqual(ack, {"ok": True, "result": "CLEARED"})
        sim.data.extend(packet(2, record("BP2,170,0,0,26750,1,0,4,7169,2,3834,2264,73,2,0,0")))
        sim.data.extend(packet(2, record("BV2,170,-1,-1,29000,0")))
        session.poll()
        self.assertEqual(json.loads(stdout.getvalue())["fall_clear_reason"], "manual")

    def test_failed_manual_ack_does_not_report_a_clear(self):
        sim, session, stdout, stderr = self.session(profile_reply("READY"), scene_events=True)
        session.start()
        sim.data.extend(packet(1, b"FALL_ACK\r\nSTORE_FAILED\nError -1\nmmwDemo:/>\n"))
        session.handle_command("FALL_ACK")
        ack = json.loads(stderr.getvalue().splitlines()[-1].removeprefix("FALL_ACK_JSON "))
        self.assertFalse(ack["ok"])
        self.assertIn("STORE_FAILED", ack["result"])
        self.assertEqual(stdout.getvalue(), "")

    def test_ready_status_diagnostics_and_jsonl(self):
        sim, session, stdout, stderr = self.session(
            b"boot noise" + packet(1, b"vendor Error -1\nDone\nbare prompt") +
            packet(0, b"DATA_OVERFLOW") + packet(0, b"PRODUCT_AUTOSTART_FAILED") +
            profile_reply("READY") + packet(2, bm1(0xFFFFFFFF)))
        session.start()
        sim.data.extend(packet(0, b"VENDOR_RUN_RESET"))
        session.poll()
        self.assertEqual(without_time_sync(sim.writes), [b"C:profileStatus\n"])
        self.assertEqual(json.loads(stdout.getvalue()), {
            "frame": 4294967295, "heart_bpm": 73.1, "respiration_per_min": 15.1,
            "presence": True, "fall": False,
            "fall_state": None, "fall_clear_reason": None,
        })
        self.assertEqual(stderr.getvalue().splitlines(), [
            "Firmware note DATA_OVERFLOW", "Firmware note PRODUCT_AUTOSTART_FAILED",
            "HRS_GUI2 state=READY radar=RUN frames=4", "Firmware note VENDOR_RUN_RESET",
        ])

    def test_non_ready_exits_without_jsonl(self):
        for state in ("NEEDS_PROFILE", "PROFILE_INVALID", "READYISH", "PROCESSOR_RESOURCE_ERROR"):
            with self.subTest(state=state):
                sim = SimulatedSerial(profile_reply(state) + packet(2, bm1(4)))
                out, err = io.StringIO(), io.StringIO()
                with patch.object(hrs_link.serial, "Serial", return_value=sim):
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        self.assertEqual(monitor.main(["--port", "SIMULATED"]), 1)
                self.assertEqual(out.getvalue(), "")
                self.assertIn(f"HRS_GUI2 state={state}", err.getvalue())
                self.assertIn("Provision the site HRP2", err.getvalue())
                self.assertFalse(sim.opened)

    def test_old_empty_command_only_explains_offline_provisioning(self):
        sim, session, stdout, stderr = self.session(profile_reply("READY"))
        session.start()
        session.handle_command("empty " + "a" * 32)
        session.handle_command("empty")
        self.assertEqual(without_time_sync(sim.writes), [b"C:profileStatus\n"])
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("calibration is provisioned offline as HRP2", stderr.getvalue())

    def test_requested_status_can_stop_a_stream(self):
        sim, session, stdout, stderr = self.session(profile_reply("READY"))
        session.start()
        sim.data.extend(profile_reply("PROFILE_INVALID"))
        with self.assertRaisesRegex(monitor.ProfileNotReady, "state=PROFILE_INVALID"):
            session.handle_command("status")
        self.assertEqual(without_time_sync(sim.writes), [b"C:profileStatus\n", b"C:profileStatus\n"])
        self.assertIn("state=PROFILE_INVALID", stderr.getvalue())
        self.assertEqual(stdout.getvalue(), "")

    def test_watchdog_at_five_seconds_and_recovery(self):
        sim, session, stdout, stderr = self.session(profile_reply("READY", "WAIT"))
        session.start()
        self.now = 5.0
        session.poll()
        self.assertNotIn("No valid BM1", stderr.getvalue())
        self.now = 5.01
        sim.data.extend(packet(2, b"BM1,1,731,151,1,0*00000000\n"))
        session.poll()
        self.now = 6.0
        session.poll()
        self.assertEqual(stderr.getvalue().count("No valid BM1"), 1)
        self.assertIn("Invalid measurement", stderr.getvalue())
        self.assertEqual(stdout.getvalue(), "")
        sim.data.extend(packet(2, bm1(2)))
        session.poll()
        self.assertEqual(json.loads(stdout.getvalue())["frame"], 2)
        self.now = 11.01
        session.poll()
        self.assertEqual(stderr.getvalue().count("No valid BM1"), 2)


class ProvisionCases(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.table = self.dir / "partitions.csv"
        self.output = self.dir / "a profile.hrp2"
        self.record = Path(os.environ.get("MEDICALRADAR_SAMPLES", ROOT / "validation" / "samples")) / "empty_forward"
        self.argv = ["--port", "COM3", "--partition-table", str(self.table), str(self.record), str(self.output)]

    def test_address_from_csv_and_dry_run_does_not_execute(self):
        self.table.write_text("# test a different offset\nspiffs, data, spiffs, 0x360000, 192K\n", encoding="ascii")
        out, err = io.StringIO(), io.StringIO()
        with patch.object(provision_profile.subprocess, "run") as runner:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(provision_profile.main(self.argv + ["--dry-run"]), 0)
                runner.assert_not_called()
                runner.return_value.returncode = 7
                # We exercise the non-dry-run branch using a mocked flasher only.
                self.assertEqual(provision_profile.main(self.argv), 7)
                args = runner.call_args.args[0]
        self.assertEqual(args[-4:], ["COM3", "write-flash", "0x360000", str(self.output.resolve())])
        self.assertIn("--no-stub", args)
        self.assertEqual(runner.call_args.kwargs["timeout"], 120)
        self.assertIn("0x360000", out.getvalue())
        self.assertIn("a profile.hrp2", out.getvalue())
        self.assertEqual(self.output.read_bytes()[:4], b"HRP2")

    def test_too_large_for_csv_slot(self):
        self.table.write_text("spiffs,data,spiffs,0x360000,64K\n", encoding="ascii")
        out, err = io.StringIO(), io.StringIO()
        with patch.object(provision_profile.subprocess, "run") as runner:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(provision_profile.main(self.argv + ["--dry-run"]), 1)
            runner.assert_not_called()
        self.assertIn("exceeding the 65536-byte SPIFFS slot", err.getvalue())
        self.assertFalse(self.output.exists())
        self.assertEqual(out.getvalue(), "")


class DashboardCases(unittest.TestCase):
    def test_manual_http_ack_requires_a_fresh_active_latch_and_same_local_origin(self):
        class Proc:
            stdin = io.StringIO()

            def poll(self):
                return None

        proc = Proc()
        with dashboard.ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler) as server:
            server.monitor_proc, server.monitor_lock = proc, threading.Lock()
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            host = f"127.0.0.1:{server.server_port}"

            def post(origin, action="fall-ack"):
                with contextlib.closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)) as conn:
                    conn.request("POST", "/fall-ack", headers={"Host": host, "Origin": origin,
                                 "X-MedicalRadar-Action": action})
                    return conn.getresponse().status

            try:
                with patch.object(dashboard, "last_status", {"line": {"fields": {"wire": "6"}, "at": time.time()}}):
                    with patch.object(dashboard, "last_fall", {"state": 1}):
                        self.assertEqual(post("https://elsewhere.invalid"), 403)
                        self.assertEqual(post(f"http://{host}", "wrong"), 403)
                        self.assertEqual(proc.stdin.getvalue(), "")
                        self.assertEqual(post(f"http://{host}"), 202)
                        self.assertEqual(proc.stdin.getvalue(), "FALL_ACK\n")
                    with patch.object(dashboard, "last_fall", {"state": 0}):
                        self.assertEqual(post(f"http://{host}"), 409)
                        self.assertEqual(proc.stdin.getvalue(), "FALL_ACK\n")
            finally:
                server.shutdown()
                serving.join(2)

    def test_latched_dashboard_transitions_ignore_unknown_and_duplicate_events(self):
        display = dashboard.FallDisplay()
        normal = {"frame": 21, "at": 1., "fall_state": 0, "fall": False}
        self.assertNotIn("log", display.accept(normal))
        start = display.accept({"frame": 22, "at": 1.1, "fall_state": 1, "fall": True})
        self.assertTrue(start["observed_start"])
        self.assertTrue(start["log"].startswith("낙상의심 ("))
        self.assertIsNone(display.accept({"frame": 23, "at": 1.2, "fall_state": 1, "fall": True}))
        self.assertIsNone(display.accept({"frame": 24, "at": 1.3, "presence": None, "fall_state": None}))
        self.assertEqual(display.previous, start)
        end = display.accept({"frame": 25, "at": 1.4, "fall_state": 0, "fall_clear_reason": "presence"})
        self.assertTrue(end["log"].startswith("정상 · "))
        self.assertIn("재실 확인", end["log"])
        self.assertIsNone(display.accept({**normal, "frame": 26}))
        attached = dashboard.FallDisplay().accept({"frame": 25, "at": 1.7, "fall_state": 1, "fall": False})
        self.assertFalse(attached["observed_start"])
        self.assertIn("낙상의심", attached["log"])

    def test_scene_event_not_folded_into_joined_row_feed(self):
        class Child:
            stderr = io.StringIO('SCENE_JSON {"frame":21,"presence":true,"fall":false,'
                                 '"vitals_queue_depth":5}\n')
            stdout = io.StringIO('{"frame":21,"heart_bpm":73.1,"vitals_latency_ms":460.2}\n')

            def wait(self):
                return 0

        with patch.object(dashboard, "broadcast") as dispatch:
            proc = Child()
            dashboard.pump_stderr(proc)
            dashboard.pump_stdout(proc)
        msgs = [(kind, row) for kind, row in (c.args for c in dispatch.call_args_list)
                if kind != "log"]
        self.assertEqual([kind for kind, _ in msgs], ["scene", "row"])
        self.assertEqual(msgs[0][1]["vitals_queue_depth"], 5)
        self.assertEqual(msgs[1][1]["vitals_latency_ms"], 460.2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
