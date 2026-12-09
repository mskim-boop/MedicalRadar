"""HRS vs Garmin heart-rate comparison GUI (live).

HRS:    the hub's 1 Hz heart value (the same number the dashboard and CSV show), read from the
        hub API (default http://192.168.0.10:8770, GET /api/live; this PC must be in the hub's
        --api-allow), or the SUM1 line of a local gateway (socket://127.0.0.1:55012) or a USB port.
Garmin: standard BLE Heart Rate service (0x180D / 0x2A37), e.g. HRM 200 or a
        watch with "Broadcast Heart Rate" turned on.

  python -B server/hr_compare.py [--hrs http://192.168.0.10:8770] [--serial HRS-2026-0001] [--garmin HRM]
                                 [--http-port 8766]

Open http://127.0.0.1:8766/ . Each second is logged to
MedicalRadar_backups/hr_compare_<YYYYMMDD_HHMMSS>.csv.
"""
import argparse
import asyncio
import base64
import csv
import json
import math
import os
import sys
import threading
import time
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from hrs_link import Link  # noqa: E402
from radar_wire import decode  # noqa: E402

OUT_DIR = Path(r"C:\Users\JCOMS_Lab2\MedicalRadar_backups")
HR_SERVICE = "0000180d-0000-1000-8000-00805f9b34fb"
HR_MEASUREMENT = "00002a37-0000-1000-8000-00805f9b34fb"
GARMIN_HOLD = 5.0   # seconds a Garmin reading stays current
HRS_HOLD = 3.0      # seconds without a SUM1 line before the HRS counts as offline
GOOD = 95.0         # accuracy % counted as agreement (within 5 % of Garmin)
CSV_HEADER = ["날짜", "시간", "재실", "HRS 심박", "Garmin 심박", "차이(HRS-Garmin)", "정확도(%)"]


def accuracy(hrs, garmin):
    """100 % when equal; drops by the relative error against the Garmin reference."""
    return round(max(0.0, 100 * (1 - abs(hrs - garmin) / garmin)), 1) if garmin else None


def csv_row(p):
    return [p["date"], p["t"], p["presence"]] + ["" if p[k] is None else p[k] for k in ("hrs", "garmin", "diff", "acc")]


class State:
    def __init__(self, csv_path):
        self.lock = threading.Lock()
        self.hrs = None            # (bpm or None, presence, monotonic time)
        self.hrs_status = "연결 대기"
        self.garmin = None         # (bpm, monotonic time)
        self.garmin_status = "검색 중"
        self.garmin_name = ""
        self.history = deque(maxlen=3600)
        self.pairs = []
        self.session = []          # paired seconds since the last reset, for saving
        self.started = datetime.now()
        self.csv_path = csv_path
        self.listeners = []

    def reset_stats(self):
        with self.lock:
            self.pairs = []
            self.session = []
            self.started = datetime.now()

    def save(self, png):
        with self.lock:
            rows, summary, started, name = list(self.session), stats(self.pairs), self.started, self.garmin_name
        folder = OUT_DIR / f"hr_compare_saved_{datetime.now():%Y%m%d_%H%M%S}"
        folder.mkdir(parents=True)
        with (folder / "data.csv").open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(CSV_HEADER)
            w.writerows(csv_row(r) for r in rows)
        if png:
            (folder / "chart.png").write_bytes(png)
        lines = ["HRS vs Garmin 심박 정확도 비교",
                 f"구간: {started:%Y-%m-%d %H:%M:%S} ~ {datetime.now():%H:%M:%S}",
                 f"Garmin 장치: {name or '-'}", f"비교한 초: {summary['n']}"]
        if summary["n"]:
            lines += [f"평균 정확도: {summary['acc']} %", f"최저 정확도: {summary['acc_min']} %",
                      f"정확도 {GOOD:g} % 이상 비율: {summary['good']} %",
                      f"평균 차이(HRS-Garmin): {summary['bias']} bpm", f"MAE: {summary['mae']} bpm",
                      f"RMSE: {summary['rmse']} bpm", f"상관계수 r: {summary['r']}"]
        (folder / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
        (folder / "summary.json").write_text(json.dumps({"started": started.isoformat(), "garmin": name, **summary},
                                                        ensure_ascii=False, indent=2), encoding="utf-8")
        return folder

    def tick(self):
        now, wall = time.monotonic(), datetime.now()
        with self.lock:
            hrs = self.hrs[0] if self.hrs and now - self.hrs[2] <= HRS_HOLD else None
            presence = self.hrs[1] if self.hrs and now - self.hrs[2] <= HRS_HOLD else "-"
            garmin = self.garmin[0] if self.garmin and now - self.garmin[1] <= GARMIN_HOLD else None
            diff = round(hrs - garmin, 1) if hrs is not None and garmin is not None else None
            point = {"date": wall.strftime("%Y-%m-%d"), "t": wall.strftime("%H:%M:%S"), "hrs": hrs,
                     "garmin": garmin, "diff": diff, "acc": accuracy(hrs, garmin) if diff is not None else None,
                     "presence": presence}
            if diff is not None:
                self.pairs.append((hrs, garmin))
                self.session.append(point)
            self.history.append(point)
            event = {"point": point, "stats": stats(self.pairs), "hrs_status": self.hrs_status,
                     "garmin_status": self.garmin_status, "garmin_name": self.garmin_name}
        new = not self.csv_path.exists()
        with self.csv_path.open("a", encoding="utf-8-sig" if new else "utf-8", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(CSV_HEADER)
            w.writerow(csv_row(point))
        data = ("data: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode("utf-8")
        for q in list(self.listeners):
            q.append(data)


def stats(pairs):
    n = len(pairs)
    if not n:
        return {"n": 0}
    d = [a - b for a, b in pairs]
    mean_a = sum(a for a, _ in pairs) / n
    mean_b = sum(b for _, b in pairs) / n
    sa = math.sqrt(sum((a - mean_a) ** 2 for a, _ in pairs))
    sb = math.sqrt(sum((b - mean_b) ** 2 for _, b in pairs))
    r = sum((a - mean_a) * (b - mean_b) for a, b in pairs) / (sa * sb) if sa and sb else None
    return {"n": n, "bias": round(sum(d) / n, 2), "mae": round(sum(map(abs, d)) / n, 2),
            "rmse": round(math.sqrt(sum(x * x for x in d) / n), 2),
            "acc": round(sum(accuracy(a, b) or 0 for a, b in pairs) / n, 1),
            "acc_min": min(accuracy(a, b) or 0 for a, b in pairs),
            "good": round(100 * sum((accuracy(a, b) or 0) >= GOOD for a, b in pairs) / n, 1),
            "r": None if r is None else round(r, 3)}


def api_reader(state, base, serial):
    """Poll the hub's /api/live twice a second; a new ts is a new 1 Hz value."""
    import urllib.request
    url, last = base.rstrip("/") + "/api/live", None
    while True:
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                rows = json.loads(response.read())
            wanted = (lambda r: r.get("serial") == serial) if serial else (lambda r: r.get("online"))
            row = next((r for r in rows if wanted(r)), None)
            if row is None:
                state.hrs_status = f"모듈 없음 ({serial or '연결된 모듈 없음'})"
            elif not row.get("online"):
                state.hrs_status = f"모듈 오프라인 ({row['serial']})"
            else:
                state.hrs_status = f"수신 중 ({row['serial']} · {row.get('label') or '미배정'})"
                if row.get("ts") != last:
                    last = row.get("ts")
                    heart = row.get("heart")
                    with state.lock:
                        state.hrs = (None if heart is None else float(heart), row.get("presence") or "-",
                                     time.monotonic())
        except Exception as error:  # noqa: BLE001 - keep polling until the hub answers again
            state.hrs_status = f"허브 연결 실패 ({error})"
        time.sleep(.5)


def hrs_reader(state, port):
    while True:
        try:
            link = Link(port)
        except Exception as error:  # noqa: BLE001 - keep retrying until the source returns
            state.hrs_status = f"연결 실패 ({error})"
            time.sleep(3)
            continue
        state.hrs_status = "연결됨"
        try:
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
                    except ValueError:
                        continue
                    if bytes(kind) == b"SUM1":
                        bpm = None if row["heart_bpm"] == "-" else float(row["heart_bpm"])
                        with state.lock:
                            state.hrs = (bpm, row["presence"], time.monotonic())
                            state.hrs_status = f"수신 중 ({row['serial']})"
        except Exception as error:  # noqa: BLE001
            state.hrs_status = f"끊김 ({error})"
        finally:
            link.close()
        time.sleep(2)


def parse_hr(data):
    flags = data[0]
    return int.from_bytes(data[1:3], "little") if flags & 1 else data[1]


async def garmin_loop(state, name_filter, address):
    from bleak import BleakClient, BleakScanner
    while True:
        try:
            state.garmin_status = "검색 중"
            device = None
            if address:
                device = await BleakScanner.find_device_by_address(address, timeout=10)
            else:
                found = await BleakScanner.discover(timeout=8, return_adv=True)
                for dev, adv in found.values():
                    name = dev.name or adv.local_name or ""
                    if HR_SERVICE in [u.lower() for u in adv.service_uuids] and \
                            (not name_filter or name_filter.lower() in name.lower()):
                        device = dev
                        break
            if device is None:
                state.garmin_status = "장치를 찾지 못함 (심박 송출을 켜 주세요)"
                await asyncio.sleep(3)
                continue
            state.garmin_status = "연결 중"
            disconnected = asyncio.Event()
            async with BleakClient(device, disconnected_callback=lambda _: disconnected.set()) as client:
                state.garmin_name = device.name or device.address

                def on_hr(_, data):
                    with state.lock:
                        state.garmin = (parse_hr(data), time.monotonic())

                await client.start_notify(HR_MEASUREMENT, on_hr)
                state.garmin_status = "수신 중"
                await disconnected.wait()
            state.garmin_status = "끊김, 재연결 중"
        except Exception as error:  # noqa: BLE001
            state.garmin_status = f"오류: {error}"
            await asyncio.sleep(3)


PAGE = r"""<!doctype html><html lang="ko"><head><meta charset="utf-8"><title>HRS vs Garmin 심박 비교</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--ink:#1d2433;--mute:#6b7280;--hrs:#2563eb;--gar:#ea580c;--line:#e5e7eb}
body{margin:0;font-family:"Malgun Gothic",system-ui,sans-serif;background:var(--bg);color:var(--ink)}
header{padding:14px 22px;background:var(--card);border-bottom:1px solid var(--line);display:flex;gap:24px;align-items:center}
h1{font-size:18px;margin:0}.st{font-size:13px;color:var(--mute)}.st b{color:var(--ink)}
main{padding:18px 22px;display:grid;gap:16px}
.row{display:grid;grid-template-columns:repeat(3,1fr);gap:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 18px}
.big{font-size:44px;font-weight:700;font-variant-numeric:tabular-nums}.lab{font-size:13px;color:var(--mute)}
.stats{display:grid;grid-template-columns:repeat(7,1fr);gap:8px}.stats div{text-align:center}
.stats .v{font-size:22px;font-weight:600;font-variant-numeric:tabular-nums}
canvas{width:100%;height:320px}button,select{font:inherit;padding:5px 12px;border:1px solid var(--line);border-radius:6px;background:#fff;cursor:pointer}
.leg span{display:inline-block;width:14px;height:3px;margin:0 6px 3px 14px;vertical-align:middle}
</style></head><body>
<header><h1>HRS vs Garmin 심박 비교</h1>
<div class="st">HRS: <b id="hs">-</b></div><div class="st">Garmin: <b id="gs">-</b></div>
<div style="flex:1"></div><select id="win"><option value="120">2분</option><option value="600" selected>10분</option><option value="1800">30분</option><option value="3600">60분</option></select>
<button id="reset">통계 초기화</button><button id="save" style="background:#1d2433;color:#fff">저장</button></header>
<div id="saved" class="st" style="padding:8px 22px;display:none"></div>
<main>
<div class="row">
<div class="card"><div class="lab">HRS 심박 (bpm)</div><div class="big" id="hrs" style="color:var(--hrs)">-</div><div class="lab" id="pres">재실 -</div></div>
<div class="card"><div class="lab">Garmin 심박 (bpm)</div><div class="big" id="gar" style="color:var(--gar)">-</div><div class="lab" id="gname">&nbsp;</div></div>
<div class="card"><div class="lab">정확도 (Garmin 기준)</div><div class="big" id="acc">-</div><div class="lab" id="diff">차이 - bpm</div></div>
</div>
<div class="card"><div class="lab leg">심박 추이<span style="background:var(--hrs)"></span>HRS<span style="background:var(--gar)"></span>Garmin</div><canvas id="c"></canvas></div>
<div class="card"><div class="lab" style="margin-bottom:8px">비교 통계 (둘 다 값이 있는 초만, 초기화 이후)</div>
<div class="stats">
<div><div class="v" id="n">0</div><div class="lab">비교 초</div></div>
<div><div class="v" id="sacc">-</div><div class="lab">평균 정확도 %</div></div>
<div><div class="v" id="acc_min">-</div><div class="lab">최저 정확도 %</div></div>
<div><div class="v" id="good">-</div><div class="lab">정확도 95% 이상 비율 %</div></div>
<div><div class="v" id="bias">-</div><div class="lab">평균 차이 bpm</div></div>
<div><div class="v" id="mae">-</div><div class="lab">MAE bpm</div></div>
<div><div class="v" id="r">-</div><div class="lab">상관계수 r</div></div>
</div></div>
</main>
<script>
const $=id=>document.getElementById(id);let hist=[];
const f=v=>v==null?"-":(+v).toFixed(1);
function draw(){const c=$("c"),dpr=devicePixelRatio||1,w=c.clientWidth,h=c.clientHeight;c.width=w*dpr;c.height=h*dpr;
const g=c.getContext("2d");g.scale(dpr,dpr);g.clearRect(0,0,w,h);const win=+$("win").value,pts=hist.slice(-win);
const vals=pts.flatMap(p=>[p.hrs,p.garmin]).filter(v=>v!=null);let lo=40,hi=120;
if(vals.length){lo=Math.floor((Math.min(...vals)-5)/10)*10;hi=Math.ceil((Math.max(...vals)+5)/10)*10}
const L=40,R=w-10,T=10,B=h-24,x=i=>L+(R-L)*i/Math.max(win-1,1),y=v=>B-(B-T)*(v-lo)/(hi-lo);
g.font="12px sans-serif";g.fillStyle="#6b7280";g.strokeStyle="#eef0f3";
for(let v=lo;v<=hi;v+=10){g.beginPath();g.moveTo(L,y(v));g.lineTo(R,y(v));g.stroke();g.fillText(v,6,y(v)+4)}
const off=win-pts.length;
for(let k=0;k<pts.length;k+=Math.max(1,Math.round(win/6)))g.fillText(pts[k].t,x(k+off)-24,h-6);
for(const [key,col] of [["garmin","#ea580c"],["hrs","#2563eb"]]){g.strokeStyle=col;g.lineWidth=2;g.beginPath();let pen=false;
pts.forEach((p,i)=>{const v=p[key];if(v==null){pen=false;return}const X=x(i+off),Y=y(v);pen?g.lineTo(X,Y):g.moveTo(X,Y);pen=true});g.stroke()}}
fetch("/history").then(r=>r.json()).then(h=>{hist=h;draw()});
const es=new EventSource("/events");
es.onmessage=e=>{const d=JSON.parse(e.data),p=d.point;hist.push(p);if(hist.length>3600)hist.shift();
$("hrs").textContent=f(p.hrs);$("gar").textContent=p.garmin??"-";$("pres").textContent="재실 "+p.presence;
$("acc").textContent=p.acc==null?"-":p.acc.toFixed(1)+"%";
$("acc").style.color=p.acc==null?"":p.acc>=95?"#15803d":"#dc2626";
$("diff").textContent="차이 "+(p.diff==null?"-":(p.diff>0?"+":"")+p.diff.toFixed(1))+" bpm";
$("hs").textContent=d.hrs_status;$("gs").textContent=d.garmin_status;$("gname").textContent=d.garmin_name||"\u00a0";
const s=d.stats;$("n").textContent=s.n;for(const k of["bias","mae","acc_min","good"])$(k).textContent=s.n?s[k]:"-";$("sacc").textContent=s.n?s.acc:"-";
$("r").textContent=s.r??"-";draw()};
$("win").onchange=draw;addEventListener("resize",draw);
$("save").onclick=async()=>{const m=$("saved");m.style.display="block";
try{const r=await fetch("/save",{method:"POST",headers:{"X-HR-Compare":"save","Content-Type":"text/plain"},body:$("c").toDataURL("image/png")});
if(r.ok){const j=await r.json();m.innerHTML="";m.append("저장됨 ("+j.rows+"초): "+j.folder+"  ");
const b=document.createElement("button");b.textContent="폴더 열기";b.onclick=()=>fetch("/open",{method:"POST",headers:{"X-HR-Compare":"open"}});m.append(b)}
else m.textContent="저장 실패: "+await r.text()}catch(e){m.textContent="저장 실패: "+e}};
$("reset").onclick=()=>fetch("/reset",{method:"POST",headers:{"X-HR-Compare":"reset"}});
</script></body></html>"""


def serve(state, port):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, code, body, kind):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/":
                self.send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif self.path == "/history":
                with state.lock:
                    body = json.dumps(list(state.history), ensure_ascii=False).encode("utf-8")
                self.send(200, body, "application/json")
            elif self.path == "/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                queue = deque()
                state.listeners.append(queue)
                try:
                    while True:
                        while queue:
                            self.wfile.write(queue.popleft())
                        self.wfile.flush()
                        time.sleep(.2)
                except OSError:
                    pass
                finally:
                    state.listeners.remove(queue)
            else:
                self.send(404, b"", "text/plain")

        def do_POST(self):
            if self.path == "/reset" and self.headers.get("X-HR-Compare") == "reset":
                state.reset_stats()
                self.send(204, b"", "text/plain")
            elif self.path == "/save" and self.headers.get("X-HR-Compare") == "save":
                length = min(int(self.headers.get("Content-Length", 0)), 8_000_000)
                body = self.rfile.read(length).decode("ascii", "ignore")
                prefix = "data:image/png;base64,"
                png = base64.b64decode(body[len(prefix):]) if body.startswith(prefix) else b""
                try:
                    folder = state.save(png)
                except OSError as error:
                    self.send(500, str(error).encode("utf-8"), "text/plain; charset=utf-8")
                    return
                state.last_folder = folder
                rows = sum(1 for _ in (folder / "data.csv").open(encoding="utf-8-sig")) - 1
                self.send(200, json.dumps({"folder": str(folder), "rows": rows}, ensure_ascii=False).encode("utf-8"),
                          "application/json")
            elif self.path == "/open" and self.headers.get("X-HR-Compare") == "open":
                os.startfile(getattr(state, "last_folder", OUT_DIR))  # local Explorer window
                self.send(204, b"", "text/plain")
            else:
                self.send(403, b"", "text/plain")

    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--hrs", default="http://192.168.0.10:8770",
                        help="hub API URL (http://...), local gateway URL (socket://...) or USB port (COM3)")
    parser.add_argument("--serial", default="", help="module serial with --hrs http://... (default: first online)")
    parser.add_argument("--garmin", default="", help="part of the BLE device name, e.g. HRM or Forerunner")
    parser.add_argument("--garmin-address", default="", help="BLE MAC address, skips name matching")
    parser.add_argument("--http-port", type=int, default=8766)
    args = parser.parse_args(argv)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    state = State(OUT_DIR / f"hr_compare_{datetime.now():%Y%m%d_%H%M%S}.csv")
    if args.hrs.startswith(("http://", "https://")):
        threading.Thread(target=api_reader, args=(state, args.hrs, args.serial), daemon=True).start()
    else:
        threading.Thread(target=hrs_reader, args=(state, args.hrs), daemon=True).start()
    threading.Thread(target=lambda: asyncio.run(garmin_loop(state, args.garmin, args.garmin_address)),
                     daemon=True).start()
    threading.Thread(target=serve, args=(state, args.http_port), daemon=True).start()
    print(f"HR compare: http://127.0.0.1:{args.http_port}/  CSV {state.csv_path}", flush=True)
    try:
        while True:
            time.sleep(1 - time.time() % 1)
            state.tick()
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
