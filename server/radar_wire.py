"""CRC-checked HRS measurements and bounded, capture-ordered frame joining."""
from collections import OrderedDict
import zlib


def decode(line):
    body, checksum = line.strip().rsplit(b"*", 1)
    if len(checksum) != 8 or int(checksum, 16) != zlib.crc32(body):
        raise ValueError("CRC mismatch")
    kind, *fields = body.split(b",")
    frame, a, b, c, d = map(int, fields)
    if not 0 <= frame < 2**32:
        raise ValueError("Invalid frame number")

    def scene(presence, fall):
        if presence not in (-1, 0, 1) or fall not in (-1, 0, 1):
            raise ValueError("Invalid scene state")
        return {"presence": None if presence < 0 else bool(presence),
                "fall": None if fall < 0 else bool(fall)}

    def vitals(hr, rr):
        if (hr != -1 and not 300 <= hr <= 2200) or (rr != -1 and not 10 <= rr <= 600):
            raise ValueError("Invalid vital sign")
        return {"heart_bpm": hr/10 if hr > 0 else None,
                "respiration_per_min": rr/10 if rr > 0 else None}

    if kind == b"BM1":
        return kind, {"frame": frame, **vitals(a, b), **scene(c, d)}
    if not 0 <= c < 2**32:
        raise ValueError("Invalid latency")
    if kind == b"BP2" and 0 <= d <= 65535:
        return kind, {"frame": frame, **scene(a, b), "scene_latency_ms": c/1000,
                      "vitals_queue_depth": d}
    if kind == b"BV2" and d in (0, 1) and (not d or (a, b) == (-1, -1)):
        return kind, {"frame": frame, **vitals(a, b), "vitals_latency_ms": c/1000,
                      "vitals_status": "dropped" if d else "ok"}
    raise ValueError("Unexpected measurement format")


class FrameMerger:
    """Use wire order of BP2 (not numeric order, which wraps at uint32)."""
    def __init__(self, *, capacity=64, timeout=5.0):
        self.pending = OrderedDict()
        self.capacity = capacity
        self.timeout = timeout

    def accept(self, kind, row, now):
        frame = row["frame"]
        if kind == b"BP2":
            self.pending.setdefault(frame, [now, row, None])
        elif kind == b"BV2" and (entry := self.pending.get(frame)) is not None:
            # An orphan result can be seen on attach, after its BP2 was sent.
            if entry[2] is None:
                entry[2] = row
        return self.flush(now)

    def flush(self, now):
        while self.pending:
            frame = next(iter(self.pending))
            began, scene, vitals = self.pending[frame]
            if vitals is None:
                if now-began <= self.timeout and len(self.pending) <= self.capacity:
                    break
                vitals = {"heart_bpm": None, "respiration_per_min": None,
                          "vitals_latency_ms": None, "vitals_status": "missing"}
            del self.pending[frame]
            yield {**scene, **vitals}
