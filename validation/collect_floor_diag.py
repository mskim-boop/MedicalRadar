"""Capture wire-v4 floor diagnostics and status from a known-empty COM3 room."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
from hrs_link import Link, command
from radar_wire import decode


def write(out, kind, row):
    print(json.dumps({"kind": kind, "at": datetime.now(timezone.utc).isoformat(), **row}),
          file=out, flush=True)


def status(link):
    reply = command(link, "profileStatus").decode("ascii")
    fields = dict(token.split("=", 1) for token in reply.split()[1:])
    if fields.get("state") != "READY" or fields.get("radar") != "RUN" or fields.get("wire") != "4":
        raise ValueError(f"Not a running wire-v4 device: {reply}")
    return fields


def collect(link, out, seconds):
    beginning = status(link)
    write(out, "initial", beginning)
    link.data.clear()
    start = time.monotonic()
    previous = None
    maps = 0
    while time.monotonic() - start < seconds:
        link.pump(.03)
        while b"\n" in link.data:
            line, _, rest = link.data.partition(b"\n")
            link.data = bytearray(rest)
            kind, row = decode(line)
            if kind != b"BP2":
                continue
            frame = row["frame"]
            if previous is not None and (frame-previous) % (1 << 32) != 1:
                raise ValueError(f"Nonconsecutive scene {previous} -> {frame}")
            previous = frame
            if row["floor_raw_db"] is not None:
                write(out, "floor", row)
                maps += 1
    end = status(link)
    write(out, "final", {**end, "maps": maps, "elapsed_s": time.monotonic() - start})
    errors = ("overflow", "gaps", "bad", "queue_drop", "rx_fifo", "rx_full")
    if any(end[k] != beginning[k] for k in errors) or maps < 1.95 * seconds:
        raise ValueError(f"Lost diagnostics or UART frames: {maps} maps, {end}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", choices=["COM3"], required=True)
    parser.add_argument("--seconds", type=int, default=180)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.seconds < 120:
        parser.error("collect at least two minutes of known-empty data")
    link = Link(args.port, exclusive=True)
    try:
        with args.output.open("x", encoding="utf-8") as out:
            collect(link, out, args.seconds)
    finally:
        link.close()


if __name__ == "__main__":
    main()
