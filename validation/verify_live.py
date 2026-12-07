"""Check the normal COM3 build's CRC-protected 10 Hz BP2/BV2 output."""
import argparse
from collections import deque
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
from hrs_link import Link, command
from radar_wire import decode

MASK = (1 << 32) - 1
ERRORS = ("bad", "overflow", "gaps", "queue_drop", "history_overrun", "rx_fifo", "rx_full")


def ready_status(link, timeout=6.):
    raw = command(link, "profileStatus", timeout=timeout).decode("ascii")
    prefix, *fields = raw.split()
    status = dict(field.split("=", 1) for field in fields)
    if prefix != "HRS_GUI2" or status["state"] != "READY" or status["wire"] not in ("6", "7"):
        raise ValueError(f"normal firmware/profile is not ready: {raw}")
    return {k: int(v) if v.isdecimal() else v for k, v in status.items()}


def check(link, seconds):
    until = time.monotonic() + 20
    while time.monotonic() < until:
        try:
            initial = ready_status(link, timeout=min(2., until-time.monotonic()))
        except TimeoutError:
            continue  # The ROM reset can complete before the measurement app responds.
        if initial["radar"] == "RUN":
            break
        time.sleep(.25)
    else:
        raise TimeoutError("radar did not reach RUN")
    link.notes.clear()
    # The status exchange may already have buffered several complete records.
    # Start the clock at the next BP2 to measure the live rather than attach cadence.
    link.data.clear()
    scenes = deque()
    previous = first = None
    begin = elapsed = 0.
    complete = 0
    presence_counts = {"occupied": 0, "empty": 0, "unknown": 0}
    fall_states = {0: 0, 1: 0}
    fall_transitions = []
    last_fall = None
    floor_maps = 0
    scene_max = vital_max = 0.
    deadline = time.monotonic() + seconds + 20
    while elapsed < seconds:
        if time.monotonic() >= deadline:
            raise TimeoutError(f"only {complete} complete BP2/BV2 pairs in {elapsed:.3f} s")
        link.pump(.01)
        link.cli.clear()
        while b"\n" in link.data and elapsed < seconds:
            line, _, link.data = link.data.partition(b"\n")
            kind, row = decode(line)
            frame = row["frame"]
            if kind == b"BP2":
                if row["fall_state"] not in fall_states or "floor_standing" not in row:
                    raise ValueError("missing wire-v6 scene fields")
                floor_maps += row["floor_raw_db"] is not None
                state = row["fall_state"], row["fall_clear_reason"]
                if state != last_fall:
                    fall_transitions.append(dict(frame=frame, fall_state=state[0], fall_clear_reason=state[1],
                                                 floor_raw_db=row["floor_raw_db"],
                                                 floor_spread_5s_db=row["floor_spread_5s_db"],
                                                 floor_shape_bp=row["floor_shape_bp"],
                                                 floor_excess_bp=row["floor_excess_bp"],
                                                 received_utc=datetime.now(timezone.utc).isoformat(timespec="milliseconds")))
                    last_fall = state
                if previous is not None and (frame - previous) & MASK != 1:
                    raise ValueError(f"nonconsecutive BP2 {previous} to {frame}")
                t = time.monotonic()
                if first is None:
                    first, begin = frame, t
                previous = frame
                scenes.append((frame, t, row["presence"], row["fall_state"]))
                if len(scenes) > 64:
                    raise ValueError("BP2 stream outpaced BV2 by more than 64 frames")
                scene_max = max(scene_max, row["scene_latency_ms"])
            elif kind == b"BV2":
                # Attach may observe vitals for the frame before the first BP2.
                if complete == 0 and (first is None or 0 < (first - frame) & MASK < 1 << 31):
                    continue
                if not scenes or scenes[0][0] != frame or row["vitals_status"] != "ok":
                    raise ValueError(f"missing, out-of-order or dropped BV2 before/on {frame}")
                last, t, presence, state = scenes.popleft()
                fall_states[state] += 1
                complete += 1
                presence_counts["unknown" if presence is None else "occupied" if presence else "empty"] += 1
                elapsed = t - begin
                vital_max = max(vital_max, row["vitals_latency_ms"])
            else:
                raise ValueError(f"unexpected {kind!r} record in wire v6")
    final = ready_status(link)
    hz = (complete - 1) / elapsed
    if final["radar"] != "RUN" or any(initial.get(k, 0) or final.get(k, 0) for k in ERRORS):
        raise ValueError(f"board reported stream errors: {final}")
    if not 9.9 <= hz <= 10.1 or scene_max >= 80 or floor_maps < 1.90 * elapsed:
        raise ValueError(f"normal-mode cadence or scene latency failed: {hz:.4f} Hz, {scene_max} ms")
    return dict(first=first, last=last, pairs=complete, seconds=elapsed, hz=hz, presence=presence_counts, fall_state=fall_states,
                bp2_max_ms=scene_max, bv2_max_ms=vital_max, floor_maps=floor_maps,
                fall_transitions=fall_transitions, initial=initial, final=final,
                notes=[n.decode("ascii", errors="replace") for n in link.notes])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True)
    parser.add_argument("--seconds", type=int, default=61)
    args = parser.parse_args()
    if args.seconds < 60:
        parser.error("--seconds must be at least 60")
    link = Link(args.port, exclusive=True)
    try:
        report = check(link, args.seconds)
    finally:
        link.close()
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
