"""Build the hub's radar engine and publish it, so every hub can update its engine over the network.

    python installer/publish_engine.py --note "누운 환자 반사 0.3 m부터 침대 위로 인정"
    python installer/publish_engine.py --zip-only        build, pack and sign only (build/engine/)

Builds build/wifi/hrs-wifi-engine.exe from firmware/gui_parity (the reproducible MinGW command the hub
kits use), packs engine-<commit>.zip = hrs-wifi-engine.exe + engine.json {"kind": "jcc-engine",
"version", "sha256", "note"}, signs the zip with this PC's dashboard signing key
(%USERPROFILE%/.medicalradar/dashboard-signing-key.pem, needs the Python package cryptography) and
attaches zip + .sig to the GitHub release engine-<commit> of this public repository (not marked latest).
Hubs fetch it within --engine-interval (10 min) and apply it after a self-test when 자동 적용 is on,
else from the dashboard (설정 > 업데이트 > 레이더 엔진). Needs the gh CLI, signed in with push rights.
"""
import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = "mskim-boop/MedicalRadar"
KEY = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".medicalradar" / "dashboard-signing-key.pem"
SOURCES = ["live.cpp", "processor.cpp", "spatial.cpp", "spectrum.cpp", "vitals.cpp", "../src/empty_power_fall.c"]
GXX = [os.environ.get("GXX"), shutil.which("g++"), r"C:\Qt\Tools\mingw1310_64\bin\g++.exe"]


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()


def build(out):
    gxx = next((g for g in GXX if g and Path(g).is_file()), None)
    if gxx is None:
        sys.exit("g++ (MinGW 13.1) not found: set GXX")
    env = {**os.environ, "PATH": str(Path(gxx).parent) + os.pathsep + os.environ.get("PATH", "")}
    out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([gxx, "-std=c++17", "-O2", "-ffp-contract=off", "-static", "-s", "-Wl,--no-insert-timestamp",
                    *SOURCES, "-o", str(out)], cwd=ROOT / "firmware" / "gui_parity", env=env, check=True)


def sign(data):
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
    except ImportError:
        sys.exit("pip install cryptography (needed to sign engines)")
    if not KEY.is_file():
        sys.exit(f"signing key missing: {KEY} (only the development PC has it)")
    key = serialization.load_pem_private_key(KEY.read_bytes(), None)
    return base64.b64encode(key.sign(data, padding.PKCS1v15(), hashes.SHA256())).decode()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--note", default="", help="one line shown in the dashboard")
    ap.add_argument("--zip-only", action="store_true")
    args = ap.parse_args()
    dirty = git("status", "--porcelain", "--", "firmware/gui_parity", "firmware/src")
    if dirty and not args.zip_only:
        sys.exit("engine sources have uncommitted changes: commit first\n" + dirty)
    version = git("rev-parse", "--short=7", "HEAD") + ("-dirty" if dirty else "")
    exe = ROOT / "build" / "wifi" / "hrs-wifi-engine.exe"
    build(exe)
    data = exe.read_bytes()
    meta = {"kind": "jcc-engine", "version": version, "sha256": hashlib.sha256(data).hexdigest(),
            "note": args.note, "commit": git("rev-parse", "HEAD")}
    folder = ROOT / "build" / "engine"
    folder.mkdir(parents=True, exist_ok=True)
    package = folder / f"engine-{version}.zip"
    with zipfile.ZipFile(package, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("hrs-wifi-engine.exe", data)
        z.writestr("engine.json", json.dumps(meta, ensure_ascii=False))
    sig = package.with_name(package.name + ".sig")
    sig.write_text(sign(package.read_bytes()), encoding="ascii")
    print(f"{package} engine sha256 {meta['sha256']}")
    if args.zip_only:
        return
    run = subprocess.run(["gh", "release", "create", f"engine-{version}", str(package), str(sig), "--repo", REPO,
                          "--target", meta["commit"], "--title", f"레이더 엔진 {version}",
                          "--notes", args.note or "레이더 엔진 업데이트", "--latest=false"],
                         cwd=ROOT, capture_output=True, text=True)
    if run.returncode:
        sys.exit(f"gh release create failed: {run.stderr.strip()}")
    print(run.stdout.strip())


if __name__ == "__main__":
    main()
