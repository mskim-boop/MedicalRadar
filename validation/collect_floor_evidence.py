"""Capture CRC-verified BP2 floor features and latch events for labelled floor trials."""
import argparse
from datetime import datetime, timezone
from pathlib import Path
import sys
import time

from collect_floor_diag import write

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
from hrs_link import Link, command
from radar_wire import decode


def status(link):
    reply = command(link, "profileStatus").decode("ascii")
    values = dict(token.split("=", 1) for token in reply.split()[1:])
    if values.get("state") != "READY" or values.get("radar") != "RUN" or values.get("wire") != "5":
        raise ValueError(f"Not running wire v5: {reply}")
    return values


def collect(link, out, seconds):
    initial = status(link)
    write(out, "initial", initial)
    link.data.clear()
    start = time.monotonic()
    print(f"START {datetime.now(timezone.utc).isoformat()}", flush=True)
    prev, seen = None, 0
    while time.monotonic()-start < seconds:
        link.pump(.03)
        while b"\n" in link.data:
            raw, _, pending = link.data.partition(b"\n")
            link.data = bytearray(pending)
            kind, row = decode(raw)
            if kind != b"BP2":
                continue
            if "floor_standing" not in row:
                raise ValueError("v5 floor evidence missing")
            frame = row["frame"]
            if prev is not None and (frame-prev) % (1 << 32) != 1:
                raise ValueError(f"Nonconsecutive frame {prev} -> {frame}")
            prev = frame
            row["elapsed_s"] = round(time.monotonic()-start, 3)
            write(out, "scene", row)
            seen += 1
    final = status(link)
    write(out, "final", {**final, "scenes": seen, "elapsed_s": time.monotonic()-start})
    if seen < 9.9*seconds or any(final[k] != initial[k] for k in
                                ("overflow", "gaps", "bad", "queue_drop", "rx_fifo", "rx_full")):
        raise ValueError(f"Loss during floor trial: {seen} scenes, {final}")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", choices=["COM3"], required=True)
    ap.add_argument("--seconds", type=int, default=180)
    ap.add_argument("--output", type=Path, required=True)
    args = ap.parse_args()
    if args.seconds < 61:
        ap.error("at least 61 seconds is required")
    link = Link(args.port, exclusive=True)
    try:
        with args.output.open("x", encoding="utf-8") as out:
            collect(link, out, args.seconds)
    finally:
        link.close()


if __name__ == "__main__":
    main()
