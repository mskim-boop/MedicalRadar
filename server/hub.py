"""MedicalRadar hub: many HRS modules over Wi-Fi, one PC.

Every module runs the Wi-Fi bridge app (firmware/wifi) and connects with
TLS-PSK. The hub identifies each connection by its serial (C:serialStatus),
starts one GUI-parity engine per serial with that room's HRP2, and produces
the 1 Hz summary per module.

  python -B server/hub.py --bind 192.168.0.4 --key-file KEY --profiles DIR [--default-profile HRP2]

Wireless firmware update: server/hub_ota.py (POST /api/ota).

Profiles: DIR/<serial>.hrp2 (the HRP2 installed on that module), else
--default-profile. A legacy single-module R8BR feed (USB wire 7) stays on
socket://127.0.0.1:55012 for the existing monitor, dashboard and hr_compare;
--legacy-serial picks the module (default: the first one connected).
"""
import argparse
import queue
import select
import socket
import ssl
import struct
import subprocess
import sys
import threading
import json
import time
import zlib
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import serials  # noqa: E402
from hub_api import Api, serve  # noqa: E402
from hub_ota import OtaJob, check_image  # noqa: E402
from hub_store import DEFAULT_DB, Store, hrp2_sha  # noqa: E402
from wifi_gateway import (CIPHER, DEFAULT_PORT, ENGINE, FALL_LATCHED, IDENTITY, LOCAL_PORT,  # noqa: E402
                          VITALS_HOLD, crc_line, key_bytes, read_record, record)

# The radar runs at 10 frames/s. Wi-Fi stalls of a few seconds are common on site
# (HRS-2026-0003, 2026-12-12/14: 37 receive holes over 2 s and ~30 reconnects in 10 minutes
# while the engine kept the bed occupied). Keep showing the bed through a stall, and keep the
# session open, instead of flashing 측정 대기.
SHOW_HOLD = 5.0          # a bed keeps its last state this long after its last frame
LINK_IDLE = 10.0         # a session ends after this long without any data from the module
HELLO_TIMEOUT = 5.0      # serialStatus must answer within this
# A dashboard command (Wi-Fi scan, learning, update) that finds its module between two connections
# waits this long for it to come back instead of failing at once. On site a module drops and
# reconnects within seconds many times an hour in the daytime (HRS-2026-0003, 2026-12-15 08:45-11:31:
# 201 disconnects, most back within 5 s), so a press in such a moment was refused as "not connected".
RECONNECT_WAIT = 15.0
PRESENCE = {1: "재실", 0: "공실", -1: "판정중"}
CLEAR_REASON = {2: "presence", 3: "floor_quiet", 4: "standing", 5: "manual"}


class TlsStream:
    """One module's TLS connection, shared by its session reader and command senders.

    An OpenSSL connection must not be read and written by two threads at once, so
    every read and write takes one lock; the reader waits for data outside it.
    """
    POLL = 0.05

    def __init__(self, tls, idle):
        self.tls, self.idle, self.lock, self.buffer = tls, idle, threading.Lock(), bytearray()
        self.quiet_until = 0.0   # monotonic time until which silence is expected (Wi-Fi scan)
        self.ended = threading.Event()   # set when the session reading this stream has cleaned up
        self.accepted = time.monotonic()  # when the module opened this connection

    def abort(self):
        """End the session from another thread: its reader sees the connection close."""
        try:
            socket.socket.shutdown(self.tls, socket.SHUT_RDWR)
        except OSError:
            pass

    def _recv(self):
        self.tls.setblocking(False)
        try:
            return self.tls.recv(65536)
        except (ssl.SSLWantReadError, BlockingIOError):
            return None

    def poll(self):
        with self.lock:
            if self.tls.pending():
                return self._recv()
        if not select.select([self.tls], [], [], self.POLL)[0]:
            return None
        with self.lock:
            return self._recv()

    def read(self, n):
        deadline = time.monotonic() + self.idle
        while len(self.buffer) < n:
            chunk = self.poll()
            if chunk == b"":
                break
            if chunk:
                self.buffer += chunk
                deadline = time.monotonic() + self.idle
            elif time.monotonic() > max(deadline, self.quiet_until):
                raise TimeoutError("The read operation timed out")
        out = bytes(self.buffer[:n])
        del self.buffer[:n]
        return out

    def sendall(self, data):
        with self.lock:
            self.tls.settimeout(5)
            self.tls.sendall(data)


class Device:
    """One module: its engine, live state and (when connected) TLS session."""

    def __init__(self, hub, serial, profile):
        self.hub, self.serial, self.profile = hub, serial, Path(profile)
        self.profile_data = self.profile.read_bytes()
        self.profile_sha = hrp2_sha(self.profile_data)
        self.engine_lock = threading.Lock()
        self.send_lock = threading.Lock()
        self.tls = None
        self.address = None
        self.mac = None
        self.frames = self.gaps = self.crc_errors = self.bad = self.sessions = 0
        self.presence = -1
        self.fall_code = 0
        self.heart = self.breath = None
        self.heart_at = self.breath_at = self.last_frame_at = 0.0
        self.ack_waiters = []
        self.fields = {}          # last serialStatus (part, ota, build, proto ...)
        self.ota = None           # running OtaJob
        self.learn = None         # running LearnJob (empty-room learning)
        self.wifi = {}            # last C:WIFI_STATUS (hub_wifi.py)
        self.wifi_push = None     # (list id, monotonic time) of a Wi-Fi list sent and not yet answered
        self.wifi_scan = None     # {event, result} of a C:WIFI_SCAN waiting for its answer
        self.hub_push = None      # ("a.b.c.d:port", monotonic time) of a hub address sent, not answered
        self.closing = False
        self.engine_level = 1     # fall sensitivity the engine confirmed (LEVEL line)
        self.engine = self.spawn_engine(hub.engine_path())
        threading.Thread(target=self.engine_reader, args=(self.engine,), daemon=True, name=f"engine-{serial}").start()

    # ---- engine ----
    def spawn_engine(self, exe):
        engine = subprocess.Popen([str(exe), str(self.profile)], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        ready = engine.stdout.readline().decode("ascii", errors="replace").strip()
        if not ready.startswith("READY,"):
            engine.kill()
            raise RuntimeError(f"{self.serial} engine failed: {ready}")
        if self.hub.fall_level != 1:   # level 1 is every engine's default (older engines know no 'L')
            engine.stdin.write(b"L" + struct.pack("<I", 1) + bytes([self.hub.fall_level]))
            engine.stdin.flush()
        return engine

    def restart_engine(self, exe):
        """Run this module on [exe] from now on (hub_engine.py); the fall state carries over."""
        engine = self.spawn_engine(exe)
        with self.engine_lock:
            old, self.engine = self.engine, engine
            engine.stdin.write(b"R" + struct.pack("<I", 1) + bytes([self.fall_code]))
            engine.stdin.write(b"G" + struct.pack("<I", 0))
            engine.stdin.flush()
        threading.Thread(target=self.engine_reader, args=(engine,), daemon=True, name=f"engine-{self.serial}").start()
        old.kill()
        for pipe in (old.stdin, old.stdout):
            try:
                pipe.close()
            except OSError:
                pass      # unflushed input of a dead engine

    def engine_send(self, kind, payload=b""):
        with self.engine_lock:
            try:
                self.engine.stdin.write(kind + struct.pack("<I", len(payload)) + payload)
                self.engine.stdin.flush()
            except OSError:
                pass          # the engine process stopped: hub_engine.py restarts it within seconds

    def restore_fall(self, code):
        self.fall_code = code if 0 <= code <= 5 else FALL_LATCHED
        self.engine_send(b"R", bytes([self.fall_code]))

    def engine_reader(self, engine):
        for raw in engine.stdout:
            if engine is not self.engine:
                break         # replaced by restart_engine
            line = raw.decode("ascii", errors="replace").strip()
            kind, _, rest = line.partition(",")
            if kind == "BP2":
                self.presence = int(rest.split(",")[1])
                self.hub.legacy_line(self, line)
            elif kind == "BV2":
                fields, now = rest.split(","), time.monotonic()
                if int(fields[1]) > 0:
                    self.heart, self.heart_at = int(fields[1]), now
                if int(fields[2]) > 0:
                    self.breath, self.breath_at = int(fields[2]), now
                self.hub.legacy_line(self, line)
            elif kind == "FC":
                self.fall_changed(int(rest))
            elif kind == "LEVEL":
                self.engine_level = int(rest)   # the engine took the fall sensitivity
            elif kind == "ACK":
                for waiter in self.ack_waiters:
                    waiter.put(rest)
                self.ack_waiters.clear()
            elif kind == "ERR":
                self.bad += 1
            if self.hub.recorder is not None:
                self.hub.recorder.line(self, line)

    def fall_changed(self, code):
        if code == self.fall_code:
            return
        old, self.fall_code = self.fall_code, code
        if code == FALL_LATCHED:
            self.hub.event(self, "fall_suspected", "")
            if self.hub.recorder is not None:
                self.hub.recorder.keep(self, "fall_suspected")
        elif old == FALL_LATCHED:
            self.hub.event(self, "fall_cleared", CLEAR_REASON.get(code, str(code)))
        self.command(f"C:SET_FALL {code}")  # the module NVS keeps the latch for the USB app

    def fall_ack(self):
        waiter = queue.Queue()
        self.ack_waiters.append(waiter)
        self.engine_send(b"A")
        try:
            return waiter.get(timeout=2)
        except queue.Empty:
            return None

    # ---- live state ----
    def online(self, now=None):
        """Frames arrived within SHOW_HOLD (also across a reconnect in progress)."""
        return self.last_frame_at > 0 and (now or time.monotonic()) - self.last_frame_at <= SHOW_HOLD

    def summary(self, now, wall):
        """The SUM1 row (same rules as the USB firmware), or None once no frames arrived for SHOW_HOLD."""
        if not self.online(now):
            return None
        empty = self.presence == 0
        heart = self.heart / 10 if not empty and self.heart and now - self.heart_at <= VITALS_HOLD else None
        breath = self.breath / 10 if not empty and self.breath and now - self.breath_at <= VITALS_HOLD else None
        return {"serial": self.serial, "date": f"{wall:%Y-%m-%d}", "time": f"{wall:%H:%M:%S}",
                "presence": PRESENCE.get(self.presence, "판정중"), "heart_bpm": heart, "respiration_per_min": breath,
                "fall": self.fall_code == FALL_LATCHED}

    def command(self, line):
        with self.send_lock:
            if self.tls is None:
                return False
            try:
                self.tls.sendall((line + "\n").encode("ascii"))
                return True
            except OSError:
                return False

    def wifi_busy(self):
        from hub_wifi import PUSH_WAIT
        now = time.monotonic()
        return any(push and now - push[1] < PUSH_WAIT for push in (self.wifi_push, self.hub_push))

    def close(self):
        self.closing = True
        self.engine.kill()


class Hub:
    def __init__(self, profiles, default_profile=None, legacy_serial=None, store=None, recorder=None):
        self.recorder = recorder  # hub_record.Recorder: rolling raw frames for replaying alarms
        self.profiles = Path(profiles) if profiles else None
        self.default_profile = Path(default_profile) if default_profile else None
        self.legacy_serial = serials.canonical(legacy_serial)
        self.store = store
        self.lock = threading.Lock()
        self.rename_files()
        self.devices = {}
        self.latest = {}          # serial -> last 1 Hz summary row
        self.clients = []
        self.seq = 0
        self.ota_jobs = {}        # serial -> last OtaJob
        self.learn_jobs = {}      # serial -> last LearnJob
        self.rollout = None       # last hospital-wide update (hub_rollout.py)
        self.engines = None       # hub_engine.EngineStore: the engine build the modules run (None = the kit's)
        self.fall_level = 1       # fall sensitivity 1-4 for every module (전체 설정; live.cpp 'L')
        self.fall_level_file = None
        from hub_wifi import WifiSync
        self.wifi = WifiSync(self)
        threading.Thread(target=self.tick_loop, daemon=True, name="tick").start()

    # ---- engine ----
    def engine_path(self):
        return self.engines.path() if self.engines is not None else ENGINE

    def load_fall_level(self, path):
        self.fall_level_file = Path(path)
        try:
            level = int(json.loads(self.fall_level_file.read_text(encoding="utf-8"))["level"])
            self.fall_level = level if 1 <= level <= 4 else 1
        except (OSError, ValueError, KeyError, TypeError):
            self.fall_level = 1

    def set_fall_level(self, level):
        """Fall sensitivity for every module from now on (dashboard 전체 설정), kept across restarts."""
        if isinstance(level, bool) or not isinstance(level, int) or not 1 <= level <= 4:
            raise ValueError("level must be 1, 2, 3 or 4")
        self.fall_level = level
        if self.fall_level_file is not None:
            part = self.fall_level_file.with_suffix(".part")
            part.write_text(json.dumps({"level": level}), encoding="utf-8")
            part.replace(self.fall_level_file)
        with self.lock:
            devices = list(self.devices.values())
        for dev in devices:
            dev.engine_send(b"L", bytes([level]))
        print(f"{datetime.now():%H:%M:%S} fall sensitivity {level}", flush=True)
        return {"level": level}

    def switch_engine(self, exe):
        """Restart every module's engine on [exe] (hub_engine.py checked it first)."""
        with self.lock:
            devices = list(self.devices.values())
        for dev in devices:
            try:
                dev.restart_engine(exe)
            except Exception as error:  # noqa: BLE001 - keep the others going; the watchdog retries
                print(f"{dev.serial} engine switch failed: {error}", flush=True)

    # ---- devices ----
    def rename_files(self):
        """Profiles DIR/HRS-*.hrp2 and raw recordings raw/HRS-* take the module's JCC name (serials.py), once."""
        moves = []
        if self.profiles and self.profiles.is_dir():
            moves += [(f, f.with_name(serials.canonical(f.stem) + f.suffix)) for f in self.profiles.glob("HRS-*.hrp2")]
        if self.recorder is not None and self.recorder.root.is_dir():
            moves += [(d, d.with_name(serials.canonical(d.name))) for d in self.recorder.root.glob("HRS-*") if d.is_dir()]
        for old, new in moves:
            if not new.exists():
                old.rename(new)
                print(f"renamed {old} -> {new.name}", flush=True)

    def profile_for(self, serial):
        """HRP2 for a module: its installation's profile in the DB, else DIR/<serial>.hrp2, else the default."""
        found = self.store.installation_profile(serial) if hasattr(self.store, "installation_profile") else None
        if found:
            sha, data = found
            cache = self.store.path.parent / "profile-cache" / f"{sha}.hrp2"   # the engine reads a file
            if not cache.is_file():
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_bytes(data)
            return cache
        if self.profiles and (self.profiles / f"{serial}.hrp2").is_file():
            return self.profiles / f"{serial}.hrp2"
        return self.default_profile or self.starter_profile()

    def starter_profile(self):
        """A new module with no profile yet still connects (so it can be installed and learn its room):
        DIR/default.hrp2, else the newest profile in DIR. Its numbers mean little until empty-room learning."""
        if not self.profiles or not self.profiles.is_dir():
            return None
        if (self.profiles / "default.hrp2").is_file():
            return self.profiles / "default.hrp2"
        found = sorted(self.profiles.glob("*.hrp2"), key=lambda f: f.stat().st_mtime, reverse=True)
        return found[0] if found else None

    def device(self, serial):
        """The module's Device; a disconnected one is rebuilt when its profile changed (new installation)."""
        profile = self.profile_for(serial)
        if profile is None:
            raise RuntimeError(f"{serial}: no HRP2 profile (install one, or {self.profiles}/{serial}.hrp2)")
        with self.lock:
            dev = self.devices.get(serial)
        if dev is not None and dev.tls is None and dev.ota is None and dev.profile_sha != hrp2_sha(profile.read_bytes()):
            self.event(dev, "profile_changed", f"{dev.profile_sha[:16]} -> {profile.name}")
            dev.close()
            with self.lock:
                self.devices.pop(serial, None)
            dev = None
        if dev is None:
            dev = Device(self, serial, profile)
            with self.lock:
                dev = self.devices.setdefault(serial, dev)
        return dev

    def refresh_profile(self, serial):
        """After a new installation profile: drop the module's session so it reconnects with that profile."""
        with self.lock:
            dev = self.devices.get(serial)
        if dev is None or dev.tls is None or dev.ota is not None:
            return False
        found = self.store.installation_profile(serial) if hasattr(self.store, "installation_profile") else None
        if not found or found[0] == dev.profile_sha:
            return False
        try:
            dev.tls.tls.shutdown(socket.SHUT_RDWR)   # the module reconnects within ~2 s
        except OSError:
            pass
        return True

    def connected(self, serial, wait=RECONNECT_WAIT):
        """The module's Device once it has a live session; waits up to [wait] s for a reconnect.
        A module that has not connected since the hub started is not waited for."""
        deadline = time.monotonic() + wait
        while True:
            with self.lock:
                dev = self.devices.get(serial)
            if dev is None:
                return None
            if dev.tls is not None:
                return dev
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.2)

    def start_ota(self, serial, path, data=None):
        """Update one module with the image at [path] ([data]: its bytes, already read)."""
        dev = self.connected(serial)
        if dev is None:
            raise LookupError("module is not connected")
        if dev.fields.get("proto") != "HRS_OTA_V1":
            raise ValueError("the module's firmware has no wireless update yet; flash it once with a cable")
        if dev.ota is not None:
            raise ValueError("an update of this module is already running")
        if dev.learn is not None:
            raise ValueError("empty-room learning of this module is running")
        if dev.wifi_busy():
            raise ValueError("a Wi-Fi change of this module is in progress")
        if data is None:
            try:
                data = Path(path).read_bytes()
            except OSError as error:
                raise ValueError(f"cannot read {path}: {error.strerror}") from None
        check_image(data)
        job = OtaJob(self, dev, data, Path(path).name)
        dev.ota = self.ota_jobs[serial] = job
        job.start()
        return job.status()

    def start_rollout(self, path):
        """Update every module the hub knows, one after another (hub_rollout.py)."""
        from hub_rollout import Rollout
        if self.store is None:
            raise ValueError("the hub runs without a database; update the modules one by one")
        with self.lock:
            if self.rollout is not None and self.rollout.running:
                raise ValueError("a hospital-wide update is already running")
        rollout = Rollout(self, self.store, path)
        with self.lock:
            self.rollout = rollout
        rollout.start()
        return rollout.status()

    def start_learn(self, serial, geometry=None):
        """Empty-room learning of an installed, connected module (hub_learn.py)."""
        from hub_learn import LearnJob, geometry_of
        dev = self.connected(serial)
        if dev is None:
            raise LookupError("module is not connected")
        if dev.ota is not None or dev.learn is not None:
            raise ValueError("an update or a learning run of this module is already running")
        if dev.wifi_busy():
            raise ValueError("a Wi-Fi change of this module is in progress")
        current = self.store.installations(serial=serial, current=True) if self.store else []
        if not current:
            raise ValueError("install the module on a bed first")
        values = {**geometry_of(dev.profile_data), **(geometry or {})}
        job = LearnJob(self, dev, values, current[0], self.store.path.parent / "learn")
        dev.learn = self.learn_jobs[serial] = job
        self.event(dev, "learn_started", " ".join(f"{k}={v:g}" for k, v in values.items()))
        job.start()
        return job.status()

    def event(self, dev, kind, detail):
        print(f"{datetime.now():%H:%M:%S} {dev.serial} {kind} {detail}", flush=True)
        if self.store:
            self.store.event(dev.serial, kind, detail)

    def tick_loop(self):
        while True:
            time.sleep(1 - time.time() % 1)
            now, wall = time.monotonic(), datetime.now()
            with self.lock:
                devices = list(self.devices.values())
            rows = [row for dev in devices if (row := dev.summary(now, wall))]
            self.wifi.poll(devices, wall)
            with self.lock:
                self.latest.update((row["serial"], row) for row in rows)
            if self.store and rows:
                self.store.measurements(rows)
                if wall.second % 10 == 0:
                    self.store.touch([row["serial"] for row in rows])
            legacy = self.legacy_device()
            for row in rows:
                if legacy is not None and row["serial"] == legacy.serial:
                    fmt = lambda v: "-" if v is None else f"{v:.1f}"  # noqa: E731
                    self.broadcast(2, crc_line(f"SUM1,{row['date']},{row['time']},{row['serial']},{row['presence']},"
                                               f"{fmt(row['heart_bpm'])},{fmt(row['respiration_per_min'])},"
                                               f"{'낙상의심' if row['fall'] else '정상'}"))

    # ---- TLS side ----
    def hello(self, stream):
        """Ask the module who it is; return (serial, fields) or raise."""
        stream.sendall(b"C:serialStatus\n")
        deadline = time.monotonic() + HELLO_TIMEOUT
        while time.monotonic() < deadline:
            rec = read_record(stream)
            if rec is None:
                raise EOFError("closed before serialStatus")
            channel, _, payload = rec
            if channel == 1 and payload.startswith(b"serialStatus"):
                text = payload.decode("ascii", errors="replace")
                fields = dict(p.split("=", 1) for p in text.split() if "=" in p)
                if fields.get("serial"):
                    return serials.canonical(fields["serial"]), fields
        raise TimeoutError("no serialStatus")

    def session(self, tls, address):
        stream = TlsStream(tls, LINK_IDLE)
        serial, fields = self.hello(stream)
        dev = self.device(serial)
        with dev.send_lock:
            old = dev.tls
        same_module = old is not None and fields.get("mac") and fields.get("mac") == dev.mac
        if same_module and stream.accepted < old.accepted:
            # An older connection attempt of the module answered only now, after a newer one already
            # took over (2026-12-15: 9 times a stale attempt ended the fresh session and then itself).
            raise RuntimeError(f"{serial}: an older connection answered late; keeping the newer one")
        if same_module:
            # The same module reconnects while its old session still waits out LINK_IDLE (the module
            # gave up on a stalled link first). Without this the module is refused for up to 10 s
            # at every reconnect (2026-12-14 13:21-13:36: 180 refusals, 측정 대기 for minutes).
            print(f"{serial} reconnected from {address}; ending its previous session", flush=True)
            old.abort()
            if not old.ended.wait(HELLO_TIMEOUT):
                print(f"{serial} previous session did not end in time; replacing it", flush=True)
        with dev.send_lock:
            if dev.tls is not None and not (same_module and dev.tls is old):
                raise RuntimeError(f"{serial} is already connected from {dev.address}; check duplicate serials")
            dev.tls, dev.address, dev.mac = stream, address, fields.get("mac")
            dev.fields = fields
        dev.sessions += 1
        if fields.get("fall", "").isdigit():
            dev.fall_code = int(fields["fall"])
            dev.engine_send(b"R", bytes([dev.fall_code]))
        dev.engine_send(b"G")
        if self.recorder is not None:
            self.recorder.gap(dev, f"connected fall={dev.fall_code}")
        if self.legacy_serial is None:
            self.legacy_serial = serial
        if self.store:
            self.store.device_seen(serial, dev.mac, address, str(dev.profile), dev.profile_sha, dev.profile_data)
        self.event(dev, "connected", address)
        if serials.old(fields["serial"]) and serials.numbered(serial) and fields.get("provisional") == "0":
            dev.command(f"C:SET_SERIAL {serial}")    # store the JCC number in the module (firmware that takes it)
        if dev.ota is not None:
            dev.ota.on_hello(fields)
        dev.command("C:WIFI_STATUS")      # Wi-Fi list and signal; the hub may bring the list up to date
        last_seq = None
        try:
            while (rec := read_record(stream)) is not None:
                channel, seq, payload = rec
                if last_seq is not None and seq != (last_seq + 1) & 0xFFFFFFFF:
                    dev.gaps += 1
                    dev.engine_send(b"G")
                    if self.recorder is not None:
                        self.recorder.gap(dev, "sequence")
                    if (job := dev.learn) is not None:
                        job.on_gap()
                last_seq = seq
                if channel == 3:
                    packet, crc = payload[:-4], struct.unpack("<I", payload[-4:])[0]
                    if zlib.crc32(packet) != crc:
                        dev.crc_errors += 1
                        dev.engine_send(b"G")
                        if self.recorder is not None:
                            self.recorder.gap(dev, "crc")
                        if (job := dev.learn) is not None:
                            job.on_gap()
                        continue
                    dev.frames += 1
                    dev.last_frame_at = time.monotonic()
                    dev.engine_send(b"P", packet)
                    if self.recorder is not None:
                        self.recorder.packet(dev, packet)
                    if (job := dev.learn) is not None:
                        job.on_packet(packet)
                elif channel in (0, 1) and payload.startswith(b"OTA_"):
                    if payload.startswith(b"OTA_CONFIRMED"):
                        dev.fields = {**dev.fields, "ota": "ok"}
                    if (job := dev.ota) is not None:
                        job.on_record(channel, payload)
                elif channel == 1 and payload.startswith(b"WIFI_SCAN"):
                    self.wifi.on_scan(dev, payload)
                elif channel == 1 and payload.startswith(b"WIFI_STATUS"):
                    self.wifi.on_status(dev, payload)
                elif channel == 1 and payload.startswith(b"WIFI_NETS"):
                    self.wifi.on_reply(dev, payload)
                elif channel == 1 and payload.startswith(b"SET_SERIAL"):
                    lines = payload.decode("ascii", errors="replace").splitlines()
                    if "Done" in lines:
                        dev.fields = {**dev.fields, "serial": serial}
                        self.event(dev, "serial_stored", f"{fields['serial']} -> {serial}")
                    else:
                        self.event(dev, "serial_store_refused", " ".join(lines[1:2]) or "no reply")
                elif channel == 1 and payload.startswith(b"HUB_ADDR"):
                    self.wifi.on_hub_reply(dev, payload)
                elif channel == 0 and payload.startswith(b"WIFI_NETS_CONFIRMED"):
                    dev.command("C:WIFI_STATUS")
                elif self.legacy_device() is dev:
                    self.broadcast(channel, payload)
        finally:
            with dev.send_lock:
                current = dev.tls is stream
                if current:
                    dev.tls = None
            if current:          # else a newer session of the same module took over: leave it alone
                dev.engine_send(b"G")
                if self.recorder is not None:
                    self.recorder.gap(dev, "disconnected")
                # The bed keeps its state for SHOW_HOLD: a quick reconnect continues where it left off
                # (the engine bridges the gap); a longer silence ends the row in summary().
                self.event(dev, "disconnected", address)
                if dev.ota is not None:
                    dev.ota.on_closed()
                if (job := dev.learn) is not None:
                    job.on_closed()
            stream.ended.set()

    def listen(self, bind, port, key):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_2
        context.set_ciphers(CIPHER)
        context.set_psk_server_callback(lambda identity: key if identity == IDENTITY else b"")
        with socket.create_server((bind, port)) as server:
            print(f"JcomsCare hub listening {bind}:{port}", flush=True)
            while True:
                connection, address = server.accept()
                threading.Thread(target=self.accept, args=(context, connection, address[0]), daemon=True).start()

    def accept(self, context, connection, address):
        connection.settimeout(HELLO_TIMEOUT)
        try:
            tls = context.wrap_socket(connection, server_side=True)
        except (ssl.SSLError, OSError) as error:
            print(f"TLS rejected {address} ({type(error).__name__})", flush=True)
            connection.close()
            return
        tls.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            self.session(tls, address)
        except (EOFError, ValueError, OSError, RuntimeError, TimeoutError) as error:
            print(f"session {address} ended ({error})", flush=True)
        finally:
            tls.close()

    # ---- legacy single-module R8BR feed ----
    def legacy_device(self):
        with self.lock:
            return self.devices.get(self.legacy_serial) if self.legacy_serial else None

    def legacy_line(self, dev, line):
        if self.legacy_device() is dev:
            self.broadcast(2, crc_line(line))

    def broadcast(self, channel, payload):
        with self.lock:
            data = record(channel, payload, self.seq)
            self.seq += 1
            clients = list(self.clients)
        for client in clients:
            try:
                client.sendall(data)
            except OSError:
                with self.lock:
                    if client in self.clients:
                        self.clients.remove(client)

    def reply(self, cmd, line, ok=True):
        self.broadcast(1, f"{cmd}\r\n{line}\n{'Done' if ok else 'Error -1'}\nmmwDemo:/>\n".encode("utf-8"))

    def legacy_command(self, line):
        dev, cmd = self.legacy_device(), line.removeprefix("C:")
        if cmd in ("profileStatus", "emptyStatus", "patientMonitorStatus"):
            if dev is None:
                self.reply(cmd, "HRS_GUI2 state=WAITING radar=WAIT wire=7 transport=wifi link=OFFLINE")
            else:
                self.reply(cmd, f"HRS_GUI2 state=READY radar={'RUN' if dev.online() else 'WAIT'} frames={dev.frames} "
                                f"bad={dev.bad} overflow=0 gaps={dev.gaps} crc_errors={dev.crc_errors} wire=7 "
                                f"transport=wifi link={'TLS' if dev.tls else 'OFFLINE'} serial={dev.serial}")
        elif cmd.startswith("SET_TIME "):
            self.reply(cmd, "TIME_SET")
        elif cmd == "FALL_ACK":
            result = dev.fall_ack() if dev else None
            self.reply(cmd, result or "NOT_READY", result is not None)
        elif line == "PING":
            self.broadcast(0, b"PONG")
        elif line and (dev is None or not dev.command(line)):
            self.reply(cmd, "HRS_OFFLINE", False)

    def serve_legacy(self, port):
        with socket.create_server(("127.0.0.1", port)) as server:
            while True:
                client, _ = server.accept()
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                with self.lock:
                    self.clients.append(client)
                threading.Thread(target=self.legacy_reader, args=(client,), daemon=True).start()

    def legacy_reader(self, client):
        buffer = b""
        try:
            while chunk := client.recv(1024):
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    self.legacy_command(line.decode("ascii", errors="replace").strip())
        except OSError:
            pass
        with self.lock:
            if client in self.clients:
                self.clients.remove(client)


def build_parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--bind", required=True)
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--key-file", type=Path, required=True)
    p.add_argument("--profiles", type=Path, default=Path(r"C:\Users\JCOMS_Lab2\MedicalRadar_backups\profiles"))
    p.add_argument("--default-profile", type=Path)
    p.add_argument("--legacy-port", type=int, default=LOCAL_PORT)
    p.add_argument("--legacy-serial")
    p.add_argument("--db", type=Path, default=DEFAULT_DB, help="SQLite file (measurements, events, modules)")
    p.add_argument("--api-port", type=int, default=8770, help="local JSON API for the dashboard (0 = off)")
    p.add_argument("--api-bind", default="127.0.0.1",
                   help="address of the dashboard API (e.g. 192.168.0.4 for dashboards on other PCs)")
    p.add_argument("--raw-hours", type=int, default=6,
                   help="keep the modules' raw frames of the last N hours in <db dir>/raw (hours with a "
                        "suspected fall are kept for --keep-days days; 0 = no recording)")
    p.add_argument("--keep-days", type=int, default=7,
                   help="after N days keep only the per-second heart/breath values (packed per minute) and the "
                        "events, and delete the raw hours, fall hours too (hub_retention.py; 0 = keep everything)")
    p.add_argument("--api-allow", default="",
                   help="comma-separated IP addresses of other PCs that may use the API (needed with --api-bind)")
    p.add_argument("--api-plain", action="store_true",
                   help="let other PCs use the API over plain HTTP without an access code (not recommended); "
                        "by default they need https:// and the code in <db dir>/api-tls/dashboard-access-code.txt")
    p.add_argument("--discover-port", type=int, default=55012,
                   help="UDP port where modules that lost their hub address ask for one (hub_discovery.py; 0 = off)")
    p.add_argument("--engine-feed", default="mskim-boop/MedicalRadar",
                   help="GitHub repository whose releases carry signed engine builds (hub_engine.py; empty = off)")
    p.add_argument("--engine-interval", type=int, default=600, help="seconds between engine feed checks")
    p.add_argument("--dashboard-feed", default="mskim-boop/jcoms_health_dash",
                   help="GitHub repository whose latest release carries dashboard builds for the dashboards "
                        "to update from (dashboard_feed.py; empty = off)")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    store = Store(args.db)
    from hub_record import Recorder
    recorder = Recorder(Path(args.db).resolve().parent / "raw", args.raw_hours) if args.raw_hours > 0 else None
    hub = Hub(args.profiles, args.default_profile, args.legacy_serial, store=store, recorder=recorder)
    import hub_engine
    hub.engines = hub_engine.EngineStore(Path(args.db).resolve().parent / "engine", ENGINE)
    hub.load_fall_level(Path(args.db).resolve().parent / "fall-level.json")
    engine_updater = hub_engine.EngineUpdater(
        hub, hub.engines, hub_engine.GithubEngineFeed(hub.engines, args.engine_feed) if args.engine_feed else None,
        interval=args.engine_interval, log=lambda text: print(text, flush=True),
        raw_root=recorder.root if recorder is not None else None).start()
    if args.keep_days > 0:
        import hub_retention
        hub_retention.start(store, Path(args.db).resolve().parent / "raw", args.keep_days,
                            log=lambda text: print(text, flush=True))
    if args.api_port:
        allow = [a.strip() for a in args.api_allow.split(",") if a.strip()]
        api = Api(hub, store)
        api.engine = engine_updater
        tls = token = None
        if args.api_bind not in ("127.0.0.1", "::1", "localhost") and not args.api_plain:
            import ssl
            from hub_crypto import api_identity
            folder = Path(args.db).resolve().parent / "api-tls"
            cert, key, token, fp = api_identity(folder)
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.minimum_version = ssl.TLSVersion.TLSv1_2
            tls.load_cert_chain(cert, key)
            print(f"dashboard API HTTPS for other PCs: certificate {fp[:16]}..., "
                  f"access code in {folder / 'dashboard-access-code.txt'}", flush=True)
        serve(api, args.api_port, args.api_bind, allow, tls=tls, token=token)
        print(f"dashboard API http://{args.api_bind}:{args.api_port}/api/live"
              + (f" (also for {', '.join(allow)})" if allow else ""), flush=True)
        if args.dashboard_feed:
            from dashboard_feed import GithubFeed
            GithubFeed(api.dashboard_dir, args.dashboard_feed,
                       log=lambda text: print(text, flush=True)).start()
    threading.Thread(target=hub.serve_legacy, args=(args.legacy_port,), daemon=True).start()
    if args.discover_port:
        from hub_discovery import Responder
        try:
            Responder(args.port, port=args.discover_port).start()
            print(f"module discovery on UDP {args.discover_port}", flush=True)
        except OSError as error:
            print(f"module discovery off: UDP {args.discover_port} unavailable ({error})", flush=True)
    try:
        hub.listen(args.bind, args.port, key_bytes(args.key_file))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
