"""Checks the HRS -> JCC module numbering change (server/serials.py): an existing hub database, profile
files and raw recordings move to the JCC names once, and old HRS serials in API calls mean the JCC module.

  python -B validation/verify_serials.py
"""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
import serials  # noqa: E402
from hub_api import canonical_body, canonical_query  # noqa: E402
from hub_store import Store  # noqa: E402


class SerialTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_names(self):
        self.assertEqual(serials.canonical("HRS-2026-0003"), "JCC-2026-0003")
        self.assertEqual(serials.canonical("HRS-A1B2C3"), "JCC-A1B2C3")
        self.assertEqual(serials.canonical("JCC-2026-0003"), "JCC-2026-0003")
        self.assertEqual(serials.canonical(None), None)
        self.assertTrue(serials.valid("JCC-2026-0003") and serials.valid("HRS-2026-0003"))
        self.assertFalse(serials.valid("XYZ-2026-0003") or serials.valid("JCC-2026-003"))
        self.assertEqual(canonical_query({"serial": ["HRS-2026-0003"], "x": ["1"]}),
                         {"serial": ["JCC-2026-0003"], "x": ["1"]})
        self.assertEqual(canonical_body({"serial": "HRS-2026-0001", "serials": ["HRS-2026-0002", "JCC-2026-0004"]}),
                         {"serial": "JCC-2026-0001", "serials": ["JCC-2026-0002", "JCC-2026-0004"]})

    def test_existing_database_moves_to_jcc_once(self):
        path = self.dir / "medicalradar.db"
        s = Store(path)
        s.device_seen("HRS-2026-0003", "D4D4DA8EF980", "192.168.0.7", None, None, None)
        s.install("HRS-2026-0003", "302", 1)
        s.measurements([{"serial": "HRS-2026-0003", "date": "2026-12-15", "time": f"10:00:{i:02d}", "presence": "재실",
                         "heart_bpm": 70.0, "respiration_per_min": 15.0, "fall": False} for i in range(10)])
        s.event("HRS-2026-0003", "fall_suspected", "")
        s.close()

        s = Store(path)                                      # the new hub opens the old database
        self.assertTrue(s.serials_backup.is_file())
        with s.lock:
            left = s.db.execute("SELECT COUNT(*) FROM measurements WHERE serial LIKE 'HRS-%'").fetchone()[0]
        self.assertEqual(left, 0)
        self.assertEqual([d["serial"] for d in s.devices()], ["JCC-2026-0003"])
        self.assertEqual(s.devices()[0]["room"], "302")      # the installation moved with it
        self.assertEqual(len(s.history("JCC-2026-0003", "2026-12-15", "2026-12-15 23:59:59", 100)), 10)
        kinds = [e["kind"] for e in s.events("JCC-2026-0003", "2026-01-01", "2027-01-01", None, 10)]
        self.assertIn("fall_suspected", kinds)
        self.assertIn("serial_renamed", kinds)
        s.close()
        backup = sqlite3.connect(next(self.dir.glob("medicalradar.hrs-backup-*.db")))
        self.assertEqual(backup.execute("SELECT serial FROM devices").fetchone()[0], "HRS-2026-0003")
        backup.close()

        s = Store(path)                                      # nothing left to move: no second backup
        self.assertFalse(hasattr(s, "serials_backup"))
        s.close()
        self.assertEqual(len(list(self.dir.glob("medicalradar.hrs-backup-*.db"))), 1)

    def test_profile_files_and_raw_hours_are_renamed(self):
        import hub as hubmod
        from hub_record import Recorder
        profiles, raw = self.dir / "profiles", self.dir / "raw"
        profiles.mkdir()
        (profiles / "HRS-2026-0003.hrp2").write_bytes(b"x")
        (profiles / "default.hrp2").write_bytes(b"d")
        (raw / "HRS-2026-0003" / "20261215_14").mkdir(parents=True)
        hubmod.Hub(profiles, store=None, recorder=Recorder(raw, 6))
        self.assertEqual(sorted(p.name for p in profiles.iterdir()), ["JCC-2026-0003.hrp2", "default.hrp2"])
        self.assertTrue((raw / "JCC-2026-0003" / "20261215_14").is_dir())
        self.assertFalse((raw / "HRS-2026-0003").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
