"""Exercise HRS_GUI2 monitoring and provisioning without accessing serial hardware."""
import contextlib
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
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
                                  "scene_latency_ms": 12.345, "vitals_queue_depth": 12},
                                 {"frame": 0, "presence": None, "fall": False,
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

    def test_ready_status_diagnostics_and_jsonl(self):
        sim, session, stdout, stderr = self.session(
            b"boot noise" + packet(1, b"vendor Error -1\nDone\nbare prompt") +
            packet(0, b"DATA_OVERFLOW") + packet(0, b"PRODUCT_AUTOSTART_FAILED") +
            profile_reply("READY") + packet(2, bm1(0xFFFFFFFF)))
        session.start()
        sim.data.extend(packet(0, b"VENDOR_RUN_RESET"))
        session.poll()
        self.assertEqual(sim.writes, [b"C:profileStatus\n"])
        self.assertEqual(json.loads(stdout.getvalue()), {
            "frame": 4294967295, "heart_bpm": 73.1, "respiration_per_min": 15.1,
            "presence": True, "fall": False,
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
        self.assertEqual(sim.writes, [b"C:profileStatus\n"])
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("calibration is provisioned offline as HRP2", stderr.getvalue())

    def test_requested_status_can_stop_a_stream(self):
        sim, session, stdout, stderr = self.session(profile_reply("READY"))
        session.start()
        sim.data.extend(profile_reply("PROFILE_INVALID"))
        with self.assertRaisesRegex(monitor.ProfileNotReady, "state=PROFILE_INVALID"):
            session.handle_command("status")
        self.assertEqual(sim.writes, [b"C:profileStatus\n", b"C:profileStatus\n"])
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
