"""Answer modules that look for their hub on the local network.

A module that cannot reach its stored hub address for a while broadcasts "MRHUB? <serial>" to UDP
port 55012 (firmware/wifi/wifi_bridge.cpp, discoverHub). This answers "MRHUB <module port>" to the
sender; the module then connects to this PC and keeps its address. The module port's TLS-PSK
handshake is what proves this is a real hub, so the answer itself carries nothing secret.
"""
import socket
import threading

DISCOVER_PORT = 55012
ASK = b"MRHUB?"


def answer(data, module_port):
    """The reply to one datagram, or None when it is not a discovery request."""
    if not data.startswith(ASK):
        return None
    return b"MRHUB %d\n" % module_port


def asker_serial(data):
    parts = data[len(ASK):].split()
    return parts[0].decode("ascii", "replace")[:24] if parts else "-"


class Responder:
    def __init__(self, module_port, bind="0.0.0.0", port=DISCOVER_PORT, log=print):
        self.module_port = module_port
        self.log = log
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((bind, port))
        self.port = self.sock.getsockname()[1]
        self.seen = set()

    def serve(self):
        while True:
            try:
                data, sender = self.sock.recvfrom(256)
            except OSError:
                return
            reply = answer(data, self.module_port)
            if reply is None:
                continue
            try:
                self.sock.sendto(reply, sender)
            except OSError:
                continue
            who = (asker_serial(data), sender[0])
            if who not in self.seen:
                self.seen.add(who)
                self.log(f"discovery: told {who[0]} at {who[1]} to use this hub", flush=True)

    def start(self):
        threading.Thread(target=self.serve, daemon=True).start()
        return self

    def close(self):
        self.sock.close()
