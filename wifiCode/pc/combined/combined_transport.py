"""Use the prior HRS 3D image for COM6 RAM sessions."""
import hashlib
import json
import struct
import time
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
IMAGE_SHA256 = 'f7c2dbdfa7928982e6e2038604eaab920fe025bc5aecb65078c270711d21a61d'


def persistent_install(link):
    from serial.tools.list_ports import comports
    for port in comports():
        if port.device == link.s.port and port.serial_number:
            for path in (HERE.parent/'recovery').glob(f'*_{port.serial_number}/TI/installed.json'):
                try:
                    record = json.loads(path.read_text(encoding='utf-8'))
                    if record.get('serial') == port.serial_number and record.get('image_sha256') == IMAGE_SHA256 and record.get('readback_match'):
                        return True
                except (OSError,ValueError):
                    pass
    return False


def start_demo(link, stop, progress, *, allow_ram=True):
    if allow_ram:
        from hrs_port import verify_bridge
        verify_bridge(link)
    else:
        from patient_server.collector import wait_for_bridge
        if not wait_for_bridge(link, stop):
            return
    # New product bridges boot in PM1 mode; legacy bridges safely ignore this.
    link.cmd("MODE:BRIDGE")
    link.pump(.2)
    link.data.clear()
    if allow_ram:
        image = (HERE/'firmware.bin').read_bytes()
        if hashlib.sha256(image).hexdigest() != IMAGE_SHA256 or zlib.crc32(image[:-4]) != int.from_bytes(image[-4:], 'little'):
            raise RuntimeError('3D firmware integrity check failed')
    # Reuse an already loaded demo after a previous sensorStop.
    link.cli.clear()
    link.cmd('C:version')
    link.pump(.5)
    if b'mmwDemo:/>' in link.cli:
        progress("기존 통합 펌웨어 응답 확인")
        return
    if stop.is_set():
        return
    # Normal flash boot is preferred; only old devices need a RAM fallback.
    link.cli.clear()
    link.cmd('RESET_RUN')
    link.pump(4)
    link.cmd('MODE:BRIDGE')
    link.pump(.2)
    link.data.clear()
    link.cli.clear()
    link.cmd('C:version')
    link.pump(.5)
    if b'mmwDemo:/>' in link.cli:
        progress('영구 저장 통합 펌웨어 부팅 확인 · RAM 전송 생략')
        return
    if stop.is_set():
        return
    if not allow_ram:
        raise TimeoutError('설치된 레이더 펌웨어가 응답하지 않습니다')
    if persistent_install(link):
        raise TimeoutError('영구 저장 펌웨어 응답 없음 · RAM 재전송 없이 연결 재시도')
    data = image[:-4]
    link.boot()
    link.ack(b'\x21'+struct.pack('>4I',len(data),4,4,0),10)
    link.packet(b'\x23')
    if link.response() not in (b'\x40',b'\x40\0\0\0'):
        raise RuntimeError('RAM OPEN rejected')
    progress('RAM 펌웨어 전송 0%')
    for offset in range(0,len(data),192):
        if stop.is_set():
            raise RuntimeError('RAM upload cancelled')
        link.ack(b'\x26'+data[offset:offset+192],10)
        if offset % 9600 == 0 and offset:
            progress(f'RAM 펌웨어 전송 {100*(offset+192)//len(data)}%')
    progress('RAM 펌웨어 전송 완료 · 레이더 부팅 확인 중')
    link.ack(b'\x22'+struct.pack('>I',4),10)
    deadline = time.monotonic()+12
    while time.monotonic()<deadline and not stop.is_set():
        link.pump(.03)
        if b'mmwDemo:/>' in link.cli:
            return
    raise RuntimeError('3D RAM firmware boot prompt not received')


def configure(link, profile, *, stop=None):
    for line in (HERE/profile).read_text(encoding='utf-8').splitlines():
        if stop is not None and stop.is_set():
            return
        line=line.strip()
        if not line or line.startswith('%'):
            continue
        link.cli.clear()
        link.cmd('C:'+line)
        deadline=time.monotonic()+6
        while time.monotonic()<deadline:
            if stop is not None and stop.is_set():
                return
            link.pump(.02)
            link.data.clear()
            if b'Error' in link.cli or b'not recognized' in link.cli:
                raise RuntimeError(f'Sensor rejected {line}: {bytes(link.cli[-200:])!r}')
            if b'Done' in link.cli:
                break
        else:
            raise TimeoutError(f'No response: {line}')
