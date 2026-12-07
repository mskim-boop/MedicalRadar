"""Exercise the shared TI packet and COM3 profile parsers without a serial port."""
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import zlib

from gui_parity import build, prepare
from verify import compiler_path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
from radar_wire import decode


def test_scene_records():
    def wired(body):
        body = body.encode("ascii")
        return body + f"*{zlib.crc32(body):08x}\n".encode("ascii")

    for fields, state, reason in (("1,0,0", None, None), ("1,0,0,1,0", 1, None),
                                  ("0,0,0,0,1", 0, "presence"), ("0,0,0,0,2", 0, "floor_quiet")):
        _, row = decode(wired(f"BP2,4294967295,-1,{fields}"))
        assert (row["fall_state"], row["fall_clear_reason"]) == (state, reason)
    for line in [wired(f"BP2,7,-1,{fields}") for fields in
                 ("1,0,0,1", "1,0,0,2,0", "1,0,0,0,0", "0,0,0,0,3", "0,0,0,1,2", "-1,0,0,1,0")] + [
            wired("BV2,7,-1,-1,0,0,0,2"), wired("BP2,7,-1,1,0,0,1,0").replace(b",1,0*", b",0,0*")]:
        try:
            decode(line)
        except ValueError:
            pass
        else:
            raise AssertionError(f"malformed wire record accepted: {line!r}")
    _, new = decode(wired("BP2,7,0,0,3300,1,1,0,7288,15"))
    assert (new["floor_raw_db"], new["floor_spread_5s_db"]) == (72.88, .15)
    _, warm = decode(wired("BP2,7,0,0,3300,1,1,0,7288,-1"))
    assert (warm["floor_raw_db"], warm["floor_spread_5s_db"]) == (72.88, None)
    _, between = decode(wired("BP2,7,0,0,3300,1,1,0,-1,-1"))
    assert between["floor_raw_db"] is between["floor_spread_5s_db"] is None
    for fields in ("-1,15", "-2,-1", "30,-2", "32768,1", "30,32768"):
        try:
            decode(wired(f"BP2,7,0,0,3300,1,1,0,{fields}"))
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted invalid floor diagnostics: {fields}")
    _, current = decode(wired("BP2,5,0,0,22000,1,1,0,7218,2,3600,1980,68,2,1,0"))
    assert current["floor_shape_bp"] == 3600 and current["floor_excess_bp"] == 1980
    assert current["floor_low_points"] == 2 and current["floor_below_points"] == 1 and not current["floor_standing"]
    for suffix in ("10001,0,5,1,0,1", "100,100,-1,1,0,1", "100,100,5,513,0,1", "100,100,5,2,0,2"):
        try:
            decode(wired(f"BP2,5,0,0,22000,1,1,0,7218,2,{suffix}"))
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted invalid v5 evidence: {suffix}")
    print("valid legacy/v3 scene records, malformed arities, latch/reason invariants and CRC checked")


def main():
    test_scene_records()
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
        compiler = compiler_path()
        env = dict(os.environ, PATH=str(compiler.parent) + os.pathsep + os.environ["PATH"])
        latch = d / "fall_latch.exe"
        subprocess.run([str(compiler), "-std=c++17", str(ROOT/"validation/native/fall_latch.cpp"),
                        str(ROOT/"firmware/gui_parity/spatial.cpp"),
                        str(ROOT/"firmware/src/empty_power_fall.c"), "-o", str(latch)], env=env, check=True)
        subprocess.run([str(latch)], env=env, check=True)
        print("fall latch self-test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
