"""Build and run the standalone C++ GUI-equivalent processor on saved raw HRS frames."""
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
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SRC = ROOT / "firmware" / "gui_parity"
DEFAULT_EXE = ROOT / "build" / ("hrs-gui-parity.exe" if os.name == "nt" else "hrs-gui-parity")
RATES = ("heart_mean_bpm", "respiration_mean_per_min")


def build(exe):
    from verify import compiler_path
    compiler = compiler_path()
    env = dict(os.environ, PATH=str(compiler.parent) + os.pathsep + os.environ["PATH"])
    exe.parent.mkdir(parents=True, exist_ok=True)
    sources = [SRC / n for n in ("replay.cpp", "processor.cpp", "spatial.cpp", "spectrum.cpp", "vitals.cpp")]
    flags = ["-static", "-municode", "-s", "-Wl,--no-insert-timestamp"] if os.name == "nt" else []
    with tempfile.TemporaryDirectory(dir=exe.parent) as tmp:
        staged = Path(tmp) / exe.name
        subprocess.run([str(compiler), "-std=c++17", "-O2", "-ffp-contract=off", *flags,
                        *map(str, sources), str(ROOT/"firmware/src/empty_power_fall.c"),
                        "-o", str(staged)], env=env, check=True)
        staged.replace(exe)


def build_esp_library():
    """Compile the same processors for ESP32 Xtensa without linking or flashing a board image."""
    cxx = shutil.which("xtensa-esp32-elf-g++")
    if not cxx:
        base = Path(os.environ.get("PLATFORMIO_CORE_DIR", Path.home()/".platformio"))
        name = "xtensa-esp32-elf-g++" + (".exe" if os.name == "nt" else "")
        cxx = base/"packages"/"toolchain-xtensa-esp32"/"bin"/name
    tools = Path(cxx).resolve().parent
    env = dict(os.environ, PATH=str(tools) + os.pathsep + os.environ["PATH"])
    def tool(name):
        return str(tools / ("xtensa-esp32-elf-" + name + (".exe" if os.name == "nt" else "")))
    output = ROOT/"build"/"libhrs-gui-parity-esp32.a"
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        objects = []
        for source in [SRC/"processor.cpp", SRC/"spatial.cpp", SRC/"spectrum.cpp", SRC/"vitals.cpp",
                       ROOT/"firmware/src/empty_power_fall.c"]:
            obj = Path(temp)/(source.stem+".o")
            cc = [tool("gcc"), "-std=gnu11"] if source.suffix == ".c" else [
                tool("g++"), "-std=gnu++17", "-fno-rtti", "-fno-exceptions"]
            subprocess.run([*cc, "-Os", "-mlongcalls", "-ffunction-sections", "-fdata-sections",
                            "-ffp-contract=off", "-c", str(source), "-o", str(obj)], env=env, check=True)
            objects.append(str(obj))
        archive = Path(temp)/output.name
        subprocess.run([tool("ar"), "rcs", str(archive), *objects], env=env, check=True)
        archive.replace(output)
    print(output)


def prepare(record, path):
    """Export only installation constants from the saved empty-room background."""
    import numpy as np
    source = ROOT / "reference_gui"
    sys.path[:0] = [str(source/"combined"), str(source)]
    from bed_monitor_core import BedMonitorEngine, installation_ready
    from radar_pose import rotation

    meta = json.loads((record / "metadata.json").read_text(encoding="utf-8-sig"))
    engine = BedMonitorEngine(meta, record/"background_initial")
    if not installation_ready(engine) or "empty" not in engine.occupancy.examples:
        raise ValueError(f"{record}: a completed installation background is required")
    grid = engine.reflection.grid
    if grid.shape != (34, 508) or not np.array_equal(grid.bins, np.arange(4, 38)):
        raise ValueError("unsupported beam grid")
    empty = engine.occupancy.examples["empty"]
    center = np.median(empty, axis=0)
    scale = np.maximum(1.48 * np.median(np.abs(empty-center), axis=0), 2.)
    delta = (empty-center)/scale
    def limit(a):
        return np.quantile(((a[:, 1:]+a[:, :-1])/2).max(axis=1), .95)
    p_limit = limit(np.abs(delta[:, :34]))
    m_limit = limit(delta[:, 34:])
    buf = io.BytesIO()
    def array(values, dtype):
        buf.write(np.asarray(values, dtype=dtype).tobytes(order="C"))
    def vector(values):
        buf.write(struct.pack("<I", len(values)))
        array(values, "<i4")
    # Reproduce the Windows monitor mode on all host platforms.
    ceiling = bool(np.isclose(engine.pose["pitch"], -90.))
    buf.write(struct.pack("<4sIII", b"HGP1", grid.shape[1], ceiling, 1))
    array([getattr(engine.zone, k) for k in ("left","right","front","back","margin","height")], "<f8")
    array([engine.pose[k] for k in ("x","y","z")], "<f8")
    array(rotation(engine.pose), "<f8")
    array(center, "<f8"); array(scale, "<f8"); array(empty[:, 34:].max(axis=0), "<f8")
    array([max(1.5,p_limit+.25), max(2.5,p_limit+1), max(1.5,m_limit+.25)], "<f8")
    array(grid.steering, "<c8")
    array(engine.reflection.baseline, "<f4")
    array(np.median(engine.reflection.baseline), "<f4")
    vector(engine.floor_bins); vector(engine.bed_support.bed_cells); vector(engine.bed_support.raised_cells)
    array(engine.bed_support.raised_xyz, "<f8")
    cells = engine.mask.motion_cells if engine.mask.motion_cells is not None else engine.mask.cells
    vector(sorted(cells))
    path.write_bytes(buf.getvalue())


def compare(folder, exe, profile, rows, expected_count=None):
    proc = subprocess.run([str(exe), str(profile), str(folder/"uart.bin")],
                          stdout=subprocess.PIPE, text=True, check=True)
    diffs = dict.fromkeys((*RATES, "presence", "fall_event"), 0)
    first = {}
    alerts = []
    count = hr_frames = rr_frames = 0
    for ref, out in zip(rows, csv.DictReader(io.StringIO(proc.stdout)), strict=True):
        if ref["frame"] != out["frame"]:
            raise ValueError(f"{folder.name}: frame mismatch {ref['frame']} vs {out['frame']}")
        for key in diffs:
            want, got = ref[key], out[key]
            equal = (float(want) == float(got)) if key in RATES and want and got else (want == got)
            if not equal:
                diffs[key] += 1
                first.setdefault(key, (out["frame"], want, got))
        if out["fall_event"] == "1":
            alerts.append(round(float(ref["capture_elapsed_s"]), 3))
        hr_frames += bool(out["heart_mean_bpm"])
        rr_frames += bool(out["respiration_mean_per_min"])
        count += 1
    if not count or (expected_count is not None and count != expected_count):
        raise ValueError(f"unexpected frame count: {count}")
    print(f"{folder.name}: {count} frames; differences {diffs}; valid HR/RR {hr_frames}/{rr_frames}; alarms {alerts}", flush=True)
    if first:
        print("first difference (frame, GUI, C++):",first,flush=True)
    return any(diffs.values())


def reference_rows(record):
    """Compute ground truth independently with the frozen Windows GUI implementation."""
    from bed_monitor_core import BedMonitorEngine
    from bed_vitals import EMPTY, PRESENT, UNCERTAIN
    from replay import saved_frames

    if sys.platform != "win32":
        raise RuntimeError("run the independent Windows GUI comparison on Windows")
    meta = json.loads((record/"metadata.json").read_text(encoding="utf-8-sig"))
    with tempfile.TemporaryDirectory() as temp:
        baseline = Path(temp)/"background"
        shutil.copytree(record/"background_initial", baseline)
        engine = BedMonitorEngine(meta, baseline)
        with (record/"frame_times.csv").open(encoding="utf-8-sig", newline="") as times:
            for row, (_, frame) in zip(csv.DictReader(times), saved_frames(record/"uart.bin"), strict=True):
                if int(row["frame"]) != frame["frame"]:
                    raise ValueError("timing file and raw frame numbers differ")
                result = engine.process(frame, float(row["elapsed_s"]))
                fields = result["feature"]
                hr, rr = fields["heart_mean_bpm"], fields["breath_mean_per_min"]
                yield {"frame": row["frame"], "capture_elapsed_s": row["elapsed_s"],
                       "presence": {PRESENT:"present", EMPTY:"empty", UNCERTAIN:"unknown"}[fields["presence"]],
                       "fall_event": str(int(bool(result["events"]))),
                       "heart_mean_bpm": "" if hr is None else str(hr),
                       "respiration_mean_per_min": "" if rr is None else str(rr)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, default=DEFAULT_EXE)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("build")
    commands.add_parser("build-esp-library")
    commands.add_parser("verify")
    holdout = commands.add_parser("verify-record")
    holdout.add_argument("record", type=Path, nargs="+")
    profile = commands.add_parser("profile")
    profile.add_argument("record",type=Path); profile.add_argument("output",type=Path)
    run = commands.add_parser("run")
    run.add_argument("record",type=Path)
    args = parser.parse_args()
    exe=args.exe.resolve()
    if args.action == "build-esp-library":
        build_esp_library()
        return 0
    if args.action == "build":
        build(exe)
        return 0
    if args.action == "profile":
        if args.output.exists(): parser.error("select a new output file")
        prepare(args.record, args.output)
        return 0
    if args.action in ("verify","verify-record"):
        build(exe)
    elif not exe.is_file():
        build(exe)
    with tempfile.TemporaryDirectory() as temp:
        profile = Path(temp)/"installation.bin"
        if args.action == "run":
            prepare(args.record, profile)
            return subprocess.run([str(exe), str(profile), str(args.record/"uart.bin")]).returncode
        if args.action == "verify-record":
            failed = False
            for record in args.record:
                prepare(record, profile)
                failed |= compare(record, exe, profile, reference_rows(record))
            return int(failed)
        index=json.loads((HERE/"index.json").read_text(encoding="utf-8"))
        root=Path(os.environ.get("MEDICALRADAR_SAMPLES", HERE/"samples"))
        failed=False
        for case in index["cases"]:
            folder=root/case["id"]
            for name,digest in case["files"].items():
                if hashlib.sha256((folder/name).read_bytes()).hexdigest()!=digest:
                    raise ValueError(f"{folder/name}: checksum mismatch")
            prepare(folder, profile)
            with (folder/"reference.csv").open(encoding="utf-8-sig", newline="") as ref:
                failed |= compare(folder, exe, profile, csv.DictReader(ref), case["frames"])
        return int(failed)

if __name__ == "__main__":
    raise SystemExit(main())
