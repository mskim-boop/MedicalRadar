"""Exercise short gaps, a longer interruption, and uint32 rollover on a real occupied recording."""
import csv
import os
import shutil
import struct
import tempfile
from pathlib import Path

from gui_parity import DEFAULT_EXE, HERE, build, compare, prepare, reference_rows


def main():
    source = Path(os.environ.get("MEDICALRADAR_SAMPLES", HERE/"samples"))/"lying_forward"
    if not DEFAULT_EXE.exists():
        build(DEFAULT_EXE)
    with tempfile.TemporaryDirectory() as tmp:
        record = Path(tmp)/"lying_with_gaps"
        record.mkdir()
        shutil.copy(source/"metadata.json", record)
        shutil.copytree(source/"background_initial", record/"background_initial")
        profile = Path(tmp)/"installation.bin"
        prepare(record, profile)
        from replay import saved_frames

        # Offset the uint32 frame clock, keeping the raw signal and actual reception times.
        # The wrap happens during occupied tracking. Three missing frames are interpolable,
        # the eleven-frame omission later interrupts continuous presence.
        omitted = set(range(530, 533)) | {655} | set(range(920, 931))
        rows = 0
        with ((source/"reference.csv").open(encoding="utf-8") as times,
              (record/"frame_times.csv").open("w", newline="", encoding="utf-8") as timing,
              (record/"uart.bin").open("wb") as raw):
            writer = csv.writer(timing)
            writer.writerow(["frame", "elapsed_s"])
            for i, ((_, sample), row) in enumerate(zip(
                    saved_frames(source/"uart.bin"), csv.DictReader(times), strict=True)):
                if i in omitted:
                    continue
                frame = (sample["frame"] + 2**32 - 750) & 0xffffffff
                packet = bytearray(sample["raw"])
                struct.pack_into("<I", packet, 20, frame)
                raw.write(packet)
                writer.writerow([frame, row["capture_elapsed_s"]])
                rows += 1
        return int(compare(record, DEFAULT_EXE, profile, reference_rows(record), rows))


if __name__ == "__main__":
    raise SystemExit(main())
