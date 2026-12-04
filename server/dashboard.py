"""Local web dashboard for the HRS_GUI2 firmware.

Runs server_empty_monitor.py as a child process, so the wire handling and
JSONL contract stay in one place, and serves a live page at
http://127.0.0.1:8765/ (stdlib only, bound to localhost).

    python -B server/dashboard.py --port COM3
"""
import argparse
import json
import queue
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATUS_EVERY_S = 10

clients = []
clients_lock = threading.Lock()
last_status = {"line": None}


def broadcast(kind, data):
    msg = f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")
    with clients_lock:
        for q in list(clients):
            try:
                q.put_nowait(msg)
            except queue.Full:
                clients.remove(q)


def parse_status(line):
    fields = dict(part.split("=", 1) for part in line.split()[1:] if "=" in part)
    return {"raw": line.strip(), "fields": fields, "at": time.time()}


def pump_stdout(proc):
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
    broadcast("log", {"text": "monitor stdout closed", "at": time.time(), "level": "error"})


def pump_stderr(proc):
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
        elif line.startswith("HRS_GUI2 "):
            last_status["line"] = parse_status(line)
            broadcast("status", last_status["line"])
        else:
            broadcast("log", {"text": line, "at": time.time()})
    broadcast("log", {"text": f"monitor exited ({proc.wait()})", "at": time.time(), "level": "error"})


def ask_status(proc):
    while proc.poll() is None:
        time.sleep(STATUS_EVERY_S)
        try:
            proc.stdin.write("status\n")
            proc.stdin.flush()
        except OSError:
            return


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/":
            body = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            q = queue.Queue(maxsize=2000)
            if last_status["line"]:
                q.put(f"event: status\ndata: {json.dumps(last_status['line'])}\n\n".encode("utf-8"))
            with clients_lock:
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
    proc = subprocess.Popen([sys.executable, "-B", str(HERE / "server_empty_monitor.py"),
                             "--port", args.port, "--scene-events"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace", bufsize=1)
    for target in (pump_stdout, pump_stderr, ask_status):
        threading.Thread(target=target, args=(proc,), daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", args.http_port), Handler)
    print(f"Dashboard: http://127.0.0.1:{args.http_port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        proc.kill()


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
canvas{width:100%;height:220px;display:block}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:16px}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}td{padding:4px 0;border-bottom:1px solid var(--line)}td:last-child{text-align:right}
#log{font:12px/1.5 ui-monospace,Consolas,monospace;max-height:220px;overflow:auto;white-space:pre-wrap}
.legend span{margin-right:14px;font-size:12px}.legend i{display:inline-block;width:10px;height:3px;margin-right:5px;vertical-align:middle}
@media (max-width:800px){.tiles{grid-template-columns:repeat(2,1fr)}.grid2{grid-template-columns:1fr}}
</style></head><body>
<header><h1>MedicalRadar · COM3 실시간 모니터</h1><div id="conn"><span class="dot" id="dot"></span><span id="connText">연결 중…</span></div></header>
<main>
<section class="tiles">
 <div class="tile"><div class="k">재실</div><div class="v" id="presence">–</div><div class="s" id="presenceSince"></div></div>
 <div class="tile"><div class="k">심박 (bpm, 1분 평균)</div><div class="v" id="hr" style="color:var(--hr)">–</div><div class="s">재실 60초 후부터 출력</div></div>
 <div class="tile"><div class="k">호흡 (회/분, 1분 평균)</div><div class="v" id="rr" style="color:var(--rr)">–</div><div class="s">재실 60초 후부터 출력</div></div>
 <div class="tile"><div class="k">낙상</div><div class="v" id="fall">–</div><div class="s" id="fallLast">경보 없음</div></div>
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
const WINDOW=600, rows=[]; let lastFrame=null, gaps=0, rateCount=0, rate=0, presenceSince=null, lastPresence=undefined, lastRowAt=0;
const LABEL={state:"상태",radar:"레이더",frames:"처리 프레임",bad:"오류 프레임",overflow:"UART 넘침",history_overrun:"기록 넘침",
 history_peak:"기록 최대 (B)",max_us:"최대 처리시간 (µs)",dram_free:"DRAM 여유 (B)",dram_min:"DRAM 최소 여유 (B)",largest:"최대 연속 블록 (B)",stack_free:"스택 여유 (B)"};
function log(text,level){const d=document.createElement("div");d.textContent=new Date().toLocaleTimeString()+"  "+text;
 if(level==="error")d.style.color="var(--bad)";else if(level==="warn")d.style.color="var(--warn)";$("log").prepend(d);
 while($("log").children.length>300)$("log").lastChild.remove();}
function fmt(v){return v===null||v===undefined?"–":(Math.round(v*10)/10).toFixed(1)}
const es=new EventSource("/events");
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
 const p=r.presence;$("presence").textContent=p===true?"재실":p===false?"공실":"판정 중";
 $("presence").style.color=p===true?"var(--ok)":p===false?"var(--ink)":"var(--mute)";
 if(p!==lastPresence){presenceSince=Date.now();if(lastPresence!==undefined)log(`재실 변경: ${lastPresence} → ${p}`);lastPresence=p;}
 $("fall").textContent=r.fall===true?"경보":r.fall===false?"정상":"판정 중";
 $("fall").style.color=r.fall===true?"var(--bad)":"var(--ink)";
 if(r.fall){$("fallLast").textContent="마지막 경보 "+new Date().toLocaleTimeString()+` (프레임 ${r.frame})`;log(`낙상 경보 (프레임 ${r.frame})`,"error");}
});
es.addEventListener("row",e=>{const r=JSON.parse(e.data);
 rows.push(r);while(rows.length>WINDOW)rows.shift();
 $("hr").textContent=fmt(r.heart_bpm);$("rr").textContent=fmt(r.respiration_per_min);
 vitalLatency=r.vitals_latency_ms??null;vitalFrame=r.frame;timing();
});
es.addEventListener("status",e=>{const s=JSON.parse(e.data);const t=$("status");t.innerHTML="";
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
