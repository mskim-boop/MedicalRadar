"""Rolling raw recording of every module's TI frames on the hub PC, for replaying false alarms.

Each module gets one folder per hour under <db dir>/raw/<serial>/<YYYYmmdd_HH>/:
  uart.bin      the CRC-checked TI packets in arrival order (the format of hub_learn / the USB
                pipeline, so build/hrs-gui-parity.exe PROFILE uart.bin --fall-state replays it)
  frames.csv    frame number and local receive time of each packet; "gap" rows where the hub
                told the engine the stream broke (sequence gap, CRC error, reconnect)
  engine.csv    the hub engine's output lines (BP2/BV2/FC) with their receive time
  profile-<sha16>.hrp2   the HRP2 the engine used (a new file when the profile changes)
  keep.txt      why the hour is kept: a suspected fall, or a mark from POST /api/record/mark

Hours without keep.txt are deleted once they are older than --raw-hours (an hour of one module is
about 160 MB); kept hours go after --keep-days days (hub_retention.py). A fall keeps its own hour and the hour before it, so the minutes leading up to it
are there even when it comes right after the hour turns. Recording pauses while the disk has
less than MIN_FREE_BYTES free.
"""
from datetime import datetime, timedelta
import hashlib
from pathlib import Path
import shutil
import struct
import threading

MIN_FREE_BYTES = 5 << 30
HOUR = "%Y%m%d_%H"


class Recorder:
    def __init__(self, root, hours):
        self.root, self.hours = Path(root), hours
        self.lock = threading.Lock()
        self.open = {}            # serial -> _Hour
        self.paused = False
        self.pruned_at = None

    @property
    def enabled(self):
        return self.hours > 0

    # ---- called from the hub ----
    def packet(self, dev, packet, now=None):
        if not self.enabled:
            return
        now = now or datetime.now()
        frame = struct.unpack_from("<I", packet, 20)[0] if len(packet) >= 24 else -1
        with self.lock:
            hour = self._hour(dev, now)
            if hour is None:
                return
            hour.raw.write(packet)
            hour.frames.write(f"{frame},{now:%H:%M:%S.%f}\n")

    def gap(self, dev, why, now=None):
        self._text(dev, "frames", f"gap,{(now or datetime.now()):%H:%M:%S.%f},{why}\n", now)

    def line(self, dev, line, now=None):
        self._text(dev, "engine", f"{(now or datetime.now()):%H:%M:%S.%f},{line}\n", now)

    def keep(self, dev, why, now=None):
        """Keep this hour and the one before it for dev (a fall, or a mark for a staged trial)."""
        if not self.enabled:
            return None
        now = now or datetime.now()
        stamp = f"{now:%Y-%m-%d %H:%M:%S} {why}\n"
        with self.lock:
            folders = [self.root / dev.serial / f"{now - timedelta(hours=1):{HOUR}}",
                       self.root / dev.serial / f"{now:{HOUR}}"]
            kept = []
            for folder in folders:
                if folder.is_dir():
                    with (folder / "keep.txt").open("a", encoding="utf-8") as out:
                        out.write(stamp)
                    kept.append(folder.name)
            return kept

    def close(self, dev):
        with self.lock:
            if (hour := self.open.pop(dev.serial, None)) is not None:
                hour.close()

    def listing(self, serial=None):
        """Recorded hours: [{serial, hour, bytes, kept, reasons}] newest first."""
        rows = []
        if not self.root.is_dir():
            return rows
        for module in sorted(self.root.iterdir()):
            if not module.is_dir() or (serial and module.name != serial):
                continue
            for folder in module.iterdir():
                if not folder.is_dir():
                    continue
                keep = folder / "keep.txt"
                reasons = keep.read_text(encoding="utf-8").splitlines() if keep.exists() else []
                size = sum(f.stat().st_size for f in folder.iterdir() if f.is_file())
                rows.append({"serial": module.name, "hour": folder.name, "bytes": size,
                             "kept": bool(reasons), "reasons": reasons})
        rows.sort(key=lambda r: (r["hour"], r["serial"]), reverse=True)
        return rows

    # ---- internals (self.lock held) ----
    def _text(self, dev, which, text, now):
        if not self.enabled:
            return
        with self.lock:
            hour = self._hour(dev, now or datetime.now())
            if hour is not None:
                getattr(hour, which).write(text)

    def _hour(self, dev, now):
        name = f"{now:{HOUR}}"
        hour = self.open.get(dev.serial)
        if hour is not None and hour.name == name and hour.profile_sha == dev.profile_sha:
            return hour
        if hour is not None:
            hour.close()
            del self.open[dev.serial]
        if hour is None or hour.name != name:
            self._prune(now)
        if self.paused:
            return None
        folder = self.root / dev.serial / name
        folder.mkdir(parents=True, exist_ok=True)
        hour = _Hour(name, folder, dev)
        self.open[dev.serial] = hour
        return hour

    def _prune(self, now):
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            self.paused = shutil.disk_usage(self.root).free < MIN_FREE_BYTES
        except OSError:
            self.paused = True
        if self.pruned_at == f"{now:{HOUR}}":
            return
        self.pruned_at = f"{now:{HOUR}}"
        oldest = f"{now - timedelta(hours=self.hours):{HOUR}}"
        current = {h.folder for h in self.open.values()}
        for module in self.root.iterdir():
            if not module.is_dir():
                continue
            for folder in module.iterdir():
                if (folder.is_dir() and folder.name < oldest and folder not in current
                        and not (folder / "keep.txt").exists()):
                    shutil.rmtree(folder, ignore_errors=True)


class _Hour:
    def __init__(self, name, folder, dev):
        self.name, self.folder, self.profile_sha = name, folder, dev.profile_sha
        data = dev.profile_data
        profile = folder / f"profile-{hashlib.sha256(data).hexdigest()[:16]}.hrp2"
        if not profile.exists():
            profile.write_bytes(data)
        new = not (folder / "frames.csv").exists()
        self.raw = (folder / "uart.bin").open("ab")
        self.frames = (folder / "frames.csv").open("a", encoding="utf-8", buffering=1 << 16)
        self.engine = (folder / "engine.csv").open("a", encoding="utf-8", buffering=1 << 16)
        if new:
            self.frames.write("frame,received\n")
            self.engine.write("received,line\n")
        # a new file or a reopened one (profile change, hub restart) starts a new engine stream
        self.frames.write(f"gap,{datetime.now():%H:%M:%S.%f},{'start' if new else 'reopen'} {profile.name}\n")

    def close(self):
        for f in (self.raw, self.frames, self.engine):
            try:
                f.close()
            except OSError:
                pass
