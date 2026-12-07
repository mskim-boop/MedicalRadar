"""Provision the HRS over USB and capture its original binary data over Wi-Fi."""

import argparse
import base64
from contextlib import ExitStack
from datetime import datetime
from getpass import getpass
from ipaddress import IPv4Address
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import struct
import time


HEADER = struct.Struct('<4sBHI')
CONFIG = struct.Struct('<33s65s4sH65s')
IDENTITY = 'hrs-raw-v1'
CIPHER = 'PSK-AES128-GCM-SHA256'
MODE_STATUS = re.compile(
    rb'WIFI_MODE_V1 active=(hybrid|raw_only) next=(hybrid|raw_only) '
    rb'profile=[a-z_]+ uart_bytes=\d+ uart_overflow=\d+'
)


def key_bytes(path, *, create=False):
    try:
        return_value = bytes.fromhex(path.read_text(encoding='ascii').strip())
    except FileNotFoundError:
        if not create:
            raise
        return_value = secrets.token_bytes(32)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        with os.fdopen(os.open(path, flags, 0o600), 'w', encoding='ascii') as file:
            file.write(return_value.hex() + '\n')
    if len(return_value) != 32:
        raise ValueError('키 파일에는 32바이트 키가 필요합니다.')
    return return_value


def config_command(ssid, password, address, port, key):
    ssid = ssid.encode('utf-8')
    password = password.encode('utf-8')
    if not 1 <= len(ssid) <= 32 or b'\0' in ssid:
        raise ValueError('SSID는 UTF-8 기준 1~32바이트여야 합니다.')
    if password and not 8 <= len(password) <= 63:
        raise ValueError('Wi-Fi 암호는 UTF-8 기준 8~63바이트여야 합니다.')
    if b'\0' in password or len(key) != 32 or not 1 <= port <= 65535:
        raise ValueError('Wi-Fi 암호, 키 또는 포트가 올바르지 않습니다.')
    address = IPv4Address(address)
    if address.is_loopback or address.packed[0] == 0 or address.packed[0] >= 224:
        raise ValueError('PC의 사내망 IPv4 주소를 지정하세요.')
    payload = CONFIG.pack(ssid, password, address.packed, port, key.hex().encode('ascii'))
    return 'WIFI_CONFIG:' + base64.b64encode(payload).decode('ascii')


def checked_usb_link(args):
    from serial.tools.list_ports import comports
    from ti_rom_loader import Link

    if not any(p.device.upper() == args.usb.upper() and p.serial_number == args.device
               and (p.vid, p.pid) == (0x1a86, 0x55d4) for p in comports()):
        raise RuntimeError('지정한 포트에서 같은 CH9102 USB 일련번호를 찾지 못했습니다.')
    return Link(args.usb)


def provision(args):
    link = checked_usb_link(args)
    try:
        link.cmd('')
        link.cmd('WIFI_RAW_STATUS')
        link.pump(0.8)
        if b'WIFI_RAW_V1' not in link.status:
            raise RuntimeError('이 장치에서 Wi-Fi 원신호 앱의 응답을 확인하지 못했습니다.')
        key = key_bytes(args.key_file, create=True)
        ssid = input('Wi-Fi SSID: ')
        password = getpass('Wi-Fi 암호 (개방망이면 Enter): ')
        command = config_command(ssid, password, args.pc, args.port, key)
        link.status.clear()
        link.cmd(command)
        link.pump(2)
        if b'WIFI_RAW_CONFIG_SAVED_REBOOT' not in link.status:
            raise RuntimeError('모듈이 Wi-Fi 설정 저장을 확인하지 않았습니다.')
    finally:
        link.close()
    print('설정 저장을 확인했습니다. ESP32가 다시 시작하면 적용됩니다.')


def read_wifi_mode(link):
    link.status.clear()
    link.cmd('WIFI_MODE_STATUS')
    link.pump(.8)
    status = MODE_STATUS.search(link.status)
    if status is None:
        raise RuntimeError('이 장치에서 Wi‑Fi 원신호 모드 상태를 확인하지 못했습니다.')
    return status


def wifi_mode(args):
    link = checked_usb_link(args)
    try:
        link.cmd('')
        status = read_wifi_mode(link)
        if args.profile is not None:
            command, expected = {
                'raw-only': ('WIFI_MODE:RAW_ONLY', b'raw_only'),
                'hybrid': ('WIFI_MODE:CLEAR', b'hybrid'),
            }[args.profile]
            if status[2] != expected:
                link.status.clear()
                link.cmd(command)
                link.pump(.8)
                status = read_wifi_mode(link)
                if status[2] != expected:
                    raise RuntimeError('ESP32가 선택한 모드를 저장하지 못했습니다.')
            print('다시 시작하면 저장한 모드가 적용됩니다.')
        print(status[0].decode('ascii'))
    finally:
        link.close()


def tls_context(key):
    if not getattr(ssl, 'HAS_PSK', False):
        raise RuntimeError('TLS-PSK를 지원하는 Python 3.13 이상이 필요합니다.')
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_2
    context.set_ciphers(CIPHER)
    context.set_psk_server_callback(lambda identity: key if identity == IDENTITY else b'')
    return context


def read_chunk(stream):
    header = stream.read(HEADER.size)
    if not header:
        return None
    if len(header) != HEADER.size:
        raise EOFError('전송 헤더가 잘렸습니다.')
    magic, channel, size, sequence = HEADER.unpack(header)
    if magic != b'R8BR' or channel != 2 or not 1 <= size <= 1024:
        raise ValueError('수신한 HRS 전송 헤더가 올바르지 않습니다.')
    payload = stream.read(size)
    if len(payload) != size:
        raise EOFError('원신호 조각이 잘렸습니다.')
    return sequence, payload


def receive_session(stream, output, *, report=print):
    expected = None
    count = 0
    last_report = time.monotonic()
    with ExitStack() as segment:
        while (chunk := read_chunk(stream)) is not None:
            sequence, payload = chunk
            if sequence != expected:
                segment.close()
                if expected is not None:
                    report(f'전송 공백 감지 ({expected} → {sequence}). 새 파일을 엽니다.')
                timestamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
                path = output / f'hrs-wifi-{timestamp}-{sequence:08x}.bin'
                target = segment.enter_context(path.open('xb'))
                report(f'저장 중 {path}')
            target.write(payload)
            expected = (sequence + 1) & 0xffffffff
            count += len(payload)
            now = time.monotonic()
            if now - last_report >= 5:
                target.flush()
                report(f'연결 수신량 {count:,}바이트')
                last_report = now
    return count


def listen(args):
    context = tls_context(key_bytes(args.key_file))
    args.output.mkdir(parents=True, exist_ok=True)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind((args.bind, args.port))
        server.listen(4)
        print(f'HRS 연결 대기 {args.bind}:{args.port}', flush=True)
        while True:
            connection, address = server.accept()
            with connection:
                connection.settimeout(7)
                try:
                    tls = context.wrap_socket(connection, server_side=True)
                except (ssl.SSLError, TimeoutError, ConnectionError) as error:
                    print(f'HRS 인증 실패 {address[0]} ({type(error).__name__})', flush=True)
                    continue
                with tls, tls.makefile('rb') as stream:
                    print(f'HRS 연결 {address[0]}', flush=True)
                    try:
                        length = receive_session(stream, args.output, report=lambda msg: print(msg, flush=True))
                    except (EOFError, ValueError, ssl.SSLError, TimeoutError, ConnectionError) as error:
                        print(f'수신 연결 종료 ({error})', flush=True)
                    else:
                        print(f'수신 연결 종료 ({length:,}바이트)', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    command = parser.add_subparsers(required=True)
    usb = command.add_parser('provision')
    usb.add_argument('--usb', required=True)
    usb.add_argument('--device', required=True)
    usb.add_argument('--pc', required=True)
    usb.add_argument('--port', default=55010, type=int)
    usb.add_argument('--key-file', required=True, type=Path)
    usb.set_defaults(run=provision)
    mode = command.add_parser('mode', help='USB로 원신호 전송 모드의 상태를 보거나 선택합니다.')
    mode.add_argument('--usb', required=True)
    mode.add_argument('--device', required=True)
    mode.add_argument('--profile', choices=('raw-only', 'hybrid'))
    mode.set_defaults(run=wifi_mode)
    receiver = command.add_parser('listen')
    receiver.add_argument('--bind', required=True)
    receiver.add_argument('--port', default=55010, type=int)
    receiver.add_argument('--key-file', required=True, type=Path)
    receiver.add_argument('--output', required=True, type=Path)
    receiver.set_defaults(run=listen)
    args = parser.parse_args()
    try:
        args.run(args)
    except KeyboardInterrupt:
        print('\n종료했습니다.')
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
