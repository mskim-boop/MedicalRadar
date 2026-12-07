"""Summarize fixed, operator-labelled floor trials without learning during alarms."""
import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from analyze_floor_diag import stats

KST = timezone(timedelta(hours=9))
MAP_FEATURES = ("floor_raw_db", "floor_spread_5s_db", "floor_shape_bp", "floor_excess_bp", "floor_hot_cells")
POINT_FEATURES = ("floor_low_points", "floor_below_points")


def at(row):
    return datetime.fromisoformat(row["at"]).astimezone(KST)


def parse_clock(time, day):
    return datetime.fromisoformat(f"{day.isoformat()}T{time}+09:00")


def load(path):
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.endswith("\n")]


def describe(rows):
    details = dict(first=at(rows[0]).isoformat() if rows else None,
                   last=at(rows[-1]).isoformat() if rows else None, scenes=len(rows),
                   latched=sum(r["fall_state"] == 1 for r in rows),
                   fall_events=sum(r["fall"] is True for r in rows),
                   standing_frames=sum(r.get("floor_standing") is True for r in rows))
    details["metrics"] = {k: stats(x[k] for x in rows if x.get(k) is not None)
                          for k in (*MAP_FEATURES, *POINT_FEATURES)}
    details["latched_state_transitions"] = []
    for i, row in enumerate(rows):
        if i == 0 or row["fall_state"] != rows[i-1]["fall_state"]:
            details["latched_state_transitions"].append({k: row[k] for k in ("at", "frame", "fall_state", "fall_clear_reason")})
    hits = [x for x in rows if x.get("floor_raw_db") is not None and 71.1368 <= x["floor_raw_db"] <= 73.0168]
    details["old_band_hits"] = len(hits)
    details["old_band_and_spread_hits"] = sum(x.get("floor_spread_5s_db") is not None and x["floor_spread_5s_db"] < .10 for x in hits)
    return details


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--record", type=Path, required=True)
    parser.add_argument("--start", required=True, help="confirmed initially empty HH:MM:SS KST")
    parser.add_argument("--entry", help="end of initial empty evidence (defaults to start +15 s)")
    parser.add_argument("--still", required=True, help="fully down HH:MM:SS KST")
    parser.add_argument("--rise", required=True, help="start getting up HH:MM:SS KST")
    parser.add_argument("--out", required=True, help="fully out of room HH:MM:SS KST")
    args = parser.parse_args()
    record = load(args.record)
    scenes = [r for r in record if r["kind"] == "scene"]
    if not scenes:
        raise ValueError("No scene samples")
    day = at(scenes[0]).date()
    start, still, rise, out = (parse_clock(t, day) for t in (args.start, args.still, args.rise, args.out))
    entry = parse_clock(args.entry, day) if args.entry else start + timedelta(seconds=15)
    assert start < entry <= still < rise < out
    periods = dict(pre_empty=(start, entry), lying=(still, rise), lying_core=(still+timedelta(seconds=3), rise-timedelta(seconds=2)),
                   leave=(rise, out), post_empty=(out, out+timedelta(seconds=60)),
                   post_empty_core=(out+timedelta(seconds=5), out+timedelta(seconds=60)))
    result = {label: describe([r for r in scenes if a <= at(r) < b]) for label, (a, b) in periods.items()}
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
