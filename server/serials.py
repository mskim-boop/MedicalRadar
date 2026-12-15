"""Module serial numbers: JCC-<year>-<number> (numbered) or JCC-<6 hex> (provisional, from the MAC).

Modules were numbered HRS-... until 2026-12-15. The hub treats an HRS serial as the JCC serial with the
same digits (canonical), moves its database rows, profile files and raw recordings to the JCC name once,
and asks a module that still reports an HRS number to store the JCC one (firmware that accepts it).
Wire protocol names (HRS_GUI2, HRS_OTA_V1, HRS_SERIAL ...) are unchanged.
"""
import re

PREFIX = "JCC"
OLD_PREFIX = "HRS"
PATTERN = re.compile(r"^(?:JCC|HRS)-(\d{4}-\d{4}|[0-9A-F]{6})$")
NUMBERED = re.compile(r"^(?:JCC|HRS)-\d{4}-\d{4}$")
EXAMPLE = "JCC-2026-0001"


def canonical(serial):
    """HRS-2026-0003 -> JCC-2026-0003; anything else unchanged."""
    if isinstance(serial, str) and serial.startswith(OLD_PREFIX + "-"):
        return PREFIX + serial[len(OLD_PREFIX):]
    return serial


def valid(serial):
    return bool(PATTERN.match(serial or ""))


def numbered(serial):
    return bool(NUMBERED.match(serial or ""))


def old(serial):
    return isinstance(serial, str) and serial.startswith(OLD_PREFIX + "-")
