"""Checks hub_retention: days older than --keep-days keep only per-second heart/breath (packed per
minute) and the events; raw hours (fall hours too) go. No engine or samples needed.

  python -B validation/verify_retention.py
"""
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
import hub_retention as ret  # noqa: E402
from hub_store import Store  # noqa: E402

NOW = datetime(2026, 12, 20, 13, 30, 5)


def rows(serial, day, start, seconds, heart=70.0, breath=15.0, gaps=()):
    t0 = datetime.strptime(f"{day} {start}", "%Y-%m-%d %H:%M:%S")
    out = []
    for i in range(seconds):
        t = t0 + timedelta(seconds=i)
        empty = i in gaps
        out.append({"serial": serial, "date": f"{t:%Y-%m-%d}", "time": f"{t:%H:%M:%S}",
                    "presence": "공실" if empty else "재실", "heart_bpm": None if empty else round(heart + i % 7 * .1, 1),
                    "respiration_per_min": None if empty else breath, "fall": i == 5})
    return out


class RetentionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "t.db")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_pack_round_trip(self):
        values = [(None, None), (72.3, None), (None, 14.9), (0.0, 0.1)] + [(60.0 + i / 10, 12.5) for i in range(56)]
        self.assertEqual(ret.unpack(ret.pack(values)), values)

    def test_old_days_keep_per_second_vitals_and_events(self):
        s = self.store
        old = rows("HRS-2026-0003", "2026-12-12", "23:59:30", 90, gaps=(10, 11))   # crosses midnight into 12-13
        new = rows("HRS-2026-0003", "2026-12-13", "00:01:00", 30)
        s.measurements(old + new)
        s.event("HRS-2026-0003", "fall_suspected", "")
        before = s.history("HRS-2026-0003", "2026-12-12", "2026-12-13 23:59:59", 1000)
        per_minute = s.history("HRS-2026-0003", "2026-12-12", "2026-12-13 23:59:59", 1000, step=60)

        packed, removed = ret.run_once(s, None, 7, now=NOW, log=lambda _: None)   # cut-off 2026-12-13 00:00
        self.assertEqual((packed, removed), (30, 0))
        with s.lock:
            left = s.db.execute("SELECT COUNT(*), MIN(ts) FROM measurements").fetchone()
            minutes = s.db.execute("SELECT COUNT(*) FROM vitals_packed").fetchone()[0]
        self.assertEqual(tuple(left), (90, "2026-12-13 00:00:00"))
        self.assertEqual(minutes, 1)

        after = s.history("HRS-2026-0003", "2026-12-12", "2026-12-13 23:59:59", 1000)
        old_after = [r for r in after if r["ts"] < "2026-12-13"]
        old_before = [r for r in before if r["ts"] < "2026-12-13" and r["heart"] is not None]
        self.assertEqual([(r["ts"], r["heart"], r["breath"]) for r in old_after],
                         [(r["ts"], r["heart"], r["breath"]) for r in old_before])          # seconds without values go
        self.assertTrue(all(r["presence"] == "재실" and r["fall"] == 0 and r["packed"] for r in old_after))
        self.assertEqual(after[len(old_after):], [r for r in before if r["ts"] >= "2026-12-13"])   # newer rows as they were
        minute = s.history("HRS-2026-0003", "2026-12-12", "2026-12-13 23:59:59", 1000, step=60)
        self.assertEqual((minute[0]["ts"], minute[0]["heart"], minute[0]["breath"]),
                         (per_minute[0]["ts"], per_minute[0]["heart"], per_minute[0]["breath"]))
        self.assertEqual(minute[1:], per_minute[1:])
        self.assertEqual(len(s.events("HRS-2026-0003", "2026-01-01", "2027-01-01", None, 10)), 1)
        self.assertEqual(s.history("HRS-2026-0003", "2026-12-12", "2026-12-13 23:59:59", 3), after[:3])   # limit

        # a late row for an already packed minute is merged into it next time
        s.measurements(rows("HRS-2026-0003", "2026-12-12", "23:59:40", 1, heart=99.0))
        ret.run_once(s, None, 7, now=NOW, log=lambda _: None)
        again = s.history("HRS-2026-0003", "2026-12-12 23:59:00", "2026-12-12 23:59:59", 100)
        self.assertEqual(next(r["heart"] for r in again if r["ts"] == "2026-12-12 23:59:40"), 99.0)
        self.assertEqual(len(again), len(old_after) + 1)

    def test_bed_history_across_a_module_swap(self):
        s = self.store
        s.install("HRS-2026-0031", "401", 2)
        s.install("HRS-2026-0032", "401", 2)
        bed = s.bed_id("401", 2)
        with s.lock:
            s.db.execute("UPDATE installations SET installed_at='2026-12-01 09:00:00', "
                         "removed_at='2026-12-01 10:00:20' WHERE serial='HRS-2026-0031'")
            s.db.execute("UPDATE installations SET installed_at='2026-12-01 10:00:20' WHERE serial='HRS-2026-0032'")
        s.measurements(rows("HRS-2026-0031", "2026-12-01", "10:00:00", 30))
        s.measurements(rows("HRS-2026-0032", "2026-12-01", "10:00:20", 30, heart=80.0))
        before = s.bed_history(bed, "2026-12-01", "2026-12-01 23:59:59", 1000)
        ret.run_once(s, None, 7, now=NOW, log=lambda _: None)
        after = s.bed_history(bed, "2026-12-01", "2026-12-01 23:59:59", 1000)
        self.assertEqual(len(after), 50)                     # 20 s of 0031, then 30 s of 0032
        self.assertEqual([(r["ts"], r["serial"], r["heart"]) for r in after],
                         [(r["ts"], r["serial"], r["heart"]) for r in before if r["heart"] is not None])

    def test_raw_hours_older_than_the_cut_off_go_even_when_kept(self):
        raw = Path(self.tmp.name) / "raw" / "HRS-2026-0003"
        for name in ("20261212_23", "20261213_00", "20261220_13"):
            (raw / name).mkdir(parents=True)
            (raw / name / "keep.txt").write_text("fall_suspected\n", encoding="utf-8")
        self.assertEqual(ret.run_once(self.store, raw.parent, 7, now=NOW, log=lambda _: None), (0, 1))
        self.assertEqual(sorted(p.name for p in raw.iterdir()), ["20261213_00", "20261220_13"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
