"""Verify the user-labelled 2026-12-04 Bandicam HRS sample bundle."""
import argparse
from collections import Counter
import csv
from datetime import datetime
from hashlib import file_digest
import json
from pathlib import Path
import subprocess
import tempfile

from verify import packets, summarize


HERE = Path(__file__).resolve().parent
PRESENCE = {"빈 방": "empty", "사람 있음": "present", "판정 보류": "unknown"}


def csv_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def verify_bundle(bundle, manifest):
    for relative_path, expected in manifest["files"].items():
        path = bundle / relative_path
        with path.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != expected:
                raise ValueError(f"SHA-256 mismatch: {path}")

    recording = bundle / manifest["replay_record"]
    timing = csv_rows(recording / "frame_times.csv")
    features = csv_rows(recording / "features.csv")
    frame_ids = [frame for frame, *_ in packets(recording / "uart.bin")]
    if (len(frame_ids) != manifest["source_frames"] or
            frame_ids != [int(row["frame"]) for row in timing] or
            frame_ids != [int(row["frame"]) for row in features]):
        raise ValueError("Continuous replay and original GUI tables disagree on frame IDs")

    for case in manifest["cases"]:
        folder = bundle / case["id"]
        start = datetime.fromisoformat(case["video_start_kst"])
        end = datetime.fromisoformat(case["video_end_kst_exclusive"])
        indexes = [i for i, row in enumerate(timing) if start <= datetime.fromisoformat(row["received_utc"]) < end]
        first = case["record_row_start"]
        after = first + case["frames"]
        if indexes != list(range(first, after)):
            raise ValueError(f"Incorrect video clock alignment: {case['id']}")
        sample_ids = [frame for frame, *_ in packets(folder / "uart.bin")]
        sample_timing = csv_rows(folder / "frame_times.csv")
        sample_features = csv_rows(folder / "features.csv")
        if (sample_ids != frame_ids[first:after] or sample_ids != list(range(case["frame_first"], case["frame_last"] + 1)) or
                sample_timing != timing[first:after] or sample_features != features[first:after]):
            raise ValueError(f"Sample differs from its continuous recording: {case['id']}")
        alerts = [int(row["frame"]) for row in sample_features if row["alert"] == "True"]
        if alerts != [event["frame"] for event in case["original_gui_alerts"]]:
            raise ValueError(f"Original GUI alert mismatch: {case['id']}")
        if Counter(row["presence"] for row in sample_features) != case["original_gui_presence_counts"]:
            raise ValueError(f"Original GUI presence mismatch: {case['id']}")
        print(f"{case['id']}: {len(sample_ids)} continuous I/Q frames; original GUI alerts {alerts}")
    return recording, features


def reference_rows(features):
    return [dict(frame=row["frame"], capture_elapsed_s=row["elapsed_s"],
                 heart_mean_bpm=row["heart_mean_bpm"], respiration_mean_per_min=row["breath_mean_per_min"],
                 presence=PRESENCE[row["presence"]], fall_event=int(row["alert"] == "True"))
            for row in features]


def compare_cpp(recording, features, cases):
    from gui_parity import build, prepare

    reference = reference_rows(features)
    with tempfile.TemporaryDirectory() as directory:
        exe = Path(directory) / "hrs-replay.exe"
        profile = Path(directory) / "site.hrp2"
        build(exe)
        prepare(recording, profile, partition=True)
        replay = subprocess.run([str(exe), str(profile), str(recording / "uart.bin"), "--wire"],
                                capture_output=True, text=True)
    outputs = replay.stdout.splitlines()
    if replay.stderr:
        print(replay.stderr.rstrip())
    if len(outputs) != len(reference):
        raise ValueError(f"C++ replay returned only {len(outputs)} of {len(reference)} frames, exit {replay.returncode}")
    full = summarize(reference, outputs)
    print(f"full recording: {json.dumps(full)}; replay exit {replay.returncode}")
    for case in cases:
        first = case["record_row_start"]
        after = first + case["frames"]
        report = summarize(reference[first:after], outputs[first:after])
        print(f"{case['id']}: {json.dumps(report)}")
    return int(replay.returncode != 0 or any(full["diff"].values()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, default=HERE / "samples/bandicam_20261204")
    parser.add_argument("--compare-cpp", action="store_true", help="also compare the continuous C++ replay to saved GUI values")
    args = parser.parse_args()
    manifest = json.loads((HERE / "bandicam_20261204.json").read_text(encoding="utf-8"))
    recording, features = verify_bundle(args.bundle, manifest)
    if args.compare_cpp:
        return compare_cpp(recording, features, manifest["cases"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
