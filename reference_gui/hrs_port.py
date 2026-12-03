"""Resolve the paired HRS across Windows COM renumbering."""
from serial.tools.list_ports import comports


def paired_port(port):
    return (port.vid, port.pid) == (0x1a86, 0x55d4) and (
        port.serial_number in {'54FC021386', '54D1020313'} or
        (not port.serial_number and port.location == '1-6')
    )


def find_hrs_port():
    ports = [port for port in comports() if paired_port(port)]
    serial_matches = [port for port in ports if port.serial_number]
    matches = serial_matches or ports
    return matches[0].device if len(matches) == 1 else None


def verify_bridge(link):
    if not any(p.device.upper() == link.s.port.upper() and paired_port(p) for p in comports()):
        raise RuntimeError('연결된 포트에서 등록된 HRS를 찾지 못했습니다.')
    link.status.clear()
    link.cmd('')
    link.cmd('PING')
    link.pump(.5)
    if b'PONG' not in link.status:
        raise RuntimeError('HRS 중계 응답 없음')
