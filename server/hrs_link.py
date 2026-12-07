"""USB R8BR measurement transport and command replies."""
from collections import deque
import struct
import time

import serial


class Link:
    def __init__(self, port, *, exclusive=None):
        if str(port).startswith("socket://"):
            # COM3 Wi-Fi mode: the gateway serves the same R8BR stream on localhost.
            self.s = serial.serial_for_url(port, timeout=.02, write_timeout=2)
        else:
            self.s = serial.Serial(port=None, baudrate=921600, timeout=.02, write_timeout=2,
                                   exclusive=exclusive)
            self.s.dtr = False
            self.s.rts = False
            self.s.port = port
            self.s.open()
        self.buf = bytearray()
        self.notes = deque()
        self.cli = deque()
        self.data = bytearray()
        self.raw = deque(maxlen=32)
        self.raw_dropped = 0
        self.channel_bytes = [0, 0, 0, 0]

    def cmd(self, line):
        self.s.write((line + "\n").encode("ascii"))

    def pump(self, seconds=.002):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.buf.extend(self.s.read(max(1, self.s.in_waiting)))
            while len(self.buf) >= 11:
                start = self.buf.find(b"R8BR")
                if start < 0:
                    del self.buf[:-3]
                    break
                del self.buf[:start]
                if len(self.buf) < 11:
                    break
                channel, size, _ = struct.unpack_from("<BHI", self.buf, 4)
                if channel > 3 or size > (16384 + 4 if channel == 3 else 1024):
                    del self.buf[0]
                    continue
                end_of_packet = 11 + size
                if len(self.buf) < end_of_packet:
                    break
                payload = bytes(self.buf[11:end_of_packet])
                del self.buf[:end_of_packet]
                self.channel_bytes[channel] += end_of_packet
                if channel == 0:
                    self.notes.append(payload)
                elif channel == 1:
                    self.cli.append(payload)
                elif channel == 2:
                    self.data.extend(payload)
                else:
                    self.raw_dropped += int(len(self.raw) == self.raw.maxlen)
                    self.raw.append(payload)

    def close(self):
        self.s.close()


def command(link, text, timeout=6):
    """Match the firmware's one-packet CLI reply, ignoring radar startup chatter."""
    link.cli.clear()
    link.cmd("C:" + text)
    expected = text.encode("ascii")
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        link.pump(.02)
        while link.cli:
            lines = link.cli.popleft().splitlines()
            if len(lines) < 4 or lines[0] != expected or lines[-1] != b"mmwDemo:/>":
                continue
            if lines[-2] == b"Done":
                return b"\n".join(lines[1:-2])
            if lines[-2].startswith(b"Error"):
                detail = b" ".join(lines[1:-2]).decode("ascii", errors="replace")
                result = detail or lines[-2].decode("ascii", errors="replace")
                raise RuntimeError(f"Firmware rejected {text} ({result})")
    raise TimeoutError(f"No firmware reply for {text}")
