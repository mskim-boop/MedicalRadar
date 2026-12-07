"""Replay recorded TI frames on the ESP32 HRS_HIL build, optionally at capture rate."""
import argparse
import json
import math
import os
from pathlib import Path
import queue
import struct
import sys
import tempfile
import threading
import time
import zlib

from gui_parity import prepare
from verify import BASE, CALIBRATION, MAGIC, read_case, summarize

ROOT = BASE.parent
sys.path.insert(0, str(ROOT / "server"))
from radar_wire import decode
from verify_fall_state import BANDICAM_EXPECTED, bandicam_latch_matches, transitions

TIMING = ("frame", "us", "stack_free", "heap_min", "gaps", "overflows", "bad",
          "history_overruns", "history_peak", "spatial_us", "append_us", "rank_us",
          "breath_us", "heart_us", "vmd_iterations", "front_us", "work_us", "queue_peak", "payload_crc",
          "loop_stack_free", "dsp_stack_free", "helper_stack_free", "helper_vmd_iterations")


def packets(path):
    with path.open("rb") as source:
        while head := source.read(40):
            if len(head) != 40 or head[:8] != MAGIC:
                raise ValueError("invalid TI header")
            size, = struct.unpack_from("<I", head, 12)
            if not 40 <= size <= 16384:
                raise ValueError("TI payload exceeds board packet capacity")
            body = source.read(size-40)
            if len(body) != size-40:
                raise ValueError("truncated TI packet")
            yield head + body


def receive_note(link, prefix, timeout, observe=None, check=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check:
            check()
        link.pump(.002)
        while link.notes:
            note = link.notes.popleft()
            if note.startswith(b"HIL_ERROR"):
                raise RuntimeError(note.decode("ascii"))
            if note.startswith(prefix):
                return note
            if observe:
                observe(note)
    raise TimeoutError(f"no {prefix.decode()} reply from the HIL firmware")


def receive_measurement(link, scenes, timeout, observe=None, check=None):
    note = receive_note(link, b"HI2,", timeout, observe, check)
    timing = dict(zip(TIMING, map(int, note.split(b",")[1:]), strict=True))
    while b"\n" in link.data:
        raw, _, rest = link.data.partition(b"\n")
        link.data = bytearray(rest)
        kind, row = decode(raw)
        frame = row["frame"]
        if kind == b"BP2":
            if frame in scenes or len(scenes) > 64:
                raise ValueError("duplicate or excessive queued BP2 records")
            scenes[frame] = row
            continue
        if kind != b"BV2" or row["vitals_status"] != "ok" or frame != timing["frame"]:
            raise ValueError("unexpected BV2 for HIL timing")
        scene = scenes.pop(frame)
        if (row["vitals_latency_ms"] != timing["us"]/1000 or
                scene["scene_latency_ms"] != timing["front_us"]/1000):
            raise ValueError("scene/vitals latency differs from board timing metadata")
        def field(key):
            value = row[key] if key in row else scene[key]
            return -1 if value is None else (int(value) if isinstance(value, bool) else round(value*10))
        timing["scene_queue_depth"] = scene["vitals_queue_depth"]
        timing.update(fall_state=scene["fall_state"], fall_clear_reason=scene["fall_clear_reason"],
                      **{key: scene[key] for key in ("floor_raw_db", "floor_spread_5s_db", "floor_shape_bp",
                         "floor_excess_bp", "floor_hot_cells", "floor_low_points", "floor_below_points", "floor_standing")})
        return ",".join(map(str, (frame, *(field(key) for key in (
            "heart_bpm", "respiration_per_min", "presence", "fall"))))), timing
    raise ValueError("expected BP2 and BV2 before the HIL timing acknowledgment")


def measure(link, packet, timeout):
    link.cmd(f"HIL FRAME {len(packet)}")
    receive_note(link, b"HIL_RX", 4)
    link.s.write(packet)
    record, timing = receive_measurement(link, {}, timeout)
    if timing["payload_crc"] != zlib.crc32(packet):
        raise ValueError(f"TI bytes corrupted on frame {timing['frame']}")
    return record, timing


def paced_replay(link, raw, timeout, segment, free_run=False):
    """Drive the input at its nominal capture clock, independently of results."""
    link.cmd(f"HIL FREE {len(raw)}" if free_run else f"HIL STREAM {len(raw)} {segment}")
    rx = int(receive_note(link, b"HIL_RXF," if free_run else b"HIL_RX,", 4).split(b",")[1])
    stop = threading.Event()
    started = [0.] * len(raw)
    attempts = [0] * len(raw)
    write_seconds = [0.] * len(raw)
    errors = []
    ack = queue.Queue()
    accepted = complete = 0
    sending = None
    # COM3 is 8N1. A completed USB write need not mean that the UART has
    # serialized the chunk. At 921600, 512 bytes take 5.56 ms, not 0.8 ms.
    wire_seconds_per_byte = 10 / link.s.baudrate

    def route(note):
        nonlocal accepted
        if note == b"HIL_NAK" or note.startswith(b"HIL_ACK,"):
            if note.startswith(b"HIL_ACK,"):
                accepted += 1
            ack.put(note)

    def usb_pause(seconds):
        # On Windows an Event.wait below one scheduler tick can take ~16 ms.
        deadline = time.perf_counter() + seconds
        while not stop.is_set():
            left = deadline - time.perf_counter()
            if left <= 0:
                return False
            if left > .0005:
                time.sleep(left - .0005)
        return True

    def check_writer():
        if errors:
            raise errors[0]

    def writer():
        nonlocal sending
        epoch = time.monotonic()
        try:
            for i, packet in enumerate(raw):
                # After a late retry, do not dump a backlog onto the adapter.
                due = max(epoch + i*.1, started[i-1] + .095) if i else epoch
                if usb_pause(max(0., due - time.monotonic())):
                    return
                started[i] = time.monotonic()
                frame, = struct.unpack_from("<I", packet, 20)
                sending = frame
                expect = f"HIL_ACK,{frame}".encode("ascii")
                envelope = struct.pack("<II", len(packet), zlib.crc32(packet))
                for attempt in range(1 if free_run else 3):
                    attempts[i] = attempt
                    if not free_run:
                        if link.s.write(envelope) != len(envelope):
                            raise OSError("short HIL envelope write")
                        if usb_pause(.003):
                            return
                    # Raw free-run keeps the same UART wire-time pacing, but
                    # sends no envelope and never looks at board ACKs/results.
                    for offset in range(0, len(packet), 512):
                        part = packet[offset:offset+512]
                        began = time.perf_counter()
                        if link.s.write(part) != len(part):
                            raise OSError("short HIL payload write")
                        spent = time.perf_counter() - began
                        write_seconds[i] += spent
                        if usb_pause(max(0., len(part)*wire_seconds_per_byte + .0002 - spent)):
                            return
                    if free_run:
                        break
                    try:
                        got = ack.get(timeout=3)
                    except queue.Empty as error:
                        raise TimeoutError(f"missing capture acknowledgment for frame {frame}") from error
                    if stop.is_set():
                        return
                    if got == expect:
                        break
                    if got != b"HIL_NAK":
                        raise ValueError(f"unexpected capture acknowledgment {got!r} for frame {frame}")
                else:
                    raise OSError(f"repeated USB corruption on frame {frame}")
        except Exception as error:
            errors.append(error)

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    scenes = {}
    try:
        for i in range(len(raw)):
            record, timing = receive_measurement(link, scenes, timeout, None if free_run else route, check_writer)
            if timing["payload_crc"] != zlib.crc32(raw[i]):
                raise ValueError(f"TI bytes corrupted on frame {timing['frame']}")
            timing["usb_rx_bytes"] = rx
            timing["usb_retries"] = attempts[i]
            timing["usb_write_ms"] = round(write_seconds[i]*1000, 3)
            timing["host_ms"] = round((time.monotonic()-started[i])*1000, 3)
            if i:
                timing["offer_interval_ms"] = round((started[i]-started[i-1])*1000, 3)
            complete += 1
            yield record, timing
    except Exception as error:
        raise RuntimeError(f"HIL stream stopped: {complete} verified outputs, {accepted} capture ACKs, "
                           f"last offered frame ID {sending}: {error}") from error
    finally:
        stop.set()
        ack.put(b"STOP")
        thread.join(3)


def replay(link, case, root, limit, profile_crc, timeout, paced, repeat, bandicam=None, free_run=False):
    name, site = case["id"], case["site"]
    if bandicam is None:
        folder = root / name
        rows, _, meta = read_case(folder, case)
        calibration = root / CALIBRATION[site]
        anchor = json.loads((calibration / "metadata.json").read_text(encoding="utf-8"))
        if any(meta[k] != anchor[k] for k in ("radar_pose", "bed_zone", "profile_sha256")):
            raise ValueError(f"{name}: reference geometry/profile differs from its calibration")
    else:
        folder, rows = bandicam
        calibration = folder
    with tempfile.TemporaryDirectory() as t:
        expected = Path(t) / "expected.hrp2"
        prepare(calibration, expected, partition=True)
        crc = struct.unpack_from("<I", expected.read_bytes(), 8)[0]
    mode = site.removeprefix("ceiling_")
    link.data.clear()
    link.cmd(f"HIL START {mode}")
    actual_crc = int(receive_note(link, b"HIL_READY,", 8).split(b",")[1], 16)
    if actual_crc != crc or profile_crc.get(site, crc) != crc:
        raise ValueError(f"{name}: board HRP2 payload CRC {actual_crc:08x} != expected {crc:08x}")
    profile_crc[site] = crc
    target = min(len(rows), limit) if limit else len(rows)
    rows = rows[:target]
    records, times = [], []
    raw = packets(folder / "uart.bin")
    if paced:
        from itertools import islice
        source = list(islice(raw, target))
        if repeat > 1:
            frames = [struct.unpack_from("<I", p, 20)[0] for p in source]
            if any((b-a) % (1 << 32) != 1 for a, b in zip(frames, frames[1:])):
                raise ValueError("stress repeat requires a contiguous source capture")
            source += [packet[:20]+struct.pack("<I", (frames[i]+cycle*target) % (1 << 32))+packet[24:]
                       for cycle in range(1, repeat) for i, packet in enumerate(source)]
        outputs = paced_replay(link, source, timeout, target, free_run)
    else:
        outputs = (measure(link, packet, timeout) for packet in raw)
    for i, (record, stat) in enumerate(outputs, 1):
        records.append(record)
        times.append(stat)
        if i % (100 if repeat == 1 else 300) == 0:
            worst = max(times, key=lambda x: x["us"])
            mean = (sum(x["offer_interval_ms"] for x in times[1:]) / (i-1)) if paced else None
            print(f"{name} {i}/{target*repeat} mean_offer_ms={mean} worst={worst}", file=sys.stderr, flush=True)
        if i == target*repeat:
            break
    comparisons = []
    for repetition in range(repeat):
        output = records[repetition*target:(repetition+1)*target]
        if repetition:
            output = [f"{(int(f)-repetition*target) % (1 << 32)},{extra}"
                      for f, extra in (line.split(",", 1) for line in output)]
        comparisons.append(summarize(rows, output))
    report = comparisons[0].copy()
    if repeat > 1:
        report.update(frames=len(records), repetitions=comparisons,
                      diff={k:sum(r["diff"][k] for r in comparisons) for k in report["diff"]})
    ms = sorted(s["us"] for s in times)
    front = sorted(s["front_us"] for s in times)
    report.update(max_ms=ms[-1]/1000, p99_ms=ms[math.ceil(len(ms)*.99)-1]/1000,
                  stack_free=min(s["stack_free"] for s in times),
                  loop_stack_free=min(s["loop_stack_free"] for s in times),
                  dsp_stack_free=min(s["dsp_stack_free"] for s in times),
                  helper_stack_free=min((s["helper_stack_free"] for s in times if s["helper_stack_free"]), default=0),
                  heap_min=min(s["heap_min"] for s in times), profile_mode=mode,
                  profile_crc=f"{crc:08x}", worst=max(times, key=lambda x: x["us"]),
                  front_max_ms=front[-1]/1000, front_p99_ms=front[math.ceil(len(front)*.99)-1]/1000,
                  dsp_max_ms=max(s["work_us"] for s in times)/1000,
                  stage_max_ms={k:max(s[k+"_us"] for s in times)/1000
                                for k in ("spatial", "append", "rank", "breath", "heart")},
                  queue_peak=max(s["queue_peak"] for s in times))
    for key in ("gaps", "overflows", "bad", "history_overruns", "history_peak"):
        report[key] = max(s[key] for s in times)
    if bandicam is not None:
        occupied_indexes = [i for i, row in enumerate(rows) if row["presence"] == "present"]
        occupied = [times[i] for i in occupied_indexes]
        report["gui_occupied"] = dict(frames=len(occupied),
                                     diff=summarize([rows[i] for i in occupied_indexes],
                                                    [records[i] for i in occupied_indexes])["diff"],
                                     front_max_ms=max(s["front_us"] for s in occupied)/1000,
                                     queue_peak=max(s["queue_peak"] for s in occupied),
                                     history_peak=max(s["history_peak"] for s in occupied))
        report["fall_transitions"] = transitions(times)
        report["fall_state_matches"] = (
            [tuple(t.values()) for t in report["fall_transitions"]] == BANDICAM_EXPECTED and bandicam_latch_matches(times))
        if not report["fall_state_matches"]:
            print(f"{name}: unexpected latch transitions {report['fall_transitions']}", file=sys.stderr)
    if paced:
        intervals = sorted(x["offer_interval_ms"] for x in times[1:])
        report.update(usb_rx_bytes=times[0]["usb_rx_bytes"],
                      usb_retries=sum(x["usb_retries"] for x in times),
                      usb_write_max_ms=max(x["usb_write_ms"] for x in times),
                      host_max_ms=max(x["host_ms"] for x in times),
                      mean_offer_interval_ms=sum(intervals)/len(intervals) if intervals else 0.,
                      max_offer_interval_ms=intervals[-1] if intervals else 0.,
                      p99_offer_interval_ms=intervals[math.ceil(len(intervals)*.99)-1] if intervals else 0.)
    from hrs_link import command
    status = command(link, "profileStatus").decode("ascii")
    values = dict(field.split("=", 1) for field in status.split()[1:])
    stats = ("frames", "queue_drop", "queue_capacity", "dram_free", "dram_min", "largest")
    if free_run:
        stats += ("overflow", "gaps", "rx_fifo", "rx_full", "rx_peak", "rx_stack", "rx_ring")
    report["board_status"] = {k: int(values[k]) for k in stats}
    if (report["board_status"]["frames"] != target*repeat or
            values["state"] != "READY" or values["wire"] not in ("6", "7") or int(values["queue_depth"]) != 0):
        raise ValueError(f"{name}: incomplete HIL run or unready board: {status}")
    return report, times


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port")
    parser.add_argument("--prepare", action="store_true", help="generate the embedded forward fixture, no port opened")
    parser.add_argument("--case", action="append", help="select one or more ceiling cases")
    parser.add_argument("--bandicam", action="store_true",
                        help="replay the complete 2026-12-04 Bandicam recording using its provisioned HRP2")
    parser.add_argument("--free-run", action="store_true",
                        help="send raw Bandicam TI packets at 10 Hz with no frame acknowledgments or retries")
    parser.add_argument("--limit", type=int, help="debug prefix only, never treated as a pass")
    parser.add_argument("--timeout", type=float, default=20, help="seconds to wait for one frame acknowledgment")
    parser.add_argument("--paced", action="store_true", help="send recorded packets at 10 Hz independently of results")
    parser.add_argument("--repeat", type=int, default=1, help="continuous same-boot repeat of one complete paced case")
    parser.add_argument("--max-vitals-ms", type=float, default=1000., help="maximum benchmark result latency")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--timings", type=Path, help="JSON with every board timing sample")
    args = parser.parse_args()
    root = Path(os.environ.get("MEDICALRADAR_SAMPLES", BASE / "samples"))
    if args.prepare:
        output = ROOT / "firmware" / ".pio" / "hil-forward.hrp2"
        output.parent.mkdir(parents=True, exist_ok=True)
        prepare(root / CALIBRATION["ceiling_forward"], output, partition=True)
        print(output)
        return 0
    if not args.port or (args.limit is not None and args.limit < 1):
        parser.error("use --port for board replay and a positive --limit for a diagnostic prefix")
    if args.repeat < 1 or (args.repeat > 1 and (not args.paced or args.limit or len(args.case or ()) != 1)):
        parser.error("repetitions require one full paced case")
    if not math.isfinite(args.max_vitals_ms) or args.max_vitals_ms <= 0:
        parser.error("maximum vitals latency must be a positive finite number")
    if args.bandicam and (args.case or args.limit or args.repeat != 1 or not args.paced):
        parser.error("--bandicam requires one complete --paced replay")
    if args.free_run and not args.bandicam:
        parser.error("--free-run requires --bandicam --paced")
    cases = [c for c in json.loads((BASE / "index.json").read_text(encoding="utf-8"))["cases"]
             if c["site"] in CALIBRATION]
    bandicam = None
    if args.bandicam:
        from verify_bandicam import reference_rows, verify_bundle
        manifest = json.loads((BASE / "bandicam_20261204.json").read_text(encoding="utf-8"))
        record, features = verify_bundle(root / "bandicam_20261204", manifest)
        bandicam = record, reference_rows(features)
        cases = [dict(id=manifest["replay_record"], site="ceiling_centered")]
    if args.case:
        missing = set(args.case) - {c["id"] for c in cases}
        if missing:
            parser.error(f"not a comparable ceiling case: {sorted(missing)}")
        cases = [c for c in cases if c["id"] in args.case]
    from hrs_link import Link
    link = Link(args.port, exclusive=True)
    link.s.timeout = .005
    reports, traces, crcs = {}, {}, {}
    print("HIL calibration: Bandicam installation uses the provisioned slot." if bandicam else
          "HIL calibration: centered cases use the provisioned slot, forward cases use the HIL app's "
          "embedded forward calibration, and wall is excluded.", flush=True)
    try:
        for case in cases:
            name = case["id"]
            reports[name], traces[name] = replay(link, case, root, args.limit, crcs, args.timeout,
                                                args.paced, args.repeat, bandicam, args.free_run)
            print(name, json.dumps(reports[name]), flush=True)
    finally:
        link.close()
        for path, payload in ((args.report, reports), (args.timings, traces)):
            if path:
                path.write_text(json.dumps(payload, indent=2)+"\n", encoding="utf-8")
    return int(bool(args.limit) or any(
        any(r["diff"].values()) or not r.get("fall_state_matches", True) or
        r["front_max_ms"] >= 80 or r["max_ms"] >= args.max_vitals_ms or
        r["stack_free"] < 4096 or r["board_status"]["queue_drop"] or
        (args.free_run and (any(r["board_status"][k] for k in ("overflow", "gaps", "rx_fifo", "rx_full"))
                            or not r["board_status"]["rx_stack"])) or
        (args.paced and not 95 <= r["mean_offer_interval_ms"] <= 105) or
        any(r[k] for k in ("gaps", "overflows", "bad", "history_overruns"))
        for r in reports.values()))


if __name__ == "__main__":
    raise SystemExit(main())
