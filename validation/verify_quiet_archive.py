"""Check the v6 quiet hold using dated room-empty logs, not a synthetic room label."""
import argparse
from collections import deque
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

KST = timezone(timedelta(hours=9))


def rows(path):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if not line.endswith("\n"):
                continue  # An ongoing log can end with a partial write.
            record = json.loads(line)
            if record.get("kind") in ("floor", "scene"):
                row = record
                at = datetime.fromisoformat(row["at"])
            elif record.get("ev") == "scene":
                row = record["d"]
                at = datetime.fromtimestamp(row["at"], timezone.utc)
            else:
                continue
            if row.get("floor_raw_db") is not None:
                yield {**row, "local_time": at.astimezone(KST)}


def replay(maps, *, cold):
    raw = deque(maxlen=11)
    quiet = 0
    last = None
    first_good = None
    refilling = cold
    for row in maps:
        frame = row["frame"]
        if last is not None and (frame-last) % 2**32 != 5:
            raw.clear()
            quiet = 0
            refilling = True
        last = frame
        raw.append(round(row["floor_raw_db"]*100))
        if refilling:
            if len(raw) < 11:
                continue
            powers = sorted(raw)
            spread = (powers[9]-powers[1])/100
            # Each archived raw sample is rounded by up to 0.005 dB.
            quiet_now = spread < .24
        else:
            spread = row.get("floor_spread_5s_db")
            quiet_now = spread is not None and spread < .25
        if quiet_now:
            if quiet == 0:
                first_good = row
            quiet += 1
            if quiet == 5:
                return dict(first_frame=first_good["frame"], clear_frame=frame,
                            first_kst=first_good["local_time"].isoformat(timespec="milliseconds"),
                            clear_kst=row["local_time"].isoformat(timespec="milliseconds"),
                            since_capture_s=(row["local_time"]-maps[0]["local_time"]).total_seconds(),
                            quiet_span_s=(row["local_time"]-first_good["local_time"]).total_seconds())
        else:
            quiet = 0
    raise AssertionError("no sustained quiet in the confirmed-empty interval")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--refactor8-live", type=Path, required=True)
    args = ap.parse_args()
    windows = [
        ("first empty", Path("build/refactor7-calibration-20261207.jsonl"), "10:55:22", "10:58:32"),
        ("after lying trial", Path("build/refactor8-lying-trial.jsonl"), "11:33:16", "11:34:16"),
        ("reported stuck latch", args.refactor8_live, "11:57:50", "11:58:15"),
    ]
    for label, path, start, end in windows:
        data = [r for r in rows(path) if start <= r["local_time"].strftime("%H:%M:%S") < end]
        assert data and all(r["presence"] is not True for r in data)
        warm, cold = replay(data, cold=False), replay(data, cold=True)
        assert 1.5 <= warm["quiet_span_s"] <= 2.5 and 1.5 <= cold["quiet_span_s"] <= 2.5
        assert cold["since_capture_s"] <= 8.0, cold
        print(label, json.dumps(dict(maps=len(data), warm=warm, cold=cold)))


if __name__ == "__main__":
    main()
