"""SQLite store for the MedicalRadar hub (one file, WAL, local time stamps).

Tables: devices (serial -> room/bed assignment, last seen, HRP2), measurements
(1 Hz summary rows), events (connect, disconnect, fall, ack, assignment) and
calibrations (each HRP2 a module was seen with).

  python -B server/hub_store.py import-csv [--db DB] [CSV ...]   # old hrs_<serial>_<date>.csv files
"""
import argparse
import csv
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

DEFAULT_DB = Path(r"C:\Users\JCOMS_Lab2\MedicalRadar_backups\medicalradar.db")
SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    serial TEXT PRIMARY KEY, mac TEXT, room TEXT, bed_no INTEGER, last_ip TEXT,
    profile_path TEXT, profile_sha TEXT, first_seen TEXT, last_seen TEXT,
    UNIQUE (room, bed_no));
CREATE TABLE IF NOT EXISTS measurements (
    serial TEXT NOT NULL, ts TEXT NOT NULL, presence TEXT NOT NULL,
    heart REAL, breath REAL, fall INTEGER NOT NULL,
    PRIMARY KEY (serial, ts)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, serial TEXT NOT NULL, ts TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT);
CREATE INDEX IF NOT EXISTS events_serial_ts ON events (serial, ts);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
CREATE TABLE IF NOT EXISTS calibrations (
    serial TEXT NOT NULL, profile_sha TEXT NOT NULL, profile_path TEXT, first_seen TEXT,
    PRIMARY KEY (serial, profile_sha));
"""


def stamp(when=None):
    return (when or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")


class Store:
    def __init__(self, path=DEFAULT_DB):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)

    def close(self):
        with self.lock:
            self.db.close()

    def _write(self, sql, rows=None, many=False):
        with self.lock:
            if many:
                self.db.execute("BEGIN")
                self.db.executemany(sql, rows)
                self.db.execute("COMMIT")
            else:
                self.db.execute(sql, rows or ())

    def _read(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    # ---- hub callbacks ----
    def measurements(self, rows):
        self._write("INSERT OR REPLACE INTO measurements VALUES (?,?,?,?,?,?)",
                    [(r["serial"], f"{r['date']} {r['time']}", r["presence"], r["heart_bpm"],
                      r["respiration_per_min"], int(r["fall"])) for r in rows], many=True)

    def event(self, serial, kind, detail=""):
        self._write("INSERT INTO events (serial, ts, kind, detail) VALUES (?,?,?,?)", (serial, stamp(), kind, detail))

    def device_seen(self, serial, mac, ip, profile_path, profile_sha):
        now = stamp()
        with self.lock:
            self.db.execute("BEGIN")
            self.db.execute(
                "INSERT INTO devices (serial, mac, last_ip, profile_path, profile_sha, first_seen, last_seen) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(serial) DO UPDATE SET mac=excluded.mac, last_ip=excluded.last_ip, "
                "profile_path=excluded.profile_path, profile_sha=excluded.profile_sha, last_seen=excluded.last_seen",
                (serial, mac, ip, profile_path, profile_sha, now, now))
            self.db.execute("INSERT OR IGNORE INTO calibrations VALUES (?,?,?,?)",
                            (serial, profile_sha, profile_path, now))
            self.db.execute("COMMIT")

    def touch(self, serials):
        now = stamp()
        self._write("UPDATE devices SET last_seen=? WHERE serial=?", [(now, s) for s in serials], many=True)

    # ---- assignment ----
    def assign(self, serial, room, bed_no):
        """Put a module on room-bed (moving whatever module was there off it), or unassign with room=None."""
        with self.lock:
            self.db.execute("BEGIN")
            try:
                if self.db.execute("SELECT 1 FROM devices WHERE serial=?", (serial,)).fetchone() is None:
                    self.db.execute("INSERT INTO devices (serial, first_seen) VALUES (?,?)", (serial, stamp()))
                if room is not None:
                    self.db.execute("UPDATE devices SET room=NULL, bed_no=NULL WHERE room=? AND bed_no=? AND serial<>?",
                                    (room, bed_no, serial))
                self.db.execute("UPDATE devices SET room=?, bed_no=? WHERE serial=?", (room, bed_no, serial))
                self.db.execute("INSERT INTO events (serial, ts, kind, detail) VALUES (?,?,?,?)",
                                (serial, stamp(), "assigned", f"{room}-{bed_no}" if room is not None else "none"))
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    # ---- queries ----
    def devices(self):
        return self._read("SELECT * FROM devices ORDER BY room IS NULL, room, bed_no, serial")

    def history(self, serial, start, end, limit, step=1):
        """1 Hz rows, or per-minute rows (step=60): mean heart/breath, any fall, 재실 > 공실 > 판정중."""
        if step == 60:
            return self._read(
                "SELECT substr(ts,1,16)||':00' AS ts, "
                "CASE WHEN SUM(presence='재실')>0 THEN '재실' WHEN SUM(presence='공실')>0 THEN '공실' "
                "ELSE '판정중' END AS presence, ROUND(AVG(heart),1) AS heart, ROUND(AVG(breath),1) AS breath, "
                "MAX(fall) AS fall FROM measurements WHERE serial=? AND ts>=? AND ts<=? "
                "GROUP BY substr(ts,1,16) ORDER BY 1 LIMIT ?", (serial, start, end, limit))
        return self._read("SELECT ts, presence, heart, breath, fall FROM measurements "
                          "WHERE serial=? AND ts>=? AND ts<=? ORDER BY ts LIMIT ?", (serial, start, end, limit))

    def events(self, serial, start, end, kind, limit):
        sql, args = "SELECT serial, ts, kind, detail FROM events WHERE ts>=? AND ts<=?", [start, end]
        if serial:
            sql, args = sql + " AND serial=?", args + [serial]
        if kind:
            sql, args = sql + " AND kind=?", args + [kind]
        return self._read(sql + " ORDER BY ts DESC, id DESC LIMIT ?", args + [limit])

    # ---- migration ----
    def import_csv(self, path):
        """Old 1 Hz CSV (날짜,시간,시리얼,재실,심박,호흡,낙상) -> measurements. Returns rows imported."""
        with open(path, encoding="utf-8-sig", newline="") as f:
            rows = []
            for r in csv.DictReader(f):
                num = lambda v: None if v in ("", "-") else float(v)  # noqa: E731
                rows.append({"serial": r["시리얼"], "date": r["날짜"], "time": r["시간"], "presence": r["재실"],
                             "heart_bpm": num(r["심박"]), "respiration_per_min": num(r["호흡"]),
                             "fall": r["낙상"] == "낙상의심"})
        if rows:
            self.measurements(rows)
        return len(rows)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(required=True)
    imp = sub.add_parser("import-csv")
    imp.add_argument("--db", type=Path, default=DEFAULT_DB)
    imp.add_argument("csv", nargs="*", type=Path)
    args = p.parse_args(argv)
    files = args.csv or sorted(DEFAULT_DB.parent.glob("hrs_HRS-*_*.csv"))
    store = Store(args.db)
    for path in files:
        print(f"{path.name}: {store.import_csv(path)} rows")
    store.close()


if __name__ == "__main__":
    main()
