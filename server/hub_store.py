"""SQLite store for the MedicalRadar hub (one file, WAL, local time stamps).

Tables
  devices        one row per module (serial, MAC, last IP, HRP2 in use, first/last seen)
  beds           room / bed number (floor, ward, active, note)
  installations  which module sat on which bed from when to when, with the
                 installation values (height, tilt, distance, mount, position,
                 installer, note) and the empty-room profile (HRP2) used there
  profiles       HRP2 empty-room profiles by SHA-256 (the file itself)
  measurements   1 Hz rows per module (the last --keep-days days, hub_retention.py)
  vitals_packed  older days: per module and minute, the 60 per-second heart/breath values
  events         connect, disconnect, fall, ack, installation, update ...

Measurements stay keyed by module serial; bed history is the measurements of
the modules installed on that bed during their installation periods, so a
module swap keeps the bed's history continuous.

A database of the first layout (devices.room / bed_no, calibrations) is
migrated on open after a backup copy next to it.

  python -B server/hub_store.py import-csv [--db DB] [CSV ...]   # old hrs_<serial>_<date>.csv files
"""
import argparse
import csv
import hashlib
import json
import sqlite3
import struct
import threading
from datetime import datetime
from pathlib import Path

DEFAULT_DB = Path(r"C:\Users\JCOMS_Lab2\MedicalRadar_backups\medicalradar.db")
VERSION = 2
SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    serial TEXT PRIMARY KEY, mac TEXT, last_ip TEXT, profile_path TEXT, profile_sha TEXT,
    first_seen TEXT, last_seen TEXT);
CREATE TABLE IF NOT EXISTS beds (
    id INTEGER PRIMARY KEY, room TEXT NOT NULL, bed_no INTEGER NOT NULL, floor INTEGER, ward TEXT,
    active INTEGER NOT NULL DEFAULT 1, note TEXT, created TEXT NOT NULL,
    UNIQUE (room, bed_no));
CREATE TABLE IF NOT EXISTS installations (
    id INTEGER PRIMARY KEY, serial TEXT NOT NULL, bed_id INTEGER NOT NULL REFERENCES beds (id),
    installed_at TEXT NOT NULL, removed_at TEXT,
    height_cm REAL, tilt_deg REAL, distance_cm REAL, mount TEXT, position TEXT,
    profile_sha TEXT, installer TEXT, note TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS installations_serial_now ON installations (serial) WHERE removed_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS installations_bed_now ON installations (bed_id) WHERE removed_at IS NULL;
CREATE INDEX IF NOT EXISTS installations_bed ON installations (bed_id, installed_at);
CREATE TABLE IF NOT EXISTS profiles (
    sha TEXT PRIMARY KEY, data BLOB NOT NULL, serial TEXT, source_path TEXT, first_seen TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS measurements (
    serial TEXT NOT NULL, ts TEXT NOT NULL, presence TEXT NOT NULL,
    heart REAL, breath REAL, fall INTEGER NOT NULL,
    PRIMARY KEY (serial, ts)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS vitals_packed (
    serial TEXT NOT NULL, minute TEXT NOT NULL, data BLOB NOT NULL,
    PRIMARY KEY (serial, minute)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, serial TEXT NOT NULL, ts TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT);
CREATE INDEX IF NOT EXISTS events_serial_ts ON events (serial, ts);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
CREATE TABLE IF NOT EXISTS module_hub (
    serial TEXT PRIMARY KEY, address TEXT NOT NULL, state TEXT NOT NULL, detail TEXT,
    updated_at TEXT NOT NULL, applied_at TEXT);
CREATE TABLE IF NOT EXISTS module_wifi (
    serial TEXT PRIMARY KEY, nets_id TEXT NOT NULL, networks TEXT NOT NULL,
    state TEXT NOT NULL, detail TEXT, updated_at TEXT NOT NULL, applied_at TEXT);
"""
# installation values: API name -> column
FIELDS = {"heightCm": "height_cm", "tiltDeg": "tilt_deg", "distanceCm": "distance_cm", "mount": "mount",
          "position": "position", "installer": "installer", "note": "note"}
MOUNTS = ("wall", "ceiling", "stand", "other")
# measurements of the modules installed on a bed, within their installation periods
BED_ROWS = ("FROM measurements m JOIN installations i ON m.serial = i.serial AND m.ts >= i.installed_at "
            "AND (i.removed_at IS NULL OR m.ts < i.removed_at) WHERE i.bed_id = ? AND m.ts >= ? AND m.ts <= ?")


def stamp(when=None):
    return (when or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")


def hrp2_sha(data):
    """SHA-256 of an HRP2 profile (44-byte header + payload, 4-byte aligned)."""
    if len(data) < 44 or data[:4] != b"HRP2":
        raise ValueError("not an HRP2 profile")
    n = (44 + struct.unpack_from("<I", data, 4)[0] + 3) & ~3
    if n > len(data) + 3:
        raise ValueError("HRP2 profile is truncated")
    return hashlib.sha256(data[:n]).hexdigest()


class Store:
    def __init__(self, path=DEFAULT_DB):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        old = {r["name"] for r in self.db.execute("PRAGMA table_info(devices)")}
        if "room" in old:
            self._migrate_v1()
        self.db.executescript(SCHEMA)
        self.db.execute(f"PRAGMA user_version={VERSION}")
        self._migrate_serials()

    def close(self):
        with self.lock:
            self.db.close()

    # ---- migration from the first layout ----
    def _migrate_v1(self):
        backup = self.path.with_name(f"{self.path.stem}.v1-backup-{datetime.now():%Y%m%d-%H%M%S}{self.path.suffix}")
        target = sqlite3.connect(backup)
        try:
            self.db.backup(target)
        finally:
            target.close()          # a with-block only commits; the file would stay open
        db = self.db
        # new tables first: executescript() would commit an open transaction
        db.executescript(SCHEMA.replace("CREATE TABLE IF NOT EXISTS devices", "CREATE TABLE IF NOT EXISTS devices_v2"))
        db.execute("DELETE FROM devices_v2")   # left empty by an earlier failed attempt, if any
        db.execute("BEGIN")
        try:
            now = stamp()
            for d in db.execute("SELECT * FROM devices").fetchall():
                db.execute("INSERT INTO devices_v2 VALUES (?,?,?,?,?,?,?)",
                           (d["serial"], d["mac"], d["last_ip"], d["profile_path"], d["profile_sha"],
                            d["first_seen"], d["last_seen"]))
                if d["room"] is None:
                    continue
                bed = self._bed_id(d["room"], d["bed_no"], now)
                since = db.execute("SELECT MAX(ts) FROM events WHERE serial=? AND kind='assigned' AND detail=?",
                                   (d["serial"], f"{d['room']}-{d['bed_no']}")).fetchone()[0]
                db.execute("INSERT INTO installations (serial, bed_id, installed_at, profile_sha, note) "
                           "VALUES (?,?,?,?,?)", (d["serial"], bed, since or d["first_seen"] or now, d["profile_sha"],
                                                  "migrated from the first database layout"))
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='calibrations'").fetchone():
                for c in db.execute("SELECT * FROM calibrations").fetchall():
                    path = Path(c["profile_path"] or "")
                    if path.is_file():
                        data = path.read_bytes()
                        if hrp2_sha(data) == c["profile_sha"]:
                            db.execute("INSERT OR IGNORE INTO profiles VALUES (?,?,?,?,?)",
                                       (c["profile_sha"], data, c["serial"], str(path), c["first_seen"] or now))
                db.execute("DROP TABLE calibrations")
            db.execute("DROP TABLE devices")
            db.execute("ALTER TABLE devices_v2 RENAME TO devices")
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
        self.migrated_backup = backup

    # ---- HRS-... serials -> JCC-... (serials.py), once ----
    SERIAL_COLUMNS = ("devices", "installations", "profiles", "measurements", "vitals_packed", "events",
                      "module_hub", "module_wifi")

    def _migrate_serials(self):
        db = self.db
        if not any(db.execute(f"SELECT 1 FROM {t} WHERE serial >= 'HRS-' AND serial < 'HRS.' LIMIT 1").fetchone()
                   for t in self.SERIAL_COLUMNS):
            return
        backup = self.path.with_name(f"{self.path.stem}.hrs-backup-{datetime.now():%Y%m%d-%H%M%S}{self.path.suffix}")
        target = sqlite3.connect(backup)
        try:
            db.backup(target)
        finally:
            target.close()
        db.execute("BEGIN")
        try:
            for table in self.SERIAL_COLUMNS:
                db.execute(f"UPDATE OR IGNORE {table} SET serial = 'JCC-' || substr(serial, 5) "
                           "WHERE serial >= 'HRS-' AND serial < 'HRS.'")
            db.execute("INSERT INTO events (serial, ts, kind, detail) SELECT serial, ?, 'serial_renamed', "
                       "'HRS-' || substr(serial, 5) || ' -> ' || serial FROM devices WHERE serial LIKE 'JCC-%'",
                       (stamp(),))
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
        self.serials_backup = backup

    # ---- helpers (call with the lock held) ----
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

    def _bed_id(self, room, bed_no, now):
        self.db.execute("INSERT OR IGNORE INTO beds (room, bed_no, created) VALUES (?,?,?)", (room, bed_no, now))
        return self.db.execute("SELECT id FROM beds WHERE room=? AND bed_no=?", (room, bed_no)).fetchone()[0]

    def _end(self, where, args, now):
        """Close active installations matching where; returns them."""
        ended = self.db.execute(f"SELECT i.id, i.serial, b.room, b.bed_no FROM installations i JOIN beds b ON b.id=i.bed_id "
                                f"WHERE i.removed_at IS NULL AND {where}", args).fetchall()
        for row in ended:
            self.db.execute("UPDATE installations SET removed_at=? WHERE id=?", (now, row["id"]))
            self.db.execute("INSERT INTO events (serial, ts, kind, detail) VALUES (?,?,?,?)",
                            (row["serial"], now, "uninstalled", f"{row['room']}-{row['bed_no']}"))
        return ended

    def _insert_profile(self, data, serial, source, now):
        sha = hrp2_sha(data)
        self.db.execute("INSERT OR IGNORE INTO profiles VALUES (?,?,?,?,?)", (sha, data, serial, source, now))
        return sha

    # ---- hub callbacks ----
    def measurements(self, rows):
        self._write("INSERT OR REPLACE INTO measurements VALUES (?,?,?,?,?,?)",
                    [(r["serial"], f"{r['date']} {r['time']}", r["presence"], r["heart_bpm"],
                      r["respiration_per_min"], int(r["fall"])) for r in rows], many=True)

    def event(self, serial, kind, detail=""):
        self._write("INSERT INTO events (serial, ts, kind, detail) VALUES (?,?,?,?)", (serial, stamp(), kind, detail))

    # ---- Wi-Fi networks per module (hub_wifi.py) ----
    def wifi_get(self, serial):
        rows = self._read("SELECT * FROM module_wifi WHERE serial=?", (serial,))
        if not rows:
            return None
        r = rows[0]
        return {"serial": r["serial"], "id": r["nets_id"], "networks": json.loads(r["networks"]),
                "state": r["state"], "detail": r["detail"], "updatedAt": r["updated_at"],
                "appliedAt": r["applied_at"]}

    def wifi_set(self, serial, nets_id, networks):
        """Wanted list (passwords included: None keeps the module's own) -> pending."""
        self._write("INSERT OR REPLACE INTO module_wifi VALUES (?,?,?,?,?,?,?)",
                    (serial, nets_id, json.dumps(networks, ensure_ascii=False), "pending", None, stamp(), None))

    def wifi_mark(self, serial, nets_id, state, detail):
        """Outcome of a list; ignored if the list was edited meanwhile."""
        self._write("UPDATE module_wifi SET state=?, detail=?, applied_at=CASE WHEN ?='applied' THEN ? "
                    "ELSE applied_at END WHERE serial=? AND nets_id=?",
                    (state, detail, state, stamp(), serial, nets_id))

    # ---- hub address per module (hub_wifi.py) ----
    def hub_get(self, serial):
        rows = self._read("SELECT * FROM module_hub WHERE serial=?", (serial,))
        if not rows:
            return None
        r = rows[0]
        return {"serial": r["serial"], "address": r["address"], "state": r["state"], "detail": r["detail"],
                "updatedAt": r["updated_at"], "appliedAt": r["applied_at"]}

    def hub_set(self, serial, address):
        """Wanted hub address "a.b.c.d:port" -> pending; None forgets it."""
        if address is None:
            self._write("DELETE FROM module_hub WHERE serial=?", (serial,))
        else:
            self._write("INSERT OR REPLACE INTO module_hub VALUES (?,?,?,?,?,?)",
                        (serial, address, "pending", None, stamp(), None))

    def hub_mark(self, serial, address, state, detail):
        self._write("UPDATE module_hub SET state=?, detail=?, applied_at=CASE WHEN ? IN ('applied','moved') "
                    "THEN ? ELSE applied_at END WHERE serial=? AND address=?",
                    (state, detail, state, stamp(), serial, address))

    def device_seen(self, serial, mac, ip, profile_path, profile_sha, profile_data=None):
        """A module connected; keep the HRP2 it uses and give it to its installation if that has none."""
        now = stamp()
        with self.lock:
            self.db.execute("BEGIN")
            self.db.execute(
                "INSERT INTO devices (serial, mac, last_ip, profile_path, profile_sha, first_seen, last_seen) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(serial) DO UPDATE SET mac=excluded.mac, last_ip=excluded.last_ip, "
                "profile_path=excluded.profile_path, profile_sha=excluded.profile_sha, last_seen=excluded.last_seen",
                (serial, mac, ip, profile_path, profile_sha, now, now))
            if profile_data is not None:
                self._insert_profile(profile_data, serial, profile_path, now)
            self.db.execute("UPDATE installations SET profile_sha=? WHERE serial=? AND removed_at IS NULL "
                            "AND profile_sha IS NULL", (profile_sha, serial))
            self.db.execute("COMMIT")

    def touch(self, serials):
        now = stamp()
        self._write("UPDATE devices SET last_seen=? WHERE serial=?", [(now, s) for s in serials], many=True)

    def installation_profile(self, serial):
        """(sha, HRP2 bytes) of the module's current installation, or None."""
        with self.lock:
            row = self.db.execute("SELECT p.sha, p.data FROM installations i JOIN profiles p ON p.sha=i.profile_sha "
                                  "WHERE i.serial=? AND i.removed_at IS NULL", (serial,)).fetchone()
        return (row["sha"], bytes(row["data"])) if row else None

    # ---- beds and installations ----
    def save_bed(self, room, bed_no, floor=None, ward=None, active=None, note=None):
        now = stamp()
        with self.lock:
            self.db.execute("BEGIN")
            bed = self._bed_id(room, bed_no, now)
            for column, value in (("floor", floor), ("ward", ward), ("active", active), ("note", note)):
                if value is not None:
                    self.db.execute(f"UPDATE beds SET {column}=? WHERE id=?", (value, bed))
            if active == 0:
                self._end("i.bed_id=?", (bed,), now)
            self.db.execute("COMMIT")
        return bed

    def install(self, serial, room, bed_no, values=None, profile=None, profile_source=None):
        """Put a module on a bed from now on, ending its previous installation and the bed's.

        values: installation values by API name (FIELDS); profile: HRP2 bytes for this place.
        """
        values = values or {}
        now = stamp()
        with self.lock:
            self.db.execute("BEGIN")
            try:
                if self.db.execute("SELECT 1 FROM devices WHERE serial=?", (serial,)).fetchone() is None:
                    self.db.execute("INSERT INTO devices (serial, first_seen) VALUES (?,?)", (serial, now))
                bed = self._bed_id(room, bed_no, now)
                self.db.execute("UPDATE beds SET active=1 WHERE id=?", (bed,))
                self._end("(i.serial=? OR i.bed_id=?)", (serial, bed), now)
                sha = self._insert_profile(profile, serial, profile_source, now) if profile else None
                columns = ["serial", "bed_id", "installed_at", "profile_sha"] + [FIELDS[k] for k in values]
                cursor = self.db.execute(
                    f"INSERT INTO installations ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
                    [serial, bed, now, sha] + list(values.values()))
                self.db.execute("INSERT INTO events (serial, ts, kind, detail) VALUES (?,?,?,?)",
                                (serial, now, "installed", f"{room}-{bed_no}"))
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
        return self.installations(installation=cursor.lastrowid)[0]

    def uninstall(self, serial):
        now = stamp()
        with self.lock:
            self.db.execute("BEGIN")
            ended = self._end("i.serial=?", (serial,), now)
            self.db.execute("COMMIT")
        return len(ended)

    def assign(self, serial, room, bed_no):
        """First-layout call kept for the dashboard: install without values, or uninstall with room=None."""
        if room is None:
            self.uninstall(serial)
        else:
            self.install(serial, room, bed_no)

    # ---- queries ----
    INSTALLATION = ("SELECT i.*, b.room, b.bed_no FROM installations i JOIN beds b ON b.id=i.bed_id")

    def installations(self, serial=None, bed=None, current=False, installation=None):
        sql, args, where = self.INSTALLATION, [], []
        for clause, value in (("i.serial=?", serial), ("b.room=? AND b.bed_no=?", bed), ("i.id=?", installation)):
            if value is not None:
                where.append(clause)
                args += list(value) if isinstance(value, tuple) else [value]
        if current:
            where.append("i.removed_at IS NULL")
        if where:
            sql += " WHERE " + " AND ".join(where)
        return self._read(sql + " ORDER BY i.installed_at DESC, i.id DESC", args)

    def devices(self):
        """Modules with their current installation (room/bed_no None when not installed)."""
        return self._read(
            "SELECT d.*, b.room, b.bed_no, i.id AS installation_id, i.installed_at, i.height_cm, i.tilt_deg, "
            "i.distance_cm, i.mount, i.position, i.installer, i.note, i.profile_sha AS installation_profile "
            "FROM devices d LEFT JOIN installations i ON i.serial=d.serial AND i.removed_at IS NULL "
            "LEFT JOIN beds b ON b.id=i.bed_id ORDER BY b.room IS NULL, b.room, b.bed_no, d.serial")

    def beds(self):
        return self._read(
            "SELECT b.*, i.id AS installation_id, i.serial, i.installed_at, i.height_cm, i.tilt_deg, i.distance_cm, "
            "i.mount, i.position, i.installer, i.note AS installation_note, i.profile_sha "
            "FROM beds b LEFT JOIN installations i ON i.bed_id=b.id AND i.removed_at IS NULL "
            "ORDER BY b.room, b.bed_no")

    def bed_id(self, room, bed_no):
        with self.lock:
            row = self.db.execute("SELECT id FROM beds WHERE room=? AND bed_no=?", (room, bed_no)).fetchone()
        return row[0] if row else None

    def history(self, serial, start, end, limit, step=1):
        """1 Hz rows of one module, or per-minute rows (step=60): mean heart/breath, any fall, 재실 > 공실 > 판정중.

        Days already packed (hub_retention.py) come back as 1 Hz heart/breath with presence 재실 where
        a value exists (vitals are only measured on an occupied bed), fall 0 and "packed": true."""
        rows = self._history("FROM measurements m WHERE m.serial=? AND m.ts>=? AND m.ts<=?",
                             (serial, start, end), limit, step)
        return self._with_packed(rows, [(serial, start, end, True)], limit, step, with_serial=False)

    def bed_history(self, bed_id, start, end, limit, step=1):
        """Rows of whichever module was installed on the bed at the time (with its serial)."""
        rows = self._history(BED_ROWS, (bed_id, start, end), limit, step, with_serial=True)
        spans = [(r["serial"], max(start, r["installed_at"]), min(end, r["removed_at"] or end),
                  not r["removed_at"] or r["removed_at"] > end)
                 for r in self._read("SELECT serial, installed_at, removed_at FROM installations WHERE bed_id=? "
                                     "AND installed_at <= ? AND (removed_at IS NULL OR removed_at > ?)",
                                     (bed_id, end, start))]
        return self._with_packed(rows, spans, limit, step, with_serial=True)

    def _with_packed(self, rows, spans, limit, step, with_serial):
        """Adds the packed days of each (serial, start, end, end_included) span to rows."""
        from hub_retention import unpack
        packed = []
        for serial, start, end, end_included in spans:
            for r in self._read("SELECT minute, data FROM vitals_packed WHERE serial=? AND minute>=? AND minute<=? "
                                "ORDER BY minute", (serial, start[:16], end[:16])):
                seconds = []
                for i, (heart, breath) in enumerate(unpack(r["data"])):
                    ts = f"{r['minute']}:{i:02d}"
                    if (heart is None and breath is None) or ts < start or ts > end or (not end_included and ts >= end):
                        continue
                    seconds.append((ts, heart, breath))
                if not seconds:
                    continue
                extra = {"serial": serial} if with_serial else {}
                if step == 60:
                    mean = lambda vs: round(sum(vs) / len(vs), 1) if vs else None  # noqa: E731
                    packed.append({"ts": f"{r['minute']}:00", "presence": "재실",
                                   "heart": mean([h for _, h, _ in seconds if h is not None]),
                                   "breath": mean([b for _, _, b in seconds if b is not None]),
                                   "fall": 0, **extra, "packed": True})
                else:
                    packed += [{"ts": ts, "presence": "재실", "heart": h, "breath": b, "fall": 0, **extra,
                                "packed": True} for ts, h, b in seconds]
                if len(packed) >= limit:
                    break
        if not packed:
            return rows
        return sorted(packed + rows, key=lambda r: r["ts"])[:limit]

    def _history(self, source, args, limit, step, with_serial=False):
        if step == 60:
            serial = ", MAX(m.serial) AS serial" if with_serial else ""
            return self._read(
                "SELECT substr(m.ts,1,16)||':00' AS ts, "
                "CASE WHEN SUM(m.presence='재실')>0 THEN '재실' WHEN SUM(m.presence='공실')>0 THEN '공실' "
                f"ELSE '판정중' END AS presence, ROUND(AVG(m.heart),1) AS heart, ROUND(AVG(m.breath),1) AS breath, "
                f"MAX(m.fall) AS fall{serial} {source} GROUP BY substr(m.ts,1,16) ORDER BY 1 LIMIT ?", (*args, limit))
        serial = ", m.serial" if with_serial else ""
        return self._read(f"SELECT m.ts, m.presence, m.heart, m.breath, m.fall{serial} {source} ORDER BY m.ts LIMIT ?",
                          (*args, limit))

    def events(self, serial, start, end, kind, limit):
        sql, args = "SELECT serial, ts, kind, detail FROM events WHERE ts>=? AND ts<=?", [start, end]
        if serial:
            sql, args = sql + " AND serial=?", args + [serial]
        if kind:
            sql, args = sql + " AND kind=?", args + [kind]
        return self._read(sql + " ORDER BY ts DESC, id DESC LIMIT ?", args + [limit])

    # ---- migration of old CSV files ----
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
