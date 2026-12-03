"""Installation-specific stationary point-cloud mask for fall tracking."""
from collections import Counter
import json
import numpy as np


class FallBackground:
    CELL = .20
    STILL = .15

    def __init__(self, path, context, *, empty_seconds=30):
        self.path = path
        self.context = context
        self.cells = None
        self.motion_cells = None
        self.motion_counts = Counter()
        self.max_missing = 0
        self.sample_frames = empty_seconds * 10
        self.remaining = 0
        self.counts = Counter()
        self.last = None
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
                if data['context'] == context:
                    self.cells = {tuple(cell) for cell in data['cells']}
                    self.motion_cells = {tuple(cell) for cell in data['motion_cells']} if 'motion_cells' in data else None
            except (OSError, ValueError, KeyError, TypeError):
                pass

    def record(self):
        self.remaining = 80 + self.sample_frames
        self.counts.clear()
        self.motion_counts.clear()
        self.last = None

    def keys(self, points):
        return map(tuple, np.floor(points[:, :3]/self.CELL).astype(int).tolist())

    def update(self, frame, points):
        if not self.remaining:
            return False
        if self.last is not None and not 1 <= ((frame-self.last)&0xffffffff) <= self.max_missing + 1:
            self.record()
        self.last = frame
        if self.remaining <= self.sample_frames:
            self.motion_counts.update(set(self.keys(points)))
            still = points[abs(points[:, 3]) <= self.STILL]
            self.counts.update(set(self.keys(still)))
        self.remaining -= 1
        if self.remaining:
            return False
        minimum = self.sample_frames * 3 // 10
        cells = (self.cells or set()) | {cell for cell, count in self.counts.items() if count >= minimum}
        motion_cells=(self.motion_cells or set()) | {cell for cell,count in self.motion_counts.items() if count>=minimum}
        tmp = self.path.with_suffix('.tmp')
        tmp.write_text(json.dumps(dict(context=self.context, cells=sorted(cells),motion_cells=sorted(motion_cells))),encoding='utf-8')
        tmp.replace(self.path)
        self.cells = cells
        self.motion_cells=motion_cells
        return True

    def filter(self, points):
        keep = [abs(row[3]) > self.STILL or key not in self.cells
                for row, key in zip(points, self.keys(points))]
        return points[np.asarray(keep,dtype=bool)]


    def filter_motion(self, points):
        cells=self.motion_cells if self.motion_cells is not None else (self.cells or set())
        keep=np.asarray([key not in cells for key in self.keys(points)],dtype=bool)
        return points[keep]
