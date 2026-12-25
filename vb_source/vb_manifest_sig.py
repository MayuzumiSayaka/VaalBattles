"""ECDSA P-256 (SHA-256, RFC 6979) manifest signing and verification using Python stdlib only."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from pathlib import Path
import re
import secrets

MANIFEST_SIG_ALG = "ecdsa-p256-sha256"

# Shared release manifest signing public key (X.509 SPKI DER, NIST P-256, base64).
# Private key is stored strictly outside the repository (~/.vaalauras-signing/manifest-p256.key).
MANIFEST_PUBLIC_KEY_SPKI_B64 = (
    "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAETQU2OBSWO6bJBfVggg1XwJ4A2wsJ"
    "BFYarLAr3h7pfNrwWWNwwZLSr3kZIJFicfDB1TkxKveHMtUY5KHklV/GNQ=="
)

DEFAULT_SIGNING_KEY_PATH = Path.home() / ".vaalauras-signing" / "manifest-p256.key"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_A = _P - 3
_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_GX = 0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296
_GY = 0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5
_G = (_GX, _GY)
_P256_SPKI_PREFIX = bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d030107034200")


def is_valid_sha256(value: str | None) -> bool:
    if not isinstance(value, str):
        return False
    return bool(_SHA256_RE.match(value.strip().lower()))


def _is_on_curve(point: tuple[int, int] | None) -> bool:
    if point is None:
        return False
    x, y = point
    return 0 <= x < _P and 0 <= y < _P and (y * y - (x * x * x + _A * x + _B)) % _P == 0


def _point_add(p1: tuple[int, int] | None, p2: tuple[int, int] | None) -> tuple[int, int] | None:
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2:
        if (y1 + y2) % _P == 0:
            return None
        lam = ((3 * x1 * x1 + _A) * pow(2 * y1, -1, _P)) % _P
    else:
        lam = ((y2 - y1) * pow(x2 - x1, -1, _P)) % _P
    x3 = (lam * lam - x1 - x2) % _P
    y3 = (lam * (x1 - x3) - y1) % _P
    return (x3, y3)


def _scalar_mul(k: int, point: tuple[int, int]) -> tuple[int, int] | None:
    if k % _N == 0 or point is None:
        return None
    result: tuple[int, int] | None = None
    addend: tuple[int, int] | None = point
    n = k % _N
    while n:
        if n & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        n >>= 1
    return result


def encode_public_key_spki_b64(point: tuple[int, int]) -> str:
    if not _is_on_curve(point):
        raise ValueError("Public key point is not on NIST P-256.")
    x, y = point
    der = _P256_SPKI_PREFIX + b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big")
    return base64.b64encode(der).decode("ascii")


def decode_public_key_spki_b64(spki_b64: str) -> tuple[int, int]:
    if not isinstance(spki_b64, str) or not spki_b64.strip():
        raise ValueError("Missing manifest signing public key.")
    der = base64.b64decode(spki_b64.strip(), validate=True)
    if len(der) != 91 or not der.startswith(_P256_SPKI_PREFIX) or der[26] != 0x04:
        raise ValueError("Public key is not an uncompressed NIST P-256 SPKI DER key.")
    point = (int.from_bytes(der[27:59], "big"), int.from_bytes(der[59:91], "big"))
    if not _is_on_curve(point):
        raise ValueError("Decoded public key point is not on NIST P-256.")
    return point


def canonical_manifest_payload(manifest: dict) -> bytes:
    """Produce the exact cross-language canonical UTF-8 payload signed in VaalBattles manifests."""
    if not isinstance(manifest, dict):
        raise ValueError("Update manifest must be a JSON object.")

    def _entry(key: str) -> str:
        val = manifest.get(key)
        if not isinstance(val, dict):
            return ""
        fname = str(val.get("file") or "").strip()
        size = int(val.get("size") or 0)
        sha = str(val.get("sha256") or "").strip().lower()
        return f"{fname}|{size}|{sha}"

    lines = [
        "vaalbattles-manifest-v1",
        f"version={str(manifest.get('version') or '').strip()}",
        f"deps_fingerprint={str(manifest.get('deps_fingerprint') or '').strip()}",
        f"python_abi={str(manifest.get('python_abi') or '').strip()}",
        f"assets_pak={_entry('assets_pak')}",
        f"code_win_x64={_entry('code_win_x64')}",
        f"code_linux_x64={_entry('code_linux_x64')}",
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _rfc6979_k(private_scalar: int, h1: bytes) -> int:
    x_octets = private_scalar.to_bytes(32, "big")
    z = int.from_bytes(h1, "big") % _N
    h_octets = z.to_bytes(32, "big")
    v = b"\x01" * 32
    k = b"\x00" * 32
    k = hmac.new(k, v + b"\x00" + x_octets + h_octets, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    k = hmac.new(k, v + b"\x01" + x_octets + h_octets, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    while True:
        v = hmac.new(k, v, hashlib.sha256).digest()
        cand = int.from_bytes(v, "big")
        if 1 <= cand < _N:
            return cand
        k = hmac.new(k, v + b"\x00", hashlib.sha256).digest()
        v = hmac.new(k, v, hashlib.sha256).digest()


def sign_bytes_p256(payload: bytes, private_scalar: int) -> str:
    if not (1 <= private_scalar < _N):
        raise ValueError("Invalid P-256 private scalar.")
    h1 = hashlib.sha256(payload).digest()
    z = int.from_bytes(h1, "big")
    k = _rfc6979_k(private_scalar, h1)
    r_point = _scalar_mul(k, _G)
    if r_point is None:
        raise RuntimeError("Degenerate ECDSA nonce.")
    r = r_point[0] % _N
    if r == 0:
        raise RuntimeError("Degenerate ECDSA r == 0.")
    s = (pow(k, -1, _N) * (z + r * private_scalar)) % _N
    if s == 0:
        raise RuntimeError("Degenerate ECDSA s == 0.")
    if s > _N // 2:
        s = _N - s
    sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return base64.b64encode(sig).decode("ascii")


def verify_bytes_p256(
    payload: bytes,
    signature_b64: str,
    public_key_spki_b64: str | None = None,
) -> bool:
    try:
        pub = decode_public_key_spki_b64(public_key_spki_b64 or MANIFEST_PUBLIC_KEY_SPKI_B64)
        sig = base64.b64decode(signature_b64.strip(), validate=True)
    except Exception:
        return False
    if len(sig) != 64:
        return False
    r = int.from_bytes(sig[:32], "big")
    s = int.from_bytes(sig[32:], "big")
    if not (1 <= r < _N and 1 <= s < _N):
        return False
    z = int.from_bytes(hashlib.sha256(payload).digest(), "big")
    w = pow(s, -1, _N)
    u1 = (z * w) % _N
    u2 = (r * w) % _N
    pt = _point_add(_scalar_mul(u1, _G), _scalar_mul(u2, pub))
    return pt is not None and (pt[0] % _N) == r


def parse_private_key_scalar(raw: str) -> int:
    text = raw.strip()
    if text.lower().startswith("0x"):
        text = text[2:]
    if len(text) == 64 and all(c in "0123456789abcdefABCDEF" for c in text):
        d = int(text, 16)
    else:
        raw_bytes = base64.b64decode(text, validate=True)
        d = int.from_bytes(raw_bytes, "big")
    if not (1 <= d < _N):
        raise ValueError("Private signing key scalar out of range for NIST P-256.")
    return d


def load_signing_key() -> int:
    env_key = os.environ.get("VAALAURAS_SIGNING_KEY", "").strip()
    if env_key:
        return parse_private_key_scalar(env_key)
    env_path = os.environ.get("VAALAURAS_SIGNING_KEY_PATH", "").strip()
    key_path = Path(env_path) if env_path else DEFAULT_SIGNING_KEY_PATH
    if not key_path.is_file():
        raise FileNotFoundError(
            f"Manifest signing key not found at {key_path}. "
            "Set VAALAURAS_SIGNING_KEY / VAALAURAS_SIGNING_KEY_PATH or place key at ~/.vaalauras-signing/manifest-p256.key."
        )
    return parse_private_key_scalar(key_path.read_text(encoding="utf-8"))


def sign_manifest(manifest: dict, private_scalar: int) -> dict:
    pub = _scalar_mul(private_scalar, _G)
    if pub is None:
        raise RuntimeError("Invalid signing key.")
    expected_pub = encode_public_key_spki_b64(pub)
    if expected_pub != MANIFEST_PUBLIC_KEY_SPKI_B64:
        raise ValueError("Signing private key does not match embedded MANIFEST_PUBLIC_KEY_SPKI_B64.")
    out = dict(manifest)
    out["signature_alg"] = MANIFEST_SIG_ALG
    out["signature"] = sign_bytes_p256(canonical_manifest_payload(out), private_scalar)
    return out


def verify_manifest_signature(
    manifest: dict,
    *,
    expected_version: str | None = None,
    public_key_spki_b64: str | None = None,
) -> bool:
    if not isinstance(manifest, dict):
        return False
    if str(manifest.get("signature_alg") or "").strip() != MANIFEST_SIG_ALG:
        return False
    sig = str(manifest.get("signature") or "").strip()
    if not sig:
        return False
    if expected_version:
        got = str(manifest.get("version") or "").strip().lstrip("vV")
        exp = expected_version.strip().lstrip("vV")
        if not got or got != exp:
            return False
    return verify_bytes_p256(canonical_manifest_payload(manifest), sig, public_key_spki_b64)
