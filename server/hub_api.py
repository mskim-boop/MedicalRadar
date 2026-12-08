"""Local JSON API of the MedicalRadar hub (127.0.0.1 only), used by the Flutter dashboard.

GET  /api/health
GET  /api/devices                      modules with assignment, online state and firmware (slot, build)
GET  /api/live                         latest 1 Hz row per module (bed label = "<room>-<bedNo>")
GET  /api/history?serial=|label=&from=&to=&limit=&step=1|60   (60: per-minute means)
GET  /api/events?serial=&from=&to=&kind=&limit=
POST /api/assign    {"serial": "...", "room": "302", "bedNo": 1}   (room null = unassign)
POST /api/fall-ack  {"serial": "..."}
POST /api/ota       {"serial": "...", "path": "C:/.../firmware.bin"}   wireless firmware update (hub_ota.py)
GET  /api/ota?serial=                  progress / result of the last update of a module

POSTs need "Content-Type: application/json" and "X-MedicalRadar-Action: <assign|fall-ack|ota>".
Times are local "YYYY-MM-DD HH:MM:SS".
"""
import json
import re
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

SERIAL = re.compile(r"^HRS-(\d{4}-\d{4}|[0-9A-F]{6})$")
TIME = re.compile(r"^\d{4}-\d{2}-\d{2}( \d{2}:\d{2}(:\d{2})?)?$")
HISTORY_LIMIT = 7 * 86400


def label(dev):
    return f"{dev['room']}-{dev['bed_no']}" if dev.get("room") is not None else None


class Api:
    def __init__(self, hub, store):
        self.hub, self.store = hub, store

    def devices(self):
        now = time.monotonic()
        with self.hub.lock:
            live = dict(self.hub.devices)
        out = []
        for d in self.store.devices():
            dev = live.get(d["serial"])
            out.append({"serial": d["serial"], "mac": d["mac"], "room": d["room"], "bedNo": d["bed_no"],
                        "label": label(d), "online": bool(dev and dev.online(now)), "lastSeen": d["last_seen"],
                        "lastIp": d["last_ip"], "profileSha": d["profile_sha"],
                        "firmware": {k: dev.fields.get(k) for k in ("part", "ota", "build", "proto")} if dev else None})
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

    def serial_for(self, query):
        serial = (query.get("serial") or [""])[0]
        bed = (query.get("label") or [""])[0]
        if bed:
            serial = next((d["serial"] for d in self.devices() if d["label"] == bed), "")
        return serial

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

    def get(self, path, query):
        if path == "/api/health":
            return {"ok": True, "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "modules": len(self.store.devices())}
        if path == "/api/devices":
            return self.devices()
        if path == "/api/live":
            return self.live()
        if path == "/api/history":
            serial = self.serial_for(query)
            if not serial:
                raise LookupError("unknown serial or bed label")
            start, end, limit = self.span(query)
            step = int((query.get("step") or ["1"])[0])
            if step not in (1, 60):
                raise ValueError("step must be 1 or 60 seconds")
            return {"serial": serial, "step": step, "rows": self.store.history(serial, start, end, limit, step)}
        if path == "/api/events":
            start, end, limit = self.span(query)
            kind = (query.get("kind") or [None])[0]
            return self.store.events(self.serial_for(query) or None, start, end, kind, min(limit, 10000))
        if path == "/api/ota":
            job = self.hub.ota_jobs.get((query.get("serial") or [""])[0])
            if job is None:
                raise LookupError("no update of this module since the hub started")
            return job.status()
        raise LookupError("not found")

    def post(self, path, body):
        serial = body.get("serial", "")
        if not SERIAL.match(str(serial)):
            raise ValueError("serial must look like HRS-2026-0001")
        if path == "/api/assign":
            room, bed = body.get("room"), body.get("bedNo")
            if room is not None and not (re.fullmatch(r"\d{3,4}", str(room)) and isinstance(bed, int) and 1 <= bed <= 99):
                raise ValueError("room must be digits like 302 and bedNo 1-99")
            self.store.assign(serial, None if room is None else str(room), bed if room is not None else None)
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
        raise LookupError("not found")


def serve(api, port=8770, host="127.0.0.1"):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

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
            self.handle_call(lambda: api.get(url.path, parse_qs(url.query)))

        def do_POST(self):
            url = urlparse(self.path)
            action = url.path.rsplit("/", 1)[-1]
            # read the body first: answering with unread data makes Windows reset the connection
            body = self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 4096))
            if (self.headers.get("X-MedicalRadar-Action") != action or
                    not self.headers.get("Content-Type", "").startswith("application/json")):
                self.send(403, {"error": "missing X-MedicalRadar-Action or JSON content type"})
                return
            self.handle_call(lambda: api.post(url.path, json.loads(body or b"{}")))

    server = ThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True, name="api").start()
    return server
