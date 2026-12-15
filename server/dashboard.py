"""Local web dashboard for the HRS_GUI2 firmware.

Runs server_empty_monitor.py as a child process, so the wire handling and
JSONL contract stay in one place, and serves a live page at
http://127.0.0.1:8765/ (stdlib only, bound to localhost).

    python -B server/dashboard.py --port COM3
"""
import argparse
import json
import queue
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from server import installation_setup, serials
STATUS_EVERY_S = 10

clients = []
clients_lock = threading.Lock()
last_status = {"line": None}
last_fall = None
last_installation = None
last_serial = None
SERIAL_FORMAT = re.compile(r"^(?:JCC|HRS)-(\d{4})-(\d{4})$")   # HRS = numbered before 2026-12-15
NEW_SERIAL = re.compile(r"^JCC-\d{4}-\d{4}$")
REGISTRY = installation_setup.BACKUPS / "hrs_serial_registry.json"
registry_lock = threading.Lock()


def load_registry():
    try:
        return json.loads(REGISTRY.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def remember_serial(serial, mac):
    """Registry maps each assigned serial to the module MAC it was written to."""
    if not serial or not mac or not SERIAL_FORMAT.match(serial):
        return
    with registry_lock:
        registry = load_registry()
        if registry.get(serial) != mac:
            registry[serial] = mac
            REGISTRY.write_text(json.dumps(registry, indent=1, sort_keys=True), encoding="utf-8")


def suggest_serial(mac=None):
    year = time.strftime("%Y")
    registry = load_registry()
    for serial, owner in registry.items():
        if owner == mac:
            return serials.canonical(serial)
    used = [int(m[2]) for serial in registry if (m := SERIAL_FORMAT.match(serial)) and m[1] == year]
    return f"JCC-{year}-{max(used, default=0) + 1:04d}"


class FallDisplay:
    """Keep the first observed start across browser reconnects, not across process exits."""
    def __init__(self):
        self.previous = None

    def accept(self, row):
        state = row.get("fall_state")
        if state is None or (self.previous and state == self.previous["state"]):
            return None
        alarm = state == 1
        label = {"presence": "재실 확인", "floor_quiet": "바닥 반사 변동 사라짐",
                 "floor_departure": "기립 후 바닥 공실 확인", "manual": "보호자 수동 확인"}.get(row.get("fall_clear_reason"))
        change = {"state": state, "at": row["at"], "frame": row["frame"],
                  "observed_start": alarm and row.get("fall") is True, "clear_label": label}
        if alarm:
            detail = "낙상의심" if change["observed_start"] else "이전 낙상의심 상태 확인"
            change["log"] = f"{detail} (프레임 {row['frame']})"
        elif self.previous is not None:
            change["log"] = f"정상 · 낙상 해제 — {label or '해제 사유 미확인'} (프레임 {row['frame']})"
        self.previous = change
        return change


def event_bytes(kind, data):
    return f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")


def broadcast(kind, data):
    global last_fall, last_installation, last_serial
    msg = event_bytes(kind, data)
    with clients_lock:
        if kind == "serial":
            last_serial = data
        if kind == "fall-state":
            last_fall = {k: v for k, v in data.items() if k != "log"}
        elif kind == "installation":
            last_installation = data
        for q in list(clients):
            try:
                q.put_nowait(msg)
            except queue.Full:
                clients.remove(q)


def parse_status(line):
    fields = dict(part.split("=", 1) for part in line.split()[1:] if "=" in part)
    return {"raw": line.strip(), "fields": fields, "at": time.time()}


def pump_stdout(proc, stopping=None):
    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            broadcast("log", {"text": line, "at": time.time()})
            continue
        row["at"] = time.time()
        broadcast("row", row)
    if stopping is None or not stopping.is_set():
        broadcast("log", {"text": "monitor stdout closed", "at": time.time(), "level": "error"})


def pump_stderr(proc, stopping=None):
    fall = FallDisplay()
    for line in proc.stderr:
        line = line.rstrip()
        if not line:
            continue
        if line.startswith("SCENE_JSON "):
            try:
                row = json.loads(line.removeprefix("SCENE_JSON "))
            except ValueError:
                broadcast("log", {"text": line, "at": time.time()})
                continue
            row["at"] = time.time()
            broadcast("scene", row)
            if change := fall.accept(row):
                broadcast("fall-state", change)
        elif line.startswith("HRS_GUI2 "):
            last_status["line"] = parse_status(line)
            broadcast("status", last_status["line"])
        elif line.startswith("INSTALLATION_JSON "):
            try:
                broadcast("installation", json.loads(line.removeprefix("INSTALLATION_JSON ")))
            except ValueError:
                broadcast("log", {"text": "Invalid installation status", "at": time.time(), "level": "error"})
        elif line.startswith(("SUMMARY_JSON ", "SERIAL_JSON ", "SERIAL_SET_JSON ")):
            prefix, _, payload = line.partition(" ")
            try:
                data = json.loads(payload)
            except ValueError:
                broadcast("log", {"text": line, "at": time.time(), "level": "error"})
                continue
            if prefix == "SERIAL_JSON" and not data.get("provisional"):
                try:
                    remember_serial(data.get("serial"), data.get("mac"))
                except OSError as exc:
                    broadcast("log", {"text": f"시리얼 대장 저장 실패: {exc}", "at": time.time(), "level": "error"})
            broadcast({"SUMMARY_JSON": "summary", "SERIAL_JSON": "serial", "SERIAL_SET_JSON": "serial-set"}[prefix], data)
        elif line.startswith("FALL_ACK_JSON "):
            try:
                ack = json.loads(line.removeprefix("FALL_ACK_JSON "))
            except ValueError:
                broadcast("log", {"text": line, "at": time.time(), "level": "error"})
                continue
            broadcast("fall-ack", ack)
            if not ack["ok"]:
                broadcast("log", {"text": f"수동 확인 실패 — {ack['result']}", "at": time.time(), "level": "error"})
        else:
            broadcast("log", {"text": line, "at": time.time()})
    if stopping is None or not stopping.is_set():
        broadcast("log", {"text": f"monitor exited ({proc.wait()})", "at": time.time(), "level": "error"})


def send_monitor_command(proc, lock, command):
    with lock:
        if proc.poll() is not None:
            raise OSError("serial monitor exited")
        proc.stdin.write(command + "\n")
        proc.stdin.flush()


def ask_status(proc, lock, stopping):
    while proc.poll() is None and not stopping.wait(STATUS_EVERY_S):
        try:
            send_monitor_command(proc, lock, "status")
        except OSError:
            return


class SetupJob:
    def __init__(self, server, port, *, root=installation_setup.BACKUPS):
        self.server, self.port, self.root = server, port, root
        self.lock = threading.Lock()
        self.state = {"busy": False, "message": "설치 설정을 사용할 수 있습니다."}
        self.stop_event = threading.Event()
        self.pumps = []
        self.closed = threading.Event()
        self.job = None

    def start_monitor(self):
        proc = subprocess.Popen([sys.executable, "-B", str(HERE / "server_empty_monitor.py"),
                                 "--port", self.port, "--scene-events", "--installation-mode"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace", bufsize=1)
        stopping = self.stop_event = threading.Event()
        self.server.monitor_proc = proc
        self.pumps = [threading.Thread(target=target, args=args, daemon=True) for target, args in (
            (pump_stdout, (proc, stopping)), (pump_stderr, (proc, stopping)),
            (ask_status, (proc, self.server.monitor_lock, stopping)))]
        for thread in self.pumps:
            thread.start()

    def stop_monitor(self):
        proc = self.server.monitor_proc
        if proc is None:
            return
        self.stop_event.set()
        if proc.poll() is None:
            try:
                send_monitor_command(proc, self.server.monitor_lock, "exit")
                proc.wait(timeout=4)
            except (OSError, subprocess.TimeoutExpired):
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
        for thread in self.pumps:
            thread.join(timeout=.5)
        self.server.monitor_proc = None

    def snapshot(self):
        with clients_lock:
            installed = last_installation
        return dict(values=({key: installed[key] for key in installation_setup.FIELDS}
                           if installed and installed["configured"] else installation_setup.DEFAULT),
                    supported=installed is not None, installed=installed,
                    can_restore=installation_setup.previous_backup(self.root) is not None, **self.state)

    def progress(self, message, **extra):
        self.state = {"busy": self.lock.locked(), "message": message, **extra}
        broadcast("setup", self.state)

    def begin(self, restore=False, values=None):
        installation_setup.check_port(self.port)
        if not restore:
            values, _, _ = installation_setup.geometry(values)
        elif installation_setup.previous_backup(self.root) is None:
            raise ValueError("검증된 이전 HRP2 백업이 없습니다.")
        if last_installation is None and not restore:
            raise ValueError("설치 설정을 지원하는 펌웨어가 연결되지 않았습니다.")
        if self.closed.is_set() or not self.lock.acquire(blocking=False):
            raise RuntimeError("다른 설치 작업이 진행 중입니다.")
        self.progress("설치 작업을 시작합니다.")
        self.job = threading.Thread(target=self.run, args=(restore, values), daemon=False)
        self.job.start()

    def close(self):
        self.closed.set()
        if self.job is not None:
            self.job.join()
        self.stop_monitor()

    def run(self, restore, values):
        global last_installation, last_fall
        message, extra = "설치 작업 종료", {}
        try:
            self.progress("대시보드의 COM3 연결을 닫는 중")
            self.stop_monitor()
            with clients_lock:
                last_fall, last_installation, last_status["line"] = None, None, None
            if restore:
                p, result = installation_setup.restore(self.port, self.root, self.progress)
                message, extra = "이전 HRP2 복원 완료", {"backup": p.name, "verification": result}
            else:
                session, info = installation_setup.learn_and_apply(self.port, values, self.root, self.progress)
                message, extra = "빈방 학습 및 설치 적용 완료", {"session": session.name, **info}
        except Exception as exc:
            message, extra = f"설치 작업 중단 · {exc}", {"error": True}
        finally:
            try:
                if self.server.monitor_proc is None and not self.closed.is_set():
                    self.start_monitor()
            except OSError as exc:
                message, extra = f"{message} · 대시보드 재연결 실패: {exc}", {**extra, "error": True}
            self.lock.release()
            self.progress(message, **extra)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path in ("/installation/learn", "/installation/restore"):
            self.setup_request()
            return
        if self.path == "/serial":
            self.serial_request()
            return
        if self.path != "/fall-ack":
            self.send_error(404)
            return
        port = self.server.server_port
        host = self.headers.get("Host")
        if (host not in {f"localhost:{port}", f"127.0.0.1:{port}"} or
                self.headers.get("Origin") != f"http://{host}" or
                self.headers.get("X-MedicalRadar-Action") != "fall-ack" or
                self.headers.get("Content-Length", "0") != "0"):
            self.send_error(403)
            return
        with clients_lock:
            status = last_status["line"] or {}
            active = last_fall and last_fall["state"] == 1
        setup = getattr(self.server, "setup", None)
        if ((setup and setup.lock.locked()) or not active or not status.get("fields", {}).get("wire", "0").isdigit() or int(status["fields"]["wire"]) < 6 or
                time.time() - status["at"] > 3 * STATUS_EVERY_S):
            self.send_error(409, "No active latch on a connected wire-v6 monitor")
            return
        try:
            send_monitor_command(self.server.monitor_proc, self.server.monitor_lock, "FALL_ACK")
        except OSError:
            self.send_error(503, "Serial monitor unavailable")
            return
        self.send_response(202)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def setup_request(self):
        host = self.headers.get("Host")
        port = self.server.server_port
        if (host not in {f"localhost:{port}", f"127.0.0.1:{port}"} or
                self.headers.get("Origin") != f"http://{host}" or
                self.headers.get("X-MedicalRadar-Action") != "installation"):
            self.send_error(403)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 <= size <= 1024:
                raise ValueError("요청 크기가 올바르지 않습니다.")
            self.connection.settimeout(3)
            values = json.loads(self.rfile.read(size)) if size else None
            self.server.setup.begin(restore=self.path.endswith("/restore"), values=values)
            self.send_json(202, {"accepted": True})
        except (TimeoutError, OSError, ValueError, TypeError) as exc:
            self.send_json(400, {"error": str(exc)})
        except RuntimeError as exc:
            self.send_json(409, {"error": str(exc)})

    def serial_request(self):
        host = self.headers.get("Host")
        port = self.server.server_port
        if (host not in {f"localhost:{port}", f"127.0.0.1:{port}"} or
                self.headers.get("Origin") != f"http://{host}" or
                self.headers.get("X-MedicalRadar-Action") != "serial"):
            self.send_error(403)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 256:
                raise ValueError("요청 크기가 올바르지 않습니다.")
            self.connection.settimeout(3)
            serial = str(json.loads(self.rfile.read(size)).get("serial", "")).strip()
            if not NEW_SERIAL.match(serial):
                raise ValueError("시리얼은 JCC-2026-0001 형식이어야 합니다.")
            with clients_lock:
                current = last_serial
            if not current or not current.get("mac"):
                raise RuntimeError("시리얼 기록을 지원하는 장치가 연결되지 않았습니다.")
            owner = load_registry().get(serial)
            if owner and owner != current["mac"]:
                raise RuntimeError(f"{serial}은(는) 다른 모듈(MAC {owner})에 이미 기록되어 있습니다.")
            if self.server.setup.lock.locked():
                raise RuntimeError("설치 작업 중에는 시리얼을 기록할 수 없습니다.")
            send_monitor_command(self.server.monitor_proc, self.server.monitor_lock, f"serial {serial}")
            self.send_json(202, {"accepted": True})
        except (TimeoutError, OSError, ValueError, TypeError, AttributeError) as exc:
            self.send_json(400, {"error": str(exc)})
        except RuntimeError as exc:
            self.send_json(409, {"error": str(exc)})

    def send_json(self, code, value):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/":
            body = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/installation":
            self.send_json(200, self.server.setup.snapshot())
        elif self.path == "/serial":
            with clients_lock:
                current = last_serial
            self.send_json(200, {"current": current, "suggestion": suggest_serial(current and current.get("mac"))})
        elif self.path == "/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            q = queue.Queue(maxsize=2000)
            with clients_lock:
                if last_status["line"]:
                    q.put(event_bytes("status", last_status["line"]))
                if last_fall is not None:
                    q.put(event_bytes("fall-state", last_fall))
                if last_installation is not None:
                    q.put(event_bytes("installation", last_installation))
                if last_serial is not None:
                    q.put(event_bytes("serial", last_serial))
                clients.append(q)
            try:
                while True:
                    try:
                        self.wfile.write(q.get(timeout=15))
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
            except OSError:
                pass
            finally:
                with clients_lock:
                    if q in clients:
                        clients.remove(q)
        else:
            self.send_error(404)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", required=True, help="Device serial port, e.g. COM3")
    ap.add_argument("--http-port", type=int, default=8765)
    args = ap.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.http_port), Handler)
    server.monitor_proc, server.monitor_lock = None, threading.Lock()
    server.setup = SetupJob(server, args.port)
    server.setup.start_monitor()
    print(f"Dashboard: http://127.0.0.1:{args.http_port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.setup.close()
        server.server_close()


PAGE = r"""<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8"><title>MedicalRadar COM3</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#f6f7f9;--card:#fff;--ink:#1d2330;--mute:#6b7280;--line:#e5e7eb;--ok:#15803d;--warn:#b45309;--bad:#b91c1c;--hr:#c2410c;--rr:#1d4ed8}
*{box-sizing:border-box}body{margin:0;font:14px/1.45 system-ui,"Segoe UI","Malgun Gothic",sans-serif;background:var(--bg);color:var(--ink)}
header{display:flex;align-items:center;gap:12px;padding:14px 22px;border-bottom:1px solid var(--line);background:var(--card)}
header h1{font-size:16px;margin:0}#conn{margin-left:auto;font-size:13px;color:var(--mute)}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;background:var(--mute);margin-right:6px}
main{padding:18px 22px;display:grid;gap:16px;max-width:1200px}
.tiles{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.tile .k{color:var(--mute);font-size:12px}.tile .v{font-size:34px;font-weight:650;font-variant-numeric:tabular-nums;margin-top:2px}
.tile .s{color:var(--mute);font-size:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.card h2{font-size:13px;margin:0 0 10px;color:var(--mute);font-weight:600}
#floorDiag{font-variant-numeric:tabular-nums;margin:0 0 4px}#floorPose,#fallCode{color:var(--mute);font-size:12px}
#fallAck{margin-top:8px;padding:5px 8px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:var(--ink)}
#fallAck:disabled{opacity:.5}
canvas{width:100%;height:220px;display:block}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:16px}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}td{padding:4px 0;border-bottom:1px solid var(--line)}td:last-child{text-align:right}
#log,#summaryLines{font:12px/1.5 ui-monospace,Consolas,monospace;max-height:220px;overflow:auto;white-space:pre-wrap}
#serialBadge{font-size:13px;padding:2px 8px;border:1px solid var(--line);border-radius:6px;font-variant-numeric:tabular-nums}
#serialForm input{padding:5px;border:1px solid var(--line);border-radius:5px;font:inherit;width:150px}
.legend span{margin-right:14px;font-size:12px}.legend i{display:inline-block;width:10px;height:3px;margin-right:5px;vertical-align:middle}
.setupFields{display:grid;grid-template-columns:repeat(auto-fit,minmax(126px,1fr));gap:8px}
.setupFields label{display:grid;gap:3px;color:var(--mute);font-size:12px}
.setupFields input{min-width:0;width:100%;padding:5px;border:1px solid var(--line);border-radius:5px;font:inherit;color:var(--ink)}
.setupFields input[readonly]{background:var(--bg)} #installationResult{overflow-wrap:anywhere;font-size:12px;color:var(--mute)}
@media (max-width:800px){.tiles{grid-template-columns:repeat(2,1fr)}.grid2{grid-template-columns:1fr}}
</style></head><body>
<header><h1>MedicalRadar · COM3 실시간 모니터</h1><span id="serialBadge">시리얼 확인 중</span><div id="conn"><span class="dot" id="dot"></span><span id="connText">연결 중…</span></div></header>
<main>
<section class="tiles">
 <div class="tile"><div class="k">침대 재실</div><div class="v" id="presence">–</div><div class="s" id="presenceSince"></div></div>
 <div class="tile"><div class="k">심박 (bpm, 1분 평균)</div><div class="v" id="hr" style="color:var(--hr)">–</div><div class="s">재실 60초 후부터 출력</div></div>
 <div class="tile"><div class="k">호흡 (회/분, 1분 평균)</div><div class="v" id="rr" style="color:var(--rr)">–</div><div class="s">재실 60초 후부터 출력</div></div>
 <div class="tile"><div class="k">낙상</div><div class="v" id="fall">–</div><div class="s" id="fallLast">경보 없음</div><div id="fallCode"></div>
 <button id="fallAck" type="button" disabled>보호자 수동 확인</button><div id="fallAckStatus" class="s" role="status"></div></div>
</section>
<section class="card"><h2>1초 출력 (날짜,시간,시리얼,재실,심박,호흡,낙상)</h2>
 <div id="summaryLines">출력 대기 중</div>
 <form id="serialForm"><p>시리얼 기록 <input name="serial" placeholder="JCC-2026-0001" pattern="JCC-\d{4}-\d{4}" required>
  <button type="submit">모듈에 기록</button> <span id="serialStatus" class="s" role="status"></span></p></form>
</section>
<section class="card"><h2>설치 설정 / 빈방 학습</h2>
 <form id="installationForm">
  <div class="setupFields">
   <label>설치 높이 (m)<input name="height" required type="number" step="any" min="-1000" max="1000"></label>
   <label>침대 왼쪽 X (m)<input name="left" required type="number" step="any"></label>
   <label>침대 오른쪽 X (m)<input name="right" required type="number" step="any"></label>
   <label>Y 최소 (m)<input name="front" required type="number" step="any"></label>
   <label>Y 최대 (m)<input name="back" required type="number" step="any"></label>
   <label>양옆 바닥 폭 (m)<input name="margin" required type="number" step="any" min="0.1" max="2"></label>
   <label>침대 높이 (m)<input name="bed_height" required type="number" step="any" min="0.25" max="1.5"></label>
   <label>센서 X / Y (m)<input readonly value="0 / 0"></label>
   <label>좌우 회전 (°)<input readonly value="0"></label>
   <label>위아래 회전 (°)<input readonly value="-90"></label>
   <label>기울기 (°)<input readonly value="0"></label>
  </div>
  <p><button id="learnEmpty" type="submit" disabled>빈방 학습 후 적용</button>
     <button id="restoreHrp" type="button" disabled>이전 HRP2 복원</button></p>
 </form>
 <div id="installationProgress" role="status" aria-live="polite">설치 정보 확인 중</div>
 <div id="installationResult"></div><small id="installationIdentity"></small>
</section>
<section class="card"><h2>바닥 반사 진단</h2>
 <p id="floorDiag" aria-live="off">바닥 신호 진단 대기 중</p><small id="floorPose" aria-live="off"></small>
 <div class="s" id="floorRule">wire v6에서는 5초 변동폭이 0.25 dB 미만으로 2초 연속이면 해제합니다. 공간 진단값은 참고용입니다.</div>
</section>
<section class="card"><h2>최근 10분 추이</h2>
 <p id="vitalTiming" aria-live="off">생체 결과 대기 중</p>
 <div class="legend"><span><i style="background:var(--hr)"></i>심박</span><span><i style="background:var(--rr)"></i>호흡</span><span><i style="background:#9ca3af"></i>재실 구간</span></div>
 <canvas id="chart"></canvas></section>
<section class="grid2">
 <div class="card"><h2>장치 상태 <span id="statusAge"></span></h2><table id="status"></table></div>
 <div class="card"><h2>이벤트 · 진단</h2><div id="log"></div></div>
</section>
</main>
<script>
const $=id=>document.getElementById(id);
const WINDOW=600, rows=[]; let lastFrame=null, gaps=0, rateCount=0, rate=0, presenceSince=null, lastPresence=undefined, lastRowAt=0, lastFloorAt=0;
const LABEL={state:"상태",radar:"레이더",frames:"처리 프레임",bad:"오류 프레임",overflow:"UART 넘침",history_overrun:"기록 넘침",
 history_peak:"기록 최대 (B)",max_us:"최대 처리시간 (µs)",dram_free:"DRAM 여유 (B)",dram_min:"DRAM 최소 여유 (B)",largest:"최대 연속 블록 (B)",stack_free:"스택 여유 (B)"};
function log(text,level){const d=document.createElement("div");d.textContent=new Date().toLocaleTimeString()+"  "+text;
 if(level==="error")d.style.color="var(--bad)";else if(level==="warn")d.style.color="var(--warn)";$("log").prepend(d);
 while($("log").children.length>300)$("log").lastChild.remove();}
function fmt(v){return v===null||v===undefined?"–":(Math.round(v*10)/10).toFixed(1)}
const es=new EventSource("/events");
const installForm=$("installationForm"); let setupBusy=false, setupSupported=false, setupCanRestore=false;
function setupButtons(){
 $("learnEmpty").disabled=setupBusy||!setupSupported;$("restoreHrp").disabled=setupBusy||!setupCanRestore;
}
function setupState(s){
 setupBusy=s.busy;setupButtons();$("installationProgress").textContent=s.message;
 $("installationProgress").style.color=s.error?"var(--bad)":"var(--ink)";
 const result=s.verification, installed=result?.installation;
 if(result&&installed){
  const diff=s.old_stats&&s.new_stats?` · 바닥 기준 ${s.old_stats.floor_baseline_db.toFixed(2)} → ${s.new_stats.floor_baseline_db.toFixed(2)} dB`:"";
  $("installationResult").textContent=`CRC ${installed.hrp_crc} · 연속 ${result.frames} 프레임${diff} · ${s.session||s.backup||""}`;
 }
}
async function loadSetup(prefill){
 try{
  const r=await fetch("/installation",{cache:"no-store"});if(!r.ok)throw Error("설치 상태 조회 실패");
  const s=await r.json();setupSupported=s.supported;setupCanRestore=s.can_restore;
  if(prefill&&!s.busy)for(const [k,v]of Object.entries(s.values))installForm.elements.namedItem(k).value=v;
  setupState(s);
  $("installationIdentity").textContent=s.installed?.configured?`설치 HRP2 CRC ${s.installed.hrp_crc} · SHA-256 ${s.installed.hrp_sha}`:"";
  if(!s.supported&&!s.busy&&!s.error)$("installationProgress").textContent="설치 설정을 지원하는 장치 응답 대기 중";
 }catch(e){$("installationProgress").textContent=e.message;}
}
async function setupRequest(path, values){
 if(setupBusy)return;
 setupBusy=true;setupButtons();$("installationResult").textContent="";
 $("installationProgress").textContent="요청 전송 중";
 try{
  const r=await fetch(path,{method:"POST",headers:{"X-MedicalRadar-Action":"installation","Content-Type":"application/json"},body:JSON.stringify(values)});
  const data=await r.json();if(!r.ok)throw Error(data.error||"설치 요청 실패");
 }catch(e){setupBusy=false;setupButtons();$("installationProgress").textContent=e.message;}
}
installForm.addEventListener("submit",e=>{
 e.preventDefault();
 if(!confirm("준비 시간 동안 감지 구역에서 나가세요. 빈방 학습이 정상 완료되면 기존 HRP2를 백업하고 새 설정을 적용합니다. 계속할까요?"))return;
 const values=Object.fromEntries([...new FormData(installForm)].map(([k,v])=>[k,Number(v)]));
 setupRequest("/installation/learn",values);
});
$("restoreHrp").addEventListener("click",()=>{
 if(confirm("최근 백업한 이전 HRP2를 COM3에 복원할까요?"))setupRequest("/installation/restore",null);
});
es.addEventListener("setup",e=>{const s=JSON.parse(e.data);setupState(s);if(!s.busy)loadSetup(true);});
es.addEventListener("installation",()=>loadSetup(true));
loadSetup(true);
let summaryCount=0;
es.addEventListener("summary",e=>{const r=JSON.parse(e.data),box=$("summaryLines");
 if(!summaryCount++)box.textContent="";
 const d=document.createElement("div");d.textContent=r.line+(r.clock_synced?"":"  (장치 시각 미동기)");
 if(r.fall==="낙상의심")d.style.color="var(--bad)";box.prepend(d);while(box.children.length>60)box.lastChild.remove();});
async function loadSerial(){try{const r=await fetch("/serial",{cache:"no-store"});const s=await r.json();
 const f=$("serialForm").elements.serial;if(!f.value)f.value=s.suggestion;}catch{}}
es.addEventListener("serial",e=>{const s=JSON.parse(e.data);
 $("serialBadge").textContent=`${s.serial}${s.provisional?" (임시)":""} · 시각 ${s.time==="synced"?"동기":"미동기"}`;
 $("serialBadge").style.color=s.provisional?"var(--warn)":"var(--ink)";loadSerial();});
es.addEventListener("serial-set",e=>{const a=JSON.parse(e.data);
 $("serialStatus").textContent=a.ok?"기록 완료":`기록 실패 · ${a.result}`;$("serialStatus").style.color=a.ok?"var(--ok)":"var(--bad)";});
$("serialForm").addEventListener("submit",async e=>{e.preventDefault();const serial=e.target.elements.serial.value.trim();
 if(!confirm(`이 모듈의 시리얼을 ${serial}(으)로 기록할까요?`))return;$("serialStatus").textContent="기록 중";
 try{const r=await fetch("/serial",{method:"POST",headers:{"X-MedicalRadar-Action":"serial","Content-Type":"application/json"},body:JSON.stringify({serial})});
  if(!r.ok){const d=await r.json();throw Error(d.error||"기록 요청 실패");}}catch(err){$("serialStatus").textContent=err.message;$("serialStatus").style.color="var(--bad)";}});
loadSerial();
es.onopen=()=>{$("dot").style.background="var(--ok)";$("connText").textContent="연결됨";};
es.onerror=()=>{$("dot").style.background="var(--bad)";$("connText").textContent="연결 끊김 (재시도 중)";};
let queueDepth=null, vitalLatency=null, vitalFrame=null;
function timing(){
 const latency=vitalLatency===null?"대기 중":`${fmt(vitalLatency)} ms (프레임 ${vitalFrame})`;
 $("vitalTiming").textContent=`생체 결과 지연 ${latency} · 생체 계산 큐 ${queueDepth??"—"}`;
}
es.addEventListener("scene",e=>{const r=JSON.parse(e.data);lastRowAt=Date.now();rateCount++;
 if(lastFrame!==null&&r.frame!==((lastFrame+1)>>>0)){gaps++;log(`프레임 누락: ${lastFrame} → ${r.frame}`,"warn");}lastFrame=r.frame;
 queueDepth=r.vitals_queue_depth??null;timing();
 if(r.floor_raw_db!=null){lastFloorAt=Date.now();
  const spread=r.floor_spread_5s_db==null?"수집 중":`${r.floor_spread_5s_db.toFixed(2)} dB`;
  const shape=r.floor_shape_bp==null?"":` · 배경 형상 차이 ${(r.floor_shape_bp/100).toFixed(2)}% · 초과 반사 ${(r.floor_excess_bp/100).toFixed(2)}% · 초과 셀 ${r.floor_hot_cells}`;
  $("floorDiag").textContent=`바닥 원신호 ${r.floor_raw_db.toFixed(2)} dB · 5초 변동폭 ${spread}${shape}`;
 }
 if(r.floor_standing!=null)$("floorPose").textContent=`기립 반사 ${r.floor_standing?"감지":"미감지"} · 저상 점 ${r.floor_low_points} · 바닥 아래 점 ${r.floor_below_points}`;
 const p=r.presence;$("presence").textContent=p===true?"재실":p===false?"비어 있음":"판정 중";
 $("presence").style.color=p===true?"var(--ok)":p===false?"var(--ink)":"var(--mute)";
 if(p!==lastPresence){presenceSince=Date.now();if(lastPresence!==undefined)log(`재실 변경: ${lastPresence} → ${p}`);lastPresence=p;}
 if(r.fall_state==null&&!knowLatchedFall){
  $("fall").textContent=r.fall===true?"경보":r.fall===false?"정상":"판정 중";
  $("fall").style.color=r.fall===true?"var(--bad)":"var(--ink)";
  if(r.fall){$("fallLast").textContent="마지막 경보 "+new Date(r.at*1000).toLocaleTimeString()+` (프레임 ${r.frame})`;log(`낙상 경보 (프레임 ${r.frame})`,"error");}
 }
});
let knowLatchedFall=false, activeFall=false, canFallAck=false, ackPending=false, ackTimer;
function ackButton(){$("fallAck").disabled=!activeFall||!canFallAck||ackPending;}
function ackFinished(message){clearTimeout(ackTimer);ackPending=false;$("fallAckStatus").textContent=message;ackButton();}
$("fallAck").addEventListener("click",async()=>{
 if(!activeFall||!canFallAck||ackPending)return;
 if(!confirm("대상자의 상태와 현장 안전을 직접 확인했으며, 이 낙상 경보를 수동으로 해제하시겠습니까?"))return;
 ackPending=true;ackButton();$("fallAckStatus").textContent="장치 응답 대기 중";
 ackTimer=setTimeout(()=>ackFinished("장치 응답을 확인하지 못했습니다"),12000);
 try{const r=await fetch("/fall-ack",{method:"POST",headers:{"X-MedicalRadar-Action":"fall-ack"}});
     if(!r.ok)ackFinished("수동 확인 요청을 보내지 못했습니다");}
 catch{ackFinished("수동 확인 요청을 보내지 못했습니다");}
});
es.addEventListener("fall-ack",e=>{const a=JSON.parse(e.data);
 ackFinished(a.ok?(a.result==="CLEARED"?"장치 수동 해제 확인":"이미 해제됨"):"장치에서 수동 해제를 확인하지 못했습니다");
});
es.addEventListener("fall-state",e=>{const f=JSON.parse(e.data),alarm=f.state===1;
 knowLatchedFall=true;
 activeFall=alarm;ackButton();
 $("fallCode").textContent=`fall_state=${f.state}`;
 $("fall").textContent=alarm?"낙상의심":"정상";
 $("fall").style.color=alarm?"var(--bad)":"var(--ink)";
 const at=new Date(f.at*1000).toLocaleTimeString();
 $("fallLast").textContent=alarm?(f.observed_start?`시작 ${at}`:`연결 전 낙상의심 · 첫 확인 ${at}`):
  f.clear_label?`해제 ${f.clear_label}`:"경보 없음";
 if(f.log)log(f.log,alarm?"error":"");
});
es.addEventListener("row",e=>{const r=JSON.parse(e.data);
 rows.push(r);while(rows.length>WINDOW)rows.shift();
 $("hr").textContent=fmt(r.heart_bpm);$("rr").textContent=fmt(r.respiration_per_min);
 vitalLatency=r.vitals_latency_ms??null;vitalFrame=r.frame;timing();
});
es.addEventListener("status",e=>{const s=JSON.parse(e.data);const t=$("status");t.innerHTML="";
 canFallAck=Number(s.fields.wire)>=6;ackButton();
 for(const[k,v]of Object.entries(s.fields)){if(k==="bt_release")continue;const tr=t.insertRow();tr.insertCell().textContent=LABEL[k]||k;
  const c=tr.insertCell();c.textContent=/^\d+$/.test(v)?Number(v).toLocaleString():v;
  if(k==="front_us"&&Number(v)>=80000)c.style.color="var(--bad)";
  if(["bad","overflow","history_overrun","queue_drop"].includes(k)&&Number(v)>0)c.style.color="var(--bad)";
  if(k==="state")c.style.color=v==="READY"?"var(--ok)":"var(--bad)";}
 const tr=t.insertRow();tr.insertCell().textContent="수신율 / 누락";tr.insertCell().textContent=`${rate.toFixed(1)} Hz / ${gaps}`;
 $("statusAge").textContent="· "+new Date(s.at*1000).toLocaleTimeString();});
es.addEventListener("log",e=>{const l=JSON.parse(e.data);log(l.text,l.level||(/WARN|FAIL|OVERFLOW|watchdog/i.test(l.text)?"warn":""));});
setInterval(()=>{rate=rateCount/5;rateCount=0;if(lastRowAt&&Date.now()-lastRowAt>5000){$("dot").style.background="var(--warn)";$("connText").textContent="측정값 수신 없음 "+Math.round((Date.now()-lastRowAt)/1000)+"초";}
 else if(lastRowAt){$("dot").style.background="var(--ok)";$("connText").textContent=`수신 중 · ${rate.toFixed(1)} Hz · 프레임 ${lastFrame}`;}
 if(lastFloorAt&&Date.now()-lastFloorAt>5000){$("floorDiag").textContent="바닥 신호 진단 수신 없음";$("floorPose").textContent="";}
 if(presenceSince)$("presenceSince").textContent=Math.round((Date.now()-presenceSince)/1000)+"초째";},5000);
function draw(){const c=$("chart"),dpr=devicePixelRatio||1,w=c.clientWidth,h=c.clientHeight;c.width=w*dpr;c.height=h*dpr;
 const g=c.getContext("2d");g.scale(dpr,dpr);g.clearRect(0,0,w,h);const L=36,R=8,T=8,B=20,pw=w-L-R,ph=h-T-B,lo=0,hi=140;
 g.strokeStyle="#e5e7eb";g.fillStyle="#6b7280";g.font="11px system-ui";g.lineWidth=1;
 for(let v=0;v<=hi;v+=20){const y=T+ph*(1-(v-lo)/(hi-lo));g.beginPath();g.moveTo(L,y);g.lineTo(w-R,y);g.stroke();g.fillText(v,4,y+4);}
 const x=i=>L+pw*(i+WINDOW-rows.length)/(WINDOW-1);
 g.fillStyle="rgba(156,163,175,.18)";rows.forEach((r,i)=>{if(r.presence===true)g.fillRect(x(i),T,pw/WINDOW+.5,ph);});
 for(const[key,col]of[["heart_bpm","#c2410c"],["respiration_per_min","#1d4ed8"]]){g.strokeStyle=col;g.lineWidth=2;g.beginPath();let on=false;
  rows.forEach((r,i)=>{const v=r[key];if(v===null||v===undefined){on=false;return;}const y=T+ph*(1-(v-lo)/(hi-lo));on?g.lineTo(x(i),y):g.moveTo(x(i),y);on=true;});g.stroke();}
 g.fillStyle="#6b7280";g.fillText("−60초",L+pw*0.9-14,h-4);g.fillText("−10분",L,h-4);g.fillText("지금",w-R-24,h-4);
 requestAnimationFrame(()=>setTimeout(draw,1000));}
draw();
</script></body></html>"""

if __name__ == "__main__":
    main()
