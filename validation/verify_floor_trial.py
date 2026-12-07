"""Replay a wire-v5 trial through the exact production C++ latch state machine."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile

from analyze_lying_trial import at, load, parse_clock
from gui_parity import ROOT
from verify import compiler_path


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--record", type=Path, required=True)
    ap.add_argument("--still", required=True, help="HH:MM:SS KST")
    ap.add_argument("--out", required=True, help="HH:MM:SS KST")
    args = ap.parse_args()
    rows = [r for r in load(args.record) if r["kind"] == "scene"]
    date = at(rows[0]).date()
    still, out = (parse_clock(t, date) for t in (args.still, args.out))
    assert still < out

    def cdb(value):
        return -1 if value is None else round(value*100)

    def i(value):
        return -1 if value is None else int(value)

    source = "\n".join(" ".join(map(str, (r["frame"], int(r["fall"]), i(r["presence"]),
        cdb(r["floor_raw_db"]), cdb(r["floor_spread_5s_db"]), i(r["floor_shape_bp"]), i(r["floor_excess_bp"]),
        i(r["floor_hot_cells"]), r["floor_low_points"], r["floor_below_points"], int(r["floor_standing"]))))
        for r in rows) + "\n"
    compiler = compiler_path()
    env = dict(os.environ, PATH=str(compiler.parent) + os.pathsep + os.environ["PATH"])
    with tempfile.TemporaryDirectory() as temp:
        exe = Path(temp)/"latch.exe"
        files = ("validation/native/fall_latch.cpp", "firmware/gui_parity/spatial.cpp", "firmware/src/empty_power_fall.c")
        subprocess.run([str(compiler), "-std=c++17", *[str(ROOT/f) for f in files], "-o", str(exe)], env=env, check=True)
        result = subprocess.run([str(exe), "--trace"], env=env, check=True, input=source, text=True, stdout=subprocess.PIPE)
    state, changes = 0, []
    for row, line in zip(rows, result.stdout.splitlines(), strict=True):
        frame, code = map(int, line.split())
        assert frame == row["frame"]
        if state != code:
            changes.append(dict(frame=frame, at=at(row).isoformat(timespec="milliseconds"), code=code,
                                raw_db=row["floor_raw_db"], shape_bp=row["floor_shape_bp"], excess_bp=row["floor_excess_bp"]))
            state = code
    print(json.dumps(changes, indent=2))
    assert [r["code"] for r in changes] == [1, 3], changes
    latched, cleared = (row["at"] for row in changes)
    from datetime import datetime
    assert still <= datetime.fromisoformat(latched) < out <= datetime.fromisoformat(cleared)
    assert 0 <= (datetime.fromisoformat(cleared)-out).total_seconds() <= 20
    print(f"C++ replay held through the lying window, cleared {(datetime.fromisoformat(cleared)-out).total_seconds():.3f} s after reported exit")


if __name__ == "__main__":
    main()
