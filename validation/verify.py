"""Replay local HRS samples through the COM3 processing code without a serial port."""
import argparse
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile

BASE = Path(__file__).resolve().parent
SOURCE = BASE.parent / "firmware" / "src"
MAGIC = bytes.fromhex("0201040306050807")
CALIBRATION = {"ceiling_forward": "empty_forward", "ceiling_centered": "empty_centered"}
STATES = {"unknown": -1, "empty": 0, "present": 1}


def packets(path):
    with path.open("rb") as stream:
        while header := stream.read(40):
            if len(header) != 40 or header[:8] != MAGIC:
                raise ValueError(f"{path}: invalid packet header")
            size, _, frame, _, count, tlvs = struct.unpack_from("<6I", header, 12)
            if not (40 <= size <= 65536 and count <= 512 and tlvs <= 16):
                raise ValueError(f"{path}: invalid size or count at frame {frame}")
            body = stream.read(size - 40)
            if len(body) != size - 40:
                raise ValueError(f"{path}: partial frame {frame}")
            offset, iq, points = 0, None, b""
            for _ in range(tlvs):
                kind, length = struct.unpack_from("<II", body, offset)
                offset += 8
                if offset + length > len(body):
                    raise ValueError(f"{path}: TLV past end at frame {frame}")
                if kind == 1:
                    points = body[offset:offset+length]
                elif kind == 8:
                    iq = body[offset:offset+length]
                offset += length
            if iq is None or len(iq) != 6144 or len(points) != count * 16:
                raise ValueError(f"{path}: missing or invalid I/Q or points at frame {frame}")
            yield frame, count, iq, points


def read_case(folder, case):
    for name, expected in case["files"].items():
        path = folder / name
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError(f"checksum mismatch: {path}")
    with (folder / "reference.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    frames = list(packets(folder / "uart.bin"))
    if len(rows) != case["frames"] or [f[0] for f in frames] != [int(r["frame"]) for r in rows]:
        raise ValueError(f"{folder}: CSV and UART frames do not align")
    meta = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
    return rows, frames, meta


def compiler_path():
    supplied = os.getenv("CXX")
    path = shutil.which(supplied or "g++")
    if not path and not supplied:
        local = Path("C:/Qt/Tools/mingw1310_64/bin/g++.exe")
        if local.is_file():
            path = str(local)
    if not path:
        raise OSError("Set CXX to a GNU C++ compiler executable or put g++ on PATH")
    return Path(path).resolve()


def build(compiler, env, exe, zone):
    native = BASE / "native"
    cmd = [str(compiler), "-O2", "-DHRS_SERVER_EMPTY", "-DHRS_COMPACT_FLOOR_WEIGHTS",
           f"-DHRS_SITE_FRONT={zone['front']}", f"-DHRS_SITE_BACK={zone['back']}",
           "-I", str(native), "-I", str(SOURCE), str(native / "replay.cpp"), str(SOURCE / "bed_fall.cpp"),
           "-x", "c", str(SOURCE / "patient_core.c"), str(SOURCE / "empty_power_fall.c"),
           "-o", str(exe)]
    subprocess.run(cmd, env=env, check=True)


def run_case(exe, env, calibration, frames):
    packed = bytearray()
    for stage, collection in enumerate((calibration, frames)):
        for frame, count, iq, points in collection:
            packed.extend(struct.pack("<III", stage, frame, count))
            packed.extend(iq)
            packed.extend(points)
    result = subprocess.run([str(exe)], input=packed, stdout=subprocess.PIPE, env=env, check=True)
    return result.stdout.decode("ascii").splitlines()


def summarize(rows, outputs):
    mismatch = dict.fromkeys(("heart", "respiration", "presence", "fall"), 0)
    seen = {"gui": [0, 0], "firmware": [0, 0]}
    alarms = {"gui": [], "firmware": []}
    for row, line in zip(rows, outputs, strict=True):
        frame, *actual = map(int, line.split(","))
        if frame != int(row["frame"]):
            raise ValueError("firmware returned an unexpected frame")
        expected = [round(float(row[k])*10) if row[k] else -1
                    for k in ("heart_mean_bpm", "respiration_mean_per_min")]
        expected.extend((STATES[row["presence"]], int(row["fall_event"])))
        for key, a, b in zip(mismatch, actual, expected):
            mismatch[key] += a != b
        for source, values in (("gui", expected), ("firmware", actual)):
            for i in range(2):
                seen[source][i] += values[i] > 0
            if values[3] == 1:
                alarms[source].append(round(float(row["capture_elapsed_s"]), 3))
    return {"frames": len(rows), "diff": mismatch, "hr_rr_available": seen, "alert_capture_s": alarms,
            "firmware_trace_sha256": hashlib.sha256(("\n".join(outputs)+"\n").encode("ascii")).hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples-only", action="store_true", help="check hashes and frame alignment without compiling")
    strict = parser.add_mutually_exclusive_group()
    strict.add_argument("--require-gui-match", action="store_true", help="exit 1 if any ceiling output differs from GUI")
    strict.add_argument("--check-preview", action="store_true", help="require unchanged per-frame baseline for this preview")
    args = parser.parse_args()
    if args.samples_only and (args.check_preview or args.require_gui_match):
        parser.error("the requested comparison needs a replay")
    cases = json.loads((BASE / "index.json").read_text(encoding="utf-8"))["cases"]
    sample_root = Path(os.environ.get("MEDICALRADAR_SAMPLES", BASE / "samples"))
    data = {case["id"]: read_case(sample_root / case["id"], case) for case in cases}
    print("Verified", sum(case["frames"] for case in cases), "frames in", len(data), "cases", flush=True)
    if args.samples_only:
        return 0
    compiler = compiler_path()
    env = dict(os.environ, PATH=str(compiler.parent) + os.pathsep + os.environ["PATH"])
    reports = {}
    with tempfile.TemporaryDirectory() as temp:
        binaries = {}
        for case in cases:
            name, site = case["id"], case["site"]
            rows, frames, meta = data[name]
            if site == "wall_reference":
                print(name, "GUI reference only; the COM3 preview uses ceiling geometry")
                continue
            calibration_id = CALIBRATION[site]
            _, empty, empty_meta = data[calibration_id]
            if any(meta[k] != empty_meta[k] for k in ("radar_pose", "bed_zone", "profile_sha256")):
                raise ValueError(f"{name}: calibration geometry or radar profile differs")
            if site not in binaries:
                exe = Path(temp) / (site + (".exe" if os.name == "nt" else ""))
                build(compiler, env, exe, meta["bed_zone"])
                binaries[site] = exe
            reports[name] = summarize(rows, run_case(binaries[site], env, empty, frames))
            print(name, json.dumps(reports[name], separators=(",", ":")), flush=True)
    if args.check_preview:
        baseline = json.loads((BASE / "preview_baseline.json").read_text(encoding="utf-8"))
        return int(reports != baseline)
    if args.require_gui_match:
        return int(any(any(report["diff"].values()) for report in reports.values()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
