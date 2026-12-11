"""Replay a hub raw recording of a person lying still and count presence drops and floor falls.

python validation/verify_lying_still.py <hour folder> [--from HH:MM:SS --to HH:MM:SS] [--exe replay.exe]

The hour folder is a copy of the hub's data/raw/<serial>/<YYYYmmdd_HH>/ (uart.bin, frames.csv and the
profile-*.hrp2 it used). The 2026-12-11 HRS-2026-0003 lying test (13:03:30-13:13:30) gave 14
presence changes, 33 s of empty and 2 false floor falls before the sharp-echo fix, 2 changes (one
Wi-Fi sequence gap), 0 s empty and no fall after it. Fails when the window has an empty frame or a fall.
"""
import argparse
import csv
import io
from pathlib import Path
import subprocess
import sys
import tempfile

from gui_parity import build


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("hour", type=Path)
    parser.add_argument("--from", dest="start", default="00:00:00")
    parser.add_argument("--to", dest="end", default="99:99:99")
    parser.add_argument("--exe", type=Path)
    args = parser.parse_args()
    profiles = sorted(args.hour.glob("profile-*.hrp2"))
    if len(profiles) != 1:
        parser.error(f"expected one profile-*.hrp2 in {args.hour}, found {len(profiles)}")
    times = {}
    with (args.hour / "frames.csv").open(encoding="utf-8") as stream:
        for row in csv.reader(stream):
            if row and row[0].isdigit():
                times[int(row[0])] = row[1]
    with tempfile.TemporaryDirectory() as tmp:
        exe = args.exe or Path(tmp) / "replay.exe"
        if not args.exe:
            build(exe)
        out = subprocess.run([str(exe), str(profiles[0]), str(args.hour / "uart.bin"), "--fall-state"],
                             stdout=subprocess.PIPE, text=True, check=True).stdout
    rows = [r for r in csv.DictReader(io.StringIO(out)) if args.start <= times.get(int(r["frame"]), "") <= args.end]
    changes = sum(a["presence"] != b["presence"] for a, b in zip(rows, rows[1:]))
    empty = sum(r["presence"] == "0" for r in rows)
    falls = sum(a["fall_state"] == "0" and b["fall_state"] == "1" for a, b in zip(rows, rows[1:]))
    print(f"{len(rows)} frames {args.start}-{args.end}: presence changes {changes}, empty frames {empty}, "
          f"undecided frames {sum(r['presence'] == '-1' for r in rows)}, floor falls {falls}")
    return 1 if empty or falls else 0


if __name__ == "__main__":
    sys.exit(main())
