"""Shrinks hub data older than --keep-days (default 7) once an hour.

measurements  1 Hz rows (presence, heart, breath, fall) older than the cut-off become one
              vitals_packed row per module and minute: the 60 heart and breath values of that
              minute, 0.1 resolution, as zlib-compressed little-endian uint16 pairs
              (0xFFFF = no value). Presence and the fall flag are dropped; the events table
              (fall_suspected, fall_cleared, connects ...) is kept as it is.
raw hours     recorded radar hours (<db dir>/raw) older than the cut-off are deleted, also the
              ones kept for a suspected fall.

Only whole days are packed: the cut-off is midnight keep-days days ago.
"""
from datetime import datetime, timedelta
from pathlib import Path
import shutil
import struct
import threading
import time
import zlib

NONE = 0xFFFF
PAIR = struct.Struct("<HH")
BATCH = timedelta(hours=1)      # packed per transaction, so the store lock is held only briefly


def _code(value):
    if value is None:
        return NONE
    return min(max(int(round(value * 10)), 0), NONE - 1)


def pack(values):
    """values: 60 (heart, breath) pairs (None = no value) -> blob."""
    return zlib.compress(b"".join(PAIR.pack(_code(h), _code(b)) for h, b in values), 9)


def unpack(blob):
    raw = zlib.decompress(blob)
    return [tuple(None if v == NONE else v / 10 for v in PAIR.unpack_from(raw, i)) for i in range(0, len(raw), 4)]


def cutoff(now, days):
    return (now - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)


def compact_store(store, before):
    """Packs the measurements with ts < before (a datetime). Returns rows packed."""
    limit = f"{before:%Y-%m-%d %H:%M:%S}"
    total = 0
    while True:
        with store.lock:
            first = store.db.execute("SELECT MIN(ts) FROM measurements WHERE ts < ?", (limit,)).fetchone()[0]
            if first is None:
                return total
            hour = datetime.strptime(first[:13], "%Y-%m-%d %H")
            end = min(f"{hour + BATCH:%Y-%m-%d %H:%M:%S}", limit)
            rows = store.db.execute("SELECT serial, ts, heart, breath FROM measurements WHERE ts >= ? AND ts < ? "
                                    "ORDER BY serial, ts", (first, end)).fetchall()
            minutes = {}
            for serial, ts, heart, breath in rows:
                key = (serial, ts[:16])
                if key not in minutes:
                    old = store.db.execute("SELECT data FROM vitals_packed WHERE serial=? AND minute=?", key).fetchone()
                    minutes[key] = unpack(old[0]) if old else [(None, None)] * 60
                minutes[key][int(ts[17:19])] = (heart, breath)
            store.db.execute("BEGIN")
            try:
                store.db.executemany("INSERT OR REPLACE INTO vitals_packed VALUES (?,?,?)",
                                     [(s, m, pack(v)) for (s, m), v in minutes.items() if any(x != (None, None) for x in v)])
                store.db.execute("DELETE FROM measurements WHERE ts >= ? AND ts < ?", (first, end))
                store.db.execute("COMMIT")
            except Exception:
                store.db.execute("ROLLBACK")
                raise
            total += len(rows)


def shrink_file(store, min_free=64 << 20):
    """VACUUM when packing left more than min_free bytes of free pages (the file only shrinks then)."""
    with store.lock:
        free = store.db.execute("PRAGMA freelist_count").fetchone()[0] * store.db.execute("PRAGMA page_size").fetchone()[0]
        if free >= min_free:
            store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            store.db.execute("VACUUM")
            return free
    return 0


def expire_raw(root, before):
    """Deletes recorded hours older than before (a datetime), kept or not. Returns folders removed."""
    root, removed = Path(root), 0
    oldest = f"{before:%Y%m%d_%H}"
    if not root.is_dir():
        return 0
    for module in root.iterdir():
        if not module.is_dir():
            continue
        for folder in module.iterdir():
            if folder.is_dir() and len(folder.name) == 11 and folder.name < oldest:
                shutil.rmtree(folder, ignore_errors=True)
                removed += 1
    return removed


def run_once(store, raw_root, days, now=None, log=print):
    before = cutoff(now or datetime.now(), days)
    packed = compact_store(store, before)
    freed = shrink_file(store) if packed else 0
    removed = expire_raw(raw_root, before) if raw_root else 0
    if packed or removed:
        log(f"retention: data before {before:%Y-%m-%d} packed ({packed} rows -> per-second heart/breath)"
            + (f", file shrunk by {freed >> 20} MB" if freed else "")
            + (f", {removed} raw hours deleted" if removed else ""))
    return packed, removed


def start(store, raw_root, days, log=print, every=3600):
    def loop():
        while True:
            try:
                run_once(store, raw_root, days, log=log)
            except Exception as error:      # keep the hub running; try again next hour
                log(f"retention failed: {error}")
            time.sleep(every)
    threading.Thread(target=loop, name="retention", daemon=True).start()
