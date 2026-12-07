"""Reproduce floor-level evidence and a disabled 3 s possible-fall experiment."""
import argparse
from collections import deque
import csv
import json
import math
import os
from pathlib import Path
import struct
import tempfile

import numpy as np

from gui_parity import build, prepare
from verify import BASE, CALIBRATION, read_case
from verify_bandicam import verify_bundle
from verify_fall_state import trace


def stats(values):
    values = list(values)
    if not values:
        return None
    return dict(n=len(values), min=min(values), max=max(values),
                **{f"p{q}": round(float(np.quantile(values, q/100)), 4) for q in (5, 50, 95)})


def floor_stats(rows):
    return dict(raw_db=stats(x["floor_raw_cdb"]/100 for x in rows if x["floor_raw_cdb"] >= 0),
                spread_5s_db=stats(x["floor_spread_cdb"]/100 for x in rows if x["floor_spread_cdb"] >= 0),
                **{name: stats(x[name] for x in rows if name in x and x[name] >= 0) for name in
                   ("floor_shape_bp", "floor_excess_bp", "floor_hot_cells", "floor_low_points", "floor_below_points")},
                standing_frames=sum(x.get("floor_standing", 0) for x in rows))


def early_rows(rows):
    """Exploration only. Seven maps, GUI floor gate, spread and slope tests."""
    history = deque(maxlen=14)
    latched, alerts = False, []
    for row in rows:
        f, db = row["frame"], row["floor_raw_cdb"]
        if not row["floor_monitor_empty"]:
            history.clear()
            latched = False
        if not row["floor_monitor_empty"] or db < 0:
            continue
        if history and (f-history[-1][0]) % (1 << 32) != 5:
            history.clear()
        history.append((f, db))
        if len(history) < 7:
            continue
        v = np.array([x[1] for x in list(history)[-7:]])
        span = lambda x: np.quantile(x, .9)-np.quantile(x, .1)
        spread = span(v)
        if latched:
            latched = spread >= 25
            continue
        if spread < max(25, 1.5*span([x[1] for x in list(history)[:7]]) if len(history) == 14 else 0):
            continue
        slopes = np.diff(v)
        if (min(abs(slopes[0]), abs(slopes[-1])) < 4 or
                np.any(np.abs(slopes).reshape(3, 2).max(axis=1) < 4)):
            continue
        if not all(span(part) >= 12.5 and np.diff(part).max() >= 4 and np.diff(part).min() <= -4
                   for part in (v[:4], v[3:])):
            continue
        latched = True
        alerts.append(dict(first=history[-7][0], frame=f))
    return alerts


def profile_floor_db(path):
    # HGP2 layout in firmware/gui_parity/processor.cpp and gui_parity.prepare.
    data = path.read_bytes()
    off = 44 + 16 + 18*8 + 5*34*8 + 3*8 + 508*12*8
    baseline = np.frombuffer(data, dtype="<f4", count=34*508, offset=off)
    count, = struct.unpack_from("<I", data, off + 34*508*4 + 4)
    floor = np.frombuffer(data, dtype="<u2", count=count, offset=off + 34*508*4 + 8)
    return round(10*math.log10(1 + baseline[floor].sum(dtype=float)), 4)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--live", type=Path)
    args = parser.parse_args()
    root = Path(os.environ.get("MEDICALRADAR_SAMPLES", BASE / "samples"))
    manifest = json.loads((BASE / "bandicam_20261204.json").read_text(encoding="utf-8"))
    capture, features = verify_bundle(root / manifest["bundle"], manifest)
    args.output.mkdir(parents=True, exist_ok=True)
    result = {}
    with tempfile.TemporaryDirectory() as work:
        exe, profile = Path(work)/"replay.exe", Path(work)/"site.hrp2"
        build(exe)
        prepare(capture, profile, partition=True)
        rows = trace(exe, profile, capture)
        assert [r["frame"] for r in rows] == [int(f["frame"]) for f in features]
        floor_error = [abs(r["floor_raw_cdb"]/100 - 10*math.log10(1+float(f["floor_power_raw"])))
                       for r, f in zip(rows, features, strict=True) if r["floor_raw_cdb"] >= 0]
        assert max(floor_error) < .011, max(floor_error)
        result["bandicam"] = dict(hrp2_background_db=profile_floor_db(profile),
                                  max_gui_raw_delta_db=max(floor_error), early=early_rows(rows))
        for case in manifest["cases"]:
            start = case["record_row_start"]
            result[case["id"]] = floor_stats(rows[start:start+case["frames"]])
        result["bandicam_post_fall"] = floor_stats([r for r in rows if 3266 <= r["frame"] <= 3299])
        result["bandicam_after_alert_until_presence"] = floor_stats([r for r in rows if 3266 <= r["frame"] <= 3405])
        with (args.output/"bandicam-floor.csv").open("w", newline="", encoding="utf-8") as out:
            writer = csv.DictWriter(out, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)

        for case in json.loads((BASE/"index.json").read_text(encoding="utf-8"))["cases"]:
            name = case["id"]
            partition = case["site"] in CALIBRATION
            reference, _, _ = read_case(root/name, case)
            prepare(root/CALIBRATION.get(case["site"], name), profile, partition=partition)
            rows = trace(exe, profile, root/name, partition=partition)
            assert [r["frame"] for r in rows] == [int(f["frame"]) for f in reference]
            result[name] = dict(**floor_stats(rows), early=early_rows(rows))
            if partition:
                result[name]["hrp2_background_db"] = profile_floor_db(profile)
    if args.live:
        live = [json.loads(line) for line in args.live.read_text(encoding="utf-8").splitlines()]
        floor = [r for r in live if r["kind"] == "floor"]
        base = result["bandicam"]["hrp2_background_db"]
        bounds = base+.47, base+2.35
        result["live"] = dict(raw_db=stats(r["floor_raw_db"] for r in floor),
                             spread_5s_db=stats(r["floor_spread_5s_db"] for r in floor
                                               if r["floor_spread_5s_db"] is not None),
                             old_band_hits=sum(72.75 <= r["floor_raw_db"] <= 73.00 for r in floor),
                             proposed_band_db=bounds,
                             proposed_band_hits=sum(bounds[0] <= r["floor_raw_db"] <= bounds[1] for r in floor),
                             max_possible_5s_spread_db=max(r["floor_spread_5s_db"] for r in floor
                                                           if r["floor_spread_5s_db"] is not None),
                             final=live[-1])
    output = json.dumps(result, indent=2)
    (args.output/"statistics.json").write_text(output+"\n", encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
