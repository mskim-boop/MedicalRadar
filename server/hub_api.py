"""Local JSON API of the MedicalRadar hub (127.0.0.1 only), used by the Flutter dashboard.

GET  /api/health
GET  /api/devices                      modules with current installation, online state and firmware
GET  /api/beds                         beds with the module installed now (and its installation values)
GET  /api/installations?serial=|label=&current=1   installation history (newest first)
GET  /api/live                         latest 1 Hz row per module (bed label = "<room>-<bedNo>")
GET  /m/                              read-only mobile dashboard and its bundled assets
GET  /api/history?serial=|label=&from=&to=&limit=&step=1|60   (60: per-minute means)
                                       label: the bed's rows across module swaps (each row has its serial)
GET  /api/events?serial=|label=&from=&to=&kind=&limit=
POST /api/beds       {"room": "302", "bedNo": 1, "floor": 3, "ward": "...", "active": true, "note": "..."}
POST /api/install    {"serial", "room", "bedNo", "heightCm", "tiltDeg", "distanceCm",
                      "mount": wall|ceiling|stand|other, "position", "installer", "note",
                      "profilePath": "C:/.../room.hrp2"}   ends the module's and the bed's previous installation
POST /api/uninstall  {"serial": "..."}
POST /api/assign     {"serial", "room", "bedNo"}   install without values (room null = uninstall)
POST /api/fall-ack   {"serial": "..."}
POST /api/ota        {"serial": "...", "path": "C:/.../firmware.bin"}   wireless firmware update (hub_ota.py)
GET  /api/ota?serial=                  progress / result of the last update of a module
POST /api/ota/all    {"path": "C:/.../firmware.bin"}   update every module of the hospital, one after another,
                      stopping at the first failure or roll-back (hub_rollout.py)
GET  /api/ota/all                      progress / result of the last hospital-wide update
POST /api/firmware   raw .bin body (Content-Type: application/octet-stream, X-File-Name: name.bin)
                      keeps the image on the hub PC and answers {"path", "sha256", "size"} for /api/ota*,
                      so a dashboard on another PC can update modules with a file of its own PC
POST /api/dashboard  raw release zip (application/octet-stream, X-MedicalRadar-Action: dashboard, X-Note: text,
                      X-Signature: base64 RSA signature by the development PC's key; unsigned builds are refused)
                      keeps it as the latest dashboard build (dashboard_store.py); answers its description
GET  /api/dashboard                    latest dashboard build {"version", "sha256", "size", "uploaded", "note", "signature"} or {}
GET  /api/dashboard/file               the latest build's zip, for dashboards that update themselves
POST /api/learn      {"serial": "...", "geometry": {"height": 2.9, "left": -0.4, "right": 0.4, "front": -1,
                      "back": 1, "margin": 0.8, "bed_height": 0.3}}   empty-room learning (hub_learn.py);
                      geometry in metres, omitted values from the current profile
GET  /api/learn?serial=                last learning run of the module and the current profile's geometry
GET  /api/wifi?serial=                 Wi-Fi networks of a module: the wanted list (no passwords) and what the
                                       module reports (network in use, signal); without serial: every module
POST /api/wifi       {"serials": [...], "networks": [{"ssid": "...", "password": "..."}]}   1-3 networks in
                      the order the module tries them; a password left out keeps the known one, "" is an open
                      network. The hub brings each module to this list (hub_wifi.py), now or when it connects.
GET  /api/hub-address?serial=          hub address a module should use and the one it reports; without serial:
                                       every module
POST /api/hub-address {"serials": [...], "address": "192.168.0.20", "port": 55011, "force": false}
                      move modules to another hub address (hub_wifi.py). Something must already answer at
                      that address unless force; "address": null forgets a stored change.
POST /api/wifi/scan  {"serial": "..."}   networks the module sees: [{ssid, rssi, channel, secured}] strongest first
GET  /api/record?serial=               raw frames kept on the hub PC (hub_record.py): [{serial, hour, bytes, kept,
                                       reasons}] newest first
GET  /api/record/file?serial=&hour=YYYYmmdd_HH&name=uart.bin   one file of a recorded hour (octet-stream; a file
                                       still being written is sent as far as it is now)
POST /api/record/mark {"serial": "...", "note": "lying still"}   keep this hour and the one before for a staged
                      trial; the note goes to keep.txt and the events (kind record_mark)

POSTs need "Content-Type: application/json" and "X-MedicalRadar-Action: <last path segment>", with a
Content-Length (a chunked body is read as empty).
The API listens on 127.0.0.1 only, unless the hub is started with --api-bind and --api-allow: then the
listed addresses (dashboards on other PCs of the hospital LAN) may call it too; every other address gets 403.
Times are local "YYYY-MM-DD HH:MM:SS".
"""
import contextlib
import hashlib
import hmac
import ipaddress
import json
import os
import re
import socket
import ssl
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import dashboard_store
from hub_learn import GEOMETRY, geometry_of
from hub_wifi import check_hub_address, check_networks, merge_passwords, module_view, new_id, probe, public
from hub_ota import SLOT_BYTES, check_image
from hub_store import FIELDS, MOUNTS, hrp2_sha

SERIAL = re.compile(r"^HRS-(\d{4}-\d{4}|[0-9A-F]{6})$")
TIME = re.compile(r"^\d{4}-\d{2}-\d{2}( \d{2}:\d{2}(:\d{2})?)?$")
LABEL = re.compile(r"^(\d{3,4})-(\d{1,2})$")
HISTORY_LIMIT = 7 * 86400
NUMBERS = {"heightCm": (0, 1000), "tiltDeg": (-90, 90), "distanceCm": (0, 2000)}


def label(row):
    return f"{row['room']}-{row['bed_no']}" if row.get("room") is not None else None


def installation(row, prefix=""):
    """An installations row (or the joined columns of one) as API JSON."""
    if row.get(prefix + "id" if prefix else "id") is None:
        return None
    out = {"id": row[prefix + "id"], "installedAt": row["installed_at"]}
    if "serial" in row:
        out["serial"] = row["serial"]
    if "removed_at" in row:
        out.update(room=row["room"], bedNo=row["bed_no"], label=label(row), removedAt=row["removed_at"])
    for name, column in FIELDS.items():
        key = "installation_note" if column == "note" and "installation_note" in row else column
        out[name] = row.get(key)
    out["profileSha"] = row.get("installation_profile", row.get("profile_sha"))
    return out


def serial_of(body):
    serial = str(body.get("serial", ""))
    if not SERIAL.match(serial):
        raise ValueError("serial must look like HRS-2026-0001")
    return serial


def bed_of(body):
    room, bed = body.get("room"), body.get("bedNo")
    if not (re.fullmatch(r"\d{3,4}", str(room)) and isinstance(bed, int) and not isinstance(bed, bool) and 1 <= bed <= 99):
        raise ValueError("room must be digits like 302 and bedNo 1-99")
    return str(room), bed


def values_of(body):
    out = {}
    for name in FIELDS:
        if body.get(name) is None:
            continue
        value = body[name]
        if name in NUMBERS:
            low, high = NUMBERS[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
                raise ValueError(f"{name} must be a number {low}..{high}")
        elif name == "mount":
            if value not in MOUNTS:
                raise ValueError(f"mount must be one of {', '.join(MOUNTS)}")
        elif not isinstance(value, str) or len(value) > 200:
            raise ValueError(f"{name} must be text up to 200 characters")
        out[name] = value
    return out


class Api:
    def __init__(self, hub, store):
        self.hub, self.store = hub, store
        self.firmware_dir = Path(store.path).parent / "firmware"   # uploaded images (POST /api/firmware)
        self.dashboard_dir = Path(store.path).parent / "dashboard"  # dashboard builds (POST /api/dashboard)

    def connected(self):
        with self.hub.lock:
            return dict(self.hub.devices)

    def devices(self):
        now, live = time.monotonic(), self.connected()
        out = []
        for d in self.store.devices():
            dev = live.get(d["serial"])
            out.append({"serial": d["serial"], "mac": d["mac"], "room": d["room"], "bedNo": d["bed_no"],
                        "label": label(d), "online": bool(dev and dev.online(now)), "lastSeen": d["last_seen"],
                        "lastIp": d["last_ip"], "profileSha": d["profile_sha"],
                        "installation": installation(d, "installation_"),
                        "firmware": {k: dev.fields.get(k) for k in ("part", "ota", "build", "proto")} if dev else None,
                        "wifi": module_view(dev, now)})
        return out

    def hub_address(self, serial):
        wanted = self.store.hub_get(serial)
        with self.hub.lock:
            dev = self.hub.devices.get(serial)
        view = module_view(dev, time.monotonic())
        return {"serial": serial, "wanted": wanted and {k: wanted[k] for k in
                                                         ("address", "state", "detail", "updatedAt", "appliedAt")},
                "module": view and {k: view[k] for k in ("online", "hub", "hubState", "hubFailed", "at")}}

    def wifi(self, serial):
        wanted = self.store.wifi_get(serial)
        with self.hub.lock:
            dev = self.hub.devices.get(serial)
        return {"serial": serial,
                "wanted": None if wanted is None else {**{k: wanted[k] for k in ("id", "state", "detail", "updatedAt",
                                                                                   "appliedAt")},
                                                       "networks": public(wanted["networks"])},
                "module": module_view(dev, time.monotonic())}

    def beds(self):
        now, live = time.monotonic(), self.connected()
        out = []
        for b in self.store.beds():
            dev = live.get(b["serial"]) if b["serial"] else None
            out.append({"id": b["id"], "room": b["room"], "bedNo": b["bed_no"], "label": label(b), "floor": b["floor"],
                        "ward": b["ward"], "active": bool(b["active"]), "note": b["note"],
                        "installation": installation(b, "installation_"), "online": bool(dev and dev.online(now))})
        return out

    def live(self):
        with self.hub.lock:
            latest = dict(self.hub.latest)
        rows = []
        for d in self.devices():
            row = latest.get(d["serial"]) if d["online"] else None
            rows.append({"serial": d["serial"], "label": d["label"], "room": d["room"], "bedNo": d["bedNo"],
                         "online": d["online"], "ts": f"{row['date']} {row['time']}" if row else None,
                         "presence": row["presence"] if row else None,
                         "heart": row["heart_bpm"] if row else None,
                         "breath": row["respiration_per_min"] if row else None,
                         "fall": bool(row and row["fall"])})
        return rows

    @staticmethod
    def bed_label(query):
        text = (query.get("label") or [""])[0]
        if not text:
            return None
        match = LABEL.match(text)
        if not match:
            raise ValueError("label must look like 302-1")
        return match.group(1), int(match.group(2))

    def serial_for(self, query):
        """serial=, or the module installed now on label=."""
        bed = self.bed_label(query)
        if bed:
            now = self.store.installations(bed=bed, current=True)
            return now[0]["serial"] if now else ""
        return (query.get("serial") or [""])[0]

    @staticmethod
    def span(query):
        now = datetime.now()
        start = (query.get("from") or [(now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")])[0]
        end = (query.get("to") or [now.strftime("%Y-%m-%d %H:%M:%S")])[0]
        if not TIME.match(start) or not TIME.match(end):
            raise ValueError("from/to must be YYYY-MM-DD[ HH:MM[:SS]]")
        if len(end) == 10:
            end += " 23:59:59"
        limit = int((query.get("limit") or [HISTORY_LIMIT])[0])
        return start, end, max(1, min(limit, HISTORY_LIMIT))

    def record_file(self, query):
        """A file of a recorded hour (GET /api/record/file), for copying a recording to another PC."""
        recorder = self.hub.recorder
        if recorder is None:
            raise LookupError("raw recording is off (hub --raw-hours 0)")
        serial, hour, name = ((query.get(k) or [""])[0] for k in ("serial", "hour", "name"))
        if (not re.fullmatch(r"[A-Za-z0-9-]{1,40}", serial) or not re.fullmatch(r"\d{8}_\d{2}", hour)
                or not re.fullmatch(r"uart\.bin|frames\.csv|engine\.csv|keep\.txt|profile-[0-9a-f]{16}\.hrp2", name)):
            raise ValueError("serial, hour (YYYYmmdd_HH) and name (uart.bin, frames.csv, engine.csv, keep.txt, "
                             "profile-<sha16>.hrp2) are needed")
        path = recorder.root / serial / hour / name
        if not path.is_file():
            raise LookupError(f"no {name} in {serial}/{hour}")
        return path

    def get(self, path, query):
        if path == "/api/health":
            return {"ok": True, "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "modules": len(self.store.devices()), "beds": len(self.store.beds())}
        if path == "/api/devices":
            return self.devices()
        if path == "/api/beds":
            return self.beds()
        if path == "/api/installations":
            serial = (query.get("serial") or [None])[0]
            current = (query.get("current") or ["0"])[0] in ("1", "true")
            return [installation(r) for r in self.store.installations(serial=serial, bed=self.bed_label(query),
                                                                       current=current)]
        if path == "/api/live":
            return self.live()
        if path == "/api/history":
            start, end, limit = self.span(query)
            step = int((query.get("step") or ["1"])[0])
            if step not in (1, 60):
                raise ValueError("step must be 1 or 60 seconds")
            bed = self.bed_label(query)
            if bed:
                bed_id = self.store.bed_id(*bed)
                if bed_id is None:
                    raise LookupError("unknown bed label")
                return {"label": f"{bed[0]}-{bed[1]}", "serial": self.serial_for(query) or None, "step": step,
                        "rows": self.store.bed_history(bed_id, start, end, limit, step)}
            serial = self.serial_for(query)
            if not serial:
                raise LookupError("unknown serial or bed label")
            return {"serial": serial, "step": step, "rows": self.store.history(serial, start, end, limit, step)}
        if path == "/api/events":
            start, end, limit = self.span(query)
            kind = (query.get("kind") or [None])[0]
            return self.store.events(self.serial_for(query) or None, start, end, kind, min(limit, 10000))
        if path == "/api/hub-address":
            serial = (query.get("serial") or [None])[0]
            if serial is not None:
                if serial not in {d["serial"] for d in self.store.devices()}:
                    raise LookupError("unknown module")
                return self.hub_address(serial)
            return [self.hub_address(d["serial"]) for d in self.store.devices()]
        if path == "/api/wifi":
            serial = (query.get("serial") or [None])[0]
            if serial is not None:
                if serial not in {d["serial"] for d in self.store.devices()}:
                    raise LookupError("unknown module")
                return self.wifi(serial)
            return [self.wifi(d["serial"]) for d in self.store.devices()]
        if path == "/api/ota/all":
            if self.hub.rollout is None:
                raise LookupError("no hospital-wide update since the hub started")
            return self.hub.rollout.status()
        if path == "/api/ota":
            job = self.hub.ota_jobs.get((query.get("serial") or [""])[0])
            if job is None:
                raise LookupError("no update of this module since the hub started")
            return job.status()
        if path == "/api/record":
            recorder = self.hub.recorder
            if recorder is None:
                raise LookupError("raw recording is off (hub --raw-hours 0)")
            return {"hours": recorder.hours, "paused": recorder.paused,
                    "recordings": recorder.listing((query.get("serial") or [None])[0])}
        if path == "/api/learn":
            serial = (query.get("serial") or [""])[0]
            job = self.hub.learn_jobs.get(serial)
            with self.hub.lock:
                dev = self.hub.devices.get(serial)
            geometry = None
            if dev is not None:
                with contextlib.suppress(ValueError):
                    geometry = geometry_of(dev.profile_data)
            if dev is None and job is None:
                raise LookupError("module has not connected since the hub started")
            return {"job": job.status() if job else None, "geometry": geometry}
        raise LookupError("not found")

    def post(self, path, body):
        if path == "/api/beds":
            room, bed = bed_of(body)
            active = body.get("active")
            floor = body.get("floor")
            if floor is not None and (isinstance(floor, bool) or not isinstance(floor, int) or not -5 <= floor <= 99):
                raise ValueError("floor must be a whole number")
            for name in ("ward", "note"):
                if body.get(name) is not None and (not isinstance(body[name], str) or len(body[name]) > 200):
                    raise ValueError(f"{name} must be text up to 200 characters")
            bed_id = self.store.save_bed(room, bed, floor, body.get("ward"), None if active is None else int(bool(active)),
                                         body.get("note"))
            return {"ok": True, "id": bed_id}
        if path == "/api/ota/all":
            return self.hub.start_rollout(str(body.get("path", "")))
        if path == "/api/record/mark":
            serial, note = str(body.get("serial", "")), body.get("note", "")
            if not isinstance(note, str) or len(note) > 200 or "\r" in note or "\n" in note:
                raise ValueError("note: one line of text up to 200 characters")
            if self.hub.recorder is None:
                raise LookupError("raw recording is off (hub --raw-hours 0)")
            with self.hub.lock:
                dev = self.hub.devices.get(serial)
            if dev is None:
                raise LookupError("module has not connected since the hub started")
            kept = self.hub.recorder.keep(dev, f"mark {note}".strip())
            self.store.event(serial, "record_mark", note)
            return {"ok": True, "kept": kept}
        if path == "/api/hub-address":
            serials = body.get("serials", [body.get("serial")] if body.get("serial") else None)
            if not isinstance(serials, list) or not serials or not all(isinstance(s, str) for s in serials):
                raise ValueError("serials: a list of module serials")
            known = {d["serial"] for d in self.store.devices()}
            unknown = [s for s in serials if s not in known]
            if unknown:
                raise LookupError(f"unknown modules: {', '.join(unknown)}")
            target = None
            if body.get("address") is not None:
                target = check_hub_address(body.get("address"), body.get("port"))
                if not body.get("force") and not probe(target):
                    raise ValueError(f"nothing answers at {target}: start the hub there first")
            out = []
            for serial in dict.fromkeys(serials):
                self.store.hub_set(serial, target)
                with self.hub.lock:
                    dev = self.hub.devices.get(serial)
                if dev is not None and dev.tls is not None and target is not None:
                    dev.command("C:WIFI_STATUS")     # the answer starts the change
                out.append(self.hub_address(serial))
            return out
        if path == "/api/wifi/scan":
            serial = str(body.get("serial", ""))
            with self.hub.lock:
                known = serial in self.hub.devices
            if not known and serial not in {d["serial"] for d in self.store.devices()}:
                raise LookupError("unknown module")
            dev = self.hub.connected(serial)     # between two connections: wait for the module
            if dev is None:
                raise ValueError("module is not connected")
            return {"serial": serial, "networks": self.hub.wifi.scan(dev),
                    "at": time.strftime("%Y-%m-%d %H:%M:%S")}
        if path == "/api/wifi":
            serials = body.get("serials", [body.get("serial")] if body.get("serial") else None)
            if not isinstance(serials, list) or not serials or not all(isinstance(s, str) for s in serials):
                raise ValueError("serials: a list of module serials")
            known = {d["serial"] for d in self.store.devices()}
            unknown = [s for s in serials if s not in known]
            if unknown:
                raise LookupError(f"unknown modules: {', '.join(unknown)}")
            networks = check_networks(body.get("networks"))
            out = []
            for serial in dict.fromkeys(serials):
                old = self.store.wifi_get(serial)
                self.store.wifi_set(serial, new_id(), merge_passwords(networks, old and old["networks"]))
                with self.hub.lock:
                    dev = self.hub.devices.get(serial)
                if dev is not None and dev.tls is not None:
                    dev.command("C:WIFI_STATUS")     # the answer starts the change
                out.append(self.wifi(serial))
            return out
        serial = serial_of(body)
        if path == "/api/install":
            room, bed = bed_of(body)
            values, profile, source = values_of(body), None, None
            if body.get("profilePath"):
                source = Path(str(body["profilePath"]))
                try:
                    profile = source.read_bytes()
                except OSError as error:
                    raise ValueError(f"cannot read {source}: {error.strerror}") from None
                hrp2_sha(profile)   # refuse anything that is not an HRP2 profile
            row = self.store.install(serial, room, bed, values, profile, str(source) if source else None)
            reconnect = bool(profile) and self.hub.refresh_profile(serial)
            return {"ok": True, "installation": installation(row), "reconnected": reconnect}
        if path == "/api/uninstall":
            return {"ok": True, "ended": self.store.uninstall(serial)}
        if path == "/api/assign":
            if body.get("room") is None:
                self.store.uninstall(serial)
            else:
                self.store.install(serial, *bed_of(body))
            return {"ok": True}
        if path == "/api/fall-ack":
            with self.hub.lock:
                dev = self.hub.devices.get(serial)
            result = dev.fall_ack() if dev else None
            if result is None:
                raise LookupError("module is not connected")
            self.store.event(serial, "fall_ack", result)
            return {"ok": True, "result": result}
        if path == "/api/ota":
            return self.hub.start_ota(serial, str(body.get("path", "")))
        if path == "/api/learn":
            geometry = body.get("geometry") or {}
            if not isinstance(geometry, dict) or set(geometry) - set(GEOMETRY) or any(
                    isinstance(v, bool) or not isinstance(v, (int, float)) or not -20 <= v <= 20
                    for v in geometry.values()):
                raise ValueError(f"geometry: numbers in metres for {', '.join(GEOMETRY)}")
            return self.hub.start_learn(serial, {k: float(v) for k, v in geometry.items()})
        raise LookupError("not found")


LOOPBACK = {"127.0.0.1", "::1"}
MOBILE_DIR = Path(__file__).with_name("mobile")
MOBILE_ASSETS = {
    "/m": ("index.html", "text/html; charset=utf-8"),
    "/m/": ("index.html", "text/html; charset=utf-8"),
    "/m/app.css": ("app.css", "text/css; charset=utf-8"),
    "/m/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/m/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/m/icon.svg": ("icon.svg", "image/svg+xml"),
    "/m/icon-192.png": ("icon-192.png", "image/png"),
    "/m/icon-512.png": ("icon-512.png", "image/png"),
}


def save_firmware(directory, data, name):
    """Keep an uploaded image under <db dir>/firmware/ and return its API answer."""
    check_image(data)
    sha = hashlib.sha256(data).hexdigest()
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", Path(name or "firmware.bin").stem)[:60] or "firmware"
    path = Path(directory) / f"{stem}-{sha[:12]}.bin"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.is_file():
        tmp = path.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.replace(path)
    return {"path": str(path), "sha256": sha, "size": len(data)}


def serve(api, port=8770, host="127.0.0.1", allow=(), tls=None, token=None, trust_loopback=True, *, read_only=False):
    """JSON API. Callers other than this PC must be in [allow] (IP addresses or CIDRs).

    With [tls] (an ssl.SSLContext) and [token], the same port also speaks HTTPS, and callers from
    other PCs must use it and send "Authorization: Bearer <token>"; this PC may still use plain HTTP.
    [trust_loopback] False treats this PC like another one (tests).
    [read_only] disables writes for the local preview fixture only (default API unchanged).
    """
    entries = tuple(map(str, allow))
    allowed = LOOPBACK | {entry for entry in entries if "/" not in entry}
    networks = tuple(ipaddress.ip_network(entry) for entry in entries if "/" in entry)
    if host not in LOOPBACK and not entries:
        raise ValueError("listening beyond this PC needs --api-allow with the dashboard PCs' addresses")
    if (tls is None) != (token is None):
        raise ValueError("HTTPS needs both a certificate and an access token")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def permitted(self, *, mobile=False):
            client = self.client_address[0].removeprefix("::ffff:")
            if client not in allowed and not any(ipaddress.ip_address(client) in net for net in networks):
                self.send(403, {"error": f"{client} may not use this hub; add it to --api-allow"})
                return False
            if (trust_loopback and client in LOOPBACK) or (tls is None and not mobile):
                return True
            if not isinstance(self.connection, ssl.SSLSocket):
                self.send(403, {"error": "use https:// with the hub access code"})
                return False
            if mobile:  # Only the public shell. The data API still needs the bearer header.
                return True
            given = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            if not hmac.compare_digest(given.encode(), token.encode()):
                self.send(401, {"error": "wrong or missing hub access code"})
                return False
            return True

        def send(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def handle_call(self, call):
            try:
                self.send(200, call())
            except LookupError as error:
                self.send(404, {"error": str(error)})
            except (ValueError, TypeError, json.JSONDecodeError) as error:
                self.send(400, {"error": str(error)})
            except Exception as error:  # noqa: BLE001 - never kill the server thread
                self.send(500, {"error": str(error)})

        def do_GET(self):
            url = urlparse(self.path)
            if url.path == "/m" or url.path.startswith("/m/"):
                if self.permitted(mobile=True):
                    self.serve_mobile(url.path)
                return
            if not self.permitted():
                return
            if url.path == "/api/dashboard":
                self.send(200, dashboard_store.latest(api.dashboard_dir))
                return
            if url.path in ("/api/record/file", "/api/dashboard/file"):
                try:
                    path = (dashboard_store.latest_file(api.dashboard_dir) if url.path == "/api/dashboard/file"
                            else api.record_file(parse_qs(url.query)))
                except LookupError as error:
                    self.send(404, {"error": str(error)})
                    return
                except ValueError as error:
                    self.send(400, {"error": str(error)})
                    return
                with path.open("rb") as stream:
                    size = os.fstat(stream.fileno()).st_size     # a live file keeps growing: send what is there now
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(size))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    left = size
                    while left and (chunk := stream.read(min(left, 1 << 20))):
                        self.wfile.write(chunk)
                        left -= len(chunk)
                return
            self.handle_call(lambda: api.get(url.path, parse_qs(url.query)))

        def serve_mobile(self, path):
            asset = MOBILE_ASSETS.get(path)
            if asset is None:
                self.send(404, {"error": "not found"})
                return
            name, content_type = asset
            try:
                body = (MOBILE_DIR / name).read_bytes()
            except FileNotFoundError:
                self.send(404, {"error": "not found"})
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; "
                             "style-src 'self'; img-src 'self'; connect-src 'self'; manifest-src 'self'; "
                             "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if read_only:
                self.close_connection = True
                if self.permitted():
                    self.send(405, {"error": "read-only preview"})
                return
            url = urlparse(self.path)
            action = url.path.rsplit("/", 1)[-1]
            length = int(self.headers.get("Content-Length", 0) or 0)
            limit = {"/api/firmware": SLOT_BYTES, "/api/dashboard": dashboard_store.LIMIT}.get(url.path, 4096)
            if length > limit:
                self.send(413, {"error": f"body larger than {limit} bytes"})
                self.close_connection = True
                return
            # read the body first: answering with unread data makes Windows reset the connection
            body = self.rfile.read(length)
            if not self.permitted():
                return
            if url.path == "/api/dashboard":
                if (self.headers.get("X-MedicalRadar-Action") != "dashboard" or
                        not self.headers.get("Content-Type", "").startswith("application/octet-stream")):
                    self.send(403, {"error": "missing X-MedicalRadar-Action or octet-stream content type"})
                    return
                note = unquote(self.headers.get("X-Note", ""))
                signature = self.headers.get("X-Signature", "")
                self.handle_call(lambda: dashboard_store.save(api.dashboard_dir, body, note, signature))
                return
            if url.path == "/api/firmware":
                if (self.headers.get("X-MedicalRadar-Action") != "firmware" or
                        not self.headers.get("Content-Type", "").startswith("application/octet-stream")):
                    self.send(403, {"error": "missing X-MedicalRadar-Action or octet-stream content type"})
                    return
                self.handle_call(lambda: save_firmware(api.firmware_dir, body, self.headers.get("X-File-Name")))
                return
            if (self.headers.get("X-MedicalRadar-Action") != action or
                    not self.headers.get("Content-Type", "").startswith("application/json")):
                self.send(403, {"error": "missing X-MedicalRadar-Action or JSON content type"})
                return
            self.handle_call(lambda: api.post(url.path, json.loads(body or b"{}")))

    class Server(ThreadingHTTPServer):
        def finish_request(self, request, client_address):
            secure = None
            if tls is not None:
                request.settimeout(10)
                try:
                    if request.recv(1, socket.MSG_PEEK) == b"":     # a TLS ClientHello: answer in HTTPS
                        secure = tls.wrap_socket(request, server_side=True)
                    (secure or request).settimeout(None)
                except (OSError, ssl.SSLError):
                    return
            try:
                super().finish_request(secure or request, client_address)
            finally:
                if secure is not None:
                    with contextlib.suppress(OSError, ssl.SSLError):
                        secure.close()

        def shutdown_request(self, request):
            with contextlib.suppress(OSError):
                super().shutdown_request(request)

    server = Server((host, port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True, name="api").start()
    return server
