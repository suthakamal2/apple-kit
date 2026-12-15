"""Characterisation tests for apple_kit/signing.py (pure/deterministic behaviour).

Retargeted from the original ``tools/ios_signing`` suite. Only the import and the adapter seams
changed: the private credentials store is gone (``apple_kit.project.asc_*`` now supply the
Keychain/env values) and PyJWT is replaced by ``openssl`` via ``make_jwt``.
"""
import argparse
import base64
import io
import json
import sys
import urllib.error
import urllib.request
import uuid

import pytest

from apple_kit import project as project_mod
from apple_kit import signing as mod


def PU(tag):
    """Canonical uppercase profile UUID for a short test tag.

    The downloader validates the remote uuid and names the file after its canonical form,
    so tests supply a deterministic UUID instead of an arbitrary tag.
    """
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, tag)).upper()


# ---------------------------------------------------------------- fixtures

class FakeResp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def keydirs(tmp_path, monkeypatch):
    """Redirect both profile dirs and the private-keys dir into tmp_path."""
    primary = tmp_path / "profiles"
    legacy = tmp_path / "legacy"
    keys = tmp_path / "keys"
    monkeypatch.setattr(mod, "PROFILES_DIR", primary)
    monkeypatch.setattr(mod, "LEGACY_PROFILES_DIR", legacy)
    monkeypatch.setattr(mod, "PRIVATE_KEYS_DIR", keys)
    return {"primary": primary, "legacy": legacy, "keys": keys}


@pytest.fixture
def fake_urlopen(monkeypatch, tokenStubInstalled):
    calls = []

    def install(bodies, *, error=None):
        seq = list(bodies)
        errs = list(error or [])

        def fake(req):
            calls.append(req)
            if errs:
                code, body = errs.pop(0)
                raise urllib.error.HTTPError(req.full_url, code, "Err", None, io.BytesIO(body))
            return FakeResp(seq.pop(0) if seq else b"{}")

        monkeypatch.setattr(urllib.request, "urlopen", fake)

    install.calls = calls
    return install


@pytest.fixture(autouse=True)
def fixed_time(monkeypatch):
    monkeypatch.setattr(mod.time, "time", lambda: 1_700_000_000.0)


@pytest.fixture
def tokenStubInstalled(fixed_time, monkeypatch):
    monkeypatch.setattr(mod, "_jwt_token", lambda: "tok")


@pytest.fixture
def asc_creds(monkeypatch, keydirs):
    """# INTENDED-CHANGE: credentials now come from apple_kit.project (Keychain then environment).

    The original suite stubbed a private ``get_credential``; this fixture backs the project's
    ``asc_issuer`` / ``asc_key_id`` / ``asc_key_path`` seams with an in-memory dict the same way.
    """
    store: dict = {}

    def key_path(key_id):
        return keydirs["keys"] / f"AuthKey_{key_id}.p8" if key_id else None

    monkeypatch.setattr(project_mod, "asc_issuer", lambda runner=None: store.get("ASC_ISSUER_ID"))
    monkeypatch.setattr(project_mod, "asc_key_id", lambda runner=None: store.get("ASC_KEY_ID"))
    monkeypatch.setattr(project_mod, "asc_key_path", key_path)
    return store


def bundle(internal_id, identifier, **attrs):
    return {"id": internal_id, "attributes": {"identifier": identifier, **attrs}}


def prof(pid, bundle_int, ptype="IOS_APP_DEVELOPMENT", state="ACTIVE",
         exp="2027-01-01T00:00:00Z"):
    return {"id": pid,
            "attributes": {"profileType": ptype, "profileState": state,
                           "expirationDate": exp, "name": pid},
            "relationships": {"bundleId": {"data": {"id": bundle_int}}}}


def dl_response(uuid_str, blob=b"profile-blob"):
    return json.dumps({"data": {"attributes": {
        "profileContent": base64.b64encode(blob).decode(), "uuid": uuid_str}}}).encode()


# ---------------------------------------------------------------- constants

def test_capability_aliases_exact_mapping():
    """CAPABILITY_ALIASES maps UI slugs to API capability types exactly."""
    assert mod.CAPABILITY_ALIASES == {
        "HEALTHKIT": "HEALTHKIT",
        "HEALTH": "HEALTHKIT",
        "PUSH": "PUSH_NOTIFICATIONS",
        "PUSH_NOTIFICATIONS": "PUSH_NOTIFICATIONS",
        "APS": "PUSH_NOTIFICATIONS",
        "ICLOUD": "ICLOUD",
        "WALLET": "WALLET",
        "SIGN_IN_WITH_APPLE": "APPLE_ID_AUTH",
    }


def test_asc_base_constant():
    """ASC_BASE is the pinned ASC v1 endpoint URL."""
    assert mod.ASC_BASE == "https://api.appstoreconnect.apple.com/v1"


def test_default_dirs_derived_from_home():
    """Module defaults derive every directory from Path.home()."""
    home = mod.Path.home()
    assert mod.PROFILES_DIR == home / "Library/Developer/Xcode/UserData/Provisioning Profiles"
    assert mod.LEGACY_PROFILES_DIR == home / "Library/MobileDevice/Provisioning Profiles"
    assert mod.PRIVATE_KEYS_DIR == home / ".appstoreconnect/private_keys"


# ---------------------------------------------------------------- JWT / creds

# INTENDED-CHANGE: PyJWT is gone. _jwt_token now delegates to make_jwt, which puts alg into the
# header (Apple requires it); the same payload/header facts are pinned on the make_jwt seam.
def test_jwt_token_payload_headers_and_algorithm(monkeypatch, keydirs, asc_creds):
    """_jwt_token mints ES256 with iss/iat/exp(iat+1200)/aud and alg/kid/typ headers."""
    captured = {}

    def fake_make_jwt(issuer, key_id, key_path, *, now=None, ttl=1200):
        captured.update(issuer=issuer, key_id=key_id, key_path=key_path, now=now, ttl=ttl)
        return "jwt-value"

    monkeypatch.setattr(mod, "make_jwt", fake_make_jwt)
    keydirs["keys"].mkdir(parents=True)
    p8 = keydirs["keys"] / "AuthKey_KID1.p8"
    p8.write_text("PEM-DATA")
    asc_creds.update({"ASC_ISSUER_ID": "iss-uuid", "ASC_KEY_ID": "KID1"})
    assert mod._jwt_token() == "jwt-value"
    assert captured == {"issuer": "iss-uuid", "key_id": "KID1", "key_path": p8,
                        "now": 1_700_000_000, "ttl": 1200}


def test_make_jwt_payload_and_headers_through_openssl(monkeypatch):
    """make_jwt emits alg/kid/typ and iss/iat/exp(iat+1200)/aud, ES256-signed, base64url-unpadded."""
    seen = {}

    def fake_sign(message, key_path):
        seen.update(message=message, key_path=key_path)
        return b"\x01" * 64

    monkeypatch.setattr(mod, "es256_sign", fake_sign)
    token = mod.make_jwt("iss-uuid", "KID1", "P8", now=1_700_000_000)
    head, body, sig = token.split(".")
    def dec(part):
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    assert dec(head) == {"alg": "ES256", "kid": "KID1", "typ": "JWT"}
    assert dec(body) == {"iss": "iss-uuid", "iat": 1_700_000_000,
                         "exp": 1_700_001_200, "aud": "appstoreconnect-v1"}
    assert "=" not in token and "." not in sig
    assert seen["message"] == f"{head}.{body}".encode() and seen["key_path"] == "P8"


def test_creds_missing_issuer_id_exits_with_setup_hint(monkeypatch, keydirs, asc_creds):
    """_creds exits with setup instructions when the issuer id is absent."""
    with pytest.raises(SystemExit) as e:
        mod._creds()
    assert "ASC credentials missing" in str(e.value)
    # INTENDED-CHANGE: the private tool's "python tools/ios_signing.py" hint is now the CLI.
    assert "apple signing setup <p8-path> <issuer-id> <key-id>" in str(e.value)


def test_creds_missing_key_id_exits(monkeypatch, keydirs, asc_creds):
    """_creds also exits when only the issuer id is present."""
    asc_creds["ASC_ISSUER_ID"] = "iss"
    with pytest.raises(SystemExit):
        mod._creds()


def test_creds_missing_p8_file_exits_with_path(monkeypatch, keydirs, asc_creds):
    """_creds exits when AuthKey_<kid>.p8 does not exist, naming the path."""
    asc_creds.update({"ASC_ISSUER_ID": "iss", "ASC_KEY_ID": "KID1"})
    with pytest.raises(SystemExit) as e:
        mod._creds()
    assert f"Private key not found at {keydirs['keys'] / 'AuthKey_KID1.p8'}" in str(e.value)


def test_creds_returns_issuer_keyid_and_p8_path(monkeypatch, keydirs, asc_creds):
    """_creds returns (issuer, key_id, p8_path) and the path points at the key file."""
    asc_creds.update({"ASC_ISSUER_ID": "iss", "ASC_KEY_ID": "KID1"})
    keydirs["keys"].mkdir(parents=True)
    (keydirs["keys"] / "AuthKey_KID1.p8").write_text("PEM")
    issuer, key_id, p8 = mod._creds()
    assert (issuer, key_id) == ("iss", "KID1")
    assert p8.read_text() == "PEM"


# ---------------------------------------------------------------- _request

def test_request_prefixes_base_and_sets_headers_and_json_body(fake_urlopen):
    """_request prefixes ASC_BASE, sends JSON headers, an unredirected Bearer and a JSON body."""
    fake_urlopen([b'{"ok": true}'])
    assert mod._request("POST", "/devices", {"a": 1}) == {"ok": True}
    req = fake_urlopen.calls[0]
    assert (req.get_method(), req.full_url) == ("POST", mod.ASC_BASE + "/devices")
    # The bearer token is unredirected, so urllib never forwards it to a redirect target.
    assert "Authorization" not in req.headers
    assert req.unredirected_hdrs.get("Authorization") == "Bearer tok"
    assert req.headers.get("Content-type") == "application/json"
    assert req.headers.get("Accept") == "application/json"
    assert json.loads(req.data.decode()) == {"a": 1}


def test_request_get_sends_no_body(fake_urlopen):
    """A GET (body=None) transmits data=None."""
    fake_urlopen([b"{}"])
    mod._request("GET", "/profiles")
    assert fake_urlopen.calls[0].data is None


def test_request_absolute_path_used_verbatim(fake_urlopen):
    """A path not starting with '/' is treated as a full URL (pagination pages)."""
    fake_urlopen([b"{}"])
    mod._request("GET", "https://api.appstoreconnect.apple.com/v1/x?page=2")
    assert fake_urlopen.calls[0].full_url == "https://api.appstoreconnect.apple.com/v1/x?page=2"


def test_request_empty_response_returns_empty_dict(fake_urlopen):
    """An empty 200 body maps to {}."""
    fake_urlopen([b""])
    assert mod._request("GET", "/x") == {}


def test_request_http_error_keeps_status_and_asc_error_fields(fake_urlopen):
    """HTTPError with a JSON ASC body exits with the status and the code/title/detail fields."""
    body = (b'{"errors": [{"code": "ENTITY_ERROR.ATTRIBUTE.INVALID", '
            b'"title": "The provided entity is invalid", "detail": "name is required"}]}')
    fake_urlopen([], error=[(409, body)])
    with pytest.raises(SystemExit) as e:
        mod._request("POST", "/profiles", {"x": 1})
    msg = str(e.value)
    assert msg.startswith("ASC API error 409 on POST /profiles:")
    assert "ENTITY_ERROR.ATTRIBUTE.INVALID" in msg
    assert "The provided entity is invalid" in msg
    assert "name is required" in msg


def test_request_http_error_non_json_reports_status_and_length_only(fake_urlopen):
    """A non-JSON error body is never echoed: only the status and the body length."""
    fake_urlopen([], error=[(500, b"<html>secret-marker</html>")])
    with pytest.raises(SystemExit) as e:
        mod._request("GET", "/x")
    msg = str(e.value)
    assert msg == "ASC API error 500 on GET /x (body length 26)"
    assert "secret-marker" not in msg


def test_request_invalid_utf8_error_body_never_echoed(fake_urlopen):
    """Undecodable error bytes stay out of the message; the length is reported instead."""
    fake_urlopen([], error=[(503, b"\xff\xfe bad")])
    with pytest.raises(SystemExit) as e:
        mod._request("GET", "/x")
    msg = str(e.value)
    assert msg == "ASC API error 503 on GET /x (body length 6)"
    assert "\ufffd" not in msg


# ---------------------------------------------------------------- _all_pages

def test_all_pages_drains_next_links_and_strips_base(fake_urlopen):
    """_all_pages follows links.next, stripping the ASC_BASE host prefix."""
    fake_urlopen([
        json.dumps({"data": [{"id": "1"}],
                    "links": {"next": mod.ASC_BASE + "/b?limit=200&page=2"}}).encode(),
        json.dumps({"data": [{"id": "2"}, {"id": "3"}]}).encode(),
    ])
    assert mod._all_pages("/b?limit=200") == [{"id": "1"}, {"id": "2"}, {"id": "3"}]
    assert fake_urlopen.calls[1].full_url == mod.ASC_BASE + "/b?limit=200&page=2"


def test_all_pages_empty_page_yields_empty_list(fake_urlopen):
    """A page with no data and no next link returns []."""
    fake_urlopen([b'{"data": []}'])
    assert mod._all_pages("/whatever") == []


def test_all_pages_stops_without_links_key(fake_urlopen):
    """A response lacking a 'links' object terminates after one page."""
    fake_urlopen([b'{"data": [{"id": 1}]}'])
    assert mod._all_pages("/x") == [{"id": 1}]
    assert len(fake_urlopen.calls) == 1


# ---------------------------------------------------------------- _lookup_bundle

def test_lookup_bundle_matches_identifier_in_filtered_query(fake_urlopen):
    """First filtered call wins when a bundle matches the identifier filter."""
    stub = bundle("INT1", "com.x.y")
    fake_urlopen([json.dumps({"data": [stub, bundle("INT2", "other")]}).encode()])
    assert mod._lookup_bundle("com.x.y") == stub
    assert "filter[identifier]=com.x.y" in fake_urlopen.calls[0].full_url


def test_lookup_bundle_falls_back_to_unfiltered_listing(fake_urlopen):
    """A filtered miss triggers a second, unfiltered sweep."""
    fake_urlopen([
        json.dumps({"data": [bundle("A", "wrong")]}).encode(),
        json.dumps({"data": [bundle("INT9", "com.x.y")]}).encode(),
    ])
    found = mod._lookup_bundle("com.x.y")
    assert found["id"] == "INT9"
    assert len(fake_urlopen.calls) == 2


def test_lookup_bundle_returns_none_when_unregistered(fake_urlopen):
    """_lookup_bundle returns None (never exits) for an unknown bundle."""
    fake_urlopen([b'{"data": []}', b'{"data": []}'])
    assert mod._lookup_bundle("com.missing.app") is None


def test_lookup_bundle_matches_identifier_attribute_not_internal_id(fake_urlopen):
    """The filter compares attributes.identifier, never the resource id."""
    fake_urlopen([
        json.dumps({"data": [bundle("com.x.y", "OTHER")]}).encode(),
        json.dumps({"data": [bundle("Z", "com.x.y")]}).encode(),
    ])
    assert mod._lookup_bundle("com.x.y")["id"] == "Z"


def test_find_bundle_exits_when_not_registered(fake_urlopen):
    """_find_bundle exits with the not-registered notice after both sweeps miss."""
    fake_urlopen([b'{"data": []}', b'{"data": []}'])
    with pytest.raises(SystemExit) as e:
        mod._find_bundle("com.gone")
    assert "Bundle ID 'com.gone' not registered. Check developer portal." in str(e.value)


# ---------------------------------------------------------------- caps cmds

def test_caps_enable_applies_alias_uppercased(monkeypatch, capsys):
    """cmd_caps_enable uppercases input, aliases it, and doesn't need --json echo."""
    monkeypatch.setattr(mod, "_find_bundle", lambda bid: bundle("INT", "com.x"))
    seen = {}
    monkeypatch.setattr(mod, "_enable_capability",
                        lambda i, c: seen.update(i=i, c=c))
    mod.cmd_caps_enable(argparse.Namespace(bundle_id="com.x", capability="push", json=False))
    assert seen == {"i": "INT", "c": "PUSH_NOTIFICATIONS"}
    assert capsys.readouterr().out == "enabled PUSH_NOTIFICATIONS on com.x\n"


def test_caps_enable_unknown_capability_passes_through(monkeypatch, capsys):
    """An unaliased capability string is uppercased and sent verbatim."""
    monkeypatch.setattr(mod, "_find_bundle", lambda bid: bundle("INT", "com.x"))
    monkeypatch.setattr(mod, "_enable_capability", lambda i, c: {})
    mod.cmd_caps_enable(argparse.Namespace(bundle_id="com.x", capability="icloud", json=False))
    assert capsys.readouterr().out == "enabled ICLOUD on com.x\n"


def test_caps_enable_json_echoes_api_response(monkeypatch, capsys):
    """With --json the API response is pretty-printed after the human line."""
    monkeypatch.setattr(mod, "_find_bundle", lambda bid: bundle("INT", "com.x"))
    monkeypatch.setattr(mod, "_enable_capability", lambda i, c: {"data": {"id": "cap-1"}})
    mod.cmd_caps_enable(argparse.Namespace(bundle_id="com.x", capability="WALLET", json=True))
    human, payload = capsys.readouterr().out.split("\n", 1)
    assert human == "enabled WALLET on com.x"
    assert json.loads(payload) == {"data": {"id": "cap-1"}}


def test_caps_ensure_no_gap_lists_sorted_requested(monkeypatch, capsys):
    """Nothing missing → single 'all requested caps already' line with sorted caps."""
    monkeypatch.setattr(mod, "_find_bundle", lambda bid: bundle("INT", "com.x"))
    monkeypatch.setattr(mod, "_request", lambda m, p, body=None: {
        "data": [{"attributes": {"capabilityType": "ICLOUD"}},
                 {"attributes": {"capabilityType": "HEALTHKIT"}}]})
    mod.cmd_caps_ensure(argparse.Namespace(bundle_id="com.x",
                                           capabilities=["health", "icloud"], json=False))
    assert capsys.readouterr().out == \
        "all requested caps already on com.x: ['HEALTHKIT', 'ICLOUD']\n"


def test_caps_ensure_enables_missing_in_sorted_order(monkeypatch, capsys):
    """Missing caps are enabled sorted, then a 'ensured N cap(s)' summary line."""
    monkeypatch.setattr(mod, "_find_bundle", lambda bid: bundle("INT", "com.x"))
    monkeypatch.setattr(mod, "_request", lambda m, p, body=None: {"data": []})
    added = []
    monkeypatch.setattr(mod, "_enable_capability", lambda i, c: added.append(c))
    mod.cmd_caps_ensure(argparse.Namespace(bundle_id="com.x",
                                           capabilities=["wallet", "aps", "health"], json=False))
    assert added == ["HEALTHKIT", "PUSH_NOTIFICATIONS", "WALLET"]
    assert capsys.readouterr().out == (
        "  + HEALTHKIT\n  + PUSH_NOTIFICATIONS\n  + WALLET\nensured 3 cap(s) on com.x\n")


# ---------------------------------------------------------------- receipts

def test_bundles_list_text_line_format(monkeypatch, capsys):
    """cmd_bundles_list pads identifier to 55 and falls back to '?' and ''."""
    monkeypatch.setattr(mod, "_all_pages", lambda p: [
        bundle("A", "short", name="Short One"),
        bundle("B", "x" * 60),
        {"id": "C", "attributes": {}}])
    mod.cmd_bundles_list(argparse.Namespace(json=False))
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "  A  " + "short".ljust(55) + "  Short One"
    assert lines[1] == "  B  " + ("x" * 60) + "  "
    assert lines[2] == "  C  " + "?".ljust(55) + "  "


def test_bundles_list_json_dumps_resource_list(monkeypatch, capsys):
    """--json dumps the raw bundle resource array with indent 2."""
    data = [bundle("A", "com.x")]
    monkeypatch.setattr(mod, "_all_pages", lambda p: data)
    mod.cmd_bundles_list(argparse.Namespace(json=True))
    out = capsys.readouterr().out
    assert json.loads(out) == data
    assert out.startswith("[\n")


def test_certs_list_line_format(monkeypatch, capsys):
    """cmd_certs_list formats id, type (padded 30), expiration, name."""
    certs = [{"id": "C1", "attributes": {"certificateType": "DEVELOPMENT",
                                         "expirationDate": "2026-01-02T03:04:05.000Z",
                                         "name": "Dev Cert"}}]
    monkeypatch.setattr(mod, "_all_pages", lambda p: certs)
    mod.cmd_certs_list(argparse.Namespace(json=False))
    line, = capsys.readouterr().out.splitlines()
    assert line == "  C1  " + "DEVELOPMENT".ljust(30) + \
        "  exp=2026-01-02T03:04:05.000Z  Dev Cert"


def test_certs_list_missing_attributes_render_empty_and_none(monkeypatch, capsys):
    """Missing cert attributes collapse to '' and unformatted None."""
    monkeypatch.setattr(mod, "_all_pages",
                        lambda p: [{"id": "C2", "attributes": {}}])
    with pytest.raises(TypeError) as exc:
        mod.cmd_certs_list(argparse.Namespace(json=False))
    assert "unsupported format string" in str(exc.value)  # quirk: missing type crashes


def test_devices_list_line_format(monkeypatch, capsys):
    """cmd_devices_list pads platform to 10 and class to 18, then name and udid."""
    devs = [{"id": "D1", "attributes": {"platform": "IOS", "deviceClass": "IPHONE",
                                        "name": "Phone", "udid": "U1"}}]
    monkeypatch.setattr(mod, "_all_pages", lambda p: devs)
    mod.cmd_devices_list(argparse.Namespace(json=False))
    assert capsys.readouterr().out == \
        "  D1  " + "IOS".ljust(10) + "  " + "IPHONE".ljust(18) + "  Phone  (U1)\n"


def test_profiles_list_filters_by_resolved_internal_id(monkeypatch, capsys):
    """--bundle-id resolves the internal id and keeps only its profiles."""
    pages = {
        "bundleIds": [bundle("INT", "com.x")],
        "profiles": [
            prof("P1", "INT"), prof("P2", "OTHER"),
            prof("P3", "INT", state="INVALID")]}
    monkeypatch.setattr(mod, "_all_pages",
                        lambda p: pages["bundleIds"] if "bundleIds" in p else pages["profiles"])
    mod.cmd_profiles_list(argparse.Namespace(json=False, bundle_id="com.x"))
    out = capsys.readouterr().out
    assert "P1" in out and "P3" in out and "P2" not in out  # state is NOT filtered here


def test_profiles_list_line_format(monkeypatch, capsys):
    """cmd_profiles_list pads type to 25 and state to 8, date truncated to 10."""
    monkeypatch.setattr(mod, "_all_pages", lambda p: [prof("P1", "I", ptype="IOS_APP_ADHOC")])
    mod.cmd_profiles_list(argparse.Namespace(json=False, bundle_id=None))
    assert capsys.readouterr().out == \
        "  P1  " + "IOS_APP_ADHOC".ljust(25) + "  " + "ACTIVE".ljust(8) + \
        "  exp=2027-01-01  P1\n"


def test_bundles_get_text_receipt(capsys, monkeypatch):
    """cmd_bundles_get prints id/identifier/name/platform/capabilities count + list."""
    monkeypatch.setattr(mod, "_find_bundle",
                        lambda bid: bundle("INT", "com.x", name="X", platform="IOS"))
    monkeypatch.setattr(mod, "_request", lambda m, p, body=None: {
        "data": [{"attributes": {"capabilityType": "HEALTHKIT"}},
                 {"attributes": {"capabilityType": "PUSH_NOTIFICATIONS"}}]})
    mod.cmd_bundles_get(argparse.Namespace(json=False, bundle_id="com.x"))
    out = capsys.readouterr().out
    assert "  internal id: INT" in out
    assert "  identifier:  com.x" in out
    assert "  name:        X" in out
    assert "  platform:    IOS" in out
    assert "  capabilities (2):" in out
    assert "    - HEALTHKIT" in out
    assert "    - PUSH_NOTIFICATIONS" in out


def test_bundles_get_json_receipt(capsys, monkeypatch):
    """--json emits {'bundle': ..., 'capabilities': [...]}."""
    monkeypatch.setattr(mod, "_find_bundle", lambda bid: bundle("INT", "com.x"))
    monkeypatch.setattr(mod, "_request", lambda m, p, body=None: {"data": []})
    mod.cmd_bundles_get(argparse.Namespace(json=True, bundle_id="com.x"))
    assert json.loads(capsys.readouterr().out) == {
        "bundle": bundle("INT", "com.x"), "capabilities": []}


# ---------------------------------------------------------------- bundles register

def test_bundles_register_exists_is_idempotent(monkeypatch, capsys):
    """Already-registered bundles short-circuit with an 'already registered' line."""
    monkeypatch.setattr(mod, "_lookup_bundle",
                        lambda bid: bundle("INT", "com.x"))
    mod.cmd_bundles_register(argparse.Namespace(bundle_id="com.x", name="N",
                                                platform="IOS", json=False))
    assert capsys.readouterr().out == "already registered: com.x (internal id INT)\n"


def test_bundles_register_creates_with_derived_name(monkeypatch, capsys):
    """Missing --name derives the display name from dots in the identifier."""
    posted = {}

    def fake_request(method, path, body=None):
        posted.update(method=method, path=path, body=body)
        return {"data": {"id": "NEW-INT"}}

    monkeypatch.setattr(mod, "_lookup_bundle", lambda bid: None)
    monkeypatch.setattr(mod, "_request", fake_request)
    mod.cmd_bundles_register(argparse.Namespace(bundle_id="com.example.demo.health",
                                                name=None, platform="IOS", json=False))
    assert posted["method"] == "POST" and posted["path"] == "/bundleIds"
    assert posted["body"]["data"]["attributes"] == {
        "identifier": "com.example.demo.health",
        "name": "com example demo health",
        "platform": "IOS"}
    assert capsys.readouterr().out == \
        "registered: com.example.demo.health (internal id NEW-INT)\n"


def test_bundles_register_json_receipts_for_both_paths(monkeypatch, capsys):
    """--json wraps either result with a 'status' discriminant key."""
    monkeypatch.setattr(mod, "_lookup_bundle", lambda bid: None)
    monkeypatch.setattr(mod, "_request",
                        lambda m, p, body=None: {"data": {"id": "N1"}})
    mod.cmd_bundles_register(argparse.Namespace(bundle_id="com.x", name="N",
                                                platform="IOS", json=True))
    assert json.loads(capsys.readouterr().out) == {
        "status": "created", "bundle": {"id": "N1"}}
    capsys.readouterr()  # drain

    monkeypatch.setattr(mod, "_lookup_bundle", lambda bid: bundle("INT", "com.x"))
    mod.cmd_bundles_register(argparse.Namespace(bundle_id="com.x", name="N",
                                                platform="IOS", json=True))
    assert json.loads(capsys.readouterr().out) == {
        "status": "exists", "bundle": bundle("INT", "com.x")}


# ---------------------------------------------------------------- device register

def test_device_register_success_posts_ios_and_name_defaults_to_udid(fake_urlopen, capsys):
    """Success path posts platform IOS, name defaulting to the udid."""
    fake_urlopen([json.dumps({"data": {"id": "DEV1",
                                       "attributes": {"name": "UDID00", "udid": "UDID00",
                                                      "status": "ENABLED"}}}).encode()])
    mod.cmd_device_register(argparse.Namespace(udid="UDID00", name=None, json=False))
    body = json.loads(fake_urlopen.calls[0].data.decode())
    assert body == {"data": {"type": "devices", "attributes": {
        "name": "UDID00", "platform": "IOS", "udid": "UDID00"}}}
    assert fake_urlopen.calls[0].full_url == mod.ASC_BASE + "/devices"
    assert capsys.readouterr().out == "device DEV1  UDID00  UDID00  status=ENABLED\n"


def test_device_register_json_receipt(fake_urlopen, capsys):
    """--json emits exactly device_id/name/udid/status (platform dropped)."""
    fake_urlopen([json.dumps({"data": {"id": "D", "attributes": {
        "name": "N", "udid": "U", "status": "ENABLED", "platform": "IOS"}}}).encode()])
    mod.cmd_device_register(argparse.Namespace(udid="U", name="N", json=True))
    assert json.loads(capsys.readouterr().out) == {
        "device_id": "D", "name": "N", "udid": "U", "status": "ENABLED"}


def test_device_register_duplicate_detail_reuses_existing(fake_urlopen, capsys, monkeypatch):
    """A 'already exists' detail (non-409) also triggers the idempotent reuse path."""
    fake_urlopen([], error=[(422, json.dumps({"errors": [{"code": "ENTITY_ERROR.SOMETHING",
                                                          "detail": "Device already exists"}]}).encode())])
    monkeypatch.setattr(mod, "_all_pages", lambda p: [
        {"id": "EXIST", "attributes": {"udid": "U", "name": "Old", "status": "ENABLED"}}])
    mod.cmd_device_register(argparse.Namespace(udid="U", name=None, json=False))
    assert capsys.readouterr().out == "device EXIST  Old  U  status=ENABLED\n"


def test_device_register_409_matches_by_udid(fake_urlopen, capsys, monkeypatch):
    """409 reuse picks the /devices record whose udid matches the request."""
    fake_urlopen([], error=[(409, b'{"errors": []}')])
    monkeypatch.setattr(mod, "_all_pages", lambda p: [
        {"id": "OTHER", "attributes": {"udid": "NOPE", "name": "o", "status": "s"}},
        {"id": "E", "attributes": {"udid": "U", "name": "n", "status": "ENABLED"}}])
    mod.cmd_device_register(argparse.Namespace(udid="U", name=None, json=False))
    assert capsys.readouterr().out == "device E  n  U  status=ENABLED\n"


def test_device_register_409_without_match_exits(fake_urlopen, monkeypatch):
    """409 but no matching udid anywhere → explicit not-found exit."""
    monkeypatch.setattr(mod, "_all_pages", lambda p: [])

    def raise_409(req):
        raise urllib.error.HTTPError(req.full_url, 409, "", None, io.BytesIO(b"{}"))

    monkeypatch.setattr(urllib.request, "urlopen", raise_409)
    with pytest.raises(SystemExit) as e:
        mod.cmd_device_register(argparse.Namespace(udid="U", name=None, json=False))
    assert "ASC returned 409 for UDID U but no matching device found" in str(e.value)


def test_device_register_feature_error_code_counts_as_duplicate(fake_urlopen,
                                                                capsys, monkeypatch):
    """Any ENTITY_ERROR* code (even empty detail) is treated as a duplicate."""
    fake_urlopen([], error=[(422, json.dumps({"errors": [{"code": "ENTITY_ERROR.X",
                                                          "detail": None}]}).encode())])
    monkeypatch.setattr(mod, "_all_pages", lambda p: [
        {"id": "E", "attributes": {"udid": "U", "name": "n", "status": "s"}}])
    mod.cmd_device_register(argparse.Namespace(udid="U", name=None, json=False))
    assert capsys.readouterr().out.startswith("device E")


def test_device_register_unrelated_error_exits_with_asc_error_fields(fake_urlopen):
    """Non-duplicate errors exit with the status and the ASC error fields (never the raw body)."""
    fake_urlopen([], error=[(403, b'{"errors": [{"detail": "forbidden"}]}')])
    with pytest.raises(SystemExit) as e:
        mod.cmd_device_register(argparse.Namespace(udid="U", name=None, json=False))
    msg = str(e.value)
    assert msg.startswith("ASC API error 403 on POST /devices")
    assert "forbidden" in msg


# ---------------------------------------------------------------- _create_profile

def test_create_profile_default_name_and_relationships(fake_urlopen):
    """Default name is 'Kit <internal-id> <epoch>'; cert/device ids become relationships."""
    fake_urlopen([b"{}"])
    mod._create_profile("BID", ["C1", "C2"], ["D1"])
    data = json.loads(fake_urlopen.calls[0].data.decode())["data"]
    assert data["type"] == "profiles"
    assert data["attributes"] == {"name": "Kit BID 1700000000",
                                  "profileType": "IOS_APP_DEVELOPMENT"}
    rels = data["relationships"]
    assert rels["bundleId"]["data"] == {"type": "bundleIds", "id": "BID"}
    assert rels["certificates"]["data"] == [
        {"type": "certificates", "id": "C1"}, {"type": "certificates", "id": "C2"}]
    assert rels["devices"]["data"] == [{"type": "devices", "id": "D1"}]


def test_create_profile_explicit_name_and_empty_devices(fake_urlopen):
    """An explicit name wins; empty device list stays an empty relationship."""
    fake_urlopen([b"{}"])
    mod._create_profile("BID", ["C1"], [], name="My Profile")
    data = json.loads(fake_urlopen.calls[0].data.decode())["data"]
    assert data["attributes"]["name"] == "My Profile"
    assert data["relationships"]["devices"]["data"] == []


def test_create_profile_posts_to_profiles(fake_urlopen):
    """_create_profile POSTs at /profiles under the base URL."""
    fake_urlopen([b"{}"])
    mod._create_profile("B", [], [])
    req = fake_urlopen.calls[0]
    assert (req.get_method(), req.full_url) == ("POST", mod.ASC_BASE + "/profiles")


# ---------------------------------------------------------------- downloads

def test_download_profile_writes_both_dirs(keydirs, fake_urlopen):
    """profileContent is base64-decoded and written to primary and legacy dirs."""
    blob = b"\xd0\xcf\x11\xe0PROFILE"
    fake_urlopen([dl_response(PU("UUID-1"), blob)])
    mod.PRIVATE_KEYS_DIR = keydirs["keys"]
    path, uuid_str = mod._download_profile_with_uuid("PID")
    assert uuid_str == PU("UUID-1")
    assert path == keydirs["primary"] / f"{PU('UUID-1')}.mobileprovision"
    assert path.read_bytes() == blob
    assert (keydirs["legacy"] / f"{PU('UUID-1')}.mobileprovision").read_bytes() == blob


def test_download_profile_creates_dirs_when_missing(keydirs, fake_urlopen):
    """Both target dirs are mkdir(parents=True) before writing."""
    fake_urlopen([dl_response(PU("U"))])
    assert not keydirs["primary"].exists()
    mod._download_profile("P")
    assert keydirs["primary"].is_dir() and keydirs["legacy"].is_dir()


def test_download_profile_missing_content_exits(keydirs, fake_urlopen):
    """No profileContent → exit naming the profile id."""
    fake_urlopen([b'{"data": {"attributes": {"uuid": "U"}}}'])
    with pytest.raises(SystemExit) as e:
        mod._download_profile_with_uuid("PID")
    assert "profile PID returned no content/uuid" in str(e.value)


def test_download_profile_missing_uuid_exits(keydirs, fake_urlopen):
    """profileContent without a uuid is rejected the same way."""
    fake_urlopen([json.dumps({"data": {"attributes": {
        "profileContent": base64.b64encode(b"x").decode()}}}).encode()])
    with pytest.raises(SystemExit):
        mod._download_profile_with_uuid("PID")


def test_download_profile_wrapper_returns_primary_path(keydirs, fake_urlopen):
    """_download_profile returns only the primary installed path."""
    fake_urlopen([dl_response(PU("U9"))])
    assert mod._download_profile("P9") == keydirs["primary"] / f"{PU('U9')}.mobileprovision"


# ---------------------------------------------------------------- profiles ensure (dev)

def test_ensure_reuses_active_dev_profile_with_latest_expiry(fake_urlopen, keydirs, capsys,
                                                             monkeypatch):
    """ensure reuses the newest-expiring ACTIVE development profile, skipping others."""
    monkeypatch.setattr(mod, "_find_bundle", lambda bid: bundle("INT", "com.x"))
    fake_urlopen([
        json.dumps({"data": [
            prof("OLD", "INT", exp="2025-01-01T00:00:00Z"),
            prof("NEW", "INT", exp="2027-01-01T00:00:00Z"),
            prof("WRONGTYPE", "INT", ptype="IOS_APP_ADHOC"),
            prof("RETIRED", "INT", state="INVALID"),
            prof("OTHERBUNDLE", "ELSE")]}).encode(),
        dl_response(PU("U1")),
    ])
    mod.cmd_profiles_ensure(argparse.Namespace(bundle_id="com.x", name=None,
                                               platform="IOS", json=True))
    out = json.loads(capsys.readouterr().out)
    assert out == {"profile_id": "NEW", "profile_uuid": PU("U1"), "reused": True,
                   "profile_path": str(keydirs["primary"] / f"{PU('U1')}.mobileprovision")}


def test_ensure_mints_with_dev_certs_and_platform_filtered_devices(fake_urlopen, keydirs,
                                                                   capsys, monkeypatch):
    """Mint path: DEVELOPMENT certs, 'ios'.upper()-filtered devices, client --name."""
    captured = {}

    def spy_request(method, path, body=None):
        if method == "POST" and path == "/profiles":
            raw = body.decode() if isinstance(body, bytes) else json.dumps(body)
            captured.update(body=json.loads(raw))
            return {"data": {"id": "NEWID", "attributes": {"uuid": PU("UUID7")}}}
        if path.startswith("/profiles/"):
            return json.loads(dl_response(PU("UUID7")).decode())
        if "certificates" in path:
            return {"data": [{"id": "C1", "attributes": {"certificateType": "DEVELOPMENT"}},
                             {"id": "C2", "attributes": {"certificateType": "IOS_DISTRIBUTION"}}]}
        if "devices" in path:
            return {"data": [{"id": "D1", "attributes": {"platform": "IOS"}},
                             {"id": "D2", "attributes": {"platform": "MAC_OS"}}]}
        return {"data": []}

    monkeypatch.setattr(mod, "_find_bundle", lambda bid: bundle("INT", "com.x"))
    monkeypatch.setattr(mod, "_request", spy_request)
    monkeypatch.setattr(mod, "_all_pages",
                        lambda p: [] if p.startswith("/profiles") else (
                            [{"id": "C1", "attributes": {"certificateType": "DEVELOPMENT"}},
                             {"id": "C2", "attributes": {"certificateType": "IOS_DISTRIBUTION"}}]
                            if "certificates" in p else
                            [{"id": "D1", "attributes": {"platform": "IOS"}},
                             {"id": "D2", "attributes": {"platform": "MAC_OS"}}]))
    mod.cmd_profiles_ensure(argparse.Namespace(bundle_id="com.x", name="Named",
                                               platform="ios", json=True))
    data = captured["body"]["data"]
    assert data["attributes"] == {"name": "Named", "profileType": "IOS_APP_DEVELOPMENT"}
    assert data["relationships"]["bundleId"]["data"] == {"type": "bundleIds", "id": "INT"}
    assert data["relationships"]["certificates"]["data"] == [{"type": "certificates", "id": "C1"}]
    assert data["relationships"]["devices"]["data"] == [{"type": "devices", "id": "D1"}]
    assert json.loads(capsys.readouterr().out) == {
        "profile_id": "NEWID", "profile_uuid": PU("UUID7"), "reused": False,
        "profile_path": str(keydirs["primary"] / f"{PU('UUID7')}.mobileprovision")}


def test_ensure_default_mint_name_uses_epoch(fake_urlopen, keydirs, monkeypatch, capsys):
    """Without --name the mint name is '<bundle-id> <epoch>'."""
    captured = {}

    def spy_request(method, path, body=None):
        if method == "POST" and path == "/profiles":
            raw = body.decode() if isinstance(body, bytes) else json.dumps(body)
            captured.update(body=json.loads(raw))
            return {"data": {"id": "N", "attributes": {"uuid": PU("U")}}}
        if path.startswith("/profiles/"):
            return json.loads(dl_response(PU("U")).decode())
        if "certificates" in path:
            return {"data": [{"id": "C1", "attributes": {"certificateType": "DEVELOPMENT"}}]}
        if "devices" in path:
            return {"data": []}
        return {"data": []}

    monkeypatch.setattr(mod, "_find_bundle", lambda bid: bundle("INT", "com.x"))
    monkeypatch.setattr(mod, "_request", spy_request)
    monkeypatch.setattr(mod, "_all_pages",
                        lambda p: [{"id": "C1", "attributes": {"certificateType": "DEVELOPMENT"}}]
                        if "certificates" in p else [])
    mod.cmd_profiles_ensure(argparse.Namespace(bundle_id="com.x", name=None,
                                               platform="IOS", json=True))
    assert captured["body"]["data"]["attributes"]["name"] == "com.x 1700000000"


def test_ensure_no_dev_certs_exits(fake_urlopen, monkeypatch):
    """ensure exits when the team has no DEVELOPMENT certificate."""
    monkeypatch.setattr(mod, "_find_bundle", lambda bid: bundle("INT", "com.x"))
    fake_urlopen([
        b'{"data": []}',
        b'{"data": [{"id": "C", "attributes": {"certificateType": "IOS_DISTRIBUTION"}}]}'])
    with pytest.raises(SystemExit) as e:
        mod.cmd_profiles_ensure(argparse.Namespace(bundle_id="com.x", name=None,
                                                   platform="IOS", json=False))
    assert "No DEVELOPMENT certificates in this team — create one first." in str(e.value)


def test_ensure_human_receipt_says_reused(fake_urlopen, keydirs, monkeypatch, capsys):
    """Non-json ensure prefixes 'reused' rather than 'minted' when reusing."""
    monkeypatch.setattr(mod, "_find_bundle", lambda bid: bundle("INT", "com.x"))
    fake_urlopen([
        json.dumps({"data": [prof("P", "INT")]}).encode(),
        dl_response(PU("UU")),
    ])
    mod.cmd_profiles_ensure(argparse.Namespace(bundle_id="com.x", name=None,
                                               platform="IOS", json=False))
    out = capsys.readouterr().out
    assert out.startswith(f"reused profile P (uuid {PU('UU')}) -> ")
    assert out.rstrip().endswith(f"{PU('UU')}.mobileprovision")


def test_ensure_unregistered_bundle_exits(fake_urlopen):
    """ensure on an unregistered bundle surfaces the _find_bundle failure message."""
    fake_urlopen([b'{"data": []}', b'{"data": []}'])
    with pytest.raises(SystemExit) as e:
        mod.cmd_profiles_ensure(argparse.Namespace(bundle_id="com.gone", name=None,
                                                   platform="IOS", json=False))
    assert "Bundle ID 'com.gone' not registered" in str(e.value)


# ---------------------------------------------------------------- ensure-adhoc

def test_ensure_adhoc_reuses_only_active_adhoc_profiles(fake_urlopen, keydirs, capsys,
                                                        monkeypatch):
    """ensure-adhoc ignores DEVELOPMENT profiles but reuses ACTIVE IOS_APP_ADHOC."""
    monkeypatch.setattr(mod, "_find_bundle", lambda bid: bundle("INT", "com.x"))
    fake_urlopen([
        json.dumps({"data": [
            prof("DEV", "INT", ptype="IOS_APP_DEVELOPMENT"),
            prof("ADH", "INT", ptype="IOS_APP_ADHOC", exp="2026-01-01T00:00:00Z"),
            prof("ADH2", "INT", ptype="IOS_APP_ADHOC", exp="2028-01-01T00:00:00Z"),
        ]}).encode(),
        dl_response(PU("UA")),
    ])
    mod.cmd_profiles_ensure_adhoc(argparse.Namespace(bundle_id="com.x", name=None, json=True))
    out = json.loads(capsys.readouterr().out)
    assert out["profile_id"] == "ADH2"  # newest expiry wins
    assert out["reused"] is True and out["profile_uuid"] == PU("UA")


def test_ensure_adhoc_mint_contract(fake_urlopen, keydirs, capsys, monkeypatch):
    """Mint path uses IOS_APP_ADHOC type, IOS_DISTRIBUTION cert and all IOS devices."""
    monkeypatch.setattr(mod, "_find_bundle", lambda bid: bundle("INT", "com.x"))
    captured = {}

    def spy_request(method, path, body=None):
        if method == "POST" and path == "/profiles":
            raw = body.decode() if isinstance(body, bytes) else json.dumps(body)
            captured.update(body=json.loads(raw))
            return {"data": {"id": "PAD", "attributes": {"uuid": PU("UUU")}}}
        if path.startswith("/profiles/"):
            return json.loads(dl_response(PU("UUU")).decode())
        if "certificates" in path:
            return {"data": [{"id": "DC", "attributes": {"certificateType": "IOS_DISTRIBUTION"}}]}
        if "devices" in path:
            return {"data": [{"id": "D1", "attributes": {"udid": "U"}}]}
        return {"data": []}

    monkeypatch.setattr(mod, "_request", spy_request)
    monkeypatch.setattr(mod, "_all_pages", lambda p: [
        {"id": "DC", "attributes": {"certificateType": "IOS_DISTRIBUTION"}}]
        if "certificates" in p else
        [{"id": "D1", "attributes": {"udid": "U"}}])
    mod.cmd_profiles_ensure_adhoc(argparse.Namespace(bundle_id="com.x", name="A Name",
                                                     json=False))
    data = captured["body"]["data"]
    assert (data["attributes"]["profileType"],
            data["attributes"]["name"]) == ("IOS_APP_ADHOC", "A Name")
    assert data["relationships"]["certificates"]["data"] == [{"type": "certificates", "id": "DC"}]
    assert data["relationships"]["devices"]["data"] == [{"type": "devices", "id": "D1"}]
    assert capsys.readouterr().out.startswith(f"minted ad-hoc profile PAD (uuid {PU('UUU')}) -> ")


def test_ensure_adhoc_no_distribution_cert_exits(fake_urlopen, monkeypatch):
    """No IOS_DISTRIBUTION cert → guidance message exit."""
    monkeypatch.setattr(mod, "_find_bundle", lambda bid: bundle("INT", "com.x"))
    fake_urlopen([b'{"data": []}', b'{"data": []}'])
    with pytest.raises(SystemExit) as e:
        mod.cmd_profiles_ensure_adhoc(argparse.Namespace(bundle_id="com.x", name=None,
                                                         json=False))
    msg = str(e.value)
    assert "No IOS_DISTRIBUTION certificate found in this team — " in msg
    assert "create one in App Store Connect first (Certificates → + → iOS Distribution)." in msg


def test_ensure_adhoc_no_devices_exits(fake_urlopen, monkeypatch):
    """No registered IOS devices → exit telling the user to register one."""
    monkeypatch.setattr(mod, "_find_bundle", lambda bid: bundle("INT", "com.x"))
    fake_urlopen([
        b'{"data": []}',
        b'{"data": [{"id": "DC", "attributes": {"certificateType": "IOS_DISTRIBUTION"}}]}',
        b'{"data": []}',
    ])
    with pytest.raises(SystemExit) as e:
        mod.cmd_profiles_ensure_adhoc(argparse.Namespace(bundle_id="com.x", name=None,
                                                         json=False))
    assert "No IOS devices registered in this team." in str(e.value)
    # INTENDED-CHANGE: the private tool's "python tools/ios_signing.py" hint is now the CLI.
    assert "apple signing devices register <udid>" in str(e.value)


def test_ensure_adhoc_default_mint_name_appends_adhoc_epoch(fake_urlopen, keydirs, monkeypatch,
                                                            capsys):
    """Default ad-hoc mint name is '<bundle-id> AdHoc <epoch>'."""
    captured = {}

    def spy_request(method, path, body=None):
        if method == "POST" and path == "/profiles":
            raw = body.decode() if isinstance(body, bytes) else json.dumps(body)
            captured.update(body=json.loads(raw))
            return {"data": {"id": "P", "attributes": {"uuid": PU("U")}}}
        if path.startswith("/profiles/"):
            return json.loads(dl_response(PU("U")).decode())
        if "certificates" in path:
            return {"data": [{"id": "DC", "attributes": {"certificateType": "IOS_DISTRIBUTION"}}]}
        if "devices" in path:
            return {"data": [{"id": "D1", "attributes": {"udid": "U"}}]}
        return {"data": []}

    monkeypatch.setattr(mod, "_find_bundle", lambda bid: bundle("INT", "com.x"))
    monkeypatch.setattr(mod, "_request", spy_request)
    monkeypatch.setattr(mod, "_all_pages",
                        lambda p: [{"id": "DC", "attributes": {"certificateType": "IOS_DISTRIBUTION"}}]
                        if "certificates" in p else
                        [{"id": "D1", "attributes": {"udid": "U"}}])
    mod.cmd_profiles_ensure_adhoc(argparse.Namespace(bundle_id="com.x", name=None, json=False))
    assert captured["body"]["data"]["attributes"]["name"] == "com.x AdHoc 1700000000"


# ---------------------------------------------------------------- dirs + timestamp

def test_download_writes_both_dirs_and_copies_bytes(keydirs, fake_urlopen):
    """Primary and legacy files receive identical identical bytes (regression pin)."""
    fake_urlopen([dl_response(PU("UUIDX"), b"same-bytes")])
    path, _ = mod._download_profile_with_uuid("PID")
    assert (keydirs["legacy"] / f"{PU('UUIDX')}.mobileprovision").read_bytes() == \
        (keydirs["primary"] / f"{PU('UUIDX')}.mobileprovision").read_bytes() == b"same-bytes"


# ---------------------------------------------------------------- profiles create

def test_profiles_create_json_receipt_without_install(monkeypatch, capsys):
    """--json without --install emits four parseable keys with a null path."""
    monkeypatch.setattr(mod, "_find_bundle", lambda bid: bundle("INT", "com.x"))
    monkeypatch.setattr(mod, "_all_pages", lambda p: (
        [{"id": "C1", "attributes": {"certificateType": "DEVELOPMENT"}}]
        if "certificates" in p else
        [{"id": "D1", "attributes": {"platform": "IOS"}}]))
    monkeypatch.setattr(mod, "_create_profile",
                        lambda bid, certs, devs, name=None:
                        {"data": {"id": "PID", "attributes": {"uuid": "PU", "name": "PN"}}})
    mod.cmd_profiles_create(argparse.Namespace(bundle_id="com.x", name=None, platform=None,
                                               install=False, json=True))
    assert json.loads(capsys.readouterr().out) == {
        "profile_id": "PID", "profile_uuid": "PU", "profile_name": "PN", "profile_path": None}


def test_profiles_create_with_install_reports_installed_path(monkeypatch, capsys, keydirs):
    """--install downloads the profile and adds an 'installed at' human line."""
    monkeypatch.setattr(mod, "_find_bundle", lambda bid: bundle("INT", "com.x"))
    monkeypatch.setattr(mod, "_all_pages", lambda p: (
        [{"id": "C", "attributes": {"certificateType": "DEVELOPMENT"}}]
        if "certificates" in p else []))
    monkeypatch.setattr(mod, "_create_profile",
                        lambda bid, certs, devs, name=None:
                        {"data": {"id": "PID", "attributes": {"uuid": "PU"}}})
    target = keydirs["primary"] / "PU.mobileprovision"
    monkeypatch.setattr(mod, "_download_profile", lambda pid: target)
    mod.cmd_profiles_create(argparse.Namespace(bundle_id="com.x", name=None, platform=None,
                                               install=True, json=False))
    out = capsys.readouterr().out
    assert out == f"created profile PID (uuid PU)\ninstalled at {target}\n"


def test_profiles_download_prints_installed_at(monkeypatch, capsys, keydirs):
    """cmd_profiles_download echoes 'installed at <path>' for the profile id."""
    target = keydirs["primary"] / "x.mobileprovision"
    monkeypatch.setattr(mod, "_download_profile", lambda pid: target)
    mod.cmd_profiles_download(argparse.Namespace(profile_id="P"))
    assert capsys.readouterr().out == f"installed at {target}\n"


# ---------------------------------------------------------------- pipeline

def test_pipeline_mints_per_bundle_and_json_summary(fake_urlopen, keydirs, capsys,
                                                    monkeypatch):
    """pipeline pre-fetches certs/devices once, enables missing caps, mints per bundle."""
    monkeypatch.setattr(mod, "_find_bundle", lambda bid: bundle("I-com.x", "com.x"))
    fake_urlopen([
        json.dumps({"data": [{"id": "C", "attributes": {"certificateType": "DEVELOPMENT"}}]}).encode(),
        json.dumps({"data": [{"id": "D", "attributes": {"udid": "u"}}]}).encode(),
        json.dumps({"data": [{"attributes": {"capabilityType": "HEALTHKIT"}}]}).encode(),
        b"{}",   # capability POST
        json.dumps({"data": {"id": "NEWP", "attributes": {"uuid": PU("UUID-P")}}}).encode(),
        dl_response(PU("UUID-P")),  # download GET
    ])
    mod.cmd_pipeline(argparse.Namespace(bundle_ids=["com.x"], caps=["aps"], json=True))
    # capability POST body aliases 'aps' → PUSH_NOTIFICATIONS
    cap_post = json.loads(fake_urlopen.calls[3].data.decode())
    assert cap_post["data"]["attributes"]["capabilityType"] == "PUSH_NOTIFICATIONS"
    assert cap_post["data"]["relationships"]["bundleId"]["data"] == {
        "type": "bundleIds", "id": "I-com.x"}
    text = capsys.readouterr().out
    assert "using 1 dev cert(s), 1 device(s)" in text  # human lines precede the JSON
    lines = text.splitlines()
    payload = "\n".join(lines[lines.index("["):])
    out = json.loads(payload)
    assert out == [{
        "bundle_id": "com.x", "profile_id": "NEWP", "profile_uuid": PU("UUID-P"),
        "profile_path": str(keydirs["primary"] / f"{PU('UUID-P')}.mobileprovision"),
        "profile_name": "Kit Auto com.x 1700000000"}]


def test_pipeline_skips_already_present_caps(fake_urlopen, keydirs, capsys, monkeypatch):
    """Caps already on the bundle are not re-POSTed and a 'caps already complete' line prints."""
    monkeypatch.setattr(mod, "_find_bundle", lambda bid: bundle("I-com.x", "com.x"))
    fake_urlopen([
        json.dumps({"data": [{"id": "C", "attributes": {"certificateType": "DEVELOPMENT"}}]}).encode(),
        json.dumps({"data": []}).encode(),
        json.dumps({"data": [{"attributes": {"capabilityType": "HEALTHKIT"}},
                             {"attributes": {"capabilityType": "PUSH_NOTIFICATIONS"}}]}).encode(),
        json.dumps({"data": {"id": "P", "attributes": {"uuid": PU("UU")}}}).encode(),
        dl_response(PU("UU")),
    ])
    mod.cmd_pipeline(argparse.Namespace(bundle_ids=["com.x"],
                                        caps=["HEALTHKIT", "PUSH_NOTIFICATIONS"], json=False))
    out = capsys.readouterr().out
    assert "caps already complete: ['HEALTHKIT', 'PUSH_NOTIFICATIONS']" in out
    # only 4 requests: certs, devices, caps-get, profile-post (no capability POST)
    assert len(fake_urlopen.calls) == 5


def test_pipeline_no_dev_certs_exits_before_bundles(fake_urlopen):
    """pipeline validates certs up front, before touching any bundle."""
    fake_urlopen([b'{"data": [{"id": "C", "attributes": {"certificateType": "OTHER"}}]}'])
    with pytest.raises(SystemExit) as e:
        mod.cmd_pipeline(argparse.Namespace(bundle_ids=["com.x"], caps=["HEALTHKIT"],
                                            json=False))
    assert "No DEVELOPMENT certificates" in str(e.value)


# ---------------------------------------------------------------- setup cmd

# INTENDED-CHANGE: the remote credential-store sync is gone; creds now go to the macOS Keychain
# (stubbed here), and the persistence lines are pinned against that new seam.
def test_cmd_setup_saves_p8_and_creds(tmp_path, keydirs, monkeypatch, capsys,
                                      fake_urlopen):
    """cmd_setup copies the p8, chmods 0600, persists both creds, and smoke-tests."""
    keychain: dict = {}
    monkeypatch.setattr(mod, "_store_keychain", lambda account, value: keychain.update({account: value}))
    src = tmp_path / "AuthKey_SRC.p8"
    src.write_bytes(b"P8-BYTES")
    fake_urlopen([b'{"data": [{"id": "u1"}]}'])
    mod.cmd_setup(argparse.Namespace(p8_path=str(src), issuer_id="ISS", key_id="K1X2Y3Z4A5",
                                     json=False))
    dest = keydirs["keys"] / "AuthKey_K1X2Y3Z4A5.p8"
    assert dest.read_bytes() == b"P8-BYTES"
    assert dest.stat().st_mode & 0o777 == 0o600
    assert keychain == {"ASC_ISSUER_ID": "ISS", "ASC_KEY_ID": "K1X2Y3Z4A5"}
    out = capsys.readouterr().out
    assert f"saved .p8 to {dest}" in out
    assert "stored ASC_ISSUER_ID + ASC_KEY_ID in the Keychain" in out
    assert "auth OK — fetched 1 user record" in out


def test_cmd_setup_missing_p8_exits(tmp_path):
    """A nonexistent .p8 path exits naming the expanded path."""
    with pytest.raises(SystemExit) as e:
        mod.cmd_setup(argparse.Namespace(p8_path=str(tmp_path / "nope.p8"),
                                         issuer_id="I", key_id="K", json=False))
    assert f".p8 file not found at {tmp_path / 'nope.p8'}" in str(e.value)


# INTENDED-CHANGE: no remote credential sync exists, so the setup arg list is unchanged but the
# Keychain write replaces the credential store (stubbed).
def test_cmd_setup_expanduser_tilde(tmp_path, keydirs, monkeypatch, capsys,
                                    fake_urlopen):
    """cmd_setup expands '~' in the p8 path via expanduser."""
    fake_key = tmp_path / "real.p8"
    fake_key.write_bytes(b"Z")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(mod, "_store_keychain", lambda account, value: None)
    fake_urlopen([b"{}"])
    mod.cmd_setup(argparse.Namespace(p8_path="~/real.p8", issuer_id="I", key_id="K1X2Y3Z4A5",
                                     json=False))
    assert (keydirs["keys"] / "AuthKey_K1X2Y3Z4A5.p8").read_bytes() == b"Z"


# INTENDED-CHANGE: the remote sync step was removed, so there is no "sync failed" warning path;
# instead a failing Keychain write must abort setup rather than claim success.
def test_cmd_setup_keychain_failure_exits(tmp_path, keydirs, monkeypatch, capsys):
    """A failing Keychain write exits, naming the account, and no success line prints."""
    src = tmp_path / "k.p8"
    src.write_bytes(b"B")

    def boom(account, value):
        sys.exit(f"could not store {account} in the Keychain (exit 1): denied")

    monkeypatch.setattr(mod, "_store_keychain", boom)
    with pytest.raises(SystemExit) as e:
        mod.cmd_setup(argparse.Namespace(p8_path=str(src), issuer_id="I", key_id="K1X2Y3Z4A5",
                                         json=False))
    assert "could not store ASC_ISSUER_ID in the Keychain" in str(e.value)
    # the .p8 is already in place (0600) even though setup aborted before the success lines
    dest = keydirs["keys"] / "AuthKey_K1X2Y3Z4A5.p8"
    assert dest.read_bytes() == b"B"
    assert dest.stat().st_mode & 0o777 == 0o600
    out = capsys.readouterr().out
    assert "stored ASC_ISSUER_ID" not in out


# ---------------------------------------------------------------- argparse wiring

WIRING = [
    (["setup", "a.p8", "ISS", "KEY1234567"],
     {"p8_path": "a.p8", "issuer_id": "ISS", "key_id": "KEY1234567"}),
    (["bundles", "register", "com.x"],
     {"bundle_id": "com.x", "name": None, "platform": "IOS"}),
    (["bundles", "register", "com.x", "--name", "N", "--platform", "MAC_OS"],
     {"bundle_id": "com.x", "name": "N", "platform": "MAC_OS"}),
    (["bundles", "get", "com.x"], {"bundle_id": "com.x"}),
    (["caps", "enable", "com.x", "WALLET"], {"bundle_id": "com.x", "capability": "WALLET"}),
    (["caps", "ensure", "com.x", "A", "B", "C"],
     {"bundle_id": "com.x", "capabilities": ["A", "B", "C"]}),
    (["devices", "register", "UD", "--name", "Phone"], {"udid": "UD", "name": "Phone"}),
    (["devices", "register", "UD"], {"udid": "UD", "name": None}),
    (["profiles", "list"], {"bundle_id": None}),
    (["profiles", "list", "--bundle-id", "com.x"], {"bundle_id": "com.x"}),
    (["profiles", "create", "com.x", "--platform", "MAC_OS"],
     {"bundle_id": "com.x", "name": None, "platform": "MAC_OS", "install": False}),
    (["profiles", "create", "com.x", "--install"],
     {"bundle_id": "com.x", "name": None, "platform": None, "install": True}),
    (["profiles", "ensure", "com.x"],
     {"bundle_id": "com.x", "name": None, "platform": "IOS"}),
    (["profiles", "ensure-adhoc", "com.x"], {"bundle_id": "com.x", "name": None}),
    (["profiles", "download", "P"], {"profile_id": "P"}),
    (["pipeline", "com.x", "com.y"],
     {"bundle_ids": ["com.x", "com.y"], "caps": ["HEALTHKIT", "PUSH_NOTIFICATIONS"]}),
    (["pipeline", "com.x", "--caps", "WALLET"],
     {"bundle_ids": ["com.x"], "caps": ["WALLET"]}),
]


@pytest.mark.parametrize("argv,expected", WIRING)
def test_argparse_wiring_parses_expected_attributes(argv, expected, monkeypatch):
    """register(...) parses each argv form into exactly the documented attributes."""
    captured = {}
    monkeypatch.setattr(sys, "argv", ["prog", *argv])
    for name in dir(mod):
        if name.startswith("cmd_"):
            monkeypatch.setattr(mod, name, lambda ns: captured.update(ns=vars(ns).copy()))
    mod.main()
    for key, value in expected.items():
        assert captured["ns"][key] == value, (argv, key)


@pytest.mark.parametrize(("argv", "func_name"), [
    (["setup", "a", "i", "k"], "cmd_setup"),
    (["bundles", "list"], "cmd_bundles_list"),
    (["bundles", "get", "com.x"], "cmd_bundles_get"),
    (["bundles", "register", "com.x"], "cmd_bundles_register"),
    (["caps", "enable", "com.x", "C"], "cmd_caps_enable"),
    (["caps", "ensure", "com.x", "C"], "cmd_caps_ensure"),
    (["certs", "list"], "cmd_certs_list"),
    (["devices", "list"], "cmd_devices_list"),
    (["devices", "register", "u"], "cmd_device_register"),
    (["profiles", "list"], "cmd_profiles_list"),
    (["profiles", "create", "com.x"], "cmd_profiles_create"),
    (["profiles", "ensure", "com.x"], "cmd_profiles_ensure"),
    (["profiles", "ensure-adhoc", "com.x"], "cmd_profiles_ensure_adhoc"),
    (["profiles", "download", "P"], "cmd_profiles_download"),
    (["pipeline", "com.x"], "cmd_pipeline"),
])
def test_argparse_dispatches_to_correct_handler(argv, func_name, monkeypatch):
    """Every subcommand dispatches to its documented cmd_* handler."""
    called = []
    for name in dir(mod):
        if name.startswith("cmd_"):
            monkeypatch.setattr(mod, name,
                                lambda ns, marker=name: called.append(marker))
    monkeypatch.setattr(sys, "argv", ["prog", *argv])
    mod.main()
    assert called == [func_name]


def test_missing_subcommand_exits_argparse_error(capsys, monkeypatch):
    """No subcommand → argparse usage error with exit code 2."""
    monkeypatch.setattr(sys, "argv", ["prog"])
    with pytest.raises(SystemExit) as e:
        mod.main()
    assert e.value.code == 2


def test_top_level_json_flag_sets_args_json(monkeypatch):
    """--json before the subcommand sets args.json True; default is False."""
    captured = {}
    monkeypatch.setattr(sys, "argv", ["prog", "--json", "certs", "list"])
    for name in dir(mod):
        if name.startswith("cmd_"):
            monkeypatch.setattr(mod, name, lambda ns: captured.update(json=ns.json))
    mod.main()
    assert captured["json"] is True

    captured.clear()
    monkeypatch.setattr(sys, "argv", ["prog", "certs", "list"])
    mod.main()
    assert captured["json"] is False


def test_json_flag_rejected_after_subcommand_that_lacks_it(capsys, monkeypatch):
    """Arguments after a subcommand must belong to that subparser, not the top level."""
    monkeypatch.setattr(sys, "argv", ["prog", "certs", "list", "stray-arg"])
    for name in dir(mod):
        if name.startswith("cmd_"):
            monkeypatch.setattr(mod, name, lambda ns: None)
    with pytest.raises(SystemExit) as e:
        mod.main()
    assert e.value.code == 2


# ---------------------------------------------------------------- register() / CLI seam
# Not from the original suite: the original was a standalone script. These pin the apple-kit
# group wiring: Receipt handlers, captured stdout and SystemExit -> failed/blocked stages.

from apple_kit import project as project_mod  # noqa: E402
from apple_kit.receipt import Receipt  # noqa: E402


def _group_parser(**kwargs):
    import argparse

    from apple_kit import cli

    parser = cli._Parser(prog=cli.PROG, add_help=False)
    sub = parser.add_subparsers(dest="group", required=True)
    mod.register(sub)
    return parser


def test_register_parses_asc_verbs_into_a_documented_namespace():
    """`apple signing profiles ensure <id>` parses to bundle_id/name/platform (and so on)."""
    parser = _group_parser()
    ns = parser.parse_args(["signing", "profiles", "ensure", "com.example.demo"])
    assert (ns.bundle_id, ns.name, ns.platform) == ("com.example.demo", None, "IOS")
    ns = parser.parse_args(["signing", "bundles", "register", "com.example.demo", "--name", "N"])
    assert (ns.bundle_id, ns.name, ns.platform) == ("com.example.demo", "N", "IOS")
    ns = parser.parse_args(["signing", "pipeline", "com.example.demo"])
    assert ns.bundle_ids == ["com.example.demo"]
    assert ns.caps == ["HEALTHKIT", "PUSH_NOTIFICATIONS"]


def test_register_group_rejects_unknown_command():
    """An unknown verb is rejected by the CLI parser (its _ParseError, surfaced as exit 2)."""
    from apple_kit import cli

    parser = _group_parser()
    with pytest.raises(cli._ParseError):
        parser.parse_args(["signing", "nope"])


def test_register_handler_returns_receipt_with_captured_stdout(monkeypatch):
    """A handler runs the cmd_* under redirect_stdout and folds the output into the Receipt."""
    parser = _group_parser()
    ns = parser.parse_args(["signing", "certs", "list"])
    monkeypatch.setattr(mod, "cmd_certs_list", lambda a: print("line one"))
    receipt = ns.handler(ns)
    assert isinstance(receipt, Receipt)
    assert receipt.command == "signing certs list"
    assert receipt.ok
    assert receipt.context["stdout"] == "line one\n"
    assert receipt.stages[0].status == "passed"


def test_register_handler_folds_system_exit_into_failed_stage(monkeypatch):
    """A SystemExit(str) becomes a failed stage carrying the message, not an exception."""
    parser = _group_parser()
    ns = parser.parse_args(["signing", "certs", "list"])

    def boom(args):
        print("partial")
        sys.exit("ASC API error 403 on GET /certificates")

    monkeypatch.setattr(mod, "cmd_certs_list", boom)
    receipt = ns.handler(ns)
    assert receipt.stages[0].status == "failed"
    assert "ASC API error 403" in receipt.stages[0].detail
    assert receipt.context["stdout"] == "partial\n"
    assert receipt.exit_code == 1


def test_register_handler_treats_missing_credentials_as_blocked(monkeypatch, asc_creds):
    """No ASC credentials is an unmet precondition: blocked (exit 2), never failed."""
    parser = _group_parser()
    ns = parser.parse_args(["signing", "certs", "list"])
    receipt = ns.handler(ns)
    assert receipt.stages[0].status == "blocked"
    assert "ASC credentials missing" in receipt.stages[0].detail
    assert receipt.exit_code == 2


def test_register_verify_without_project_is_blocked(tmp_path, monkeypatch):
    """`signing verify` with no apple.toml reports a blocked load stage."""
    parser = _group_parser()
    ns = parser.parse_args(["signing", "verify", str(tmp_path / "com.example.demo.app"),
                            "--project", str(tmp_path / "missing.toml")])
    receipt = ns.handler(ns)
    assert receipt.stages[0].status == "blocked"
    assert "missing.toml" in receipt.stages[0].detail


def test_main_still_builds_the_nested_original_tree(monkeypatch):
    """The module entry point keeps the original `python -m` style tree (setup/.../pipeline)."""
    called = []
    for name in dir(mod):
        if name.startswith("cmd_"):
            monkeypatch.setattr(mod, name, lambda ns, marker=name: called.append(marker))
    monkeypatch.setattr(sys, "argv", ["prog", "profiles", "ensure-adhoc", "com.example.demo"])
    mod.main()
    assert called == ["cmd_profiles_ensure_adhoc"]
