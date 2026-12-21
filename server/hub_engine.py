"""Engine updates over the network: new hrs-wifi-engine builds from GitHub, checked, tried and switched live.

The development PC (installer/publish_engine.py) builds the engine, packs it as engine-<version>.zip
(hrs-wifi-engine.exe + engine.json {"kind": "jcc-engine", "version", "sha256", "note"}), signs the zip
with the same key as the dashboard builds (dashboard_store.PUBLIC_N) and attaches zip + .sig to a GitHub
release of the public MedicalRadar repository. The hub looks at the recent releases every
--engine-interval seconds and keeps every signed engine package it has not seen under <db dir>/engine/.

An engine is applied (automatically when "auto" is on, else from the dashboard: POST /api/engine/apply)
only after a self-test: it must start with every module's HRP2 and turn the newest recorded minute of
radar frames into one BP2 line per frame. Then every module's engine process is restarted on it; the
fall state carries over (R), the vitals restart (about 20 s without heart/breath values).
If an engine process of the new build dies within WATCH seconds, the hub goes back to the previous
engine at once and never applies that build again on its own. The kit's engine
(build/wifi/hrs-wifi-engine.exe) stays as the last fallback.

State: <db dir>/engine/state.json {"active", "previous", "auto", "failed": [...], "history": [...]}.
"""
import base64
import hashlib
import io
import json
import re
import struct
import subprocess
import threading
import time
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path

import dashboard_store
import hub_crypto

API = "https://api.github.com"
ASSET = re.compile(r"^engine-([A-Za-z0-9][A-Za-z0-9._+-]{0,39})\.zip$")
EXE = "hrs-wifi-engine.exe"
META = "engine.json"
KIND = "jcc-engine"
LIMIT = 16 << 20            # largest package
WATCH = 600.0               # seconds a new engine is watched for crashes before it counts as good
TEST_FRAMES = 600           # recorded frames replayed in the self-test (one minute)
MAGIC = bytes([2, 1, 4, 3, 6, 5, 8, 7])
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,39}")


def now_text():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def check_package(data, signature):
    """(version, exe bytes, meta) of a signed engine package; ValueError otherwise."""
    if len(data) > LIMIT:
        raise ValueError(f"engine package larger than {LIMIT} bytes")
    try:
        raw = base64.b64decode(signature or "", validate=True)
    except ValueError:
        raw = b""
    if not raw or not hub_crypto.verify(dashboard_store.PUBLIC_N, dashboard_store.PUBLIC_E, data, raw):
        raise ValueError("engine package is not signed by the development PC")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as error:
        raise ValueError(f"not a zip file: {error}") from None
    with archive:
        if sorted(archive.namelist()) != sorted([EXE, META]):
            raise ValueError(f"an engine package holds exactly {EXE} and {META}")
        meta = json.loads(archive.read(META).decode("utf-8"))
        exe = archive.read(EXE)
    version = str(meta.get("version", ""))
    if meta.get("kind") != KIND or not _VERSION.fullmatch(version):
        raise ValueError("engine.json is not a JcomsCare engine description")
    if hashlib.sha256(exe).hexdigest() != meta.get("sha256") or exe[:2] != b"MZ":
        raise ValueError(f"{EXE} does not match engine.json")
    return version, exe, meta


def packets(path, limit):
    """The last [limit] TI packets of a recorded uart.bin (bytes list)."""
    data = Path(path).read_bytes()[-(limit * 7000):]
    out, i = [], data.find(MAGIC)
    while 0 <= i and i + 16 <= len(data):
        n = struct.unpack_from("<I", data, i + 12)[0]
        if n < 40 or n > 16384 or i + n > len(data):
            i = data.find(MAGIC, i + 1)
            continue
        out.append(data[i:i + n])
        i += n
    return out[-limit:]


def self_test(exe, profiles, recording=None, timeout=60):
    """Raise unless [exe] starts with every profile and answers a recorded minute frame by frame."""
    if not profiles:
        raise ValueError("no module profile to test the engine with")
    frames = []
    if recording is not None:
        try:
            frames = packets(recording[0], TEST_FRAMES)
        except OSError:
            frames = []
    for index, profile in enumerate(profiles):
        feed = bytearray()
        if index == 0 and recording is not None and Path(recording[1]) == Path(profile):
            for packet in frames:
                feed += b"P" + struct.pack("<I", len(packet)) + packet
        expected = len(feed) and len(frames)
        try:
            run = subprocess.run([str(exe), str(profile)], input=bytes(feed), capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise ValueError(f"engine did not finish the self-test in {timeout} s") from None
        lines = run.stdout.decode("ascii", "replace").splitlines()
        if not lines or not lines[0].startswith("READY,"):
            raise ValueError(f"engine did not start with {Path(profile).name}: "
                             f"{(lines[:1] or [run.stderr.decode('ascii', 'replace')[:120]])[0]}")
        bp2 = sum(line.startswith("BP2,") for line in lines)
        if expected and bp2 != expected:
            raise ValueError(f"engine answered {bp2} of {expected} recorded frames")
        if any(line.startswith("ERR,") for line in lines):
            raise ValueError("engine reported errors on recorded frames")
    return len(frames)


class EngineStore:
    def __init__(self, directory, builtin):
        self.directory = Path(directory)
        self.builtin = Path(builtin)
        self.lock = threading.RLock()

    def _state_path(self):
        return self.directory / "state.json"

    def state(self):
        try:
            state = json.loads(self._state_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
        state.setdefault("active", None)
        state.setdefault("previous", None)
        state.setdefault("auto", False)
        state.setdefault("failed", [])
        state.setdefault("history", [])
        return state

    def save_state(self, state):
        with self.lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            state["history"] = state["history"][-30:]
            tmp = self._state_path().with_suffix(".part")
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self._state_path())

    def exe(self, version):
        return self.builtin if version is None else self.directory / version / EXE

    def path(self):
        """The engine the modules should run now."""
        active = self.state()["active"]
        exe = self.exe(active)
        return exe if exe.is_file() else self.builtin

    def packages(self):
        out = []
        for meta in self.directory.glob(f"*/{META}"):
            try:
                info = json.loads(meta.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (meta.parent / EXE).is_file():
                out.append(info)
        return sorted(out, key=lambda i: i.get("published") or i.get("received") or "", reverse=True)

    def has(self, version):
        return (self.directory / version / EXE).is_file()

    def save(self, data, signature, note="", published=None, source="upload"):
        version, exe, meta = check_package(data, signature)
        with self.lock:
            folder = self.directory / version
            if folder.is_dir() and (folder / EXE).is_file():
                if hashlib.sha256((folder / EXE).read_bytes()).hexdigest() != meta["sha256"]:
                    raise ValueError(f"engine {version} is already here with other contents")
                return version
            part = self.directory / (version + ".part")
            part.mkdir(parents=True, exist_ok=True)
            (part / EXE).write_bytes(exe)
            info = {**meta, "note": meta.get("note") or note, "published": published, "received": now_text(),
                    "source": source, "size": len(exe)}
            (part / META).write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
            part.replace(folder)
        return version


class GithubEngineFeed:
    def __init__(self, store, repo, api=API):
        self.store, self.repo, self.api = store, repo, api.rstrip("/")

    def _get(self, url, limit, accept="application/vnd.github+json"):
        req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "JcomsCare-hub"})
        with urllib.request.urlopen(req, timeout=60) as response:
            data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f"larger than {limit} bytes: {url}")
        return data

    def check(self):
        """Download the newest signed engine release if it is new here; answer its version or None."""
        releases = json.loads(self._get(f"{self.api}/repos/{self.repo}/releases?per_page=30", 4 << 20))
        for release in releases:
            if release.get("draft") or release.get("prerelease"):
                continue
            assets = {a.get("name"): a for a in release.get("assets", [])}
            for name, asset in assets.items():
                match = ASSET.match(name or "")
                if not match or name + ".sig" not in assets:
                    continue
                version = match.group(1)
                if not self.store.has(version):
                    if asset.get("size", 0) > LIMIT:
                        raise ValueError(f"{name} is larger than {LIMIT} bytes")
                    data = self._get(asset["browser_download_url"], LIMIT, "application/octet-stream")
                    digest = asset.get("digest") or ""
                    if digest.startswith("sha256:") and hashlib.sha256(data).hexdigest() != digest[7:].lower():
                        raise ValueError(f"{name}: SHA-256 differs from GitHub's")
                    signature = self._get(assets[name + ".sig"]["browser_download_url"], 4096,
                                          "application/octet-stream").decode("ascii", "replace").strip()
                    note = (release.get("body") or release.get("name") or "").strip().splitlines()
                    saved = self.store.save(data, signature, note[0] if note else "",
                                            release.get("published_at"), f"GitHub {self.repo}")
                    if saved != version:
                        raise ValueError(f"{name} holds engine {saved}")
                return version
        return None


class EngineUpdater:
    """Keeps the modules on the chosen engine: checks GitHub, applies, watches and rolls back."""

    def __init__(self, hub, store, feed=None, interval=600, log=print, raw_root=None):
        self.hub, self.store, self.feed, self.interval, self.log = hub, store, feed, interval, log
        self.raw_root = raw_root  # the hub's raw recordings (hub_record.py): the self-test replays the newest
        self.lock = threading.Lock()
        self.status = {"state": "idle", "detail": "", "at": None}
        self.latest = None
        self.last_check = None
        self.last_error = None
        self.watch_until = 0.0
        self.wake = threading.Event()
        self.stopped = False

    # ---- information for the dashboard ----
    def info(self):
        state = self.store.state()
        packages = self.store.packages()
        builtin = self.store.builtin
        return {"active": state["active"], "previous": state["previous"], "auto": state["auto"],
                "failed": state["failed"], "latest": self.latest, "lastCheck": self.last_check,
                "lastError": self.last_error, "status": dict(self.status),
                "running": str(self.store.path().name if state["active"] is None else state["active"]),
                "builtin": {"sha256": _sha(builtin)},
                "packages": [{k: p.get(k) for k in ("version", "sha256", "note", "published", "received", "source")}
                             for p in packages[:10]],
                "history": state["history"][-10:]}

    def _set(self, state, detail=""):
        self.status = {"state": state, "detail": detail, "at": now_text()}

    # ---- settings and commands ----
    def set_auto(self, auto):
        if not isinstance(auto, bool):
            raise ValueError("auto must be true or false")
        state = self.store.state()
        state["auto"] = auto
        self.store.save_state(state)
        if auto:
            self.wake.set()
        return self.info()

    def check_now(self):
        self.wake.set()
        return {"ok": True}

    def start_apply(self, version, why="manual"):
        if not isinstance(version, str) or not self.store.has(version):
            raise LookupError(f"engine {version} is not on this hub")
        if self.lock.locked():
            raise ValueError("an engine change is already running")
        threading.Thread(target=self.apply, args=(version, why), daemon=True, name="engine-apply").start()
        return {"ok": True, "state": "testing"}

    def start_rollback(self):
        state = self.store.state()
        if state["active"] is None and state["previous"] is None:
            raise ValueError("the kit's engine is running; there is nothing to go back to")
        threading.Thread(target=self.rollback, args=("manual",), daemon=True, name="engine-rollback").start()
        return {"ok": True}

    # ---- work ----
    def recording(self):
        """(uart.bin, profile) of the newest recorded hour of a module that is still installed, or None."""
        if self.raw_root is None:
            return None
        best = None
        for uart in Path(self.raw_root).glob("*/*/uart.bin"):
            profiles = sorted(uart.parent.glob("profile-*.hrp2"), key=lambda p: p.stat().st_mtime)
            if profiles and uart.stat().st_size > 1 << 20 and (best is None or uart.stat().st_mtime > best[0]):
                best = (uart.stat().st_mtime, uart, profiles[-1])
        return best and (best[1], best[2])

    def profiles(self):
        with self.hub.lock:
            devices = list(self.hub.devices.values())
        profiles = [dev.profile for dev in devices]
        starter = None
        try:
            starter = self.hub.starter_profile()
        except Exception:  # noqa: BLE001 - no profiles at all: tested with the recording's
            pass
        if starter is not None:
            profiles.append(Path(starter))
        return profiles

    def apply(self, version, why="manual"):
        with self.lock:
            exe = self.store.exe(version)
            self._set("testing", version)
            try:
                rec = self.recording()
                profiles = self.profiles()
                if rec is not None:
                    profiles = [rec[1]] + [p for p in profiles if p != rec[1]]
                tested = self_test(exe, list(dict.fromkeys(profiles)), rec)
            except Exception as error:  # noqa: BLE001
                state = self.store.state()
                if version not in state["failed"]:
                    state["failed"].append(version)
                state["history"].append({"at": now_text(), "to": version, "result": "self-test failed",
                                         "detail": str(error)})
                self.store.save_state(state)
                self._set("failed", f"{version}: {error}")
                self.log(f"{datetime.now():%H:%M:%S} engine {version} self-test failed: {error}")
                return False
            state = self.store.state()
            old = state["active"]
            if old != version:
                state["previous"] = old
            state["active"] = version
            state["failed"] = [v for v in state["failed"] if v != version]
            state["history"].append({"at": now_text(), "from": old, "to": version, "result": "applied", "why": why,
                                     "detail": f"self-test {tested} frames"})
            self.store.save_state(state)
            self.hub.switch_engine(exe)
            self.watch_until = time.monotonic() + WATCH
            self._set("watching", version)
            self.log(f"{datetime.now():%H:%M:%S} engine {old or 'kit'} -> {version} ({why}, self-test {tested} frames)")
            return True

    def rollback(self, why):
        with self.lock:
            state = self.store.state()
            bad, back = state["active"], state["previous"]
            if bad is not None and why != "manual" and bad not in state["failed"]:
                state["failed"].append(bad)
            if back is not None and not self.store.has(back):
                back = None
            state["active"], state["previous"] = back, None
            state["history"].append({"at": now_text(), "from": bad, "to": back, "result": "rolled back", "why": why})
            self.store.save_state(state)
            self.hub.switch_engine(self.store.path())
            self.watch_until = 0.0
            self._set("rolled back", f"{bad} -> {back or 'kit'} ({why})")
            self.log(f"{datetime.now():%H:%M:%S} engine {bad} -> {back or 'kit'} rolled back ({why})")

    def check(self):
        if self.feed is None:
            return None
        self._set("checking")
        try:
            self.latest = self.feed.check()
            self.last_error = None
        except Exception as error:  # noqa: BLE001 - offline or GitHub refused: try again later
            text = f"{type(error).__name__}: {error}"
            if text != self.last_error:
                self.log(f"{datetime.now():%H:%M:%S} engine feed: {text}")
            self.last_error = text
        self.last_check = now_text()
        if self.status["state"] == "checking":
            self._set("idle")
        return self.latest

    def watchdog(self):
        """An engine process that died: back to the previous engine while a new one is watched, else restart it."""
        with self.hub.lock:
            devices = list(self.hub.devices.values())
        dead = [dev for dev in devices if dev.engine.poll() is not None and not dev.closing]
        if not dead:
            if self.watch_until and time.monotonic() > self.watch_until:
                self.watch_until = 0.0
                self._set("idle", f"{self.store.state()['active']} running")
            return
        if self.watch_until and time.monotonic() <= self.watch_until:
            self.rollback(f"engine stopped on {dead[0].serial}")
            return
        for dev in dead:
            self.log(f"{datetime.now():%H:%M:%S} {dev.serial} engine stopped (exit {dev.engine.poll()}); restarting")
            try:
                dev.restart_engine(self.store.path())
            except Exception as error:  # noqa: BLE001
                self.log(f"{datetime.now():%H:%M:%S} {dev.serial} engine restart failed: {error}")

    def run(self):
        next_check = 0.0
        while not self.stopped:
            try:
                self.watchdog()
                if time.monotonic() >= next_check or self.wake.is_set():
                    self.wake.clear()
                    next_check = time.monotonic() + self.interval
                    latest = self.check()
                    state = self.store.state()
                    if (state["auto"] and latest and latest != state["active"] and latest not in state["failed"]
                            and self.store.has(latest) and not self.lock.locked()):
                        self.apply(latest, "auto")
            except Exception as error:  # noqa: BLE001 - the updater must never stop the hub
                self.log(f"{datetime.now():%H:%M:%S} engine updater: {type(error).__name__}: {error}")
            self.wake.wait(5)

    def start(self):
        self.thread = threading.Thread(target=self.run, daemon=True, name="engine-updater")
        self.thread.start()
        return self

    def stop(self):
        self.stopped = True
        self.wake.set()
        if getattr(self, "thread", None) is not None:
            self.thread.join(30)


def _sha(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None
