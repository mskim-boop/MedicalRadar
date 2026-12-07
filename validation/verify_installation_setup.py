"""Offline verification of GUI learning, raw integrity and bounded slot writes."""
import csv
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from server import installation_setup as setup
from server.hrs_link import Link

BANDICAM = ROOT / "validation/samples/bandicam_20261204"
RECORD = BANDICAM / "record/20261204153047_179360"
REFERENCE = ROOT / "releases/medicalradar-com3-refactor-9/bandicam-20261204.hrp2"


def ti_frames(blob):
    offset = 0
    while offset < len(blob):
        size, = struct.unpack_from("<I", blob, offset+12)
        yield blob[offset:offset+size]
        offset += size


def write_capture(output, frames):
    setup.atomic_json(output/"metadata.json", setup.metadata("COM3", setup.DEFAULT))
    with (output/"uart.bin").open("xb") as raw, (output/"frame_times.csv").open("x", newline="", encoding="utf-8") as times:
        writer = csv.writer(times)
        writer.writerow(("frame", "elapsed_s", "received_utc"))
        for i, frame in enumerate(frames):
            raw.write(frame)
            writer.writerow((struct.unpack_from("<I", frame, 20)[0], i/10., setup.utc()))


class InstallationTests(unittest.TestCase):
    def test_completed_bandicam_uses_identical_hrp2_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp)/"archived.hrp2"
            setup.build_profile(RECORD, target)
            self.assertEqual(target.read_bytes(), REFERENCE.read_bytes())

    def test_gui_learns_from_complete_empty_sample_and_rejects_partial(self):
        frames = list(ti_frames((BANDICAM/"01_empty/uart.bin").read_bytes()))
        with tempfile.TemporaryDirectory() as temp:
            partial, complete = Path(temp)/"partial", Path(temp)/"full"
            partial.mkdir()
            complete.mkdir()
            write_capture(partial, frames[:179])
            write_capture(complete, frames[:180])
            with self.assertRaisesRegex(ValueError, "학습 완료"):
                setup.learn_background(partial)
            self.assertFalse((partial/"background_initial").exists())
            setup.learn_background(complete)
            for name in ("fall_background.json", "reflection_background.npz", "occupancy_calibration.npz",
                         "point_height_baseline.json"):
                self.assertTrue((complete/"background_initial"/name).is_file(), name)
            image = complete/"learned.hrp2"
            setup.build_profile(complete, image)
            self.assertNotEqual(image.read_bytes(), REFERENCE.read_bytes())
            self.assertEqual(setup.logical_identity(image.read_bytes())["hrp_crc"], "c109c8b2")

    def test_geometry_and_raw_record_guards(self):
        _, pose, zone = setup.geometry(setup.DEFAULT)
        self.assertEqual((pose["pitch"], zone.margin), (-90., .8))
        for key, value in (("height", 1001), ("right", -.4), ("front", 1.), ("margin", .01), ("bed_height", 2.)):
            with self.assertRaises(ValueError):
                setup.geometry({**setup.DEFAULT, key: value})
        frame = next(ti_frames((BANDICAM/"01_empty/uart.bin").read_bytes()))
        raw = frame + struct.pack("<I", zlib.crc32(frame))
        self.assertEqual(setup.unwrap_raw(raw)[1], frame)
        with self.assertRaisesRegex(ValueError, "CRC32"):
            setup.unwrap_raw(raw[:-1] + bytes([raw[-1] ^ 1]))

        class SimPort:
            def __init__(self, *a, **kw):
                self.traffic = bytearray(b"R8BR" + struct.pack("<BHI", 3, len(raw), 1) + raw)

            def open(self):
                pass

            @property
            def in_waiting(self):
                return len(self.traffic)

            def read(self, n):
                data = bytes(self.traffic[:min(n, 1021)])
                del self.traffic[:len(data)]
                return data

        with patch("server.hrs_link.serial.Serial", SimPort):
            link = Link("SIM")
            link.pump(.01)
            self.assertEqual(link.channel_bytes[3], len(raw)+11)
            self.assertEqual(link.raw.popleft(), raw)
            self.assertFalse(link.data)

    def test_invalid_gui_learning_cannot_attempt_to_write(self):
        class SimLink:
            def close(self):
                pass

        with tempfile.TemporaryDirectory() as temp, patch.object(setup, "Link", return_value=SimLink()), \
                patch.object(setup, "install_status"), patch.object(setup, "capture", return_value={}), \
                patch.object(setup, "learn_background", side_effect=ValueError("사람이 감지되었습니다")), \
                patch.object(setup, "backup_slot") as backup, patch.object(setup, "write_slot") as write:
            root = Path(temp)
            with self.assertRaisesRegex(ValueError, "사람이 감지"):
                setup.learn_and_apply("COM3", setup.DEFAULT, root, lambda _: None)
            backup.assert_not_called()
            write.assert_not_called()
            self.assertEqual(json.loads(next(root.glob("*/application.json")).read_text(encoding="utf-8"))["state"], "failed")

    def test_rom_ops_are_restricted_to_one_slot_and_backups_are_immutable(self):
        image = REFERENCE.read_bytes()
        slot = image.ljust(setup.SLOT_SIZE, b"\xff")
        installed = {"configured": True, **setup.logical_identity(image)}
        calls = []

        def esptool(args, timeout):
            calls.append(args)
            self.assertIn("--no-stub", args)
            self.assertIn("COM3", args)
            self.assertIn("0x3d0000", args)
            self.assertNotIn("0x10000", args)
            if "read-flash" in args:
                self.assertIn("4MB", args)
                self.assertEqual(timeout, setup.READ_TIMEOUT)
                self.assertIn("0x30000", args)
                Path(args[-1]).write_bytes(slot)
            else:
                self.assertEqual(timeout, setup.WRITE_TIMEOUT)
            return "Hash of data verified"

        with tempfile.TemporaryDirectory() as temp, patch.object(setup, "esptool_run", esptool):
            root = Path(temp)
            first = setup.backup_slot("COM3", root, installed, lambda _: None)
            second = setup.backup_slot("COM3", root, installed, lambda _: None)
            self.assertNotEqual(first, second)
            self.assertEqual(first.read_bytes(), slot)
            self.assertEqual(second.read_bytes(), slot)
            setup.write_slot("COM3", second, lambda _: None)
            with self.assertRaises(ValueError):
                setup.write_slot("COM6", second, lambda _: None)
            self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
