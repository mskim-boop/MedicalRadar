"""Empty-room (background) learning over Wi-Fi.

The hub records the module's raw TI frames from its TLS stream (8 s to leave the room, then
EMPTY_LEARN_SECONDS of empty room), learns with the same GUI code as the USB pipeline
(installation_setup.learn_background / build_profile), and keeps the new HRP2 in the DB as a
new installation of the same bed with the same values. The module's session is then dropped
so it reconnects with an engine on the new profile. Nothing is written to the module.

Geometry (metres, ceiling mount pointing down): height of the radar, the bed zone
left/right/front/back relative to the radar, margin, and bed height.
Defaults come from the profile the module uses now (geometry_of).

Recordings stay in <db dir>/learn/<serial>_<time>/ (uart.bin, frame_times.csv, metadata.json,
learned.hrp2, result.json).
"""
from datetime import datetime
import json
from pathlib import Path
import struct
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
GEOMETRY = ("height", "left", "right", "front", "back", "margin", "bed_height")
PREP_FRAMES = 80                    # 8 s to leave the detection zone (as the USB pipeline)
FRAME_PERIOD = .1


def geometry_of(profile):
    """Geometry stored in an HRP2 (zone left..margin, bed height; pose z)."""
    if len(profile) < 60 + 9 * 8 or struct.unpack_from("<4s", profile, 44)[0] != b"HGP2":
        raise ValueError("not an HRP2 profile with a geometry block")
    left, right, front, back, margin, bed_height, _x, _y, z = struct.unpack_from("<9d", profile, 60)
    return {"height": z, "left": left, "right": right, "front": front, "back": back,
            "margin": margin, "bed_height": bed_height}


def setup():
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from server import installation_setup
    return installation_setup


class LearnJob(threading.Thread):
    """One learning run of one module; progress is in .status() for the API."""

    def __init__(self, hub, dev, values, installation, root):
        super().__init__(daemon=True, name=f"learn-{dev.serial}")
        self.hub, self.dev, self.values, self.installation = hub, dev, values, installation
        self.setup = setup()
        self.count = PREP_FRAMES + 10 * self.setup.gui()[3]
        self.meta = self.setup.metadata(dev.serial, values)          # validates the geometry
        self.session = root / f"{dev.serial}_{datetime.now():%Y%m%d_%H%M%S}"
        self.session.mkdir(parents=True)
        self.setup.atomic_json(self.session / "metadata.json", self.meta)
        self.raw = (self.session / "uart.bin").open("xb")
        self.times = [("frame", "elapsed_s", "received_utc")]
        self.received, self.previous, self.started = 0, None, None
        self.captured = threading.Event()
        self.lock = threading.RLock()
        self.state, self.message, self.error, self.result = "preparing", "감지 구역에서 나가세요", None, None
        self.created = time.time()

    # ---- called from the hub's session thread ----
    def on_packet(self, packet):
        with self.lock:
            if not self.captured.is_set():
                self._packet(packet)

    def _packet(self, packet):
        frame = struct.unpack_from("<I", packet, 20)[0]
        now = time.monotonic()
        if self.started is None:
            self.started = now
        if self.previous is not None and (frame - self.previous) % (1 << 32) != 1:
            return self.abort(f"프레임이 빠졌습니다 ({self.previous} → {frame}). 다시 학습해 주세요.")
        self.previous = frame
        self.raw.write(packet)
        self.times.append((frame, f"{now - self.started:.6f}", self.setup.utc()))
        self.received += 1
        if self.received <= PREP_FRAMES:
            self.update("preparing", f"감지 구역에서 나가세요 · {(PREP_FRAMES - self.received + 9) // 10}초")
        else:
            self.update("capturing", f"빈방 기록 중 · {(self.count - self.received + 9) // 10}초 남음")
        if self.received >= self.count:
            self.captured.set()

    def on_gap(self):
        self.abort("수신이 끊기거나 깨진 프레임이 있었습니다. 다시 학습해 주세요.")

    def on_closed(self):
        self.abort("모듈 연결이 끊겼습니다. 다시 학습해 주세요.")

    def abort(self, why):
        with self.lock:
            if self.captured.is_set():
                return
            self.error = why
        self.captured.set()

    # ---- job ----
    def update(self, state, message):
        with self.lock:
            self.state, self.message = state, message

    def run(self):
        try:
            if not self.captured.wait(self.count * FRAME_PERIOD + 15):
                self.error = "프레임이 들어오지 않습니다. 모듈 연결을 확인해 주세요."
            self.captured.set()
            self.dev.learn = None                          # stop feeding before the files close
            with self.lock:
                self.raw.close()
            if self.error:
                raise RuntimeError(self.error)
            self.write_times()
            self.update("learning", "학습 중 · 이제 들어와도 됩니다")
            s = self.setup
            s.learn_background(self.session, lambda m: self.update("learning", m))
            image = self.session / "learned.hrp2"
            s.build_profile(self.session, image)
            blob = image.read_bytes()
            stats = s.profile_stats(blob)
            old = None
            try:
                old = s.profile_stats(self.dev.profile_data)
            except ValueError:
                pass
            self.update("applying", "새 프로필 적용 중")
            inst = self.installation
            values = {api: inst.get(col) for api, col in self.hub_fields().items() if inst.get(col) is not None}
            row = self.hub.store.install(self.dev.serial, inst["room"], inst["bed_no"], values, blob, str(image))
            reconnected = self.hub.refresh_profile(self.dev.serial)
            self.result = {"installationId": row.get("id") if isinstance(row, dict) else None,
                           "profileSha": s.logical_identity(blob)["hrp_sha"], "reconnected": reconnected,
                           "floorBaselineDb": round(stats["floor_baseline_db"], 2),
                           "previousFloorBaselineDb": round(old["floor_baseline_db"], 2) if old else None,
                           "frames": self.received, "session": self.session.name}
            self.hub.event(self.dev, "learned", f"{self.session.name} sha={self.result['profileSha'][:16]}")
            self.update("done", "학습 완료 · 새 프로필로 계산합니다")
        except Exception as error:   # noqa: BLE001 - every failure is reported to the dashboard
            self.dev.learn = None
            with self.lock:
                if not self.raw.closed:
                    self.raw.close()
            self.error = self.error or str(error)
            self.hub.event(self.dev, "learn_failed", self.error)
            self.update("failed", self.error)
        finally:
            self.setup.atomic_json(self.session / "result.json", self.status())

    @staticmethod
    def hub_fields():
        from hub_store import FIELDS
        return FIELDS

    def write_times(self):
        import csv
        with (self.session / "frame_times.csv").open("x", newline="", encoding="utf-8") as out:
            csv.writer(out).writerows(self.times)

    def status(self):
        with self.lock:
            total = self.count
            return {"serial": self.dev.serial, "state": self.state, "message": self.message,
                    "error": self.error if self.state == "failed" else None,
                    "frames": self.received, "totalFrames": total,
                    "progress": round(min(self.received, total) / total, 3),
                    "geometry": self.values, "result": self.result,
                    "running": self.state not in ("done", "failed"),
                    "started": datetime.fromtimestamp(self.created).strftime("%Y-%m-%d %H:%M:%S")}
