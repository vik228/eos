"""WebAuthn verification: P-256 against OpenSSL, assertions, registration, CBOR."""
import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from webauthn_testkit import ORIGIN, RP_ID, TestAuthenticator, cbor

from guard_webauthn import (WebAuthnError, b64url_decode, b64url_encode, cbor_decode, parse_der_signature,
                            parse_passkey, verify_assertion, verify_es256, verify_registration)

CHALLENGE = hashlib.sha256(b"challenge").digest()


class P256(unittest.TestCase):
    @unittest.skipUnless(shutil.which("openssl"), "openssl not available")
    def test_matches_openssl(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", d / "k.pem"],
                           check=True, capture_output=True)
            subprocess.run(["openssl", "ec", "-in", d / "k.pem", "-pubout", "-outform", "DER", "-out", d / "p.der"],
                           check=True, capture_output=True)
            (d / "m").write_bytes(b"eos prod guard")
            subprocess.run(["openssl", "dgst", "-sha256", "-sign", d / "k.pem", "-out", d / "s.der", d / "m"],
                           check=True, capture_output=True)
            point = (d / "p.der").read_bytes()[-64:]
            x, y = int.from_bytes(point[:32], "big"), int.from_bytes(point[32:], "big")
            sig = (d / "s.der").read_bytes()
        self.assertTrue(verify_es256(x, y, b"eos prod guard", sig))
        self.assertFalse(verify_es256(x, y, b"eos prod guarD", sig))
        self.assertFalse(verify_es256(x, y + 1, b"eos prod guard", sig))  # off the curve

    def test_strict_der(self):
        self.assertEqual(parse_der_signature(b"\x30\x07\x02\x02\x00\x81\x02\x01\x01"), (0x81, 1))
        for bad in (b"\x30\x07\x02\x02\x00\x01\x02\x01\x01",  # non-minimal integer
                    b"", b"\x31\x06\x02\x01\x01\x02\x01\x01", b"\x30\x06\x02\x01\x81\x02\x01\x01",
                    b"\x30\x07\x02\x01\x01\x02\x01\x01\x00"):
            with self.subTest(bad=bad), self.assertRaises(WebAuthnError):
                parse_der_signature(bad)

    def test_base64url_is_strict(self):
        self.assertEqual(b64url_decode(b64url_encode(b"\xff\xfe")), b"\xff\xfe")
        for bad in ("a+b/", "a b", 3, None):
            with self.subTest(bad=bad), self.assertRaises(WebAuthnError):
                b64url_decode(bad)


class Assertions(unittest.TestCase):
    def setUp(self):
        self.key = TestAuthenticator()

    def verify(self, assertion, stored=0, passkey=None):
        return verify_assertion(passkey or self.key.passkey, assertion, CHALLENGE, stored)

    def test_valid_assertion(self):
        self.assertEqual(self.verify(self.key.assertion(CHALLENGE)), 0)
        self.assertEqual(self.verify(self.key.assertion(CHALLENGE, count=7), stored=6), 7)

    def test_rejections(self):
        other = TestAuthenticator()
        good = self.key.assertion(CHALLENGE)
        sig = bytearray(b64url_decode(good["signature"]))
        sig[-1] ^= 1
        auth = bytearray(b64url_decode(good["authenticator_data"]))
        auth[33 + 3] ^= 1
        cases = {
            "tampered signature": dict(good, signature=b64url_encode(bytes(sig))),
            "tampered auth data": dict(good, authenticator_data=b64url_encode(bytes(auth))),
            "wrong challenge": self.key.assertion(hashlib.sha256(b"other").digest()),
            "wrong origin": self.key.assertion(CHALLENGE, origin="https://evil.example.test"),
            "wrong rp id": self.key.assertion(CHALLENGE, rp_id="evil.example.test"),
            "no user verification": self.key.assertion(CHALLENGE, flags=0x01),
            "no user presence": self.key.assertion(CHALLENGE, flags=0x04),
            "create type": self.key.assertion(CHALLENGE, kind="webauthn.create"),
            "unknown credential": self.key.assertion(CHALLENGE, credential_id=b"x" * 16),
            "other key, our credential id": other.assertion(CHALLENGE, credential_id=self.key.credential_id),
            "garbage": {"credential_id": "!!"},
        }
        for label, assertion in cases.items():
            with self.subTest(label=label), self.assertRaises(WebAuthnError):
                self.verify(assertion)

    def test_sign_count_must_increase_once_used(self):
        with self.assertRaises(WebAuthnError):
            self.verify(self.key.assertion(CHALLENGE, count=5), stored=5)
        with self.assertRaises(WebAuthnError):
            self.verify(self.key.assertion(CHALLENGE, count=0), stored=3)


class Registration(unittest.TestCase):
    def test_registration_round_trip(self):
        key = TestAuthenticator()
        response = key.registration(CHALLENGE)
        passkey = verify_registration(b64url_decode(response["client_data_json"]),
                                      b64url_decode(response["attestation_object"]), CHALLENGE, RP_ID, ORIGIN)
        self.assertEqual((passkey.x, passkey.y, passkey.credential_id), (key.x, key.y, key.credential_id))
        record = json.loads(json.dumps(passkey.to_record(1)))
        self.assertEqual(parse_passkey(record), passkey)
        self.assertEqual(verify_assertion(parse_passkey(record), key.assertion(CHALLENGE), CHALLENGE, 0), 0)

    def test_registration_rejections(self):
        key = TestAuthenticator()
        for label, response, challenge in (
            ("wrong challenge", key.registration(CHALLENGE), b"x" * 32),
            ("wrong origin", key.registration(CHALLENGE, origin="https://evil.example.test"), CHALLENGE),
            ("no user verification", key.registration(CHALLENGE, flags=0x41), CHALLENGE),
            ("no attested credential", key.registration(CHALLENGE, flags=0x05), CHALLENGE),
        ):
            with self.subTest(label=label), self.assertRaises(WebAuthnError):
                verify_registration(b64url_decode(response["client_data_json"]),
                                    b64url_decode(response["attestation_object"]), challenge, RP_ID, ORIGIN)

    def test_passkey_record_validation(self):
        record = TestAuthenticator().record()
        for bad in (dict(record, alg=-8), dict(record, x=record["y"]), dict(record, version=2), "x"):
            with self.subTest(bad=str(bad)[:40]), self.assertRaises(WebAuthnError):
                parse_passkey(bad)


class Cbor(unittest.TestCase):
    def test_round_trip_and_limits(self):
        value = {1: 2, -1: b"\x00\x01", "a": [True, False, None, "x", 70000]}
        self.assertEqual(cbor_decode(cbor(value)), (value, len(cbor(value))))
        for bad in (b"\x5f", b"\x42\x00", b"\xc0\x00", b"\xa1\x01"):
            with self.subTest(bad=bad), self.assertRaises(WebAuthnError):
                cbor_decode(bad)


if __name__ == "__main__":
    unittest.main()
