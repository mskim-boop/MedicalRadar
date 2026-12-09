"""Dashboard builds kept on the hub PC, so every dashboard PC can update itself over the network.

The development PC uploads a release zip (POST /api/dashboard); dashboards ask for the latest
(GET /api/dashboard), download it (GET /api/dashboard/file) and install it themselves.

A release zip holds the Windows build at its root: rhc_monitor_v2.exe, its DLLs, data/, and
version.txt with the build's name (the dashboard compares it with the version.txt next to its exe).
It must not hold records/: that is each PC's own patient data, which an update keeps.
"""

import hashlib
import io
import json
import re
import time
import zipfile
from pathlib import Path

EXE = "rhc_monitor_v2.exe"
VERSION = "version.txt"
KEEP = 3                                   # zips kept, newest first (the latest included)
LIMIT = 400 << 20                          # largest upload in bytes
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,39}")
_PRIVATE = "records/"                     # each PC's patient data, next to the exe


def version_of(data):
    """Version named in the zip; ValueError when it is not a dashboard release."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as error:
        raise ValueError(f"not a zip file: {error}") from None
    with archive:
        names = archive.namelist()
        for name in names:
            if name.startswith(("/", "\\")) or ".." in name.replace("\\", "/").split("/") or ":" in name:
                raise ValueError(f"unsafe path in zip: {name}")
            if name.replace("\\", "/").lower().startswith(_PRIVATE):
                raise ValueError(f"zip holds patient data ({name}); leave records/ out")
        if EXE not in names:
            raise ValueError(f"{EXE} missing at the zip's root")
        if VERSION not in names:
            raise ValueError(f"{VERSION} missing at the zip's root")
        version = archive.read(VERSION).decode("utf-8", "replace").strip()
        if not _VERSION.fullmatch(version):
            raise ValueError(f"bad version in {VERSION}: {version[:60]!r}")
        bad = archive.testzip()
        if bad:
            raise ValueError(f"damaged file in zip: {bad}")
    return version


def save(directory, data, note=""):
    """Keep an uploaded release as the latest one and answer its description."""
    version = version_of(data)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    sha = hashlib.sha256(data).hexdigest()
    path = directory / f"dashboard-{version}-{sha[:12]}.zip"
    if not path.is_file():
        tmp = path.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.replace(path)
    info = {"version": version, "sha256": sha, "size": len(data), "file": path.name,
            "uploaded": time.strftime("%Y-%m-%d %H:%M:%S"), "note": str(note)[:200]}
    tmp = directory / "latest.json.part"
    tmp.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
    tmp.replace(directory / "latest.json")
    zips = sorted(directory.glob("dashboard-*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in [p for p in zips if p != path][KEEP - 1:]:
        old.unlink(missing_ok=True)
    return info


def latest(directory):
    """Description of the latest release ({} when none was uploaded)."""
    try:
        info = json.loads((Path(directory) / "latest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not (Path(directory) / info.get("file", "")).is_file():
        return {}
    return {k: info[k] for k in ("version", "sha256", "size", "uploaded", "note") if k in info}


def latest_file(directory):
    """Path of the latest release zip; LookupError when none."""
    try:
        info = json.loads((Path(directory) / "latest.json").read_text(encoding="utf-8"))
        path = Path(directory) / Path(info["file"]).name
    except (OSError, ValueError, KeyError):
        raise LookupError("no dashboard release on this hub") from None
    if not path.is_file():
        raise LookupError("no dashboard release on this hub")
    return path
