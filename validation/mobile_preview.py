"""Isolated, HTTPS-only LAN preview for the MedicalRadar mobile dashboard."""
import argparse
import contextlib
import html
import ipaddress
import os
import secrets
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
import zlib
from datetime import datetime
from itertools import chain, cycle, islice, takewhile
from pathlib import Path
from urllib.parse import quote, urlsplit

from verify_hub import FakeModule, PROFILE, SAMPLES, hubmod, packets
from hub_api import Api, serve
from hub_crypto import api_identity
from hub_store import Store
from vendor.qrcodegen import QrCode

DEFAULT_OUT = Path.home() / "MedicalRadar" / "mobile-preview"
BEDS = (("302", 1), ("302", 2), ("304", 1))
SERIALS = tuple(f"HRS-2099-{index:04d}" for index in range(1, 4))
CAPTURES = tuple(SAMPLES / case / "uart.bin" for case in ("01_empty", "02_occupied", "03_fall"))


def lan_interface(override=None):
    """Use Windows' preferred IPv4 route and its actual prefix. No probe bytes are sent."""
    if override:
        iface = ipaddress.IPv4Interface(override)
    elif os.name == "nt":
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))  # RFC 5737, route selection only
            address = probe.getsockname()[0]
        prefix = subprocess.check_output(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             f"(Get-NetIPAddress -AddressFamily IPv4 -IPAddress '{address}').PrefixLength"],
            text=True, timeout=10,
        ).split()[0]
        iface = ipaddress.IPv4Interface(f"{address}/{prefix}")
    else:
        raise ValueError("Windows 이외의 PC에서는 --lan IP/접두사 를 지정해 주세요.")
    if not iface.ip.is_private or iface.ip.is_link_local or iface.ip.is_unspecified or iface.ip.is_multicast:
        raise ValueError("테스트 허브에는 기기의 사설 LAN IPv4 주소를 사용해 주세요.")
    return iface


def pairing_url(base, token):
    """Keep the credential out of the request target, safe even with reserved characters."""
    return f"{base}#code={quote(token, safe='')}"


def write_qr(path, value):
    qr = QrCode.encode_text(value, QrCode.Ecc.MEDIUM)
    edge, scale, quiet = qr.get_size(), 10, 4
    size = (edge + quiet * 2) * scale
    white = bytes([255]) * (quiet * scale)
    rows = [bytes([0] + [255] * size)] * (quiet * scale)
    for y in range(edge):
        row = bytes([0]) + white + b"".join(
            bytes([0 if qr.get_module(x, y) else 255]) * scale for x in range(edge)
        ) + white
        rows.extend([row] * scale)
    rows.extend([bytes([0] + [255] * size)] * (quiet * scale))

    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    path.write_bytes(
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 0, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b"")
    )


class DemoModule:
    """A deterministic 1 Hz fake sensor, with the same row contract as the engine."""
    fields, wifi, tls, hub_push = {}, None, None, None

    def __init__(self, serial, index, start, fixed):
        self.serial, self.index, self.start, self.fixed = serial, index, start, fixed

    def phase(self, now):
        return 0 if self.fixed else int(now - self.start) % 90

    def online(self, now=None):
        return not (self.index == 2 and 52 <= self.phase(now or time.monotonic()) < 67)

    def summary(self, now, wall):
        if not self.online(now):
            return None
        phase = self.phase(now)
        presence, heart, breath, fall = (
            (("재실", 78 + phase % 7, 17 + phase % 4 / 2, phase < 12)
             if phase < 35 or phase >= 58 else ("공실", None, None, False)),
            (("판정중", None, None, False) if phase < 12 else
             ("재실", 68 + phase % 9, 15 + phase % 4 / 2, False)),
            (("공실", None, None, False) if phase < 22 or phase >= 67 else
             ("재실", 82 + phase % 8, 19 + phase % 3 / 2, False)),
        )[self.index]
        return {"serial": self.serial, "date": f"{wall:%Y-%m-%d}", "time": f"{wall:%H:%M:%S}",
                "presence": presence, "heart_bpm": heart, "respiration_per_min": breath, "fall": fall}


def start_capture(hub, stop):
    """Run two locally connected TLS-PSK bridges using the validation captures."""
    empty, occupied, fall = map(packets, CAPTURES)
    if not all((empty, occupied, fall)):
        raise ValueError("UART 녹화에 유효한 레이더 패킷이 없습니다.")
    key = secrets.token_bytes(32)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    threading.Thread(target=hub.listen, args=("127.0.0.1", port, key), daemon=True).start()
    # Send no data during the startup check; then use the normal engine bridge protocol.
    for attempt in range(20):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=.2):
                break
        except OSError:
            if attempt == 19:
                raise RuntimeError("로컬 UART 테스트 허브를 시작하지 못했습니다.") from None
            time.sleep(.05)
    frames = (chain(occupied, empty), chain(islice(occupied, 220), fall, empty))
    modules = [
        FakeModule(port, key, serial,
                   takewhile(lambda _packet: not stop.is_set(), cycle(source)), fps=20)
        for serial, source in zip(SERIALS, frames)
    ]
    for module in modules:
        module.start()
    return modules


@contextlib.contextmanager
def test_server(interface, port, allow, *, replay=False, fixed=False):
    stop = threading.Event()
    with tempfile.TemporaryDirectory(prefix="medicalradar-mobile-test-") as tmp:
        root = Path(tmp)
        store = Store(root / "preview.sqlite3")
        modules = []
        try:
            for serial, (room, bed) in zip(SERIALS, BEDS):
                store.install(serial, room, bed)
                store.save_bed(room, bed, floor=3, ward="3층 · 테스트 병동")
            hub = hubmod.Hub(None, PROFILE if replay else None, store=store)
            start = time.monotonic()
            with hub.lock:
                for index in range(2 if replay else 0, len(SERIALS)):
                    serial = SERIALS[index]
                    module = DemoModule(serial, index, start, fixed)
                    hub.devices[serial] = module
                    hub.latest[serial] = module.summary(start, datetime.now())
            cert, key, token, _ = api_identity(root / "api-tls")
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.minimum_version = ssl.TLSVersion.TLSv1_2
            tls.load_cert_chain(cert, key)
            server = serve(Api(hub, store), port, str(interface.ip), allow,
                           tls=tls, token=token, trust_loopback=False, read_only=True)
            try:
                if replay:
                    modules = start_capture(hub, stop)
                yield f"https://{interface.ip}:{server.server_port}/m/", token
            finally:
                stop.set()
                server.shutdown()
                server.server_close()
                for module in modules:
                    module.join(2)
                # Let hub sessions finish their disconnect events before closing SQLite.
                if modules:
                    with hub.lock:
                        devices = [device for device in hub.devices.values() if isinstance(device, hubmod.Device)]
                    for device in devices:
                        if device.tls is not None:
                            with contextlib.suppress(OSError):
                                device.tls.tls.shutdown(socket.SHUT_RDWR)
                    deadline = time.monotonic() + 2
                    while any(device.tls is not None for device in devices) and time.monotonic() < deadline:
                        time.sleep(.05)
                    for device in devices:
                        device.close()
                        device.engine.wait(3)
        finally:
            if "hub" in locals():
                hub.store = None
                # The hub's daemon tick may already hold its current store reference.
                with store.lock:
                    pass
            store.close()


def ps_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def write_docs(out, base, interface, allow, replay):
    host = urlsplit(base)
    script = Path(__file__).resolve()
    command = f"& {ps_quote(sys.executable)} -B {ps_quote(script)} --out {ps_quote(out)}"
    mode = "UART 녹화 재생 2병상과 합성 신호 1병상" if replay else "합성 신호 3병상 (실제 환자 데이터 없음)"
    cidrs = ",".join(ps_quote(entry) for entry in allow)
    firewall = (f"New-NetFirewallRule -DisplayName 'MedicalRadar 모바일 테스트 {host.port}' "
                f"-Direction Inbound -Action Allow -Protocol TCP -LocalPort {host.port} "
                f"-LocalAddress {interface.ip} -RemoteAddress {cidrs} -Program {ps_quote(sys.executable)} -Profile Any")
    (out / "README.txt").write_text(f"""MedicalRadar 모바일 미리보기 (테스트 전용)

현재 주소 (접속 코드 없음) · {base}
데이터 · {mode}
QR 화면 · pairing.html / QR 이미지 · pairing.png

휴대폰에서 보기
1. 휴대폰을 이 개발 PC와 같은 공유기의 Wi-Fi에 연결합니다. 휴대폰과 PC의 IP가
   같은 허용 대역({', '.join(allow)})에 있어야 합니다. 게스트 Wi-Fi는 기기 간 접속을 막을 수 있습니다.
2. PC에 열린 pairing.html의 QR을 카메라로 스캔하고 브라우저에서 엽니다.
   QR에는 임시 테스트 접속 코드가 있으니 외부에 공유하지 마세요.
3. 자체 서명 인증서 경고가 나오면 주소가 위 개발 PC와 일치하는지 먼저 확인한 뒤
   Android Chrome의 ‘고급 → (안전하지 않음) 계속’ 또는 iPhone Safari의
   ‘세부사항 보기 → 이 웹 사이트 방문’을 선택합니다. 기기나 브라우저 정책에서
   계속을 허용하지 않으면 정책을 우회하거나 HTTP로 바꾸지 마세요.
   브라우저가 경고 화면에서 QR의 연결 정보를 잃으면 인증서 확인 후 QR을 다시 스캔합니다.
4. 허브 연결됨과 병상 3개가 표시되는지 확인합니다. 브라우저 메뉴에서
   ‘홈 화면에 추가’를 선택할 수 있습니다. 추가한 아이콘이 다시 연결을 요구하면
   사용 중인 브라우저에서 QR을 다시 열어 주세요. 설치 메뉴는 인증서 신뢰 상태와 브라우저에 따라 다릅니다.

시작 및 종료 (PowerShell)
- 아래 시작 명령은 현재 PC의 LAN IP를 다시 감지합니다. 포트 기본값은 8870입니다.
  {command} --port {host.port}{' --replay' if replay else ' --synthetic'}
- 재시작하면 인증서와 코드가 바뀝니다. 새 QR을 스캔하세요.
- 포그라운드에서 Ctrl+C 또는 다른 PowerShell에서 다음 명령으로 종료합니다.
  {command} --stop
- 개발 PC가 절전/종료되거나 IP가 바뀌면 접속이 끊깁니다. IP가 바뀌면 미리보기를 다시 시작하세요.
- UART 재생이 필요하면 --replay 를 사용합니다. 빌드된 엔진과 validation/samples 아래 녹화가 필요합니다.
  --synthetic 은 엔진 없이 재현 가능한 합성 신호를 사용합니다.

같은 Wi-Fi인데도 QR URL이 시간 초과될 때
PC의 방화벽이 포트를 막는 경우에만 관리자 PowerShell에서 아래 한 줄을 실행합니다.
이 도구는 방화벽 규칙을 만들거나 변경하지 않습니다.
{firewall}
테스트가 끝나면 추가한 규칙만 제거하려면
Remove-NetFirewallRule -DisplayName 'MedicalRadar 모바일 테스트 {host.port}'

이 주소는 개발 PC의 임시 테스트 허브입니다. 운영 허브와 데이터/키를 공유하지 않습니다.
""", encoding="utf-8-sig")

    (out / "pairing.html").write_text(f"""<!doctype html>
<html lang="ko"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>MedicalRadar 테스트 연결</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;padding:24px;min-height:100vh;display:grid;place-items:center;
background:#0e191c;color:#eef8f7;font:16px system-ui,'Malgun Gothic',sans-serif;text-align:center}}
main{{width:min(100%,520px);border:1px solid #375159;border-radius:24px;background:#17282d;padding:24px}}
img{{display:block;width:min(100%,330px);height:auto;margin:18px auto;border-radius:12px}}
h1{{margin:8px 0;font-size:28px}}p{{margin:7px 0;color:#b9d1d1;line-height:1.5}}strong{{color:#a0efd4}}
code{{overflow-wrap:anywhere}}
</style>
<main><strong>MedicalRadar · 테스트 전용</strong><h1>휴대폰으로 병상 현황 열기</h1>
<img src="pairing.png" alt="모바일 미리보기 연결 QR">
<p>같은 공유기의 Wi-Fi에 연결하고 카메라로 QR을 스캔하세요.</p>
<p><code>{html.escape(base)}</code></p>
<p>인증서 경고가 처음 나타나면 위 주소인지 확인하고 계속하세요.</p><p>{mode}</p>
</main></html>
""", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8870)
    parser.add_argument("--lan", help="자동 감지를 대신할 이 PC의 주소/접두사 (예: 192.168.20.103/24)")
    parser.add_argument("--api-allow", help="허용할 주소/CIDR 목록 (쉼표로 구분, 기본값은 감지한 LAN 대역)")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--stop", action="store_true", help="이 출력 폴더의 실행 중인 미리보기 종료 요청")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--replay", action="store_true", help="UART 녹화 재생")
    modes.add_argument("--synthetic", action="store_true", help="합성 신호만 사용")
    args = parser.parse_args()
    out = args.out.resolve()
    stop_file = out / "stop.request"
    if args.stop:
        if not (out / "preview.pid").is_file():
            parser.exit(1, "이 출력 폴더에 실행 중인 미리보기의 PID가 없습니다.\n")
        stop_file.touch()
        return
    capture_ready = all(path.is_file() for path in (*CAPTURES, PROFILE, hubmod.ENGINE))
    if args.replay and not capture_ready:
        parser.error("UART 녹화, HRP2 프로필 또는 빌드된 엔진이 없습니다. --synthetic 을 사용하세요.")
    replay = capture_ready and not args.synthetic
    try:
        interface = lan_interface(args.lan)
        allow = [entry.strip() for entry in args.api_allow.split(",")] if args.api_allow else [str(interface.network)]
        for entry in allow:
            ipaddress.ip_network(entry)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError) as error:
        parser.error(str(error))
    out.mkdir(parents=True, exist_ok=True)
    with test_server(interface, args.port, allow, replay=replay) as (base, token):
        stop_file.unlink(missing_ok=True)
        (out / "preview.pid").write_text(str(os.getpid()), encoding="ascii")
        try:
            write_qr(out / "pairing.png", pairing_url(base, token))
            write_docs(out, base, interface, allow, replay)
            print(f"테스트 허브: {base}\nQR: {out / 'pairing.png'}", flush=True)
            if not args.no_browser:
                # Bypass a stale pairing tab from a previous run without exposing the code.
                webbrowser.open(f"{(out / 'pairing.html').as_uri()}#run-{time.time_ns()}")
            try:
                while not stop_file.exists():
                    time.sleep(.5)
            except KeyboardInterrupt:
                pass
        finally:
            (out / "preview.pid").unlink(missing_ok=True)
            (out / "pairing.png").unlink(missing_ok=True)
            stop_file.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
