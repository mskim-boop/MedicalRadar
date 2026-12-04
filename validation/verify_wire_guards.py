"""Exercise the shared TI packet and COM3 profile parsers without a serial port."""
import os
from pathlib import Path
import struct
import subprocess
import tempfile

from gui_parity import build, prepare


def main():
    root = Path(os.environ.get("MEDICALRADAR_SAMPLES", Path(__file__).parent / "samples"))
    sample = root / "empty_forward"
    with tempfile.TemporaryDirectory() as temporary:
        d = Path(temporary)
        exe = d / ("wire-test.exe" if os.name == "nt" else "wire-test")
        profile, uart = d / "profile.bin", d / "uart.bin"
        build(exe)
        prepare(sample, profile, partition=True)
        good_profile = profile.read_bytes()
        with (sample / "uart.bin").open("rb") as f:
            header = f.read(40)
            size, = struct.unpack_from("<I", header, 12)
            packet = header + f.read(size-40)
        frame, = struct.unpack_from("<I", header, 20)
        tlvs, = struct.unpack_from("<I", header, 32)

        def run():
            return subprocess.run([str(exe), str(profile), str(uart), "--wire"],
                                  text=True, capture_output=True, check=False)

        def rejected(label, expected):
            result = run()
            if result.returncode == 0 or expected not in result.stderr:
                raise AssertionError(f"{label}: {result.returncode}, {result.stderr}")
            print(label, "rejected")

        uart.write_bytes(packet)
        good = run()
        if good.returncode or good.stdout.splitlines() != [f"{frame},-1,-1,-1,0"]:
            raise AssertionError(f"valid frame: {good.returncode}, {good.stdout}, {good.stderr}")

        body = struct.pack("<II", 0xF0, 1) + b"x" + packet[40:]
        unaligned = bytearray(header + body)
        struct.pack_into("<I", unaligned, 12, len(unaligned))
        struct.pack_into("<I", unaligned, 32, tlvs + 1)
        uart.write_bytes(unaligned)
        got = run()
        if got.returncode or got.stdout != good.stdout:
            raise AssertionError(f"unaligned TLV changed output: {got.stderr}")
        print("valid unaligned TLV matches valid aligned TLV")

        malformed = bytearray(unaligned)
        struct.pack_into("<I", malformed, 44, 0xFFFFFFF8)
        uart.write_bytes(malformed)
        rejected("wraparound TLV length", "invalid TLV")
        uart.write_bytes(packet)
        for name, at in (("profile payload CRC", 49), ("radar digest", 12)):
            damaged = bytearray(good_profile)
            damaged[at] ^= 1
            profile.write_bytes(damaged)
            rejected(name, "invalid HGP2 profile")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
