"""CRC-checked HRS measurements and bounded, capture-ordered frame joining."""
from collections import OrderedDict
import re
import zlib

try:
    import serials
except ImportError:          # imported as server.radar_wire
    from server import serials

FALL_CLEAR_REASONS = {0: None, 1: "presence", 2: "floor_quiet", 3: "floor_departure", 4: "manual"}


SUMMARY_FIELDS = ("date", "time", "serial", "presence", "heart_bpm", "respiration_per_min", "fall")
SUMMARY_COLUMNS = ("날짜", "시간", "시리얼", "재실", "심박", "호흡", "낙상")
SERIAL_PATTERN = serials.PATTERN


def summary(body):
    """SUM1 (wire v7): one human-readable line per second, made by the firmware."""
    try:
        fields = body.decode("utf-8").split(",")[1:]
    except UnicodeDecodeError as error:
        raise ValueError("Invalid summary text") from error
    if len(fields) != len(SUMMARY_FIELDS):
        raise ValueError("Unexpected summary field count")
    row = dict(zip(SUMMARY_FIELDS, fields))
    synced = row["date"] != "-"
    if synced != (row["time"] != "-") or (synced and not (
            re.fullmatch(r"\d{4}-\d{2}-\d{2}", row["date"]) and re.fullmatch(r"\d{2}:\d{2}:\d{2}", row["time"]))):
        raise ValueError("Invalid summary time")
    if not SERIAL_PATTERN.match(row["serial"]) or row["presence"] not in ("재실", "공실", "판정중") \
            or row["fall"] not in ("낙상의심", "정상"):
        raise ValueError("Invalid summary state")
    for key in ("heart_bpm", "respiration_per_min"):
        if row[key] != "-" and not re.fullmatch(r"\d{1,3}\.\d", row[key]):
            raise ValueError("Invalid summary vital sign")
    row["clock_synced"] = synced
    row["line"] = ",".join(fields)
    return row


def decode(line):
    body, checksum = line.strip().rsplit(b"*", 1)
    if len(checksum) != 8 or int(checksum, 16) != zlib.crc32(body):
        raise ValueError("CRC mismatch")
    if body.startswith(b"SUM1,"):
        return b"SUM1", summary(body)
    kind, *fields = body.split(b",")
    values = list(map(int, fields))
    if len(values) != 5 and not (kind == b"BP2" and len(values) in (7, 9, 15)):
        raise ValueError("Unexpected measurement field count")
    frame, a, b, c, d, *extension = values
    if not 0 <= frame < 2**32:
        raise ValueError("Invalid frame number")

    def scene(presence, fall):
        if presence not in (-1, 0, 1) or fall not in (-1, 0, 1):
            raise ValueError("Invalid scene state")
        return {"presence": None if presence < 0 else bool(presence),
                "fall": None if fall < 0 else bool(fall),
                "fall_state": None, "fall_clear_reason": None}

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
        row = {"frame": frame, **scene(a, b), "scene_latency_ms": c/1000, "vitals_queue_depth": d}
        if extension:
            state, reason, *floor = extension
            if (state not in (0, 1) or reason not in FALL_CLEAR_REASONS or b not in (0, 1) or
                    (state and reason) or (b and not state) or (reason >= 3 and len(floor) != 8)):
                raise ValueError("Invalid latched fall state or reason")
            row.update(fall_state=state, fall_clear_reason=FALL_CLEAR_REASONS[reason])
            if floor:
                raw, spread, *evidence = floor
                if not -1 <= raw <= 32767 or not -1 <= spread <= 32767 or (raw == -1 and spread != -1):
                    raise ValueError("Invalid floor diagnostics")
                row.update(floor_raw_db=None if raw < 0 else raw/100,
                           floor_spread_5s_db=None if spread < 0 else spread/100)
                if evidence:
                    shape, excess, hot, low, below, standing = evidence
                    has_map = raw >= 0 and 0 <= shape <= 10000 and 0 <= excess <= 10000 and 0 <= hot <= 34*508
                    map_missing = (shape, excess, hot) == (-1, -1, -1)
                    point_values_ok = 0 <= low <= 512 and 0 <= below <= 512 and standing in (0, 1)
                    if not (has_map or map_missing) or not point_values_ok:
                        raise ValueError("Invalid floor-zone evidence")
                    row.update(floor_shape_bp=None if shape < 0 else shape,
                               floor_excess_bp=None if excess < 0 else excess,
                               floor_hot_cells=None if hot < 0 else hot,
                               floor_low_points=low, floor_below_points=below, floor_standing=bool(standing))
        return kind, row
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
