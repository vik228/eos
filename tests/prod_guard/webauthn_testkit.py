"""Test-only WebAuthn authenticator: a P-256 keypair that signs like a passkey.

Never used by the guard itself. Signing uses a random nonce from `secrets`; the
key exists only for the test run.
"""
import hashlib
import json
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "configs" / "agents" / "prod-guard"))

from guard_webauthn import ES256, G, N, Passkey, b64url_encode, point_mul  # noqa: E402

RP_ID = "approve.example.test"
ORIGIN = "https://approve.example.test"


def der_int(value: int) -> bytes:
    body = value.to_bytes((value.bit_length() + 8) // 8, "big")
    return b"\x02" + bytes([len(body)]) + body


def sign(d: int, message: bytes) -> bytes:
    e = int.from_bytes(hashlib.sha256(message).digest(), "big")
    while True:
        k = secrets.randbelow(N - 1) + 1
        r = point_mul(k, G)[0] % N
        s = pow(k, -1, N) * (e + r * d) % N
        if r and s:
            body = der_int(r) + der_int(s)
            return b"\x30" + bytes([len(body)]) + body


def cbor(value) -> bytes:
    def head(major: int, n: int) -> bytes:
        if n < 24:
            return bytes([major << 5 | n])
        for info, size in ((24, 1), (25, 2), (26, 4), (27, 8)):
            if n < 1 << (8 * size):
                return bytes([major << 5 | info]) + n.to_bytes(size, "big")
        raise ValueError(n)
    if value is None:
        return b"\xf6"
    if isinstance(value, bool):
        return bytes([0xF5 if value else 0xF4])
    if isinstance(value, int):
        return head(0, value) if value >= 0 else head(1, -1 - value)
    if isinstance(value, bytes):
        return head(2, len(value)) + value
    if isinstance(value, str):
        raw = value.encode("utf-8")
        return head(3, len(raw)) + raw
    if isinstance(value, list):
        return head(4, len(value)) + b"".join(cbor(v) for v in value)
    if isinstance(value, dict):
        return head(5, len(value)) + b"".join(cbor(k) + cbor(v) for k, v in value.items())
    raise TypeError(type(value))


class TestAuthenticator:
    def __init__(self, rp_id: str = RP_ID, origin: str = ORIGIN):
        self.d = secrets.randbelow(N - 1) + 1
        self.x, self.y = point_mul(self.d, G)
        self.credential_id = secrets.token_bytes(16)
        self.rp_id, self.origin = rp_id, origin
        self.count = 0

    @property
    def passkey(self) -> Passkey:
        return Passkey(self.credential_id, self.x, self.y, self.rp_id, self.origin)

    def record(self) -> dict:
        return self.passkey.to_record(0)

    def client_data(self, kind: str, challenge: bytes, origin: str = None) -> bytes:
        return json.dumps({"type": kind, "challenge": b64url_encode(challenge),
                           "origin": origin or self.origin, "crossOrigin": False}).encode()

    def assertion(self, challenge: bytes, origin: str = None, rp_id: str = None, flags: int = 0x05,
                  count: int = None, credential_id: bytes = None, kind: str = "webauthn.get") -> dict:
        count = self.count if count is None else count
        auth = hashlib.sha256((rp_id or self.rp_id).encode()).digest() + bytes([flags]) + count.to_bytes(4, "big")
        client = self.client_data(kind, challenge, origin)
        signature = sign(self.d, auth + hashlib.sha256(client).digest())
        return {"credential_id": b64url_encode(credential_id or self.credential_id),
                "client_data_json": b64url_encode(client), "authenticator_data": b64url_encode(auth),
                "signature": b64url_encode(signature)}

    def registration(self, challenge: bytes, origin: str = None, flags: int = 0x45) -> dict:
        cose = {1: 2, 3: ES256, -1: 1, -2: self.x.to_bytes(32, "big"), -3: self.y.to_bytes(32, "big")}
        auth = (hashlib.sha256(self.rp_id.encode()).digest() + bytes([flags]) + (0).to_bytes(4, "big")
                + bytes(16) + len(self.credential_id).to_bytes(2, "big") + self.credential_id + cbor(cose))
        attestation = cbor({"fmt": "none", "attStmt": {}, "authData": auth})
        return {"credential_id": b64url_encode(self.credential_id),
                "client_data_json": b64url_encode(self.client_data("webauthn.create", challenge, origin)),
                "attestation_object": b64url_encode(attestation)}
