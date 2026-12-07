"""Validate the separate fall latch on the complete Bandicam and ceiling recordings."""
import csv
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import tempfile

from gui_parity import build, prepare
from verify import BASE, CALIBRATION, read_case

BANDICAM_EXPECTED = [(561, 1, None), (591, 0, "floor_quiet"),
                     (3266, 1, None), (3386, 0, "presence")]
reasons = {0: None, 1: "presence", 2: "floor_quiet", 3: "floor_departure", 4: "manual"}


def transitions(rows):
    state = 0
    result = []
    for row in rows:
        if row["fall_state"] != state:
            state = row["fall_state"]
            result.append(dict(frame=row["frame"], fall_state=state, fall_clear_reason=row["fall_clear_reason"]))
    return result


def bandicam_latch_matches(rows):
    state, reason = 0, None
    expected = {frame: (v, why) for frame, v, why in BANDICAM_EXPECTED}
    for row in rows:
        state, reason = expected.get(row["frame"], (state, reason))
        if (row["fall_state"], row["fall_clear_reason"]) != (state, reason):
            return False
    return True


def trace(exe, profile, capture, *, partition=True):
    mode = "--fall-state" if partition else "--fall-state-hgp2"
    run = subprocess.run([str(exe), str(profile), str(capture / "uart.bin"), mode],
                         text=True, stdout=subprocess.PIPE, check=True)
    rows = [{k: int(v) for k, v in row.items()} for row in csv.DictReader(run.stdout.splitlines())]
    for row in rows:
        row["fall_clear_reason"] = reasons[row["fall_clear_reason"]]
        if row["fall_state"] not in (0, 1) or (row["fall_event"] and row["fall_state"] != 1):
            raise AssertionError(row)
    return rows


def main():
    from verify_bandicam import verify_bundle

    root = Path(os.environ.get("MEDICALRADAR_SAMPLES", BASE / "samples"))
    manifest = json.loads((BASE / "bandicam_20261204.json").read_text(encoding="utf-8"))
    capture, features = verify_bundle(root / "bandicam_20261204", manifest)
    with tempfile.TemporaryDirectory() as tmp:
        exe, profile = Path(tmp) / "replay.exe", Path(tmp) / "site.hrp2"
        build(exe)
        prepare(capture, profile, partition=True)
        rows = trace(exe, profile, capture)
        assert [r["frame"] for r in rows] == [int(f["frame"]) for f in features]
        changes = transitions(rows)
        with (capture / "frame_times.csv").open(encoding="utf-8", newline="") as stream:
            timing = list(csv.DictReader(stream))
        kst = timezone(timedelta(hours=9))
        by_frame = {r["frame"]: t for r, t in zip(rows, timing, strict=True)}
        out = [{**r, "received_kst": datetime.fromisoformat(by_frame[r["frame"]]["received_utc"])
                .astimezone(kst).isoformat(timespec="milliseconds")} for r in changes]
        print("Bandicam", json.dumps(out))
        assert [tuple(r.values()) for r in changes] == BANDICAM_EXPECTED and bandicam_latch_matches(rows), changes
        clip_last = next(r for r in rows if r["frame"] == manifest["cases"][-1]["frame_last"])
        assert clip_last["fall_state"] == 1
        print("Bandicam state at clip end", json.dumps(clip_last))
        for case in json.loads((BASE / "index.json").read_text(encoding="utf-8"))["cases"]:
            if case["site"] not in CALIBRATION:
                continue
            name = case["id"]
            reference, _, _ = read_case(root / name, case)
            prepare(root / CALIBRATION[case["site"]], profile, partition=True)
            rows = trace(exe, profile, root / name)
            assert [r["frame"] for r in rows] == [int(f["frame"]) for f in reference]
            changes = transitions(rows)
            print(name, len(rows), "frames, transitions", json.dumps(changes),
                  "latched frames", sum(r["fall_state"] for r in rows))
            assert not changes, changes


if __name__ == "__main__":
    main()
