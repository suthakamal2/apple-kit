"""`apple signing devices sync`: reconcile Mac-connected devices with ASC registrations.

No real xcrun, no network: ``subprocess.run`` is faked to write a devicectl-style
device list, and the ASC HTTP helpers are patched at module boundary.
"""

from __future__ import annotations

import json

import pytest

from apple_kit import cli
from apple_kit import receipt as receipt_mod
from apple_kit import signing

PHONE_JSON = {
    "result": {
        "devices": [
            {"identifier": "UDID-ALREADY-REGISTERED",
             "name": "Test Phone", "platform": "IOS", "deviceType": "phone"},
            {"identifier": "UDID-NEW",
             "name": "Test iPhone", "platform": "IOS", "deviceType": "phone"},
            {"identifier": "SIM-1", "name": "-booted sim", "platform": "IOS",
             "deviceType": "simulator"},
        ],
    },
}


@pytest.fixture(autouse=True)
def isolated_evidence(tmp_path, monkeypatch):
    """Keep receipts out of the real ``~/Library/Logs`` tree."""
    monkeypatch.setattr(receipt_mod, "EVIDENCE_ROOT", tmp_path / "evidence")
    return tmp_path


def fake_devicectl(monkeypatch, payload=PHONE_JSON, writes=True):
    """``xcrun devicectl list devices --json-output <f>`` writes ``payload`` to <f>."""
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        out_file = cmd[cmd.index("--json-output") + 1]
        if writes:
            with open(out_file, "w", encoding="utf-8") as f:
                json.dump(payload, f)
        return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(signing.subprocess, "run", run)
    # Not macOS in CI: pretend it is, with devicectl available.
    monkeypatch.setattr(signing.sys, "platform", "darwin")
    monkeypatch.setattr(signing.shutil, "which", lambda name: f"/usr/bin/{name}")
    return calls


def registered_devices(monkeypatch):
    monkeypatch.setattr(
        signing, "_all_pages",
        lambda path: [
            {"id": "D1", "attributes": {"udid": "UDID-ALREADY-REGISTERED",
                                        "name": "Test Phone", "platform": "IOS",
                                        "status": "Enabled"}},
        ],
    )


def receipt_payload(capsys):
    payload = json.loads(capsys.readouterr().out)
    return payload, payload["stages"][0]["data"]["result"]


def test_sync_dry_run_lists_registers_and_missing(monkeypatch, capsys):
    """Dry run classifies devices; no POST is sent, connected/registered/missing listed."""
    fake_devicectl(monkeypatch)
    registered_devices(monkeypatch)
    posts = []
    monkeypatch.setattr(signing, "_request", lambda method, path, body=None: posts.append((method, path)))
    code = cli.main(["--json", "signing", "devices", "sync"])
    payload, out = receipt_payload(capsys)
    assert code == 0
    assert payload["stages"][0]["status"] == "passed"
    assert [c["udid"] for c in out["connected"]] == \
        ["UDID-ALREADY-REGISTERED", "UDID-NEW"]  # the simulator is ignored
    assert [d["udid"] for d in out["registered"]] == ["UDID-ALREADY-REGISTERED"]
    assert [d["udid"] for d in out["missing"]] == ["UDID-NEW"]
    assert out["registered_now"] == []
    assert posts == []  # dry run: no POST anywhere


def test_sync_apply_registers_missing_devices(monkeypatch, capsys):
    """--apply routes each missing device through the idempotent register path."""
    fake_devicectl(monkeypatch)
    registered_devices(monkeypatch)
    seen = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({
                "data": {"id": "D9", "attributes": {
                    "udid": "UDID-NEW", "name": "Test iPhone",
                    "platform": "IOS", "status": "Enabled"}},
            }).encode()

    def fake_urlopen(req):
        seen.append((req.method, json.loads(req.data.decode())["data"]["attributes"]))
        return _Resp()

    monkeypatch.setattr(signing.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(signing, "_jwt_token", lambda: "jwt")
    code = cli.main(["--json", "signing", "devices", "sync", "--apply"])
    payload, out = receipt_payload(capsys)
    assert code == 0
    assert (out["registered_now"][0]["udid"], out["registered_now"][0]["device_id"]) == \
        ("UDID-NEW", "D9")
    # `missing` keeps the pre-apply classification; registered_now records the POSTs.
    assert all(d["udid"] == "UDID-NEW" for d in out["missing"])
    assert seen and seen[0][0] == "POST"
    assert seen[0][1]["udid"] == "UDID-NEW" and seen[0][1]["platform"] == "IOS"


def test_sync_apply_platform_filter(monkeypatch, capsys):
    """--platform restricts both the connected list and the ASC lookup."""
    fake_devicectl(monkeypatch, payload={
        "result": {"devices": [
            {"identifier": "UDID-MAC", "name": "Mac studio", "platform": "MACOS",
             "deviceType": "mac"},
        ]},
    })
    monkeypatch.setattr(signing, "_all_pages", lambda path: [])
    monkeypatch.setattr(signing.urllib.request, "urlopen", lambda req: (_ for _ in ()).throw(AssertionError("no POST")))
    monkeypatch.setattr(signing, "_jwt_token", lambda: "jwt")
    code = cli.main(["--json", "signing", "devices", "sync", "--apply", "--platform", "IOS"])
    _, out = receipt_payload(capsys)
    assert code == 0
    assert out["connected"] == []  # the macOS device was filtered out


def test_sync_blocked_without_devicectl(monkeypatch, capsys):
    """No macOS devicectl is a blocked receipt, never a traceback or a failure."""
    monkeypatch.setattr(signing.shutil, "which", lambda name: None)
    monkeypatch.setattr(signing.subprocess, "run",
                        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("no subprocess")))
    code = cli.main(["--json", "signing", "devices", "sync"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["stages"][0]["status"] == "blocked"
    assert "devicectl" in payload["stages"][0]["detail"]


def test_sync_blocked_without_asc_credentials(monkeypatch, capsys):
    """Missing ASC creds are a blocked receipt (the standard signing blocked path)."""
    fake_devicectl(monkeypatch)
    monkeypatch.setattr(signing.project_mod, "asc_issuer", lambda *a, **kw: "")
    monkeypatch.setattr(signing.project_mod, "asc_key_id", lambda *a, **kw: "")
    code = cli.main(["--json", "signing", "devices", "sync"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["stages"][0]["status"] == "blocked"
    assert "ASC credentials missing" in payload["stages"][0]["detail"]


def test_register_duplicate_looks_up_the_requested_platform(monkeypatch):
    """A 409 for a non-iOS device must be resolved against that platform's device list."""
    import io
    import urllib.error

    def conflict(req):
        raise urllib.error.HTTPError(req.full_url, 409, "Conflict", {}, io.BytesIO(b"{}"))

    seen = []

    def pages(path):
        seen.append(path)
        return [{"id": "D1", "attributes": {"udid": "MAC-UDID", "platform": "MAC_OS"}}]

    monkeypatch.setattr(signing.urllib.request, "urlopen", conflict)
    monkeypatch.setattr(signing, "_jwt_token", lambda: "t")
    monkeypatch.setattr(signing, "_all_pages", pages)
    out = signing._register_device("MAC-UDID", "Test Mac", "MAC_OS")
    assert seen == ["/devices?filter[platform]=MAC_OS&limit=200"]
    assert out
