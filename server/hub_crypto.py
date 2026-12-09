"""RSA signatures and a self-signed TLS certificate with the standard library only.

The hub PC's embedded Python has no third-party crypto package, so this module does the little the
hub needs by hand:
  - verify RSASSA-PKCS1-v1_5 / SHA-256 signatures (dashboard builds signed on the development PC),
  - make an RSA key and a self-signed X.509 certificate for the dashboard API's HTTPS,
  - an access token and the certificate's SHA-256 fingerprint, which dashboards on other PCs pin.
Signing on the hub is only used for its own certificate.
"""

import base64
import hashlib
import hmac
import math
import secrets
from datetime import datetime, timezone
from pathlib import Path

# DER of DigestInfo for SHA-256 without the 32-byte digest (RFC 8017, 9.2 note 1)
_SHA256_INFO = bytes.fromhex("3031300d060960864801650304020105000420")
_E = 65537


def _emsa(digest, size):
    tail = _SHA256_INFO + digest
    if size < len(tail) + 11:
        raise ValueError("RSA key too short")
    return b"\x00\x01" + b"\xff" * (size - len(tail) - 3) + b"\x00" + tail


def verify(n, e, data, signature):
    """True when [signature] is n,e's PKCS#1 v1.5 SHA-256 signature of [data] (bytes)."""
    size = (n.bit_length() + 7) // 8
    if len(signature) != size:
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    em = pow(s, e, n).to_bytes(size, "big")
    return hmac.compare_digest(em, _emsa(hashlib.sha256(data).digest(), size))


def sign(n, d, data):
    size = (n.bit_length() + 7) // 8
    m = int.from_bytes(_emsa(hashlib.sha256(data).digest(), size), "big")
    return pow(m, d, n).to_bytes(size, "big")


# ---- key generation -------------------------------------------------------------------------

_SMALL = [p for p in range(3, 2000, 2) if all(p % q for q in range(3, int(p ** .5) + 1, 2))]


def _probable_prime(n, rounds=40):
    if any(n % p == 0 for p in _SMALL):
        return n in _SMALL
    d, r = n - 1, 0
    while d % 2 == 0:
        d //= 2
        r += 1
    for _ in range(rounds):
        x = pow(secrets.randbelow(n - 3) + 2, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _prime(bits):
    while True:
        p = secrets.randbits(bits) | (3 << (bits - 2)) | 1      # top two bits set: n has 2*bits bits
        if p % _E != 1 and _probable_prime(p):
            return p


def new_key(bits=2048):
    """(n, e, d, p, q) of a new RSA key."""
    while True:
        p, q = _prime(bits // 2), _prime(bits // 2)
        if p == q:
            continue
        lam = math.lcm(p - 1, q - 1)
        if math.gcd(_E, lam) == 1:
            return p * q, _E, pow(_E, -1, lam), p, q


# ---- DER ------------------------------------------------------------------------------------

def _len(n):
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def _tlv(tag, body):
    return bytes([tag]) + _len(len(body)) + body


def _int(v):
    return _tlv(0x02, v.to_bytes(v.bit_length() // 8 + 1, "big"))


def _seq(*parts):
    return _tlv(0x30, b"".join(parts))


def _oid(dotted):
    nums = [int(x) for x in dotted.split(".")]
    body = bytes([40 * nums[0] + nums[1]])
    for v in nums[2:]:
        chunk = [v & 0x7F]
        v >>= 7
        while v:
            chunk.append(0x80 | (v & 0x7F))
            v >>= 7
        body += bytes(reversed(chunk))
    return _tlv(0x06, body)


def _pem(label, der):
    text = base64.encodebytes(der).decode().replace("\n", "")
    lines = [text[i:i + 64] for i in range(0, len(text), 64)]
    return f"-----BEGIN {label}-----\n" + "\n".join(lines) + f"\n-----END {label}-----\n"


def self_signed(name="MedicalRadar hub", bits=2048):
    """(certificate PEM, private key PEM, certificate DER) of a new self-signed certificate."""
    n, e, d, p, q = new_key(bits)
    sha256_rsa = _seq(_oid("1.2.840.113549.1.1.11"), b"\x05\x00")
    subject = _seq(_tlv(0x31, _seq(_oid("2.5.4.3"), _tlv(0x0C, name.encode()))))
    now = datetime.now(timezone.utc)
    validity = _seq(_tlv(0x17, now.strftime("%y%m%d%H%M%SZ").encode()),
                    _tlv(0x18, b"20491231235959Z"))
    spki = _seq(_seq(_oid("1.2.840.113549.1.1.1"), b"\x05\x00"), _tlv(0x03, b"\x00" + _seq(_int(n), _int(e))))
    tbs = _seq(_tlv(0xA0, _int(2)), _int(secrets.randbits(63) + 1), sha256_rsa, subject, validity, subject, spki)
    cert = _seq(tbs, sha256_rsa, _tlv(0x03, b"\x00" + sign(n, d, tbs)))
    key = _seq(_int(0), _int(n), _int(e), _int(d), _int(p), _int(q),
               _int(d % (p - 1)), _int(d % (q - 1)), _int(pow(q, -1, p)))
    return _pem("CERTIFICATE", cert), _pem("RSA PRIVATE KEY", key), cert


def fingerprint(cert_der):
    return hashlib.sha256(cert_der).hexdigest()


def cert_der(pem_text):
    body = "".join(line for line in pem_text.splitlines() if line and not line.startswith("-----"))
    return base64.b64decode(body)


def api_identity(folder):
    """Certificate, key and access token of the dashboard API in [folder], made on first use.

    Answers (cert path, key path, token, fingerprint). The access code that dashboards on other
    PCs need is "<token>.<fingerprint>"; it is written to <folder>/dashboard-access-code.txt.
    """
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    cert_path, key_path, token_path = folder / "api-cert.pem", folder / "api-key.pem", folder / "api-token.txt"
    if not (cert_path.is_file() and key_path.is_file()):
        cert_pem, key_pem, _ = self_signed()
        key_path.write_text(key_pem, encoding="ascii")
        cert_path.write_text(cert_pem, encoding="ascii")
    if not token_path.is_file():
        token_path.write_text(secrets.token_urlsafe(32), encoding="ascii")
    token = token_path.read_text(encoding="ascii").strip()
    fp = fingerprint(cert_der(cert_path.read_text(encoding="ascii")))
    (folder / "dashboard-access-code.txt").write_text(
        "Dashboards on other PCs: 전체 설정 -> 대시보드 허브 URL https://<this PC's IP>:8770\n"
        "and 허브 접속 코드 (one line, keep it secret):\n\n" + f"{token}.{fp}\n", encoding="utf-8")
    return cert_path, key_path, token, fp
