"""Capture, learn, provision, and restore the COM3 HRP2 installation slot."""
import argparse
from contextlib import ExitStack, closing, suppress
from datetime import datetime, timezone
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from validation.gui_parity import profile_slot
from validation.verify import MAGIC, packets
from server.provision_profile import esptool_args, write_profile
from server.hrs_link import Link, command
from server.radar_wire import decode

GUI = ROOT / "reference_gui"
BACKUPS = Path.home() / "MedicalRadar_backups"
FIELDS = ("height", "left", "right", "front", "back", "margin", "bed_height")
DEFAULT = dict(zip(FIELDS, (2.9, -.4, .4, -1., 1., .8, .3)))
FIXED = dict(x=0., y=0., yaw=0., pitch=-90., roll=0.)
TRANSPORT_BAUD = 921600
READ_TIMEOUT, WRITE_TIMEOUT = 180, 135
SLOT_OFFSET, SLOT_SIZE = 0x3D0000, 0x30000
BACKUP_NAME = re.compile(r"hrp2_\d{8}_\d{6}_\d{6}\.bin\Z")
COUNTERS = ("gaps", "overflow", "bad", "queue_drop", "rx_fifo", "rx_full", "history_overrun")


def gui():
    for base in (GUI, GUI / "combined"):
        if str(base) not in sys.path:
            sys.path.insert(0, str(base))
    from bed_monitor_core import BedMonitorEngine, Installation, installation_ready, EMPTY_LEARN_SECONDS
    from fall_zone import BedZone
    from radar_pose import validate
    from replay import saved_frames
    return BedMonitorEngine, Installation, installation_ready, EMPTY_LEARN_SECONDS, BedZone, validate, saved_frames


def geometry(values):
    *_, BedZone, validate, _ = gui()
    if not isinstance(values, dict) or set(values) != set(FIELDS) or any(isinstance(v, bool) for v in values.values()):
        raise ValueError("설치 높이와 침대 범위 7개 값을 입력하세요.")
    try:
        result = {k: float(values[k]) for k in FIELDS}
    except (TypeError, ValueError) as exc:
        raise ValueError("설치 값은 숫자로 입력하세요.") from exc
    pose = validate({**FIXED, "z": result["height"]})
    zone = BedZone(*(result[k] for k in FIELDS[1:]))
    return result, pose, zone


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def stamp():
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")


def frozen_config():
    text = (ROOT / "server/frozen_sensor_profile.txt").read_text(encoding="utf-8")
    header = (ROOT / "firmware/src/sensor_profile.h").read_text(encoding="utf-8")
    sha, = re.findall(r'SENSOR_PROFILE_SHA256\s+"([0-9a-f]{64})"', header)
    if hashlib.sha256(text.replace("\n", "\r\n").encode("utf-8")).hexdigest() != sha:
        raise ValueError("보관한 레이더 설정과 펌웨어의 고정 설정 SHA-256이 다릅니다.")
    return text, sha


def metadata(port, values):
    from dataclasses import asdict
    _, pose, zone = geometry(values)
    text, sha = frozen_config()
    from fall_lab_core import VERSION, RANGE_STEP
    return dict(fall_lab_version=VERSION, title="HRS 빈방 학습", port=port, started_utc=utc(),
                radar_pose=pose, bed_zone=asdict(zone), profile=text, profile_sha256=sha,
                frame_period_s=.1, range_step_m=RANGE_STEP, iq_transport="bridge",
                complex_layout="range FFT zero-Doppler complex TLV8, 12 channels; not raw ADC",
                timing_basis="host monotonic seconds from experiment start")


def atomic_json(path, record):
    fd, name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(record, out, indent=2, ensure_ascii=False, allow_nan=False)
            out.write("\n")
        Path(name).replace(path)
    finally:
        Path(name).unlink(missing_ok=True)


def check_port(port):
    if port != "COM3":
        raise ValueError("설치 작업은 COM3에서만 지원합니다.")
    if profile_slot() != (SLOT_OFFSET, SLOT_SIZE):
        raise ValueError("앱 설정의 HRP2 슬롯이 확인된 COM3 주소/크기와 다릅니다.")


def install_status(link, *, timeout=6):
    installed = json.loads(command(link, "installationStatus", timeout=timeout))
    _, frozen_sha = frozen_config()
    if installed.get("profile_sha") != frozen_sha:
        raise ValueError("장치의 고정 레이더 프로필이 기대한 버전과 다릅니다.")
    return installed


def fields(reply):
    return dict(word.split("=", 1) for word in reply.decode("ascii").split() if "=" in word)


def status(link, *, timeout=6):
    return fields(command(link, "profileStatus", timeout=timeout))


def unwrap_raw(record):
    if not 44 <= len(record) <= 16384 + 4:
        raise ValueError("크기가 잘못된 원시 USB 레코드")
    packet, crc = record[:-4], struct.unpack_from("<I", record, len(record)-4)[0]
    if crc != zlib.crc32(packet):
        raise ValueError("원시 USB 레코드 CRC32 불일치")
    if packet[:8] != MAGIC or struct.unpack_from("<I", packet, 12)[0] != len(packet):
        raise ValueError("원시 TI 패킷 헤더/크기 불일치")
    return struct.unpack_from("<I", packet, 20)[0], packet


def capture(link, session, count, progress):
    before = status(link)
    if before["radar"] != "RUN":
        raise ValueError("레이더가 실행 중이 아닙니다.")
    link.raw.clear()
    link.data.clear()
    wire_before = tuple(link.channel_bytes)
    command(link, f"CAPTURE_RAW {count}")
    start, previous, received, size = time.monotonic(), None, 0, 0
    previous_progress = None
    try:
        with ExitStack() as stack:
            raw = stack.enter_context((session / "uart.bin").open("xb"))
            times = stack.enter_context((session / "frame_times.csv").open("x", newline="", encoding="utf-8"))
            timing = csv.writer(times)
            timing.writerow(("frame", "elapsed_s", "received_utc"))
            while received < count:
                if time.monotonic() - start > count / 10 + 5 or link.raw_dropped:
                    raise ValueError("USB 원시 프레임 수집 지연 또는 수집용 큐 초과")
                link.pump(.015)
                link.data.clear()
                link.notes.clear()
                link.cli.clear()
                while link.raw:
                    frame, packet = unwrap_raw(link.raw.popleft())
                    if previous is not None and (frame-previous) % (1 << 32) != 1:
                        raise ValueError(f"연속 프레임 누락 {previous} → {frame}")
                    previous = frame
                    received += 1
                    size += len(packet)
                    raw.write(packet)
                    timing.writerow((frame, time.monotonic()-start, utc()))
                    if received <= 80:
                        message = f"준비 중 · 감지 구역에서 나가세요 · {(80-received+9)//10}초"
                    else:
                        message = f"빈방 수집 중 · {received-80}/{count-80} 프레임"
                    if received % 5 == 0 and message != previous_progress:
                        progress(message)
                        previous_progress = message
    except Exception:
        with suppress(Exception):
            command(link, "CAPTURE_RAW 0", timeout=3)
        raise
    wire_bytes = [b-a for a, b in zip(wire_before, link.channel_bytes)]
    duration = time.monotonic() - start
    stats = fields(command(link, "CAPTURE_RAW 0", timeout=3))
    after = status(link)
    if received != count or int(stats["raw_count"]) != count or int(stats["raw_gaps"]) or link.raw_dropped or any(
            int(after[k]) - int(before[k]) for k in COUNTERS):
        raise ValueError(f"빈방 수집 중 손실을 감지했습니다 ({stats}). HRP2를 변경하지 않았습니다.")
    return dict(frames=received, bytes=size, wire_bytes=wire_bytes, seconds=duration,
                wire_bytes_per_s=sum(wire_bytes)/duration, max_baud=TRANSPORT_BAUD, start=before, end=after, **stats)


def learn_background(session, progress=lambda _: None):
    Engine, Installation, ready, _, _, _, saved_frames = gui()
    meta = json.loads((session / "metadata.json").read_text(encoding="utf-8"))
    # Verify contiguous TLV8 I/Q before trusting the GUI's replay parser.
    verified = [frame for frame, _, _, _ in packets(session / "uart.bin")]
    if not verified or any((b-a) % (1 << 32) != 1 for a, b in zip(verified, verified[1:])):
        raise ValueError("학습에 필요한 연속 원본 I/Q가 없습니다.")
    with tempfile.TemporaryDirectory(dir=session) as tmp:
        work = Path(tmp)
        installation = Installation(work / "installation", meta, meta["port"])
        engine = Engine(meta, work / "background", installation=installation)
        engine.change_background("learn_empty")
        with (session / "frame_times.csv").open(encoding="utf-8", newline="") as times:
            timing = list(csv.DictReader(times))
        if len(timing) != len(verified) or any(int(row["frame"]) != expect for expect, row in zip(verified, timing)):
            raise ValueError("원시 TI 프레임과 수신 시각 표가 일치하지 않습니다.")
        for expected, row, (_, frame) in zip(verified, timing, saved_frames(session / "uart.bin"), strict=True):
            if frame["frame"] != expected or frame["heat"] is None:
                raise ValueError("학습 프레임의 순서 또는 I/Q가 올바르지 않습니다.")
            result = engine.process(frame, float(row["elapsed_s"]))
            if result["training_error"]:
                raise ValueError(result["training_error"])
            if engine.saved:
                break
        if not engine.saved or not ready(engine) or "empty" not in engine.occupancy.examples:
            raise ValueError("GUI가 빈방 학습 완료를 확인하지 못했습니다.")
        shutil.copytree(installation.path, session / "background_initial")
    progress("GUI 학습 완료 · HRP2 검증 중")


def build_profile(record, output):
    return write_profile(record, output)


def logical_identity(blob):
    if len(blob) < 44 or blob[:4] != b"HRP2":
        raise ValueError("유효한 HRP2 슬롯 이미지가 아닙니다.")
    size, crc = struct.unpack_from("<II", blob, 4)
    boundary = (44 + size + 3) & ~3
    if (not 16 <= size or boundary > min(len(blob), SLOT_SIZE) or zlib.crc32(blob[44:44+size]) != crc or
            blob[12:44].hex() != frozen_config()[1] or struct.unpack_from("<4sIII", blob, 44) != (b"HGP2", 508, 1, 1)):
        raise ValueError("HRP2 길이, CRC, 센서 설정 또는 천장 형식이 유효하지 않습니다.")
    return dict(hrp_crc=f"{crc:08x}", hrp_sha=hashlib.sha256(blob[:boundary]).hexdigest())


def profile_stats(blob):
    import numpy as np
    logical_identity(blob)
    prefix = 44 + 16 + (6 + 3 + 9)*8
    limits = struct.unpack_from("<ddd", blob, prefix + (68 + 68 + 34)*8)
    arr = np.frombuffer(blob, dtype="<f4", offset=prefix + (68 + 68 + 34 + 3)*8 + 508*12*8, count=34*508)
    start = prefix + (68 + 68 + 34 + 3)*8 + 508*12*8 + 34*508*4 + 4
    n, = struct.unpack_from("<I", blob, start)
    floor = np.frombuffer(blob, dtype="<u2", offset=start + 4, count=n)
    return dict(occupancy_empty=limits[0], occupancy_present=limits[1], occupancy_motion_empty=limits[2],
                floor_cells=n, floor_baseline_db=float(10*np.log10(1+arr[floor].sum(dtype=float))))


def esptool_run(argv, timeout):
    result = subprocess.run(argv, timeout=timeout, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            encoding="utf-8", errors="replace")
    if result.returncode:
        raise RuntimeError(f"esptool 실패 ({result.returncode}): " + " ".join(result.stdout.splitlines()[-4:]))
    return result.stdout


def backup_slot(port, root, installed, progress):
    check_port(port)
    progress("기존 HRP2 슬롯 읽기 · ROM 로더")
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        target = Path(tmp) / "slot.bin"
        esptool_run([sys.executable, "-m", "esptool", "--chip", "esp32", "--no-stub", "--port", port,
                     "read-flash", "--flash-size", "4MB", hex(SLOT_OFFSET), hex(SLOT_SIZE), str(target)], READ_TIMEOUT)
        blob = target.read_bytes()
    if len(blob) != SLOT_SIZE:
        raise ValueError("원래 HRP2 슬롯 백업 길이가 일치하지 않습니다.")
    if installed["configured"] and logical_identity(blob) != {k: installed[k] for k in ("hrp_crc", "hrp_sha")}:
        raise ValueError("장치 보고값과 백업 HRP2가 다릅니다. 아무것도 쓰지 않았습니다.")
    path = root / f"hrp2_{stamp()}.bin"
    with path.open("xb") as out:
        out.write(blob)
        out.flush()
        os.fsync(out.fileno())
    return path


def write_slot(port, path, progress, *, expected=None):
    check_port(port)
    blob = path.read_bytes()
    identity = logical_identity(blob)
    if expected is not None and identity != expected:
        raise ValueError("쓰기 직전 HRP2가 준비한 파일과 다릅니다.")
    if len(blob) > SLOT_SIZE:
        raise ValueError("HRP2가 허용된 데이터 슬롯보다 큽니다.")
    progress("HRP2 데이터 슬롯에만 쓰는 중 · 앱/NVS는 그대로 유지")
    log = esptool_run(esptool_args(port, SLOT_OFFSET, path), WRITE_TIMEOUT)
    if "Hash of data verified" not in log:
        raise RuntimeError("esptool 쓰기 해시 확인을 찾지 못했습니다. 자동으로 재시도하지 않습니다.")
    return identity


def verify_stream(port, expected, *, seconds=7.0):
    with closing(Link(port, exclusive=True)) as link:
        deadline = time.monotonic() + 20
        while True:
            try:
                before = status(link, timeout=2)
                if before.get("state") == "READY" and before.get("radar") == "RUN":
                    break
            except TimeoutError:
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError("재부팅 후 READY/RUN을 확인하지 못했습니다.")
            time.sleep(.2)
        found = install_status(link)
        if not found["configured"] or any(found[k] != v for k, v in expected.items()):
            raise ValueError("장치가 읽어 온 HRP2 CRC 또는 SHA-256이 적용 파일과 다릅니다.")
        link.data.clear()
        recent, previous, begin = None, None, time.monotonic()
        count, known, max_latency = 0, 0, 0.0
        while time.monotonic() - begin < seconds:
            link.pump(.015)
            while b"\n" in link.data:
                line, _, rest = link.data.partition(b"\n")
                link.data = bytearray(rest)
                kind, row = decode(line)
                if kind != b"BP2":
                    continue
                if row["fall_state"] not in (0, 1) or row["fall"] is None:
                    raise ValueError("적용 후 재실/낙상 wire v6 필드가 올바르지 않습니다.")
                frame = row["frame"]
                if previous is not None and (frame-previous) % (1 << 32) != 1:
                    raise ValueError(f"적용 후 프레임 누락 {previous} → {frame}")
                previous = frame
                count += 1
                known += row["presence"] is not None
                max_latency = max(max_latency, row["scene_latency_ms"])
                recent = row
        final = status(link)
        if count < seconds*9.7 or not known or any(int(final[k])-int(before[k]) for k in COUNTERS):
            raise ValueError("적용 후 연속 재실/낙상 스트림을 확인하지 못했습니다.")
        return dict(installation=found, status=final, frames=count, presence_known=known,
                    bp2_max_ms=max_latency, last_scene=recent)


def apply_learned(port, session, installed, info, progress):
    image = session / "learned.hrp2"
    blob = image.read_bytes()
    expected, stats = logical_identity(blob), profile_stats(blob)
    backup = backup_slot(port, session.parent, installed, progress)
    backup_blob = backup.read_bytes()
    info.update(state="writing", backup=backup.name, candidate=expected, new_stats=stats)
    if installed["configured"]:
        info["old_stats"] = profile_stats(backup_blob)
        info["backup_sha"] = hashlib.sha256(backup_blob).hexdigest()
    receipt = session / "application.json"
    atomic_json(receipt, info)
    write_slot(port, image, progress, expected=expected)
    progress("재부팅 후 CRC·SHA 및 실시간 스트림 확인 중")
    info.update(state="applied", verification=verify_stream(port, expected))
    atomic_json(receipt, info)
    return info


def learn_and_apply(port, values, root, progress):
    check_port(port)
    meta = metadata(port, values)
    root.mkdir(parents=True, exist_ok=True)
    session = root / f"learn_{stamp()}"
    session.mkdir()
    atomic_json(session / "metadata.json", meta)
    receipt = session / "application.json"
    info = {"state": "capturing"}
    atomic_json(receipt, info)
    try:
        count = 80 + 10*gui()[3]
        with closing(Link(port, exclusive=True)) as link:
            installed = install_status(link)
            info["capture"] = capture(link, session, count, progress)
        info.update(state="learning", capture_finished_utc=utc())
        atomic_json(receipt, info)
        progress("빈방 수집 완료 · 감지 구역에 돌아와도 됩니다 · GUI 학습 검증 중")
        learn_background(session, progress)
        build_profile(session, session / "learned.hrp2")
        return session, apply_learned(port, session, installed, info, progress)
    except Exception as exc:
        info.update(state="failed", error=str(exc))
        atomic_json(receipt, info)
        raise


def previous_backup(root):
    for session in sorted(root.glob("learn_*"), reverse=True):
        try:
            info = json.loads((session / "application.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        name, sha = info.get("backup", ""), info.get("backup_sha", "")
        if not BACKUP_NAME.fullmatch(name) or not re.fullmatch(r"[a-f0-9]{64}", sha):
            continue
        path = root / name
        if not path.is_symlink() and path.is_file() and path.stat().st_size == SLOT_SIZE and hashlib.sha256(path.read_bytes()).hexdigest() == sha:
            return path
    return None


def restore(port, root, progress):
    backup = previous_backup(root)
    if backup is None:
        raise ValueError("검증된 이전 HRP2 백업이 없습니다.")
    expected = write_slot(port, backup, progress)
    result = verify_stream(port, expected)
    atomic_json(root / f"restore_{stamp()}.json", dict(backup=backup.name, result=result))
    return backup, result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from-record", required=True, type=Path, help="existing complete GUI recording")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    build_profile(args.from_record, args.output)
    print(json.dumps(logical_identity(args.output.read_bytes())))


if __name__ == "__main__":
    main()
