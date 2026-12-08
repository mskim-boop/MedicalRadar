"""Hospital-wide firmware update: every module the hub knows, one after another.

One module is updated at a time (hub_ota.OtaJob: send, verify, reboot into the new slot, confirm or roll
back), so the other beds keep measuring while one module restarts. The rollout stops at the first module
whose update fails or rolls back: the same image would most likely fail on the others too, and the
modules not reached yet keep their working firmware ("not_started"). Modules that are offline, cannot
update over Wi-Fi yet, or are busy (an update or empty-room learning) are skipped with the reason.
"""
import hashlib
import threading
import time
from datetime import datetime
from pathlib import Path

from hub_ota import check_image

FINAL = ("confirmed", "rolled_back", "failed")


class Rollout(threading.Thread):
    def __init__(self, hub, store, path, wait_seconds=600):
        super().__init__(daemon=True, name="ota-rollout")
        self.hub, self.store, self.path = hub, store, Path(path)
        try:
            self.data = self.path.read_bytes()
        except OSError as error:
            raise ValueError(f"cannot read {path}: {error.strerror}") from None
        check_image(self.data)    # refuse a wrong file before touching any module
        self.sha = hashlib.sha256(self.data).hexdigest()
        self.wait_seconds = wait_seconds
        self.lock = threading.Lock()
        self.state, self.current, self.error = "running", None, None
        self.started, self.finished = datetime.now(), None
        rows = sorted(store.devices(), key=lambda d: (d["room"] is None, d["room"] or "", d["bed_no"] or 0,
                                                      d["serial"]))
        if not rows:
            raise ValueError("no modules are registered in the hub yet")
        self.modules = [{"serial": d["serial"], "label": f"{d['room']}-{d['bed_no']}" if d["room"] else None,
                         "state": "pending", "reason": None, "sent": 0, "total": len(self.data),
                         "fromBuild": None, "build": None} for d in rows]

    def status(self):
        with self.lock:
            modules = [dict(m) for m in self.modules]
            counts = {}
            for m in modules:
                counts[m["state"]] = counts.get(m["state"], 0) + 1
            return {"state": self.state, "file": self.path.name, "sha256": self.sha, "total": len(self.data),
                    "current": self.current, "error": self.error, "counts": counts, "modules": modules,
                    "started": f"{self.started:%Y-%m-%d %H:%M:%S}",
                    "finished": f"{self.finished:%Y-%m-%d %H:%M:%S}" if self.finished else None}

    @property
    def running(self):
        return self.state == "running"

    def _set(self, module, **values):
        with self.lock:
            module.update(values)

    def run(self):
        try:
            for module in self.modules:
                if not self._update(module):
                    with self.lock:
                        self.state = "stopped"
                        for rest in self.modules:
                            if rest["state"] == "pending":
                                rest["state"] = "not_started"
                    return
            with self.lock:
                self.state = "done"
        except Exception as error:  # noqa: BLE001 - report instead of dying silently
            with self.lock:
                self.state, self.error = "failed", f"{type(error).__name__}: {error}"
                for rest in self.modules:
                    if rest["state"] in ("pending", "updating"):
                        rest["state"] = "not_started"
        finally:
            with self.lock:
                self.current, self.finished = None, datetime.now()

    def _update(self, module):
        """Update one module; False stops the rollout."""
        serial = module["serial"]
        with self.hub.lock:
            dev = self.hub.devices.get(serial)
        if dev is None or dev.tls is None or not dev.online(time.monotonic()):
            self._set(module, state="skipped", reason="offline")
            return True
        if dev.fields.get("proto") != "HRS_OTA_V1":
            self._set(module, state="skipped", reason="no_wireless_update")
            return True
        if dev.ota is not None or dev.learn is not None:
            self._set(module, state="skipped", reason="busy")
            return True
        try:
            self.hub.start_ota(serial, str(self.path), self.data)   # the image checked at the start
        except (LookupError, ValueError) as error:   # went away or got busy just now
            self._set(module, state="skipped", reason=str(error))
            return True
        with self.lock:
            self.current = serial
            module["state"] = "updating"
        job = self.hub.ota_jobs[serial]
        deadline = time.monotonic() + self.wait_seconds
        while True:
            status = job.status()
            self._set(module, sent=status["sent"], fromBuild=status["fromBuild"], build=status["build"])
            if status["state"] in FINAL and dev.ota is None:
                break
            if time.monotonic() > deadline:
                self._set(module, state="failed", reason="the update did not finish in time")
                return False
            time.sleep(0.2)
        self._set(module, state=status["state"], reason=status["error"])
        return status["state"] == "confirmed"
