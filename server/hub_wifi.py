"""Wi-Fi networks and hub address of each module, kept in the hub database and brought to the module.

The database holds the wanted list per serial (1-3 networks, in the order the module tries them). When a
module reports a different list (C:WIFI_STATUS nets_id), the hub sends the wanted one (C:WIFI_NETS); the
module reboots with it on trial and keeps it only if it reaches the hub again within 120 s, otherwise it
goes back to its previous list and reports that id as failed. A failed list is not sent again until it
is edited. Modules that are offline get the list when they next connect.

The hub address (C:HUB_ADDR) works the same way: the module reboots with the new address on trial and
keeps it once a hub there talks to it within 120 s, else it comes back here and reports the address as
failed. A module that moved does not come back, so a change it was sent and that is not answered
within PUSH_WAIT becomes "moved": check the new hub. Before storing an address the API makes sure
something answers there (a hub must already run at the new address).

A password left out keeps the one already known: the one stored here for that SSID, else the one the
module has ("*"), so a network provisioned over USB can stay in the list without typing its password.
"""
import base64
import re
import secrets
import socket
import threading
import time

MAX_NETWORKS = 3
PUSH_WAIT = 240            # seconds for a sent list to be confirmed or reported failed
STATUS_EVERY = 30          # seconds between C:WIFI_STATUS polls of a connected module
HEX64 = re.compile(r"^[0-9A-Fa-f]{64}$")


def check_networks(networks):
    """Validate an API list: [{"ssid": str, "password": str | None}] -> normalized list."""
    if not isinstance(networks, list) or not 1 <= len(networks) <= MAX_NETWORKS:
        raise ValueError(f"networks: 1 to {MAX_NETWORKS} Wi-Fi networks")
    out, seen = [], set()
    for net in networks:
        if not isinstance(net, dict) or set(net) - {"ssid", "password"}:
            raise ValueError("networks: each item is {ssid, password}")
        ssid, password = net.get("ssid"), net.get("password")
        if not isinstance(ssid, str) or not 1 <= len(ssid.encode("utf-8")) <= 32 or any(c in ssid for c in "\0\r\n"):
            raise ValueError("ssid: 1 to 32 bytes")
        if ssid in seen:
            raise ValueError(f"ssid {ssid!r} is listed twice")
        seen.add(ssid)
        if password is not None:
            if not isinstance(password, str) or not (
                    password == "" or (8 <= len(password) <= 63 and password.isascii() and password.isprintable())
                    or HEX64.match(password)):
                raise ValueError("password: empty (open network), 8 to 63 characters, or 64 hex digits")
        out.append({"ssid": ssid, "password": password})
    return out


def merge_passwords(networks, stored):
    """Fill left-out passwords from the stored list of the same module (same SSID)."""
    known = {n["ssid"]: n["password"] for n in (stored or []) if n.get("password") is not None}
    return [{"ssid": n["ssid"], "password": n["password"] if n["password"] is not None else known.get(n["ssid"])}
            for n in networks]


def check_hub_address(address, port):
    """Validate "a.b.c.d" and a port -> "a.b.c.d:port"."""
    parts = address.split(".") if isinstance(address, str) else []
    if len(parts) != 4 or not all(p.isdigit() and 0 <= int(p) <= 255 for p in parts) \
            or not 1 <= int(parts[0]) <= 223:
        raise ValueError("address: an IPv4 address of the hub PC, like 192.168.0.4")
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ValueError("port: 1 to 65535")
    return f"{'.'.join(str(int(p)) for p in parts)}:{port}"


def probe(target, timeout=2.0):
    """True if something accepts a TCP connection at "a.b.c.d:port"."""
    host, _, port = target.rpartition(":")
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def new_id():
    return secrets.token_hex(4)


def command(nets_id, networks):
    """The C:WIFI_NETS line for a list (password None: the module keeps its own for that SSID)."""
    parts = [f"C:WIFI_NETS {nets_id} {len(networks)}"]
    for n in networks:
        ssid = base64.b64encode(n["ssid"].encode("utf-8")).decode("ascii")
        password = n["password"]
        token = "*" if password is None else "-" if password == "" else \
            base64.b64encode(password.encode("ascii")).decode("ascii")
        parts.append(f"{ssid} {token}")
    return " ".join(parts)


def parse_status(payload):
    """C:WIFI_STATUS reply -> dict (ssid decoded); None if it is not one."""
    text = payload.decode("ascii", errors="replace")
    if not text.startswith("WIFI_STATUS"):
        return None
    fields = dict(p.split("=", 1) for p in text.split() if "=" in p)
    ssid = fields.get("ssid_b64")
    if ssid and ssid != "-":
        try:
            fields["ssid"] = ssid_text(base64.b64decode(ssid))
        except ValueError:
            pass
    return fields


def ssid_text(raw):
    """SSID bytes -> text: UTF-8, else the older Korean encoding some routers use (EUC-KR)."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp949", errors="replace")


def parse_scan(payload):
    """C:WIFI_SCAN reply -> [{ssid, rssi, channel, secured}] strongest first; None if it is not one."""
    lines = payload.decode("ascii", errors="replace").split("\n")
    if len(lines) < 3 or not lines[0].startswith("WIFI_SCAN"):
        return None
    if not lines[2].startswith("Done"):
        raise ValueError(f"module: {lines[1].strip()}")
    out = []
    for item in lines[1].split()[2:]:
        fields = dict(p.split("=", 1) for p in item.split(",") if "=" in p)
        try:
            ssid = ssid_text(base64.b64decode(fields["s"]))
            out.append({"ssid": ssid, "rssi": int(fields["r"]), "channel": int(fields["c"]),
                        "secured": fields.get("a") != "0"})
        except (KeyError, ValueError):
            continue
    return sorted(out, key=lambda n: -n["rssi"])


def public(networks):
    """Networks for the API: never the passwords themselves."""
    return [{"ssid": n["ssid"], "password": "keep" if n["password"] is None else
             "open" if n["password"] == "" else "set"} for n in networks]


def module_view(dev, now=None):
    """What the module reported last (None before its first WIFI_STATUS)."""
    if dev is None or not dev.wifi:
        return None
    w = dev.wifi
    net, _, count = (w.get("net") or "").partition("/")

    def number(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None
    return {"online": dev.online(now), "ssid": w.get("ssid"), "network": number(net), "count": number(count),
            "rssi": number(w.get("rssi")) if w.get("wifi") == "1" else None, "ip": w.get("ip"),
            "listId": None if w.get("nets_id") in (None, "-") else w["nets_id"],
            "listState": w.get("nets_state"),
            "failedId": None if w.get("nets_failed") in (None, "-") else w["nets_failed"],
            "hub": None if w.get("hub") in (None, "-") else w["hub"],
            "hubState": w.get("hub_state"),
            "hubFailed": None if w.get("hub_failed") in (None, "-") else w["hub_failed"],
            "storage": None if "nvs_total" not in w else {
                "used": number(w.get("nvs_used")), "free": number(w.get("nvs_free")),
                "total": number(w.get("nvs_total")), "namespaces": w.get("nvs_ns")},
            "at": w.get("_at")}


class WifiSync:
    """Hub side: compare each module's list with the database and send the wanted one."""

    def __init__(self, hub):
        self.hub = hub

    def on_status(self, dev, payload):
        fields = parse_status(payload)
        if fields is None:
            return False
        fields["_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        dev.wifi = fields
        self.check(dev)
        self.check_hub(dev)
        return True

    def scan(self, dev, timeout=20):
        """Ask the module which networks it sees (it keeps measuring; a few frames may be late)."""
        if dev.tls is None:
            raise ValueError("module is not connected")
        if dev.ota is not None or dev.learn is not None or dev.wifi_busy():
            raise ValueError("an update, a learning run or a Wi-Fi change of this module is running")
        if dev.wifi and "nets_id" not in dev.wifi:
            raise ValueError("firmware has no Wi-Fi list support")
        waiter = dev.wifi_scan
        if waiter is None:
            waiter = dev.wifi_scan = {"event": threading.Event(), "result": None}
            stream = dev.tls
            if stream is not None:     # the module's radio leaves its channel for a few seconds
                stream.quiet_until = time.monotonic() + timeout
            if not dev.command("C:WIFI_SCAN"):
                dev.wifi_scan = None
                raise ValueError("module is not connected")
        try:
            answered = waiter["event"].wait(timeout)
        finally:
            if (stream := dev.tls) is not None:
                stream.quiet_until = 0.0
        if not answered:
            if dev.wifi_scan is waiter:
                dev.wifi_scan = None
            raise ValueError("the module did not answer the Wi-Fi scan")
        result = waiter["result"]
        if isinstance(result, Exception):
            raise result
        return result

    def on_scan(self, dev, payload):
        waiter, dev.wifi_scan = dev.wifi_scan, None
        if waiter is None:
            return
        try:
            waiter["result"] = parse_scan(payload)
        except ValueError as e:
            waiter["result"] = e
        waiter["event"].set()

    def on_reply(self, dev, payload):
        """The module's answer to C:WIFI_NETS (only refusals matter: success reboots it)."""
        lines = payload.decode("ascii", errors="replace").split("\n")
        if len(lines) > 2 and lines[2].startswith("Error") and dev.wifi_push:
            nets_id, _ = dev.wifi_push
            dev.wifi_push = None
            reason = lines[1].strip()
            self.hub.store.wifi_mark(dev.serial, nets_id, "failed", reason)
            self.hub.event(dev, "wifi_failed", f"{nets_id} {reason}")

    def on_hub_reply(self, dev, payload):
        """The module's answer to C:HUB_ADDR (only refusals: success reboots it)."""
        lines = payload.decode("ascii", errors="replace").split("\n")
        if len(lines) > 2 and lines[2].startswith("Error") and dev.hub_push:
            target, _ = dev.hub_push
            dev.hub_push = None
            reason = lines[1].strip()
            self.hub.store.hub_mark(dev.serial, target, "failed", reason)
            self.hub.event(dev, "hub_failed", f"{target} {reason}")

    def check_hub(self, dev):
        store = self.hub.store
        if store is None or not dev.wifi:
            return
        wanted = store.hub_get(dev.serial)
        if wanted is None:
            return
        target, now, w = wanted["address"], time.monotonic(), dev.wifi
        if w.get("hub") == target and w.get("hub_state") != "trial":
            dev.hub_push = None
            if wanted["state"] != "applied":
                store.hub_mark(dev.serial, target, "applied", None)
                self.hub.event(dev, "hub_applied", target)
            return
        if w.get("hub_failed") == target:
            dev.hub_push = None
            if wanted["state"] != "failed":
                store.hub_mark(dev.serial, target, "failed", "reverted")
                self.hub.event(dev, "hub_reverted", target)
            return
        if wanted["state"] in ("failed", "applied", "moved"):
            return
        if "hub" not in w:                # firmware before remote hub addresses
            store.hub_mark(dev.serial, target, "failed", "firmware has no hub address support")
            self.hub.event(dev, "hub_failed", f"{target} firmware")
            return
        if dev.hub_push:
            sent, at = dev.hub_push
            if sent == target and now - at < PUSH_WAIT:
                return
            if sent == target:            # back here, not moved and not reverted
                dev.hub_push = None
                store.hub_mark(dev.serial, target, "failed", "no answer")
                self.hub.event(dev, "hub_failed", f"{target} no answer")
                return
        if dev.ota is not None or dev.learn is not None or dev.fields.get("ota") == "trial" or dev.wifi_push \
                or w.get("nets_state") == "trial" or w.get("hub_state") == "trial" or dev.tls is None:
            return                        # try again at the next status
        host, _, port = target.rpartition(":")
        if dev.command(f"C:HUB_ADDR {host} {port}"):
            dev.hub_push = (target, now)
            store.hub_mark(dev.serial, target, "applying", None)
            self.hub.event(dev, "hub_sent", target)

    def moved(self, devices):
        """A module sent to another hub that has not come back here within PUSH_WAIT has moved."""
        store, now = self.hub.store, time.monotonic()
        for dev in devices:
            push = dev.hub_push
            if push and dev.tls is None and now - push[1] > PUSH_WAIT:
                dev.hub_push = None
                store.hub_mark(dev.serial, push[0], "moved", "not back here: check the new hub")
                self.hub.event(dev, "hub_moved", push[0])

    def check(self, dev):
        store = self.hub.store
        if store is None or not dev.wifi:
            return
        wanted = store.wifi_get(dev.serial)
        if wanted is None:
            return
        nets_id, now = wanted["id"], time.monotonic()
        if dev.wifi.get("nets_id") == nets_id and dev.wifi.get("nets_state") != "trial":
            dev.wifi_push = None
            if wanted["state"] != "applied":
                store.wifi_mark(dev.serial, nets_id, "applied", dev.wifi.get("ssid"))
                self.hub.event(dev, "wifi_applied", f"{nets_id} {dev.wifi.get('ssid', '')}")
            return
        if dev.wifi.get("nets_failed") == nets_id:
            dev.wifi_push = None
            if wanted["state"] != "failed":
                store.wifi_mark(dev.serial, nets_id, "failed", "reverted")
                self.hub.event(dev, "wifi_reverted", nets_id)
            return
        if wanted["state"] == "failed":
            return                        # sent before and refused: wait for an edited list
        if "nets_id" not in dev.wifi:     # firmware before Wi-Fi lists
            store.wifi_mark(dev.serial, nets_id, "failed", "firmware has no Wi-Fi list support")
            self.hub.event(dev, "wifi_failed", f"{nets_id} firmware")
            return
        if dev.wifi_push:
            sent_id, at = dev.wifi_push
            if sent_id == nets_id and now - at < PUSH_WAIT:
                return                    # on its way: the module reboots and reports
            if sent_id == nets_id:
                dev.wifi_push = None
                store.wifi_mark(dev.serial, nets_id, "failed", "no answer")
                self.hub.event(dev, "wifi_failed", f"{nets_id} no answer")
                return
        if dev.ota is not None or dev.learn is not None or dev.fields.get("ota") == "trial" or dev.hub_push \
                or dev.wifi.get("nets_state") == "trial" or dev.wifi.get("hub_state") == "trial" or dev.tls is None:
            return                        # try again at the next status
        networks = [{"ssid": n["ssid"], "password": n["password"]} for n in wanted["networks"]]
        if dev.command(command(nets_id, networks)):
            dev.wifi_push = (nets_id, now)
            store.wifi_mark(dev.serial, nets_id, "applying", None)
            self.hub.event(dev, "wifi_sent", f"{nets_id} " + ", ".join(n["ssid"] for n in networks))

    def poll(self, devices, wall):
        """Ask connected modules for their Wi-Fi state every STATUS_EVERY seconds."""
        if wall.second % STATUS_EVERY:
            return
        if self.hub.store is not None:
            self.moved(devices)
        for dev in devices:
            if dev.tls is not None and dev.ota is None:
                dev.command("C:WIFI_STATUS")
