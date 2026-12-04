"""Build an HRP2 calibration from a completed GUI recording and provision its COM3 data slot."""
import argparse
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from validation.gui_parity import prepare, profile_slot


def write_profile(record, output, *, partition_table=None):
    slot = profile_slot(partition_table)
    with tempfile.TemporaryDirectory() as directory:
        staged = Path(directory) / "profile.hrp2"
        prepare(record, staged, partition=True, partition_table=partition_table)
        blob = staged.read_bytes()
    if len(blob) > slot.size:
        raise ValueError(f"HRP2 blob is {len(blob)} bytes, exceeding the {slot.size}-byte SPIFFS slot")
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        with output.open("xb") as stream:
            stream.write(blob)
    except FileExistsError:
        if output.read_bytes() != blob:
            raise ValueError(f"Refusing to overwrite a different calibration at {output}")
    return slot, len(blob)


def esptool_args(port, offset, output):
    return [sys.executable, "-m", "esptool", "--chip", "esp32", "--no-stub", "--port", port,
            "write-flash", f"{offset:#x}", str(output.resolve())]


def command_line(args):
    if os.name == "nt":
        return "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in args)
    return shlex.join(args)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True, help="Target serial port, for example COM3")
    parser.add_argument("--partition-table", type=Path,
                        help="Explicit partition CSV to use instead of the COM3 build configuration")
    parser.add_argument("--dry-run", action="store_true",
                        help="Build the HRP2 file and print the esptool command without opening the port")
    parser.add_argument("record", type=Path, help="Completed GUI empty-room recording directory")
    parser.add_argument("output", type=Path, help="Path for the generated HRP2 file")
    args = parser.parse_args(argv)
    try:
        slot, size = write_profile(args.record, args.output, partition_table=args.partition_table)
        command = esptool_args(args.port, slot.offset, args.output)
        print(f"HRP2 {size} bytes for SPIFFS at {slot.offset:#x} ({slot.size} bytes)", file=sys.stderr,
              flush=True)
        if args.dry_run:
            print(command_line(command), flush=True)
            return 0
        return subprocess.run(command, check=False, timeout=120).returncode
    except subprocess.TimeoutExpired:
        print("Profile write timed out. Stopped without retrying.", file=sys.stderr, flush=True)
        return 124
    except (OSError, ValueError) as error:
        print(f"Profile provisioning stopped. {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
