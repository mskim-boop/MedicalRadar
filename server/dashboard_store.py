"""Dashboard builds kept on the hub PC, so every dashboard PC can update itself over the network.

The development PC uploads a release zip (POST /api/dashboard); dashboards ask for the latest
(GET /api/dashboard), download it (GET /api/dashboard/file) and install it themselves.

A release zip holds the Windows build at its root: rhc_monitor_v2.exe, its DLLs, data/, and
version.txt with the build's name (the dashboard compares it with the version.txt next to its exe).
It must not hold records/: that is each PC's own patient data, which an update keeps.

Every build is signed on the development PC (RSA-3072, PKCS#1 v1.5, SHA-256 of the zip; the private
key never leaves that PC). The hub keeps only builds whose signature matches PUBLIC_N, and dashboards
check the same signature again before they install (lib/services/app_update.dart).
"""

import base64
import binascii
import hashlib
import io
import json
import re
import time
import zipfile
from pathlib import Path

import hub_crypto

# public half of the development PC's signing key (%USERPROFILE%\.medicalradar\dashboard-signing-key.pem)
PUBLIC_N = int(
    "b5ffe9d0fee15ad1684c559a427e0c7403206dd63ef2607db5faef6cacaf9caa7ed51318afab8c3af4c7e2f6d50f90e0"
    "c7c63b7978b7d12c16f0d927719d61e607a2ba7aec78d44aebcd0b40a608d693a969a4588054f33180292296db114bce"
    "09b6f37cb67d2a4b66bfec8f0b8dd1e9fb04acd2eaf2f9206a32f0481da56c5de08b063a35667294f7d70cb452aa0c47"
    "a1e868e758360670004455181a8782dd516f09c4cb3125dbe941fc7fe9d0d654220b0fb2b0934082ff3b1e544b50b793"
    "96950f858fadc4ecd6fb3317c4c94469c27364fffa37063209f6a2c0d92164bea9f422173fb591b23d2acaeb498d7bef"
    "2f768176281262823d0e166d6062b83f94c775cbbc8a65f1026abbf350393e913c128cb306af630be88ab38b920ea1ed"
    "dc1cfb1591330c6a7401b35975e7998f4ca30a7278a66dfb431c1247995e602640fc4b9a24baf8ad26976fef25a01e5c"
    "a5cc83f1cd540c6e8295c4ef860dbfdfaf24c024017801188c7bb946c6bde09f60ffe1c63fd4a80fe796e018681bfb03", 16)
PUBLIC_E = 65537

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


def check_signature(data, signature):
    """Raw signature bytes of [data] from base64; ValueError unless the development PC signed it."""
    try:
        raw = base64.b64decode(signature or "", validate=True)
    except (binascii.Error, ValueError):
        raw = b""
    if not raw:
        raise ValueError("unsigned build: sign it on the development PC (tool/publish_update.py)")
    if not hub_crypto.verify(PUBLIC_N, PUBLIC_E, data, raw):
        raise ValueError("signature does not match the development PC's key")
    return raw


def save(directory, data, note="", signature=""):
    """Keep an uploaded release as the latest one and answer its description."""
    raw = check_signature(data, signature)
    version = version_of(data)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    sha = hashlib.sha256(data).hexdigest()
    path = directory / f"dashboard-{version}-{sha[:12]}.zip"
    if not path.is_file():
        tmp = path.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.replace(path)
    path.with_name(path.name + ".sig").write_text(base64.b64encode(raw).decode(), encoding="ascii")
    info = {"version": version, "sha256": sha, "size": len(data), "file": path.name,
            "signature": base64.b64encode(raw).decode(),
            "uploaded": time.strftime("%Y-%m-%d %H:%M:%S"), "note": str(note)[:200]}
    tmp = directory / "latest.json.part"
    tmp.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
    tmp.replace(directory / "latest.json")
    zips = sorted(directory.glob("dashboard-*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in [p for p in zips if p != path][KEEP - 1:]:
        old.unlink(missing_ok=True)
        old.with_name(old.name + ".sig").unlink(missing_ok=True)
    return info


def latest(directory):
    """Description of the latest release ({} when none was uploaded)."""
    try:
        info = json.loads((Path(directory) / "latest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not (Path(directory) / info.get("file", "")).is_file() or not info.get("signature"):
        return {}                          # gone, or kept before builds were signed
    return {k: info[k] for k in ("version", "sha256", "size", "uploaded", "note", "signature") if k in info}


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
