"""Builds MedicalRadar-Setup-<version>.exe: hub (embedded Python, engine, server) + dashboard in one installer.

  python -B installer/build_installer.py [--python DIR] [--dashboard-tag dashboard-xxxxxxx] [--out DIR]

--python         embedded Python 3.14 with numpy, scipy and pyserial in Lib/site-packages
                 (default: the hub-server-1 package on the development PC)
--dashboard-tag  signed dashboard release of mskim-boop/jcoms_health_dash (default: the newest one);
                 the signature is checked with the hub's public key before it goes in
The engine is built from this checkout (Qt MinGW g++, the reproducible hub build). Nothing secret goes
in: the module key is chosen on the installer's key page, the hub makes its own API certificate.
"""
import argparse
import hashlib
import io
import os
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
import dashboard_store  # noqa: E402

PYTHON = Path(r"C:\Users\JCOMS_Lab2\MedicalRadar\deploy\medicalradar-hub-server-1\MedicalRadarHub\python")
OUT = Path(r"C:\Users\JCOMS_Lab2\MedicalRadar\deploy\installer")
ISCC = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Inno Setup 6" / "ISCC.exe"
GXX = Path(r"C:\Qt\Tools\mingw1310_64\bin\g++.exe")
REPO = "mskim-boop/jcoms_health_dash"

# hub files besides server/*.py (learning reads the firmware profile layout and the GUI reference code)
APP_FILES = ["server/frozen_sensor_profile.txt", "server/requirements.txt",
             "firmware/platformio.ini", "firmware/partitions.csv", "firmware/src/sensor_profile.h",
             "reference_gui/hrs_port.py", "reference_gui/live_vmd.py",
             "validation/index.json", "validation/bandicam_20261204.json", "validation/preview_baseline.json",
             "validation/requirements-gui.txt", "validation/native/Arduino.h", "validation/native/Preferences.h",
             "validation/native/fall_latch.cpp", "validation/native/replay.cpp"]
APP_GLOBS = ["server/*.py", "reference_gui/combined/*.py", "validation/*.py"]
ENGINE_SOURCES = ["live.cpp", "processor.cpp", "spatial.cpp", "spectrum.cpp", "vitals.cpp", "../src/empty_power_fall.c"]


def run(*cmd, **kw):
    print("  >", " ".join(str(c) for c in cmd), flush=True)
    return subprocess.run([str(c) for c in cmd], check=True, **kw)


def stage_hub(stage, python):
    hub = stage / "hub"
    print("hub: embedded Python", flush=True)
    shutil.copytree(python, hub / "python", ignore=shutil.ignore_patterns("__pycache__"))
    app = hub / "app"
    files = [ROOT / f for f in APP_FILES] + [p for g in APP_GLOBS for p in sorted(ROOT.glob(g))]
    for src in files:
        dst = app / src.relative_to(ROOT)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    print(f"hub: {len(files)} app files", flush=True)
    engine = app / "build" / "wifi" / "hrs-wifi-engine.exe"
    engine.parent.mkdir(parents=True)
    env = dict(os.environ, PATH=f"{GXX.parent}{os.pathsep}{os.environ['PATH']}")
    run(GXX, "-std=c++17", "-O2", "-ffp-contract=off", "-static", "-s", "-Wl,--no-insert-timestamp",
        *ENGINE_SOURCES, "-o", engine, cwd=ROOT / "firmware" / "gui_parity", env=env)
    sha = hashlib.sha256(engine.read_bytes()).hexdigest()
    print(f"hub: engine sha256 {sha}", flush=True)
    for name in ("start-hub.bat", "start-hub-hidden.vbs", "stop-hub.bat", "check-hub.bat", "hub-control.ps1"):
        shutil.copy2(ROOT / "installer" / "hub" / name, hub / name)
    return sha


def stage_dashboard(stage, tag, work):
    if not tag:
        tags = run("gh", "release", "list", "-R", REPO, "--limit", "50", "--json", "tagName",
                   "-q", ".[].tagName", capture_output=True, text=True).stdout.split()
        tag = next(t for t in tags if t.startswith("dashboard-"))
    work.mkdir(parents=True, exist_ok=True)
    run("gh", "release", "download", tag, "-R", REPO, "--clobber", "-D", work)
    data = (work / f"{tag}.zip").read_bytes()
    signature = (work / f"{tag}.zip.sig").read_text(encoding="ascii").strip()
    try:
        dashboard_store.check_signature(data, signature)
    except ValueError as error:
        raise SystemExit(f"{tag}: {error}")
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        z.extractall(stage / "dashboard")
    if not (stage / "dashboard" / "rhc_monitor_v2.exe").is_file():
        raise SystemExit(f"{tag}: no rhc_monitor_v2.exe in the release")
    print(f"dashboard: {tag} (signature OK)", flush=True)
    return tag


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--python", type=Path, default=PYTHON)
    p.add_argument("--dashboard-tag")
    p.add_argument("--out", type=Path, default=OUT)
    p.add_argument("--test", action="store_true", help="installer that does not start the hub (for testing setup)")
    args = p.parse_args()
    head = run("git", "rev-parse", "--short=7", "HEAD", cwd=ROOT, capture_output=True, text=True).stdout.strip()
    dirty = run("git", "status", "--porcelain", "--untracked-files=no", cwd=ROOT,
                capture_output=True, text=True).stdout.strip()
    version = f"{datetime.now():%Y.%m.%d}-{head}" + ("-dirty" if dirty else "")
    stage = ROOT / "build" / "installer-stage"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    engine = stage_hub(stage, args.python)
    tag = stage_dashboard(stage, args.dashboard_tag, ROOT / "build" / "installer-dashboard")
    (stage / "BUILD.txt").write_text(f"MedicalRadar {version}\nhub {head}{' (local changes)' if dirty else ''}\n"
                                     f"engine sha256 {engine}\ndashboard {tag}\n", encoding="utf-8")
    args.out.mkdir(parents=True, exist_ok=True)
    run(ISCC, "/Q", f"/DStage={stage}", f"/DAppVersion={version}", f"/O{args.out}", *(["/DTestBuild"] if args.test else []),
        ROOT / "installer" / "MedicalRadar.iss")
    setup = args.out / f"MedicalRadar-Setup-{version}{'-TEST-no-hub-start' if args.test else ''}.exe"
    print(f"\n{setup}  {setup.stat().st_size / 1e6:.1f} MB\nsha256 {hashlib.sha256(setup.read_bytes()).hexdigest()}")


if __name__ == "__main__":
    main()
