"""Recompute the Windows GUI reference for each raw sample, offline."""
import csv
import json
import math
import os
from pathlib import Path
import shutil
import sys
import tempfile

BASE = Path(__file__).resolve().parent
ORACLE = BASE.parent / "reference_gui"
sys.path[:0] = [str(ORACLE / "combined"), str(ORACLE)]
os.environ["OPENBLAS_NUM_THREADS"] = "1"

from bed_monitor_core import BedMonitorEngine
from bed_vitals import EMPTY, PRESENT, UNCERTAIN
from replay import saved_frames


def verify(case):
    folder = Path(os.environ.get("MEDICALRADAR_SAMPLES", BASE / "samples")) / case["id"]
    meta = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
    states = {EMPTY: "empty", PRESENT: "present", UNCERTAIN: "unknown"}
    count = 0
    with tempfile.TemporaryDirectory() as temp:
        baseline = Path(temp) / "background"
        shutil.copytree(folder / "background_initial", baseline)
        engine = BedMonitorEngine(meta, baseline)
        with (folder / "reference.csv").open(encoding="utf-8", newline="") as ref:
            for row, (_, packet) in zip(csv.DictReader(ref), saved_frames(folder / "uart.bin"), strict=True):
                result = engine.process(packet, float(row["capture_elapsed_s"]))
                feature = result["feature"]
                frame = packet["frame"]
                if (frame != int(row["frame"]) or states[feature["presence"]] != row["presence"]
                        or bool(result["events"]) != bool(int(row["fall_event"]))):
                    raise ValueError(f"{case['id']} frame {frame}: frame, state or event mismatch")
                for column, field in (("heart_mean_bpm", "heart_mean_bpm"),
                                      ("respiration_mean_per_min", "breath_mean_per_min")):
                    actual = feature[field]
                    want = row[column]
                    if (actual is None) != (want == "") or (want and not math.isclose(
                            actual, float(want), abs_tol=1e-8, rel_tol=0)):
                        raise ValueError(f"{case['id']} frame {frame}: {field} mismatch")
                count += 1
    if count != case["frames"]:
        raise ValueError(f"{case['id']}: wrong number of frames")
    print(f"{case['id']}: {count} frames match", flush=True)


if __name__ == "__main__":
    for case in json.loads((BASE/"index.json").read_text(encoding="utf-8"))["cases"]:
        verify(case)
