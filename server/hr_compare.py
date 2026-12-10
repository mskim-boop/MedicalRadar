"""Compare one HRS serial from the dashboard hub with a Garmin BLE heart-rate source."""

import argparse
import asyncio
import base64
import binascii
import csv
import hashlib
import hmac
import http.client
import json
import math
import os
import re
import ssl
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

HUB = "http://127.0.0.1:8770"
HR_SERVICE = "0000180d-0000-1000-8000-00805f9b34fb"
HR_MEASUREMENT = "00002a37-0000-1000-8000-00805f9b34fb"
HRS_HOLD = 3.0
GARMIN_HOLD = 5.0
PAIR_WINDOW = 2.0  # Receipt times on this PC, not sensor acquisition times.
GOOD = 95.0
PNG_PREFIX = b"data:image/png;base64,"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
CSV_FIELDS = ("date", "t", "serial", "presence", "hrs", "garmin", "diff", "acc")
CSV_HEADER = ("날짜", "시간", "HRS 시리얼", "재실", "HRS bpm", "Garmin bpm",
              "차이 HRS−Garmin bpm", "Garmin 기준 일치도 %")


def bpm(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if math.isfinite(number) and 1 <= number <= 65535 else None


def accuracy(hrs, garmin):
    return round(max(0.0, 100 * (1 - abs(hrs - garmin) / garmin)), 1)


def parse_hr(data):
    """Decode the BLE Heart Rate Measurement's 8-bit or 16-bit BPM field."""
    if len(data) < 2:
        return None
    if data[0] & 1:
        return (int.from_bytes(data[1:3], "little") or None) if len(data) >= 3 else None
    return data[1] or None


class PairStats:
    """Running error and correlation, without rescanning a long session."""

    def __init__(self):
        self.n = self.good = 0
        self.error = self.absolute = self.squared = self.agreement = 0.0
        self.minimum = 100.0
        self.mean_h = self.mean_g = self.var_h = self.var_g = self.covar = 0.0

    def add(self, hrs, garmin, agreement):
        self.n += 1
        diff = hrs - garmin
        self.error += diff
        self.absolute += abs(diff)
        self.squared += diff ** 2
        self.agreement += agreement
        self.minimum = min(self.minimum, agreement)
        self.good += agreement >= GOOD
        dh, dg = hrs - self.mean_h, garmin - self.mean_g
        self.mean_h += dh / self.n
        self.mean_g += dg / self.n
        self.var_h += dh * (hrs - self.mean_h)
        self.var_g += dg * (garmin - self.mean_g)
        self.covar += dh * (garmin - self.mean_g)

    def snapshot(self):
        n = self.n
        if not n:
            return {"n": 0}
        r = self.covar / math.sqrt(self.var_h * self.var_g) if self.var_h > 0 and self.var_g > 0 else None
        return {"n": n, "bias": round(self.error / n, 2), "mae": round(self.absolute / n, 2),
                "rmse": round(math.sqrt(self.squared / n), 2), "acc": round(self.agreement / n, 1),
                "acc_min": self.minimum, "good": round(100 * self.good / n, 1),
                "r": round(r, 3) if r is not None else None}


class State:
    def __init__(self, out_dir, serial="", garmin_address="", source_mode="hub"):
        self.lock = threading.Lock()
        self.out_dir = Path(out_dir)
        self.serial = serial
        self.garmin_address = garmin_address.upper()
        self.garmin_revision = 0
        self.source_mode = source_mode
        self.modules = {}
        self.garmin_devices = {}
        self.hrs = None
        self.hrs_stamp = None
        self.paired_hrs_time = None
        self.hrs_status = "허브 연결 대기" if source_mode == "hub" else "장비 연결 대기"
        self.garmin = None
        self.garmin_status = "Bluetooth 검색 대기"
        self.garmin_name = ""
        self.history = deque(maxlen=3600)
        self.last_folder = None
        self._new_session()

    def _new_session(self):
        self.session = []
        self.started = datetime.now()
        self.stats = PairStats()

    def _switch_source(self):
        self.history.clear()
        self.last_folder = None
        self._new_session()

    def reset_stats(self):
        with self.lock:
            self._new_session()

    def select_serial(self, value):
        with self.lock:
            if self.source_mode != "hub" or (value and value not in self.modules):
                raise ValueError("대시보드 목록에 있는 HRS 시리얼을 선택하세요.")
            if value != self.serial:
                self.serial = value
                self.hrs = self.hrs_stamp = None
                self.hrs_status = "선택 장비 수신 대기" if value else "HRS 시리얼을 선택하세요"
                self._switch_source()

    def update_hub(self, rows, now=None):
        now = time.monotonic() if now is None else now
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("허브 응답 형식 오류")
        with self.lock:
            known = {row["serial"]: row for row in rows
                     if isinstance(row.get("serial"), str) and row["serial"]}
            self.modules = {serial: {"serial": serial, "label": str(row.get("label") or ""),
                                     "online": row.get("online") is True}
                            for serial, row in sorted(known.items())}
            row = known.get(self.serial)
            if not self.serial:
                self.hrs_status = "HRS 시리얼을 선택하세요"
            elif row is None:
                self.hrs_status = "선택한 시리얼이 대시보드 목록에 없음"
            elif row.get("online") is not True:
                self.hrs_status = "선택 장비 오프라인"
            elif not isinstance(row.get("ts"), str) or not row["ts"].strip():
                self.hrs_status = "선택 장비의 최신 측정 대기"
            else:
                value = bpm(row.get("heart"))
                if row["ts"] != self.hrs_stamp:
                    self.hrs_stamp = row["ts"]
                    self.hrs = (value, str(row.get("presence") or "–"), now)
                if self.hrs and value is None:
                    self.hrs = (None, self.hrs[1], self.hrs[2])
                self.hrs_status = ("새 측정 대기" if not self.hrs or now - self.hrs[2] > HRS_HOLD
                                   else "수신 중" if value is not None else "수신 중 · 심박 값 없음")
                return
            self.hrs = None

    def hub_unavailable(self, reason):
        with self.lock:
            self.modules = {}
            self.hrs = None
            self.hrs_status = reason

    def update_local(self, row):
        serial = row["serial"]
        with self.lock:
            if not self.serial:
                self.serial = serial
            if serial != self.serial:
                return
            self.hrs = (bpm(row["heart_bpm"]), row["presence"], time.monotonic())
            self.hrs_status = "수신 중" if self.hrs[0] is not None else "수신 중 · 심박 값 없음"

    def update_garmin_devices(self, devices):
        with self.lock:
            self.garmin_devices = {d["address"].upper(): {"address": d["address"].upper(), "name": d["name"]}
                                   for d in devices}

    def select_garmin(self, address):
        address = address.upper()
        with self.lock:
            if address and address not in self.garmin_devices:
                raise ValueError("검색된 Bluetooth 심박 장치를 선택하세요.")
            if address != self.garmin_address:
                self._set_garmin(address)

    def _set_garmin(self, address):
        self.garmin_address = address
        self.garmin_revision += 1
        self.garmin = None
        self.garmin_name = self.garmin_devices.get(address, {}).get("name", "")
        self.garmin_status = "선택 장치 연결 대기" if address else "Bluetooth 심박 장치를 선택하세요"
        self._switch_source()

    def garmin_source(self):
        with self.lock:
            return self.garmin_address, self.garmin_revision

    def update_garmin(self, value, now=None, address="", revision=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            if not address or self.garmin_address != address.upper():
                return
            if revision is not None and revision != self.garmin_revision:
                return
            value = bpm(value)
            if value is not None:
                self.garmin = (value, now)
                self.garmin_status = "수신 중"

    def garmin_unavailable(self, reason, address="", revision=None):
        with self.lock:
            if address.upper() == self.garmin_address and (revision is None or revision == self.garmin_revision):
                self.garmin = None
                self.garmin_status = reason

    def tick(self, now=None, wall=None):
        now = time.monotonic() if now is None else now
        wall = datetime.now() if wall is None else wall
        with self.lock:
            h = self.hrs if self.hrs and now - self.hrs[2] <= HRS_HOLD else None
            g = self.garmin if self.garmin and now - self.garmin[1] <= GARMIN_HOLD else None
            hrs, garmin = h[0] if h else None, g[0] if g else None
            matched = hrs is not None and garmin is not None and abs(h[2] - g[1]) <= PAIR_WINDOW
            diff = round(hrs - garmin, 1) if matched else None
            agreement = accuracy(hrs, garmin) if matched else None
            point = {"date": wall.strftime("%Y-%m-%d"), "t": wall.strftime("%H:%M:%S"),
                     "serial": self.serial, "hrs": hrs, "garmin": garmin, "diff": diff,
                     "acc": agreement, "presence": h[1] if h else "–"}
            # A held value can stay on screen but must not add repeated statistics.
            if matched and self.paired_hrs_time != h[2]:
                self.paired_hrs_time = h[2]
                self.session.append(point)
                self.stats.add(hrs, garmin, agreement)
            self.history.append(point)
            return point

    def snapshot(self):
        with self.lock:
            now = time.monotonic()
            point = dict(self.history[-1]) if self.history else None
            if point:
                if not self.hrs or now - self.hrs[2] > HRS_HOLD:
                    point.update(hrs=None, presence="–", diff=None, acc=None)
                if not self.garmin or now - self.garmin[1] > GARMIN_HOLD:
                    point.update(garmin=None, diff=None, acc=None)
            return {"history": list(self.history), "point": point, "stats": self.stats.snapshot(),
                    "hrs_status": self.hrs_status,
                    "garmin_status": ("새 심박 알림 대기" if self.garmin and now - self.garmin[1] > GARMIN_HOLD
                                      else self.garmin_status),
                    "garmin_name": self.garmin_name, "serial": self.serial, "modules": list(self.modules.values()),
                    "garmin_devices": list(self.garmin_devices.values()), "garmin_address": self.garmin_address,
                    "source_mode": self.source_mode}

    def save(self, png):
        with self.lock:
            if not self.session:
                raise ValueError("저장할 비교 데이터가 없습니다.")
            rows = list(self.session)
            now = datetime.now()
            summary = {"started": self.started.isoformat(), "ended": now.isoformat(), "serial": self.serial,
                       "garmin": self.garmin_name, "garmin_address": self.garmin_address,
                       **self.stats.snapshot()}
            folder = self.out_dir / f"hr_compare_{now:%Y%m%d_%H%M%S_%f}"
            folder.mkdir(parents=True)
            with (folder / "data.csv").open("w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(CSV_HEADER)
                writer.writerows([row[k] for k in CSV_FIELDS] for row in rows)
            (folder / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                                                 encoding="utf-8")
            if png:
                (folder / "chart.png").write_bytes(png)
            self.last_folder = folder
            return folder, len(rows)


class HubClient:
    def __init__(self, base, access_code=""):
        self.url = urlsplit(base)
        if (self.url.scheme not in ("http", "https") or not self.url.hostname or self.url.username is not None
                or self.url.password is not None or self.url.path not in ("", "/")
                or self.url.query or self.url.fragment):
            raise ValueError("허브 주소는 http://호스트:포트 또는 https://호스트:포트 형식입니다.")
        self.port = self.url.port
        self.token = self.pin = ""
        if access_code:
            self.token, sep, pin = access_code.strip().rpartition(".")
            if self.url.scheme != "https" or not sep or not re.fullmatch(r"[0-9a-fA-F]{64}", pin) or not re.fullmatch(
                    r"[A-Za-z0-9_-]+", self.token):
                raise ValueError("접속 코드는 HTTPS 허브와 대시보드 접속 코드 형식을 사용해야 합니다.")
            self.pin = pin.lower()

    def read(self):
        host = self.url.hostname
        headers = {"Accept": "application/json"}
        if self.url.scheme == "https":
            context = ssl.create_default_context()
            if self.pin:
                # The hub's self-signed leaf is pinned before sending any bearer credential.
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
            conn = http.client.HTTPSConnection(host, self.port, timeout=3, context=context)
        else:
            conn = http.client.HTTPConnection(host, self.port, timeout=3)
        try:
            if self.pin:
                conn.connect()
                cert = conn.sock.getpeercert(binary_form=True)
                if not cert or not hmac.compare_digest(hashlib.sha256(cert).hexdigest(), self.pin):
                    raise ValueError("허브 인증서 지문 불일치")
                headers["Authorization"] = "Bearer " + self.token
            conn.request("GET", "/api/live", headers=headers)
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError(f"허브 응답 HTTP {response.status}")
            return json.loads(response.read(2_000_000))
        finally:
            conn.close()


def api_reader(state, client):
    while True:
        try:
            state.update_hub(client.read())
        except (OSError, ValueError, http.client.HTTPException) as error:
            state.hub_unavailable(f"허브 연결 실패 · {error}")
        time.sleep(.5)


def hrs_reader(state, port):
    """Preserve the legacy explicit SUM1 gateway/USB input for development use."""
    try:
        from hrs_link import Link
        from radar_wire import decode
    except ImportError:
        state.hub_unavailable("로컬 SUM1 연결에는 pyserial이 필요합니다")
        return
    while True:
        link = None
        try:
            link = Link(port)
            while True:
                link.pump(.1)
                link.notes.clear()
                link.cli.clear()
                link.raw.clear()
                while b"\n" in link.data:
                    line, _, rest = link.data.partition(b"\n")
                    link.data = bytearray(rest)
                    try:
                        kind, row = decode(line)
                        if bytes(kind) == b"SUM1":
                            state.update_local(row)
                    except ValueError:
                        continue
        except (OSError, ValueError) as error:
            state.hub_unavailable(f"로컬 장비 연결 끊김 · {error}")
        finally:
            if link:
                link.close()
        time.sleep(2)


async def garmin_loop(state, name_filter):
    try:
        from bleak import BleakClient, BleakScanner
    except ImportError:
        state.garmin_unavailable("BLE 모듈 없음 · Bleak 설치 필요", *state.garmin_source())
        return
    last_devices = {}
    while True:
        address, revision = state.garmin_source()
        try:
            if not address:
                state.garmin_unavailable("Bluetooth 검색 중")
                found = await BleakScanner.discover(timeout=5, return_adv=True)
                last_devices = {dev.address.upper(): dev for dev, adv in found.values()
                                if HR_SERVICE in {uuid.lower() for uuid in adv.service_uuids}}
                names = {dev.address.upper(): adv.local_name or dev.name or "이름 없음"
                         for dev, adv in found.values() if dev.address.upper() in last_devices}
                state.update_garmin_devices([{"address": a, "name": n} for a, n in sorted(names.items())])
                if name_filter and revision == 0 and state.garmin_source() == (address, revision):
                    matches = [a for a, n in names.items() if name_filter.casefold() in n.casefold()]
                    if len(matches) == 1:
                        state.select_garmin(matches[0])
                state.garmin_unavailable("Bluetooth 심박 장치를 선택하세요" if names else
                                         "심박 장치 미검색 · Garmin 심박 전송을 켜세요")
                await asyncio.sleep(1)
                continue
            state.garmin_unavailable("선택 장치에 연결 중", address, revision)
            device = last_devices.get(address) or await BleakScanner.find_device_by_address(address, timeout=6)
            if state.garmin_source() != (address, revision):
                continue
            if device is None:
                state.garmin_unavailable("선택 장치 미검색 · 심박 전송을 확인하세요", address, revision)
                await asyncio.sleep(2)
                continue
            disconnected = asyncio.Event()

            def on_disconnect(_client, addr=address, seq=revision, event=disconnected):
                state.garmin_unavailable("Bluetooth 끊김 · 재연결 중", addr, seq)
                event.set()

            def on_hr(_sender, data, addr=address, seq=revision):
                state.update_garmin(parse_hr(data), address=addr, revision=seq)

            async with BleakClient(device, disconnected_callback=on_disconnect, timeout=8) as client:
                with state.lock:
                    if (state.garmin_address, state.garmin_revision) == (address, revision):
                        state.garmin_name = state.garmin_name or device.name or address
                if state.garmin_source() != (address, revision):
                    continue
                state.garmin_unavailable("연결됨 · 심박 값 대기", address, revision)
                await client.start_notify(HR_MEASUREMENT, on_hr)
                while not disconnected.is_set() and state.garmin_source() == (address, revision):
                    await asyncio.sleep(.3)
            last_devices.pop(address, None)
        except Exception as error:
            last_devices.pop(address, None)
            state.garmin_unavailable(f"Bluetooth 오류 · {error}", address, revision)
            await asyncio.sleep(3)


def create_server(state, port=8766):
    page = Path(__file__).with_name("hr_compare.html").read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, code, body=b"", kind="text/plain; charset=utf-8"):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if body:
                self.wfile.write(body)

        def send_json(self, value):
            self.send(200, json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"),
                      "application/json; charset=utf-8")

        def local_request(self):
            expected = f"http://127.0.0.1:{self.server.server_port}"
            return (self.headers.get("Host", "") in (f"127.0.0.1:{self.server.server_port}",
                                                    f"localhost:{self.server.server_port}")
                    and self.headers.get("Origin", expected) in
                    (expected, f"http://localhost:{self.server.server_port}"))

        def do_GET(self):
            if not self.local_request():
                self.send(403)
            elif self.path == "/":
                self.send(200, page, "text/html; charset=utf-8")
            elif self.path == "/state":
                self.send_json(state.snapshot())
            else:
                self.send(404)

        def body(self, maximum):
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= maximum:
                raise ValueError("요청 크기를 확인하세요.")
            return self.rfile.read(length)

        def do_POST(self):
            if not self.local_request() or self.headers.get("X-HR-Compare", "") != self.path.lstrip("/"):
                self.send(403)
                return
            try:
                if self.path == "/select":
                    selection = json.loads(self.body(1024))
                    if not isinstance(selection, dict) or len(selection) != 1:
                        raise ValueError("장비를 한 개씩 선택하세요.")
                    key, value = next(iter(selection.items()))
                    if not isinstance(value, str):
                        raise ValueError("장비 선택 값이 올바르지 않습니다.")
                    if key == "serial":
                        state.select_serial(value)
                    elif key == "garmin_address":
                        state.select_garmin(value)
                    else:
                        raise ValueError("알 수 없는 장비 선택입니다.")
                    self.send(204)
                elif self.path == "/reset":
                    state.reset_stats()
                    self.send(204)
                elif self.path == "/save":
                    data = self.body(8_000_000)
                    png = b""
                    if data:
                        if not data.startswith(PNG_PREFIX):
                            raise ValueError("PNG 그래프 형식이 아닙니다.")
                        png = base64.b64decode(data[len(PNG_PREFIX):], validate=True)
                        if not png.startswith(PNG_SIGNATURE):
                            raise ValueError("PNG 그래프 형식이 아닙니다.")
                    folder, rows = state.save(png)
                    self.send_json({"folder": str(folder), "rows": rows})
                elif self.path == "/open":
                    with state.lock:
                        folder = state.last_folder
                    if folder is None or not hasattr(os, "startfile"):
                        raise ValueError("열 수 있는 저장 폴더가 없습니다.")
                    os.startfile(folder)
                    self.send(204)
                else:
                    self.send(404)
            except (ValueError, binascii.Error) as error:
                self.send(400, str(error).encode("utf-8"))
            except OSError as error:
                self.send(500, str(error).encode("utf-8"))

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hrs", default=HUB, help="hub URL, explicit SUM1 gateway URL, or USB COM port")
    parser.add_argument("--serial", default="", help="HRS serial to select at launch (otherwise choose on screen)")
    parser.add_argument("--garmin", default="", help="optional unique advertised device-name substring")
    parser.add_argument("--garmin-address", default="", help="optional known Bluetooth device address")
    parser.add_argument("--http-port", type=int, default=8766)
    parser.add_argument("--out-dir", type=Path, default=Path(os.environ.get("LOCALAPPDATA") or Path.home())
                        / "JCOMS" / "HRS-Garmin-Compare" / "records")
    parser.add_argument("--open-browser", action="store_true")
    parser.add_argument("--check-ble", action="store_true", help="check packaged BLE module imports without a scan")
    args = parser.parse_args(argv)
    if args.check_ble:
        from bleak import BleakClient, BleakScanner
        if os.name == "nt":
            from bleak.backends.winrt.client import BleakClientWinRT
            from bleak.backends.winrt.scanner import BleakScannerWinRT
            assert BleakClientWinRT and BleakScannerWinRT
        assert BleakClient and BleakScanner
        print("BLE modules OK")
        return 0
    is_hub = args.hrs.startswith(("http://", "https://"))
    try:
        hub = HubClient(args.hrs, os.environ.get("HRS_HUB_ACCESS_CODE", "")) if is_hub else None
        state = State(args.out_dir, args.serial, args.garmin_address, "hub" if is_hub else "local")
        server = create_server(state, args.http_port)
    except (OSError, ValueError) as error:
        parser.exit(1, f"HR Compare: {error}\n")
    if is_hub:
        threading.Thread(target=api_reader, args=(state, hub), daemon=True).start()
    else:
        threading.Thread(target=hrs_reader, args=(state, args.hrs), daemon=True).start()
    threading.Thread(target=lambda: asyncio.run(garmin_loop(state, args.garmin)), daemon=True).start()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"HRS vs Garmin: {url}\nExports: {args.out_dir}", flush=True)
    if args.open_browser:
        webbrowser.open(url)
    try:
        while True:
            time.sleep(1 - time.time() % 1)
            state.tick()
    except KeyboardInterrupt:
        return 0
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
