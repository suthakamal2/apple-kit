"""Acceptance tests for the ES256 JWT path of apple_kit.signing (frozen: authored by the executor, not the worker).

Contract under test:
    der_to_p1363(der: bytes, size: int = 32) -> bytes       ECDSA DER -> raw r||s, each left-padded to `size`
    es256_sign(message: bytes, key_path) -> bytes           64-byte raw signature via `openssl dgst -sha256 -sign`
    make_jwt(issuer, key_id, key_path, *, now=None, ttl=1200) -> str
"""

from __future__ import annotations

import base64
import json
import shutil
import subprocess

import pytest

from apple_kit import signing

needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl binary required")


def _der(r: bytes, s: bytes) -> bytes:
    def integer(v: bytes) -> bytes:
        if v[0] & 0x80:
            v = b"\x00" + v
        return b"\x02" + bytes([len(v)]) + v

    body = integer(r) + integer(s)
    return b"\x30" + bytes([len(body)]) + body


def _p1363_to_der(sig: bytes) -> bytes:
    r, s = sig[:32].lstrip(b"\x00") or b"\x00", sig[32:].lstrip(b"\x00") or b"\x00"
    return _der(r, s)


def _b64u(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


VECTORS = [
    # (r, s, expected hex of the 64-byte result)
    (b"\x01", b"\x02", "00" * 31 + "01" + "00" * 31 + "02"),  # both very short
    (b"\x01" + b"\xab" * 30, b"\xcd" * 32, "00" + "01" + "ab" * 30 + "cd" * 32),  # short r (31 bytes)
    (b"\xef" * 32, b"\x7f" + b"\x11" * 30, "ef" * 32 + "00" + "7f" + "11" * 30),  # short s (31 bytes)
    (b"\x80" + b"\x22" * 31, b"\xff" * 32, "80" + "22" * 31 + "ff" * 32),  # high bit set: DER carries a leading 0x00
    (b"\xff" * 32, b"\x80" + b"\x00" * 31, "ff" * 32 + "80" + "00" * 31),
    (b"\x7f" + b"\x01" * 31, b"\x7f" + b"\x02" * 31, "7f" + "01" * 31 + "7f" + "02" * 31),  # full length, no pad
]


@pytest.mark.parametrize("r,s,expected", VECTORS)
def test_der_vectors(r, s, expected):
    out = signing.der_to_p1363(_der(r, s))
    assert len(out) == 64
    assert out.hex() == expected


def test_der_leading_zero_is_stripped_not_kept():
    # r has the high bit set, so DER stores 33 bytes (0x00 + 32); the result must still be 64 bytes total.
    out = signing.der_to_p1363(_der(b"\x90" * 32, b"\x91" * 32))
    assert out == b"\x90" * 32 + b"\x91" * 32


@pytest.fixture(scope="module")
def key(tmp_path_factory):
    d = tmp_path_factory.mktemp("es256")
    ec = subprocess.run(["openssl", "ecparam", "-genkey", "-name", "prime256v1", "-noout"], capture_output=True, check=True).stdout
    p8 = d / "AuthKey_TEST.p8"
    p8.write_bytes(subprocess.run(["openssl", "pkcs8", "-topk8", "-nocrypt"], input=ec, capture_output=True, check=True).stdout)
    pub = d / "pub.pem"
    pub.write_bytes(subprocess.run(["openssl", "pkey", "-in", str(p8), "-pubout"], capture_output=True, check=True).stdout)
    return p8, pub, d


def _verify(pub, d, message: bytes, sig64: bytes) -> bool:
    (d / "m.bin").write_bytes(message)
    (d / "s.der").write_bytes(_p1363_to_der(sig64))
    r = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(pub), "-signature", str(d / "s.der"), str(d / "m.bin")], capture_output=True)
    return r.returncode == 0


@needs_openssl
def test_sign_then_verify_round_trip_many(key):
    p8, pub, d = key
    short = 0
    for i in range(160):  # enough signatures that short r or s values (leading zero byte) occur
        msg = f"message-{i}".encode()
        sig = signing.es256_sign(msg, p8)
        assert len(sig) == 64
        if sig[0] == 0 or sig[32] == 0:
            short += 1
        assert _verify(pub, d, msg, sig), f"signature {i} did not verify"
    assert not _verify(pub, d, b"tampered", sig)


@needs_openssl
def test_make_jwt_structure_and_signature(key):
    p8, pub, d = key
    token = signing.make_jwt("11111111-2222-3333-4444-555555555555", "KEYID12345", p8, now=1_700_000_000)
    h, p, s = token.split(".")
    assert "=" not in token
    assert json.loads(_b64u(h)) == {"alg": "ES256", "kid": "KEYID12345", "typ": "JWT"}
    assert json.loads(_b64u(p)) == {
        "iss": "11111111-2222-3333-4444-555555555555",
        "iat": 1_700_000_000,
        "exp": 1_700_001_200,
        "aud": "appstoreconnect-v1",
    }
    sig = _b64u(s)
    assert len(sig) == 64
    assert _verify(pub, d, f"{h}.{p}".encode(), sig)


@needs_openssl
def test_make_jwt_custom_ttl(key):
    p8, _, _ = key
    token = signing.make_jwt("iss", "K", p8, now=100, ttl=60)
    assert json.loads(_b64u(token.split(".")[1]))["exp"] == 160


@needs_openssl
def test_missing_key_raises(tmp_path):
    with pytest.raises(Exception):
        signing.es256_sign(b"x", tmp_path / "nope.p8")
