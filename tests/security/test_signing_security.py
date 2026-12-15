"""Security regressions for ``apple_kit.signing``.

Covers the key-file write, profile filenames, pagination/redirect handling, JWT lifetime and
error messages built from remote response bodies.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import stat
import urllib.error
import uuid

import pytest

from apple_kit import signing

UUID_A = str(uuid.UUID("11111111-2222-3333-4444-555555555555"))


@pytest.fixture
def keydirs(tmp_path, monkeypatch):
    primary = tmp_path / "profiles"
    legacy = tmp_path / "legacy"
    keys = tmp_path / "keys"
    monkeypatch.setattr(signing, "PROFILES_DIR", primary)
    monkeypatch.setattr(signing, "LEGACY_PROFILES_DIR", legacy)
    monkeypatch.setattr(signing, "PRIVATE_KEYS_DIR", keys)
    return {"primary": primary, "legacy": legacy, "keys": keys}


@pytest.fixture
def setup_seams(monkeypatch):
    """Stub the Keychain and the auth smoke-test request."""
    stored: dict = {}
    monkeypatch.setattr(signing, "_store_keychain", lambda account, value: stored.update({account: value}))
    monkeypatch.setattr(signing, "_request", lambda method, path, body=None: {"data": []})
    return stored


def _setup_args(p8_path, key_id="ABC123DEF4", issuer_id="issuer-uuid"):
    return argparse.Namespace(p8_path=str(p8_path), issuer_id=issuer_id, key_id=key_id)


# -- 3. setup: key id validation and a never-world-readable key file ----------

@pytest.mark.parametrize("key_id", [
    "abc123def4",       # lower case
    "ABC123",           # too short
    "ABC123DEF4567",    # too long
    "../../etc/passwd", # path traversal
    "ABC 123 DEF",      # spaces
    "-ABC123DEF4",      # option-shaped
    "ABC123DEF4\n",     # trailing newline
])
def test_setup_rejects_a_bad_key_id_before_writing(keydirs, setup_seams, tmp_path, key_id):
    p8 = tmp_path / "source.p8"
    p8.write_text("PEM")
    with pytest.raises(SystemExit) as exc:
        signing.cmd_setup(_setup_args(p8, key_id=key_id))
    assert "invalid key id" in str(exc.value)
    assert not keydirs["keys"].exists()  # nothing was created
    assert setup_seams == {}


def test_setup_writes_the_key_0600(keydirs, setup_seams, tmp_path):
    p8 = tmp_path / "source.p8"
    p8.write_bytes(b"P8-BYTES")
    signing.cmd_setup(_setup_args(p8))
    dest = keydirs["keys"] / "AuthKey_ABC123DEF4.p8"
    assert dest.read_bytes() == b"P8-BYTES"
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600


def test_setup_tightens_a_preexisting_world_readable_key(keydirs, setup_seams, tmp_path):
    """A stale 0644 file from an older setup is rewritten and chmodded to 0600."""
    keydirs["keys"].mkdir(parents=True)
    dest = keydirs["keys"] / "AuthKey_ABC123DEF4.p8"
    dest.write_bytes(b"OLD")
    dest.chmod(0o644)
    p8 = tmp_path / "source.p8"
    p8.write_bytes(b"NEW")
    signing.cmd_setup(_setup_args(p8))
    assert dest.read_bytes() == b"NEW"
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600


def test_setup_fchmods_the_fd_before_any_key_byte_is_written(keydirs, setup_seams, tmp_path, monkeypatch):
    """os.fchmod lands between the os.open and the first write, so a pre-existing
    looser-mode file is tightened before the key material reaches it."""
    keydirs["keys"].mkdir(parents=True)
    dest = keydirs["keys"] / "AuthKey_ABC123DEF4.p8"
    dest.write_bytes(b"OLD")
    dest.chmod(0o644)
    order: list[str] = []
    real_fchmod, real_fdopen = os.fchmod, os.fdopen

    def fake_fchmod(fd, mode):
        order.append("fchmod")
        return real_fchmod(fd, mode)

    def fake_fdopen(fd, *a, **k):
        f = real_fdopen(fd, *a, **k)
        raw = f.write

        def write(data):
            order.append("write")
            return raw(data)

        f.write = write
        return f

    monkeypatch.setattr(signing.os, "fchmod", fake_fchmod)
    monkeypatch.setattr(signing.os, "fdopen", fake_fdopen)
    p8 = tmp_path / "source.p8"
    p8.write_bytes(b"NEW")
    signing.cmd_setup(_setup_args(p8))
    assert order == ["fchmod", "write"]
    assert dest.read_bytes() == b"NEW"
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600


def test_setup_refuses_to_follow_a_symlink_at_the_destination(keydirs, setup_seams, tmp_path):
    """O_NOFOLLOW: a planted symlink at the key path is not written through."""
    keys = keydirs["keys"]
    keys.mkdir(parents=True)
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"untouched")
    (keys / "AuthKey_ABC123DEF4.p8").symlink_to(victim)
    p8 = tmp_path / "source.p8"
    p8.write_bytes(b"P8")
    with pytest.raises(OSError):
        signing.cmd_setup(_setup_args(p8))
    assert victim.read_bytes() == b"untouched"


# -- 4. profile download: canonical uuid filename, nothing written on garbage ----

@pytest.fixture
def download(monkeypatch):
    def install(uuid_value, blob=b"blob"):
        payload = {"data": {"attributes": {
            "profileContent": base64.b64encode(blob).decode(),
            "uuid": uuid_value,
        }}}
        monkeypatch.setattr(signing, "_request", lambda method, path, body=None: payload)
    return install


def test_download_uses_the_canonical_uppercase_uuid(keydirs, download):
    download(UUID_A.lower())
    path, name = signing._download_profile_with_uuid("P1")
    assert name == UUID_A
    assert path == keydirs["primary"] / f"{UUID_A}.mobileprovision"
    assert (keydirs["legacy"] / f"{UUID_A}.mobileprovision").exists()


@pytest.mark.parametrize("bad", [
    "../../../../tmp/evil",
    "not-a-uuid",
    "/absolute/path",
    "11111111-2222-3333-4444",
])
def test_download_refuses_an_unparseable_uuid_before_any_write(keydirs, download, bad):
    download(bad)
    with pytest.raises(SystemExit) as exc:
        signing._download_profile_with_uuid("P1")
    assert "malformed uuid" in str(exc.value)
    assert not keydirs["primary"].exists()
    assert not keydirs["legacy"].exists()


# -- 5a. pagination stays on the ASC origin ------------------------------------

def _pages(monkeypatch, bodies):
    seq = list(bodies)

    def fake_request(method, path, body=None):
        return seq.pop(0)

    monkeypatch.setattr(signing, "_request", fake_request)


@pytest.mark.parametrize("next_link", [
    "https://attacker.example/v1/bundleIds?page=2",
    "https://api.appstoreconnect.apple.com.attacker.example/v1/x?page=2",
    "http://api.appstoreconnect.apple.com/v1/x?page=2",
    "/v1/x?page=2",
])
def test_pagination_refuses_an_off_origin_next_link(monkeypatch, next_link):
    _pages(monkeypatch, [{"data": [{"id": "1"}], "links": {"next": next_link}}])
    with pytest.raises(SystemExit) as exc:
        signing._all_pages("/bundleIds?limit=200")
    assert str(exc.value) == "refusing off-origin pagination link"


def test_pagination_follows_a_same_origin_next_link(monkeypatch):
    _pages(monkeypatch, [
        {"data": [{"id": "1"}], "links": {"next": signing.ASC_BASE + "/b?limit=200&page=2"}},
        {"data": [{"id": "2"}]},
    ])
    assert signing._all_pages("/b?limit=200") == [{"id": "1"}, {"id": "2"}]


# -- 5b. the bearer token is never forwarded across a redirect ----------------

class _Capture:
    def __init__(self):
        self.requests = []

    def __call__(self, req):
        self.requests.append(req)
        raise urllib.error.URLError("stop here")


@pytest.fixture
def capture(monkeypatch):
    cap = _Capture()
    monkeypatch.setattr(signing, "_jwt_token", lambda: "tok")
    monkeypatch.setattr(signing.urllib.request, "urlopen", cap)
    return cap


def _assert_unredirected_bearer(req):
    assert "Authorization" not in req.headers
    assert req.unredirected_hdrs.get("Authorization") == "Bearer tok"


def test_request_attaches_the_bearer_unredirected(capture):
    with pytest.raises(urllib.error.URLError):
        signing._request("GET", "/devices")
    _assert_unredirected_bearer(capture.requests[0])


def test_device_register_attaches_the_bearer_unredirected(capture):
    with pytest.raises(urllib.error.URLError):
        signing.cmd_device_register(argparse.Namespace(udid="U", name=None, json=False))
    _assert_unredirected_bearer(capture.requests[0])


def test_request_refuses_an_off_origin_url_before_minting_or_sending(monkeypatch):
    """A non-ASC url must never reach token minting or urlopen."""
    def forbidden(*_a, **_k):
        raise AssertionError("credentials must never be minted or sent off the ASC origin")

    monkeypatch.setattr(signing, "_jwt_token", forbidden)
    monkeypatch.setattr(signing.urllib.request, "urlopen", forbidden)
    with pytest.raises(SystemExit) as exc:
        signing._request("GET", "https://evil.example.com/x")
    assert str(exc.value) == "refusing to send credentials off the App Store Connect origin"


# -- 6. JWT lifetime is bounded ------------------------------------------------

@pytest.mark.parametrize("ttl", [0, -1, 1201, 10_000])
def test_make_jwt_rejects_a_ttl_outside_the_window(monkeypatch, ttl):
    def boom(*_a, **_k):
        raise AssertionError("signing must not run for a rejected ttl")

    monkeypatch.setattr(signing, "es256_sign", boom)
    with pytest.raises(ValueError):
        signing.make_jwt("iss", "KEYID", "key.p8", now=1_700_000_000, ttl=ttl)


@pytest.mark.parametrize("ttl", [1, 1200])
def test_make_jwt_accepts_the_window_edges(monkeypatch, ttl):
    monkeypatch.setattr(signing, "es256_sign", lambda message, key_path: b"\x00" * 64)
    assert signing.make_jwt("iss", "KEYID", "key.p8", now=1_700_000_000, ttl=ttl)


# -- 7. error messages keep status + ASC fields, never a raw body -------------

def _http_error(code, body):
    return urllib.error.HTTPError("https://asc.example/x", code, "err", {}, io.BytesIO(body))


@pytest.fixture(autouse=True)
def no_live_jwt(monkeypatch):
    """Never load real credentials or mint a real token in these tests."""
    monkeypatch.setattr(signing, "_jwt_token", lambda: "tok")


def test_error_message_keeps_code_title_and_detail(monkeypatch):
    body = json.dumps({"errors": [{
        "code": "ENTITY_ERROR.ATTRIBUTE.INVALID",
        "title": "The provided entity is invalid",
        "detail": "name is required",
    }]}).encode()
    monkeypatch.setattr(signing.urllib.request, "urlopen",
                        lambda req: (_ for _ in ()).throw(_http_error(409, body)))
    with pytest.raises(SystemExit) as exc:
        signing._request("POST", "/profiles", {"x": 1})
    msg = str(exc.value)
    assert msg.startswith("ASC API error 409 on POST /profiles:")
    assert "ENTITY_ERROR.ATTRIBUTE.INVALID" in msg
    assert "The provided entity is invalid" in msg
    assert "name is required" in msg


def test_error_message_for_a_non_json_body_is_status_and_length_only(monkeypatch):
    body = b'<html>token=hunter2</html>'
    monkeypatch.setattr(signing.urllib.request, "urlopen",
                        lambda req: (_ for _ in ()).throw(_http_error(502, body)))
    with pytest.raises(SystemExit) as exc:
        signing._request("GET", "/devices")
    msg = str(exc.value)
    assert msg == f"ASC API error 502 on GET /devices (body length {len(body)})"
    assert "hunter2" not in msg


def test_device_register_error_never_echoes_the_raw_body(monkeypatch, keydirs):
    body = b"upstream said: hunter2"
    monkeypatch.setattr(signing.urllib.request, "urlopen",
                        lambda req: (_ for _ in ()).throw(_http_error(500, body)))
    with pytest.raises(SystemExit) as exc:
        signing.cmd_device_register(argparse.Namespace(udid="U", name=None, json=False))
    msg = str(exc.value)
    assert msg.startswith(f"ASC API error 500 on POST /devices (body length {len(body)})")
    assert "hunter2" not in msg
