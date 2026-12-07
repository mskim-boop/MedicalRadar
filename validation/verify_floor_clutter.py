"""Audit point-cloud fixture masking using recorded empty-room TI packets."""
from collections import Counter
import json
import os
from pathlib import Path
import sys

import numpy as np

from verify import BASE, packets

sys.path.insert(0, str(BASE.parent / "reference_gui" / "combined"))
from radar_pose import rotation


def audit(raw, profile):
    meta = json.loads((profile / "metadata.json").read_text(encoding="utf-8-sig"))
    cal = json.loads((profile / "background_initial/fall_background.json").read_text(encoding="utf-8-sig"))
    pose, zone = meta["radar_pose"], meta["bed_zone"]
    offset = np.array([pose[k] for k in ("x", "y", "z")])
    mat = rotation(pose)
    masked = set(map(tuple, cal.get("motion_cells", cal["cells"])))
    hist = Counter()
    observed = Counter()
    for _, _, _, points in packets(raw):
        xyzv = np.frombuffer(points, dtype="<f4").reshape(-1, 4)
        xyzv = xyzv[np.isfinite(xyzv[:, :3]).all(axis=1)]
        xyzv = xyzv[np.sum(xyzv[:, :3].astype(np.float64)**2, axis=1) <= 3.5**2]
        xyz = xyzv[:, :3]
        room = xyz @ mat.T + offset
        x, y, z = room.T
        side = (x < zone["left"]) | (x > zone["right"])
        in_zone = ((x >= zone["left"]-zone["margin"]) & (x <= zone["right"]+zone["margin"]) &
                   (y >= zone["front"]) & (y <= zone["back"]))
        below = in_zone & (z < -.25)
        low = in_zone & (z >= -.25) & (z <= .50) & side
        novel_low = novel_below = 0
        for idx in np.flatnonzero(low | below):
            key = tuple(np.floor(xyz[idx] / np.float32(.2)).astype(int))
            covered = key in masked and abs(xyzv[idx, 3]) <= .15
            observed[(key, bool(covered))] += 1
            novel_low += int(low[idx] and not covered)
            novel_below += int(below[idx] and not covered)
        hist[(int(low.sum()), int(below.sum()), novel_low, novel_below)] += 1
    return dict(raw_low_below_novel_low_below={str(k): v for k, v in hist.items()},
                voxels={str(k): v for k, v in observed.items()})


def main():
    root = Path(os.environ.get("MEDICALRADAR_SAMPLES", BASE / "samples"))
    bandicam = root / "bandicam_20261204"
    map_date = next((bandicam / "record").iterdir())
    cases = [(bandicam / "01_empty/uart.bin", map_date)] + [(root / name / "uart.bin", root / name)
                                                            for name in ("empty_forward", "empty_centered")]
    for path, profile in cases:
        print(path.parent.name, json.dumps(audit(path, profile), sort_keys=True))


if __name__ == "__main__":
    main()
