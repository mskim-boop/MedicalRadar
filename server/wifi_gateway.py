"""COM3 Wi-Fi mode gateway: TLS-PSK receiver + PC-side GUI-parity engine.

The COM3 Wi-Fi app (firmware/wifi, app1) streams every TI packet as an R8BR
channel-3 record over TLS-PSK. This gateway verifies each record, runs the
same C++ Processor the USB firmware runs (build/wifi/hrs-wifi-engine.exe), and
serves an R8BR stream on 127.0.0.1 that looks like the USB firmware (wire 7):
BP2/BV2/SUM1 lines, notes and CLI replies. Point the monitor or dashboard at
it with --port socket://127.0.0.1:55012.

  python -B server/wifi_gateway.py listen --bind 192.168.0.4 --key-file KEY --profile site.hrp2
  python -B server/wifi_gateway.py provision --usb COM3 --device 54D1020313 --pc 192.168.0.4 --key-file KEY
  python -B server/wifi_gateway.py mode --usb COM3 --device 54D1020313 --to wifi|usb

Never print the key or the Wi-Fi password.
"""
import argparse
import base64
from getpass import getpass
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import zlib
from datetime import datetime

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "build" / "wifi" / "hrs-wifi-engine.exe"
STATE = Path(r"C:\Users\JCOMS_Lab2\MedicalRadar_backups") / "hrs_wifi_fall_state.json"
IDENTITY = "hrs-com3-v1"
CIPHER = "PSK-AES128-GCM-SHA256"
CONFIG = struct.Struct("<33s65s4sH65s")
HEADER = struct.Struct("<4sBHI")
DEFAULT_PORT = 55011
LOCAL_PORT = 55012
VITALS_HOLD = 10.0
FRAME_TIMEOUT = 2.0  # radar runs at 10 frames/s
FALL_LATCHED = 1


def key_bytes(path, *, create=False):
    try:
        key = bytes.fromhex(path.read_text(encoding="ascii").strip())
    except FileNotFoundError:
        if not create:
            raise
        key = secrets.token_bytes(32)
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="ascii") as f:
            f.write(key.hex() + "\n")
    if len(key) != 32:
        raise ValueError("키 파일에는 32바이트 키가 필요합니다.")
    return key


def config_command(ssid, password, address, port, key):
    ssid, password = ssid.encode("utf-8"), password.encode("utf-8")
    if not 1 <= len(ssid) <= 32 or b"\0" in ssid:
        raise ValueError("SSID는 UTF-8 기준 1~32바이트여야 합니다.")
    if password and not 8 <= len(password) <= 63 or b"\0" in password:
        raise ValueError("Wi-Fi 암호는 UTF-8 기준 8~63바이트여야 합니다.")
    address = IPv4Address(address)
    if address.is_loopback or address.packed[0] == 0 or address.packed[0] >= 224 or not 1 <= port <= 65535:
        raise ValueError("PC의 사내망 IPv4 주소와 포트를 지정하세요.")
    payload = CONFIG.pack(ssid, password, address.packed, port, key.hex().encode("ascii"))
    return "WIFI_CONFIG:" + base64.b64encode(payload).decode("ascii")


def record(channel, payload, seq):
    return HEADER.pack(b"R8BR", channel, len(payload), seq & 0xFFFFFFFF) + payload


def crc_line(text):
    body = text.encode("utf-8")
    return body + b"*%08x\n" % zlib.crc32(body)


def read_record(stream):
    header = stream.read(HEADER.size)
    if not header:
        return None
    if len(header) != HEADER.size:
        raise EOFError("truncated header")
    magic, channel, size, seq = HEADER.unpack(header)
    if magic != b"R8BR" or channel > 3 or size > 16384 + 4:
        raise ValueError("bad R8BR header")
    payload = stream.read(size)
    if len(payload) != size:
        raise EOFError("truncated record")
    return channel, seq, payload


class Gateway:
    def __init__(self, profile, state_path=STATE):
        self.state_path = Path(state_path)
        self.lock = threading.Lock()
        self.engine_lock = threading.Lock()
        self.clients = []
        self.seq = 0
        self.device = None           # TLS socket to the HRS
        self.device_lock = threading.Lock()
        self.frames = self.gaps = self.bad = self.crc_errors = self.sessions = 0
        self.last_device_seq = None
        self.serial = "-"
        self.presence = -1
        self.fall_code = 0
        self.heart = self.breath = None
        self.heart_at = self.breath_at = 0.0
        self.last_frame_at = 0.0
        self.ack_waiters = []
        self.engine = subprocess.Popen([str(ENGINE), str(profile)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE)
        ready = self.engine.stdout.readline().decode("ascii", errors="replace").strip()
        if not ready.startswith("READY,"):
            raise RuntimeError(f"engine failed: {ready or self.engine.stderr.read().decode(errors='replace')}")
        self.profile_crc = ready.split(",", 1)[1]
        self.restore_fall()
        threading.Thread(target=self.engine_reader, daemon=True).start()
        threading.Thread(target=self.summary_loop, daemon=True).start()

    # ---- engine ----
    def engine_send(self, kind, payload=b""):
        with self.engine_lock:
            self.engine.stdin.write(kind + struct.pack("<I", len(payload)) + payload)
            self.engine.stdin.flush()

    def restore_fall(self):
        try:
            code = int(json.loads(self.state_path.read_text(encoding="utf-8"))["fall_code"])
        except (OSError, ValueError, KeyError):
            code = 0
        self.fall_code = code if 0 <= code <= 5 else FALL_LATCHED
        self.engine_send(b"R", bytes([self.fall_code]))

    def save_fall(self, code):
        if code == self.fall_code:
            return
        self.fall_code = code
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps({"fall_code": code, "at": datetime.now().isoformat()}),
                                       encoding="utf-8")
        except OSError as error:
            self.note(f"FALL_STORE_WRITE_ERROR {error}")
        self.device_command(f"C:SET_FALL {code}")  # mirror into the HRS NVS for the USB app

    def engine_reader(self):
        for raw in self.engine.stdout:
            line = raw.decode("ascii", errors="replace").strip()
            kind, _, rest = line.partition(",")
            if kind in ("BP2", "BV2"):
                fields = rest.split(",")
                if kind == "BP2":
                    self.presence = int(fields[1])
                else:
                    now = time.monotonic()
                    heart, breath = int(fields[1]), int(fields[2])
                    if heart > 0:
                        self.heart, self.heart_at = heart, now
                    if breath > 0:
                        self.breath, self.breath_at = breath, now
                self.broadcast(2, crc_line(line))
            elif kind == "FC":
                self.save_fall(int(rest))
            elif kind == "ACK":
                for waiter in self.ack_waiters:
                    waiter.put(rest)
                self.ack_waiters.clear()
            elif kind == "ERR":
                self.bad += 1
                self.note(rest)
        self.note("ENGINE_STOPPED")

    # ---- local (monitor/dashboard) side ----
    def broadcast(self, channel, payload):
        with self.lock:
            data = record(channel, payload, self.seq)
            self.seq += 1
            for client in list(self.clients):
                try:
                    client.sendall(data)
                except OSError:
                    self.clients.remove(client)

    def note(self, text):
        self.broadcast(0, text.encode("ascii", errors="replace"))

    def reply(self, cmd, line, ok=True):
        self.broadcast(1, f"{cmd}\r\n{line}\n{'Done' if ok else 'Error -1'}\nmmwDemo:/>\n".encode("utf-8"))

    def summary_loop(self):
        while True:
            time.sleep(1 - time.time() % 1)
            now, wall = time.monotonic(), datetime.now()
            if now - self.last_frame_at > FRAME_TIMEOUT:
                continue  # No radar frames, no output: never repeat stale values.
            empty = self.presence == 0
            heart = f"{self.heart // 10}.{self.heart % 10}" if (
                not empty and self.heart and now - self.heart_at <= VITALS_HOLD) else "-"
            breath = f"{self.breath // 10}.{self.breath % 10}" if (
                not empty and self.breath and now - self.breath_at <= VITALS_HOLD) else "-"
            presence = "재실" if self.presence > 0 else "공실" if self.presence == 0 else "판정중"
            fall = "낙상의심" if self.fall_code == FALL_LATCHED else "정상"
            self.broadcast(2, crc_line(f"SUM1,{wall:%Y-%m-%d},{wall:%H:%M:%S},{self.serial},{presence},"
                                       f"{heart},{breath},{fall}"))

    def status(self):
        link = "TLS" if self.device is not None else "OFFLINE"
        return (f"HRS_GUI2 state=READY radar={'RUN' if self.device is not None else 'WAIT'} frames={self.frames} "
                f"bad={self.bad} overflow=0 gaps={self.gaps} crc_errors={self.crc_errors} wire=7 transport=wifi "
                f"link={link} sessions={self.sessions} hrp_crc={self.profile_crc}")

    def local_command(self, line):
        cmd = line.removeprefix("C:")
        if cmd in ("profileStatus", "emptyStatus", "patientMonitorStatus"):
            self.reply(cmd, self.status())
        elif cmd.startswith("SET_TIME "):
            self.reply(cmd, "TIME_SET")  # The gateway stamps SUM1 with the PC clock.
        elif cmd == "serialStatus":
            if not self.device_command(line):
                self.reply(cmd, "HRS_OFFLINE", False)
        elif cmd.startswith("SET_SERIAL "):
            if not self.device_command(line):
                self.reply(cmd, "HRS_OFFLINE", False)
        elif cmd == "FALL_ACK":
            import queue
            waiter = queue.Queue()
            self.ack_waiters.append(waiter)
            self.engine_send(b"A")
            try:
                result = waiter.get(timeout=2)
            except queue.Empty:
                self.reply(cmd, "NOT_READY", False)
                return
            self.reply(cmd, result)
        elif line == "PING":
            self.note("PONG")
        elif line in ("RESET_RUN", "C:BOOT_USB_MODE", "C:WIFI_STATUS") or line.startswith("C:"):
            if not self.device_command(line):
                self.reply(cmd, "HRS_OFFLINE", False)

    def serve_local(self, port):
        with socket.create_server(("127.0.0.1", port)) as server:
            while True:
                client, _ = server.accept()
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                with self.lock:
                    self.clients.append(client)
                threading.Thread(target=self.client_reader, args=(client,), daemon=True).start()

    def client_reader(self, client):
        buffer = b""
        try:
            while chunk := client.recv(1024):
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    self.local_command(line.decode("ascii", errors="replace").strip())
        except OSError:
            pass
        with self.lock:
            if client in self.clients:
                self.clients.remove(client)

    # ---- HRS (TLS) side ----
    def device_command(self, line):
        with self.device_lock:
            if self.device is None:
                return False
            try:
                self.device.sendall((line + "\n").encode("ascii"))
                return True
            except OSError:
                return False

    def device_session(self, tls, address):
        self.sessions += 1
        self.last_device_seq = None
        self.engine_send(b"G")
        with self.device_lock:
            self.device = tls
        print(f"HRS 연결 {address}", flush=True)
        self.note("WIFI_HRS_CONNECTED")
        self.device_command("C:serialStatus")
        stream = tls.makefile("rb")
        try:
            while (rec := read_record(stream)) is not None:
                channel, seq, payload = rec
                if self.last_device_seq is not None and seq != (self.last_device_seq + 1) & 0xFFFFFFFF:
                    self.gaps += 1
                    self.engine_send(b"G")
                self.last_device_seq = seq
                if channel == 3:
                    packet, crc = payload[:-4], struct.unpack("<I", payload[-4:])[0]
                    if zlib.crc32(packet) != crc:
                        self.crc_errors += 1
                        self.engine_send(b"G")
                        continue
                    self.frames += 1
                    self.last_frame_at = time.monotonic()
                    self.engine_send(b"P", packet)
                elif channel == 1:
                    text = payload.decode("ascii", errors="replace")
                    if text.startswith("serialStatus"):
                        for part in text.split():
                            if part.startswith("serial="):
                                self.serial = part[7:]
                            elif part.startswith("fall=") and part[5:].isdigit() and int(part[5:]) <= 5:
                                # The HRS NVS holds the latest latch, also across USB-mode use.
                                self.fall_code = int(part[5:])
                                self.engine_send(b"R", bytes([self.fall_code]))
                    elif text.startswith("SET_SERIAL") and "\nDone" in text:
                        self.serial = text.split("\n")[1].strip()
                    self.broadcast(1, payload)
                else:
                    self.broadcast(channel, payload)
        finally:
            with self.device_lock:
                self.device = None
            self.engine_send(b"G")
            self.presence, self.heart, self.breath = -1, None, None
            self.note("WIFI_HRS_DISCONNECTED")
            print("HRS 연결 종료", flush=True)

    def listen(self, bind, port, key):
        if not getattr(ssl, "HAS_PSK", False):
            raise RuntimeError("TLS-PSK를 지원하는 Python 3.13 이상이 필요합니다.")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_2
        context.set_ciphers(CIPHER)
        context.set_psk_server_callback(lambda identity: key if identity == IDENTITY else b"")
        with socket.create_server((bind, port)) as server:
            print(f"HRS(COM3) Wi-Fi 연결 대기 {bind}:{port}", flush=True)
            while True:
                connection, address = server.accept()
                connection.settimeout(FRAME_TIMEOUT + 1)
                try:
                    tls = context.wrap_socket(connection, server_side=True)
                except (ssl.SSLError, OSError) as error:
                    print(f"HRS 인증 실패 {address[0]} ({type(error).__name__})", flush=True)
                    connection.close()
                    continue
                tls.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                try:
                    self.device_session(tls, address[0])
                except (EOFError, ValueError, OSError) as error:
                    print(f"수신 연결 종료 ({error})", flush=True)
                finally:
                    tls.close()


def usb_link(args):
    sys.path.insert(0, str(Path(__file__).parent))
    from serial.tools.list_ports import comports
    from hrs_link import Link
    if not any(p.device.upper() == args.usb.upper() and p.serial_number == args.device for p in comports()):
        raise RuntimeError("지정한 포트에서 같은 USB 일련번호를 찾지 못했습니다.")
    return Link(args.usb)


def wait_note(link, wanted, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        link.pump(.05)
        while link.notes:
            text = link.notes.popleft().decode("ascii", errors="replace")
            for token in wanted:
                if token in text:
                    return token
    return None


def provision(args, ssid=None, password=None):
    """Send Wi-Fi name and password, hub address and module key over USB. Asks for the name and the
    password on the console unless given (a window passes them; the password is never printed)."""
    key = key_bytes(args.key_file, create=True)
    link = usb_link(args)
    try:
        link.cmd("PING")
        if not wait_note(link, ["PONG"], 2):
            raise RuntimeError("HRS가 응답하지 않습니다.")
        if ssid is None:
            ssid = input("Wi-Fi SSID: ")
        if password is None:
            password = getpass("Wi-Fi 암호 (개방망이면 Enter): ")
        link.cmd(config_command(ssid, password, args.pc, args.port, key))
        result = wait_note(link, ["WIFI_CONFIG_SAVED_REBOOT", "WIFI_BAD_CONFIG", "WIFI_CONFIG_FAILED"], 3)
        if result != "WIFI_CONFIG_SAVED_REBOOT":
            raise RuntimeError(f"Wi-Fi 설정 저장 실패 ({result or '응답 없음'})")
    finally:
        link.close()
    print("Wi-Fi 설정을 저장했습니다. HRS가 다시 시작하며 PC 게이트웨이에 연결합니다.")


def mode(args):
    from hrs_link import command
    link = usb_link(args)
    try:
        result = command(link, "BOOT_WIFI_MODE" if args.to == "wifi" else "BOOT_USB_MODE", timeout=3)
        print(result.decode("ascii", errors="replace"))
    finally:
        link.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(required=True)
    p = sub.add_parser("listen")
    p.add_argument("--bind", required=True)
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--local-port", type=int, default=LOCAL_PORT)
    p.add_argument("--key-file", type=Path, required=True)
    p.add_argument("--profile", type=Path, required=True, help="site HRP2 (same file installed at 0x3d0000)")
    p.set_defaults(run=lambda a: run_listen(a))
    p = sub.add_parser("provision")
    p.add_argument("--usb", required=True)
    p.add_argument("--device", required=True)
    p.add_argument("--pc", required=True)
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--key-file", type=Path, required=True)
    p.set_defaults(run=provision)
    p = sub.add_parser("mode")
    p.add_argument("--usb", required=True)
    p.add_argument("--device", required=True)
    p.add_argument("--to", choices=("wifi", "usb"), required=True)
    p.set_defaults(run=mode)
    args = parser.parse_args(argv)
    try:
        args.run(args)
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, RuntimeError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


def run_listen(args):
    gateway = Gateway(args.profile)
    threading.Thread(target=gateway.serve_local, args=(args.local_port,), daemon=True).start()
    print(f"대시보드 연결: --port socket://127.0.0.1:{args.local_port}", flush=True)
    gateway.listen(args.bind, args.port, key_bytes(args.key_file))


if __name__ == "__main__":
    raise SystemExit(main())
