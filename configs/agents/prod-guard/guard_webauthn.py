"""WebAuthn (passkey) verification using only the Python standard library.

Only ES256 (ECDSA on P-256 with SHA-256, COSE algorithm -7) is supported. It is
what phone passkeys on iOS and Android use. Verification needs only the public
key, so this module holds no secret and timing side channels do not matter.

Why no dependency: the guard runs from a root-owned install with
`python3 -I`. A third-party package would live in a site-packages directory
that the agent's user may be able to write, which would reopen the tamper gap
the install closes. P-256 verification is about 60 lines of arithmetic and is
cross-checked against OpenSSL in the tests.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from typing import Optional

# P-256 domain parameters (SEC 2, FIPS 186-4).
P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
A = P - 3
B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
     0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5)

ES256 = -7
FLAG_UP, FLAG_UV, FLAG_AT, FLAG_ED = 0x01, 0x04, 0x40, 0x80
B64URL_RE = re.compile(r"^[A-Za-z0-9_-]*$")
MAX_FIELD = 16384


class WebAuthnError(ValueError):
    pass


# ---- encoding ----------------------------------------------------------------
def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def b64url_decode(text: object) -> bytes:
    if not isinstance(text, str) or len(text) > MAX_FIELD or not B64URL_RE.match(text):
        raise WebAuthnError("expected a base64url string")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as exc:
        raise WebAuthnError("invalid base64url") from exc


# ---- P-256 ECDSA -------------------------------------------------------------
def on_curve(x: int, y: int) -> bool:
    return 0 <= x < P and 0 <= y < P and (y * y - (x * x * x + A * x + B)) % P == 0


def _add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    (x1, y1), (x2, y2) = p1, p2
    if x1 == x2:
        if (y1 + y2) % P == 0:
            return None
        lam = (3 * x1 * x1 + A) * pow(2 * y1, -1, P) % P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, P) % P
    x3 = (lam * lam - x1 - x2) % P
    return x3, (lam * (x1 - x3) - y1) % P


def point_mul(k: int, point):
    result, addend = None, point
    while k:
        if k & 1:
            result = _add(result, addend)
        addend = _add(addend, addend)
        k >>= 1
    return result


def parse_der_signature(sig: bytes) -> tuple:
    """Strict DER: SEQUENCE { INTEGER r, INTEGER s }, minimal encodings only."""
    if len(sig) < 8 or len(sig) > 72 or sig[0] != 0x30 or sig[1] != len(sig) - 2:
        raise WebAuthnError("signature is not a DER sequence")

    def read_int(off: int) -> tuple:
        if off + 2 > len(sig) or sig[off] != 0x02:
            raise WebAuthnError("signature integer missing")
        length = sig[off + 1]
        body = sig[off + 2:off + 2 + length]
        if length == 0 or length > 33 or len(body) != length or body[0] & 0x80:
            raise WebAuthnError("signature integer malformed")
        if length > 1 and body[0] == 0 and not body[1] & 0x80:
            raise WebAuthnError("signature integer not minimal")
        return int.from_bytes(body, "big"), off + 2 + length

    r, off = read_int(2)
    s, off = read_int(off)
    if off != len(sig):
        raise WebAuthnError("trailing bytes after signature")
    return r, s


def verify_es256(x: int, y: int, message: bytes, der_signature: bytes) -> bool:
    if not on_curve(x, y):
        return False
    try:
        r, s = parse_der_signature(der_signature)
    except WebAuthnError:
        return False
    if not (1 <= r < N and 1 <= s < N):
        return False
    e = int.from_bytes(hashlib.sha256(message).digest(), "big")
    w = pow(s, -1, N)
    point = _add(point_mul(e * w % N, G), point_mul(r * w % N, (x, y)))
    return point is not None and point[0] % N == r


# ---- CBOR (subset used by WebAuthn) -----------------------------------------
def cbor_decode(data: bytes, offset: int = 0, depth: int = 0) -> tuple:
    """Decode one definite-length CBOR item. Returns (value, next_offset)."""
    if depth > 8:
        raise WebAuthnError("CBOR nesting too deep")

    def take(n: int) -> bytes:
        nonlocal offset
        if offset + n > len(data):
            raise WebAuthnError("CBOR truncated")
        chunk = data[offset:offset + n]
        offset += n
        return chunk

    initial = take(1)[0]
    major, info = initial >> 5, initial & 0x1F
    if info < 24:
        arg = info
    elif info in (24, 25, 26, 27):
        arg = int.from_bytes(take(1 << (info - 24)), "big")
    else:
        raise WebAuthnError("indefinite or reserved CBOR length")
    if major == 0:
        return arg, offset
    if major == 1:
        return -1 - arg, offset
    if major in (2, 3):
        if arg > MAX_FIELD:
            raise WebAuthnError("CBOR string too long")
        raw = take(arg)
        if major == 2:
            return raw, offset
        try:
            return raw.decode("utf-8"), offset
        except UnicodeDecodeError as exc:
            raise WebAuthnError("CBOR text is not UTF-8") from exc
    if major in (4, 5):
        if arg > 64:
            raise WebAuthnError("CBOR container too large")
        if major == 4:
            items = []
            for _ in range(arg):
                item, offset = cbor_decode(data, offset, depth + 1)
                items.append(item)
            return items, offset
        mapping = {}
        for _ in range(arg):
            key, offset = cbor_decode(data, offset, depth + 1)
            if isinstance(key, (list, dict)) or key in mapping:
                raise WebAuthnError("bad CBOR map key")
            mapping[key], offset = cbor_decode(data, offset, depth + 1)
        return mapping, offset
    if major == 7 and info in (20, 21, 22):
        return {20: False, 21: True, 22: None}[info], offset
    raise WebAuthnError("unsupported CBOR item")


# ---- WebAuthn structures -----------------------------------------------------
@dataclass
class AuthData:
    rp_id_hash: bytes
    flags: int
    sign_count: int
    credential_id: Optional[bytes] = None
    public_key: Optional[tuple] = None


def parse_cose_es256(key: object) -> tuple:
    if not isinstance(key, dict) or key.get(1) != 2 or key.get(3) != ES256 or key.get(-1) != 1:
        raise WebAuthnError("passkey is not an ES256 P-256 key")
    x, y = key.get(-2), key.get(-3)
    if not (isinstance(x, bytes) and isinstance(y, bytes) and len(x) == 32 and len(y) == 32):
        raise WebAuthnError("passkey coordinates malformed")
    xi, yi = int.from_bytes(x, "big"), int.from_bytes(y, "big")
    if not on_curve(xi, yi):
        raise WebAuthnError("passkey point is not on P-256")
    return xi, yi


def parse_auth_data(data: bytes) -> AuthData:
    if len(data) < 37:
        raise WebAuthnError("authenticator data too short")
    auth = AuthData(data[:32], data[32], int.from_bytes(data[33:37], "big"))
    if auth.flags & FLAG_AT:
        if len(data) < 55:
            raise WebAuthnError("attested credential data truncated")
        cred_len = int.from_bytes(data[53:55], "big")
        if 55 + cred_len > len(data):
            raise WebAuthnError("credential id truncated")
        auth.credential_id = data[55:55 + cred_len]
        key, end = cbor_decode(data, 55 + cred_len)
        auth.public_key = parse_cose_es256(key)
        if end != len(data) and not auth.flags & FLAG_ED:
            raise WebAuthnError("trailing bytes in authenticator data")
    elif len(data) != 37 and not auth.flags & FLAG_ED:
        raise WebAuthnError("trailing bytes in authenticator data")
    return auth


def check_client_data(raw: bytes, kind: str, challenge: bytes, origin: str) -> None:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WebAuthnError("client data is not JSON") from exc
    if not isinstance(data, dict) or data.get("type") != kind:
        raise WebAuthnError(f"client data type is not {kind}")
    if not hmac.compare_digest(b64url_decode(data.get("challenge")), challenge):
        raise WebAuthnError("challenge does not match this request")
    if data.get("origin") != origin:
        raise WebAuthnError(f"origin {data.get('origin')!r} is not {origin!r}")
    if data.get("crossOrigin") is True:
        raise WebAuthnError("cross-origin ceremony")


def _check_flags_and_rp(auth: AuthData, rp_id: str) -> None:
    if not hmac.compare_digest(auth.rp_id_hash, hashlib.sha256(rp_id.encode("ascii")).digest()):
        raise WebAuthnError("rpId hash does not match")
    if not auth.flags & FLAG_UP:
        raise WebAuthnError("user presence flag not set")
    if not auth.flags & FLAG_UV:
        raise WebAuthnError("user verification flag not set")


# ---- passkey record ----------------------------------------------------------
def fingerprint(x: int, y: int) -> str:
    digest = hashlib.sha256(x.to_bytes(32, "big") + y.to_bytes(32, "big")).hexdigest()[:32]
    return ":".join(digest[i:i + 4] for i in range(0, 32, 4))


@dataclass(frozen=True)
class Passkey:
    credential_id: bytes
    x: int
    y: int
    rp_id: str
    origin: str

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.x, self.y)

    def to_record(self, created_at: float) -> dict:
        return {
            "version": 1, "alg": ES256, "rp_id": self.rp_id, "origin": self.origin,
            "credential_id": b64url_encode(self.credential_id),
            "x": b64url_encode(self.x.to_bytes(32, "big")),
            "y": b64url_encode(self.y.to_bytes(32, "big")),
            "fingerprint": self.fingerprint, "created_at": round(created_at),
        }


def parse_passkey(data: object) -> Passkey:
    if not isinstance(data, dict) or data.get("version") != 1 or data.get("alg") != ES256:
        raise WebAuthnError("passkey record must be version 1 with alg -7")
    rp_id, origin = data.get("rp_id"), data.get("origin")
    if not (isinstance(rp_id, str) and rp_id and isinstance(origin, str) and origin):
        raise WebAuthnError("passkey record needs rp_id and origin")
    x, y = b64url_decode(data.get("x")), b64url_decode(data.get("y"))
    cred = b64url_decode(data.get("credential_id"))
    if len(x) != 32 or len(y) != 32 or not cred:
        raise WebAuthnError("passkey record key fields malformed")
    key = Passkey(cred, int.from_bytes(x, "big"), int.from_bytes(y, "big"), rp_id, origin)
    if not on_curve(key.x, key.y):
        raise WebAuthnError("passkey record point is not on P-256")
    return key


# ---- ceremonies --------------------------------------------------------------
def verify_registration(client_data_json: bytes, attestation_object: bytes, challenge: bytes,
                        rp_id: str, origin: str) -> Passkey:
    """Check a navigator.credentials.create() response. Attestation is not trusted
    (the page asks for "none"); trust in the key comes from the human running the
    registration in their own terminal and confirming the fingerprint at install."""
    check_client_data(client_data_json, "webauthn.create", challenge, origin)
    obj, end = cbor_decode(attestation_object)
    if end != len(attestation_object) or not isinstance(obj, dict) or not isinstance(obj.get("authData"), bytes):
        raise WebAuthnError("attestation object malformed")
    auth = parse_auth_data(obj["authData"])
    _check_flags_and_rp(auth, rp_id)
    if not auth.flags & FLAG_AT or auth.public_key is None or not auth.credential_id:
        raise WebAuthnError("no attested credential in registration")
    return Passkey(auth.credential_id, auth.public_key[0], auth.public_key[1], rp_id, origin)


def verify_assertion(passkey: Passkey, assertion: object, challenge: bytes, stored_sign_count: int) -> int:
    """Check a navigator.credentials.get() response. Returns the new sign count.

    Raises WebAuthnError on any mismatch: credential, challenge, origin, rpId,
    user presence or verification, sign count, or signature.
    """
    if not isinstance(assertion, dict):
        raise WebAuthnError("assertion must be an object")
    cred = b64url_decode(assertion.get("credential_id"))
    if not hmac.compare_digest(cred, passkey.credential_id):
        raise WebAuthnError("assertion is from a passkey that is not registered")
    client_data = b64url_decode(assertion.get("client_data_json"))
    auth_raw = b64url_decode(assertion.get("authenticator_data"))
    signature = b64url_decode(assertion.get("signature"))
    check_client_data(client_data, "webauthn.get", challenge, passkey.origin)
    auth = parse_auth_data(auth_raw)
    _check_flags_and_rp(auth, passkey.rp_id)
    # Synced passkeys often always report 0. A counter that has ever moved must keep increasing.
    if (auth.sign_count or stored_sign_count) and auth.sign_count <= stored_sign_count:
        raise WebAuthnError("sign count did not increase (replay or cloned authenticator)")
    signed = auth_raw + hashlib.sha256(client_data).digest()
    if not verify_es256(passkey.x, passkey.y, signed, signature):
        raise WebAuthnError("signature does not verify against the registered passkey")
    return auth.sign_count
