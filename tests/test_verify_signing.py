"""Tests for ``apple_kit.verify_signing``: profile decoding, profile/entitlement audits, app receipts."""

from __future__ import annotations

import plistlib
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from apple_kit import verify_signing as vs
from apple_kit.project import SigningAudit, parse_project
from apple_kit.receipt import Receipt

TEAM = "ABCDE12345"
OTHER_TEAM = "ZZZZZ99999"
BUNDLE = "com.example.demo"
NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


# --- helpers ------------------------------------------------------------------


def full_audit(**overrides) -> SigningAudit:
    data = {
        "expected_team": TEAM,
        "require_entitlements": ("com.apple.developer.healthkit",),
        "forbid_entitlements": ("com.apple.developer.associated-domains",),
        "profile_max_age_days": 365,
    }
    data.update(overrides)
    return SigningAudit(**data)


def make_profile(**overrides) -> dict:
    profile = {
        "TeamIdentifier": [TEAM],
        "AppIDName": "Demo",
        "CreationDate": datetime(2026, 1, 1, 0, 0, 0),  # naive, as plistlib returns
        "ExpirationDate": datetime(2027, 1, 1, 0, 0, 0),
        "Entitlements": {
            "application-identifier": f"{TEAM}.{BUNDLE}",
            "com.apple.developer.healthkit": True,
        },
    }
    profile.update(overrides)
    return profile


def codes(findings) -> list[str]:
    return [f.code for f in findings]


class Done:
    def __init__(self, returncode=0, stdout=b"", stderr=b""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeRunner:
    """``subprocess.run`` lookalike: records commands, answers by first-argument rule.

    The rule matches the executable's basename, so a hardened absolute path such as
    ``/usr/bin/security`` is answered by a rule written as ``["security"]``.
    """

    def __init__(self, answers):
        self.answers = answers
        self.calls: list[list[str]] = []

    @staticmethod
    def _matches(cmd, prefix) -> bool:
        if len(cmd) < len(prefix) or Path(str(cmd[0])).name != Path(str(prefix[0])).name:
            return False
        return list(cmd)[1:len(prefix)] == list(prefix)[1:]

    def __call__(self, cmd, capture_output=True, **kwargs):
        self.calls.append(list(cmd))
        for prefix, answer in self.answers:
            if self._matches(cmd, prefix):
                if isinstance(answer, Exception):
                    raise answer
                return answer
        return Done(returncode=2, stderr=b"unexpected command")


def cms_profile_runner(profile: dict) -> FakeRunner:
    return FakeRunner([(["openssl"], Done(stdout=plistlib.dumps(profile, fmt=plistlib.FMT_XML)))])


def codesign_runner(entitlements: dict) -> FakeRunner:
    return FakeRunner([
        (["codesign"], Done(stdout=b"Executable=/tmp/Demo.app/Demo\n" + plistlib.dumps(entitlements))),
        (["openssl"], Done(stdout=plistlib.dumps(make_profile()))),
    ])


PROJECT_TOML = f"""
schema = 1

[team]
id = "{TEAM}"

[apps.demo]
bundle = "{BUNDLE}"
dir = "apps/demo"
project = "Demo.xcodeproj"
scheme = "Demo"

[apps.demo.signing_audit]
expected_team = "{TEAM}"
require_entitlements = ["com.apple.developer.healthkit"]
forbid_entitlements = ["com.apple.developer.associated-domains"]
profile_max_age_days = 365

[apps.plain]
bundle = "com.example.plain"
dir = "apps/plain"
project = "Plain.xcodeproj"
scheme = "Plain"
"""


@pytest.fixture
def project(tmp_path):
    return parse_project(PROJECT_TOML, tmp_path / "apple.toml")


def make_app(tmp_path, profile: dict | None = None, name: str = "com.example.demo.app") -> Path:
    # an unslugged verify resolves the app by the bundle id in the .app directory name
    app_dir = tmp_path / name
    app_dir.mkdir()
    if profile is not None:
        (app_dir / "embedded.mobileprovision").write_bytes(plistlib.dumps(profile))
    return app_dir


# --- decode_profile -----------------------------------------------------------


def test_decode_profile_xml_is_parsed_directly(tmp_path):
    p = tmp_path / "x.mobileprovision"
    p.write_bytes(b"\n  " + plistlib.dumps(make_profile()))  # declaration must still parse
    assert vs.decode_profile(p)["TeamIdentifier"] == [TEAM]


def test_decode_profile_bplist_is_parsed_directly(tmp_path):
    p = tmp_path / "b.mobileprovision"
    p.write_bytes(plistlib.dumps(make_profile(), fmt=plistlib.FMT_BINARY))
    assert vs.decode_profile(p)["Entitlements"]["application-identifier"] == f"{TEAM}.{BUNDLE}"


def test_decode_profile_cms_falls_through_to_openssl(tmp_path):
    p = tmp_path / "cms.mobileprovision"
    p.write_bytes(b"\x30\x82CMS-BLOB")
    runner = cms_profile_runner(make_profile())
    assert vs.decode_profile(p, runner=runner)["TeamIdentifier"] == [TEAM]
    assert runner.calls[-1][0] == "openssl"
    assert runner.calls[-1][1:5] == ["smime", "-inform", "DER", "-verify"]


def test_decode_profile_uses_security_first_on_darwin(tmp_path, monkeypatch):
    p = tmp_path / "cms.mobileprovision"
    p.write_bytes(b"\x30\x82CMS-BLOB")
    monkeypatch.setattr(sys, "platform", "darwin")
    runner = FakeRunner([
        (["security"], Done(stdout=plistlib.dumps(make_profile()))),
        (["openssl"], Done(stdout=b"should not be reached")),
    ])
    assert vs.decode_profile(p, runner=runner)["TeamIdentifier"] == [TEAM]
    # the executable may be the hardened absolute path or, without it on disk, the bare name
    assert Path(runner.calls[0][0]).name == "security"
    assert runner.calls[0][1:] == ["cms", "-D", "-i", str(p)]
    assert len(runner.calls) == 1


def test_decode_profile_security_failure_falls_back_to_openssl(tmp_path, monkeypatch):
    p = tmp_path / "cms.mobileprovision"
    p.write_bytes(b"\x30\x82CMS-BLOB")
    monkeypatch.setattr(sys, "platform", "darwin")
    runner = FakeRunner([
        (["security"], Done(returncode=1, stderr=b"SecKeyVerifySignature failed")),
        (["openssl"], Done(stdout=plistlib.dumps(make_profile()))),
    ])
    assert vs.decode_profile(p, runner=runner)["TeamIdentifier"] == [TEAM]
    assert [Path(c[0]).name for c in runner.calls] == ["security", "openssl"]


def test_decode_profile_raises_when_every_decoder_fails(tmp_path):
    p = tmp_path / "bad.mobileprovision"
    p.write_bytes(b"\x30\x82junk")
    runner = FakeRunner([(["openssl"], Done(returncode=1, stderr=b"smime: bad input"))])
    with pytest.raises(ValueError) as e:
        vs.decode_profile(p, runner=runner)
    msg = str(e.value)
    assert "cannot decode provisioning profile" in msg
    assert "openssl exited 1" in msg


def test_decode_profile_raises_on_non_plist_output(tmp_path):
    p = tmp_path / "bad.mobileprovision"
    p.write_bytes(b"\x30\x82junk")
    runner = FakeRunner([(["openssl"], Done(stdout=b"not a plist at all"))])
    with pytest.raises(ValueError, match="cannot parse"):
        vs.decode_profile(p, runner=runner)


def test_decode_profile_raises_on_missing_file(tmp_path):
    with pytest.raises(ValueError, match="cannot read provisioning profile"):
        vs.decode_profile(tmp_path / "nope.mobileprovision")


def test_decode_profile_raises_on_runner_oserror(tmp_path):
    p = tmp_path / "cms.mobileprovision"
    p.write_bytes(b"\x30\x82CMS-BLOB")
    runner = FakeRunner([(["openssl"], FileNotFoundError("openssl"))])
    with pytest.raises(ValueError, match="exited 127"):
        vs.decode_profile(p, runner=runner)


# --- audit_profile: team ------------------------------------------------------


def test_audit_profile_clean_profile_has_no_findings():
    assert vs.audit_profile(make_profile(), full_audit(), BUNDLE, now=NOW) == []


def test_audit_profile_team_mismatch():
    profile = make_profile(TeamIdentifier=[OTHER_TEAM])
    findings = vs.audit_profile(profile, full_audit(), BUNDLE, now=NOW)
    assert codes(findings)[0] == "team-mismatch"
    assert findings[0].level == "error"
    assert OTHER_TEAM in findings[0].message and TEAM in findings[0].message
    # the application identifier still names the expected team, so only the team tuple is wrong
    assert codes(vs.audit_profile(make_profile(TeamIdentifier=[], Entitlements={
        "application-identifier": f"{TEAM}.{BUNDLE}",
        "com.apple.developer.healthkit": True}), full_audit(), BUNDLE, now=NOW)) == ["team-mismatch"]


def test_audit_profile_missing_team_identifier():
    profile = make_profile()
    del profile["TeamIdentifier"]
    assert "team-mismatch" in codes(vs.audit_profile(profile, full_audit(), BUNDLE, now=NOW))


def test_audit_profile_application_identifier_team_mismatch():
    ents = {"application-identifier": f"{OTHER_TEAM}.{BUNDLE}",
            "com.apple.developer.healthkit": True}
    profile = make_profile(Entitlements=ents)
    findings = vs.audit_profile(profile, full_audit(), BUNDLE, now=NOW)
    assert codes(findings) == ["team-mismatch", "app-id-mismatch"]
    assert findings[0].level == "error"


# --- audit_profile: application identifier ------------------------------------


@pytest.mark.parametrize("app_id,matches", [
    (f"{TEAM}.{BUNDLE}", True),
    (f"{TEAM}.*", True),
    (f"{TEAM}.com.example.*", True),
    (f"{TEAM}.com.example.demo.*", False),
    (f"{TEAM}.com.other.*", False),
    (f"{TEAM}.com.example.other", False),
    (f"{TEAM}.com.example.*.demo", False),
    (f"{TEAM}.{BUNDLE}.extra", False),
])
def test_audit_profile_application_identifier_matching(app_id, matches):
    profile = make_profile(Entitlements={"application-identifier": app_id,
                                         "com.apple.developer.healthkit": True})
    found = vs.audit_profile(profile, full_audit(), BUNDLE, now=NOW)
    assert ("app-id-mismatch" in codes(found)) is (not matches), app_id


def test_audit_profile_missing_application_identifier():
    profile = make_profile(Entitlements={"com.apple.developer.healthkit": True})
    assert codes(vs.audit_profile(profile, full_audit(), BUNDLE, now=NOW)) == ["app-id-mismatch"]


# --- audit_profile: dates -----------------------------------------------------


def test_audit_profile_expired_profile():
    profile = make_profile(ExpirationDate=datetime(2026, 5, 31, 0, 0, 0))
    findings = vs.audit_profile(profile, full_audit(), BUNDLE, now=NOW)
    assert codes(findings) == ["profile-expired"]
    assert findings[0].level == "error"


def test_audit_profile_naive_expiry_is_treated_as_utc():
    profile = make_profile(ExpirationDate=datetime(2026, 6, 1, 13, 0, 0))  # 1h after NOW (UTC)
    assert vs.audit_profile(profile, full_audit(), BUNDLE, now=NOW) == []
    profile["ExpirationDate"] = datetime(2026, 6, 1, 11, 0, 0)  # 1h before NOW
    assert codes(vs.audit_profile(profile, full_audit(), BUNDLE, now=NOW)) == ["profile-expired"]


def test_audit_profile_aware_expiry_converted_to_utc():
    tz = timezone(timedelta(hours=5))
    profile = make_profile(ExpirationDate=datetime(2026, 6, 1, 16, 30, 0, tzinfo=tz))  # 11:30 UTC
    assert codes(vs.audit_profile(profile, full_audit(), BUNDLE, now=NOW)) == ["profile-expired"]


def test_audit_profile_default_now_is_aware_utc():
    # a profile expiring in the far future passes regardless of the wall clock
    profile = make_profile(ExpirationDate=datetime(2999, 1, 1), CreationDate=datetime(2998, 12, 1))
    assert vs.audit_profile(profile, full_audit(), BUNDLE) == []


def test_audit_profile_stale_creation_date_warns():
    profile = make_profile(CreationDate=datetime(2024, 1, 1))
    findings = vs.audit_profile(profile, full_audit(), BUNDLE, now=NOW)
    assert codes(findings) == ["profile-stale"]
    assert findings[0].level == "warn"


def test_audit_profile_fresh_creation_date_is_clean():
    profile = make_profile(CreationDate=NOW - timedelta(days=364))
    assert vs.audit_profile(profile, full_audit(), BUNDLE, now=NOW) == []


def test_audit_profile_stale_threshold_is_configurable():
    profile = make_profile(CreationDate=NOW - timedelta(days=40))
    assert vs.audit_profile(profile, full_audit(), BUNDLE, now=NOW) == []
    assert codes(vs.audit_profile(profile, full_audit(profile_max_age_days=30), BUNDLE, now=NOW)) == ["profile-stale"]


# --- entitlements -------------------------------------------------------------


def test_audit_entitlements_missing_required_key():
    findings = vs.audit_entitlements({}, full_audit())
    assert codes(findings) == ["entitlement-missing"]
    assert findings[0].level == "error"
    assert "com.apple.developer.healthkit" in findings[0].message


def test_audit_entitlements_present_required_key_passes():
    assert vs.audit_entitlements({"com.apple.developer.healthkit": False}, full_audit()) == []


def test_audit_entitlements_forbidden_key_present():
    ents = {"com.apple.developer.healthkit": True, "com.apple.developer.associated-domains": []}
    findings = vs.audit_entitlements(ents, full_audit())
    assert codes(findings) == ["entitlement-forbidden"]
    assert "com.apple.developer.associated-domains" in findings[0].message


def test_audit_entitlements_reports_every_offender():
    audit = full_audit(require_entitlements=("a", "b"), forbid_entitlements=("c",))
    findings = vs.audit_entitlements({"c": 1}, audit)
    assert [(f.code, f.message.split("'")[1]) for f in findings] == [
        ("entitlement-missing", "a"), ("entitlement-missing", "b"), ("entitlement-forbidden", "c"),
    ]


def test_audit_entitlements_empty_requirements_are_clean():
    audit = SigningAudit(expected_team=TEAM)
    assert vs.audit_entitlements({"anything": 1}, audit) == []


def test_audit_profile_entitlement_findings():
    ents = {"application-identifier": f"{TEAM}.{BUNDLE}", "com.apple.developer.associated-domains": []}
    findings = vs.audit_profile(make_profile(Entitlements=ents), full_audit(), BUNDLE, now=NOW)
    assert codes(findings) == ["entitlement-missing", "entitlement-forbidden"]


def test_finding_is_frozen_and_serialisable():
    f = vs.Finding("warn", "profile-stale", "old")
    with pytest.raises(Exception):
        f.level = "error"  # type: ignore[misc]
    assert f.as_dict() == {"level": "warn", "code": "profile-stale", "message": "old"}


# --- verify_app ---------------------------------------------------------------


def test_verify_app_clean_app_passes(project, tmp_path):
    app_dir = make_app(tmp_path, make_profile())
    receipt = vs.verify_app(app_dir, project, "demo", now=NOW,
                            runner=codesign_runner({"com.apple.developer.healthkit": True}))
    assert isinstance(receipt, Receipt)
    assert receipt.ok and receipt.exit_code == 0
    names = [s.name for s in receipt.stages]
    assert names == ["load", "profile", "profile-audit", "codesign", "entitlements", "summary"]
    assert all(s.status == "passed" for s in receipt.stages)
    assert receipt.context["bundle"] == BUNDLE


def test_verify_app_profile_error_fails_but_still_checks_codesign(project, tmp_path):
    profile = make_profile(TeamIdentifier=[OTHER_TEAM])
    app_dir = make_app(tmp_path, profile)
    runner = codesign_runner({"com.apple.developer.healthkit": True})
    receipt = vs.verify_app(app_dir, project, "demo", now=NOW, runner=runner)
    statuses = {s.name: s.status for s in receipt.stages}
    assert statuses["profile"] == "passed"
    assert statuses["profile-audit"] == "failed"
    assert statuses["codesign"] == "passed"
    assert statuses["summary"] == "failed"
    assert not receipt.ok and receipt.exit_code == 1
    assert any(c[0] == "codesign" for c in runner.calls)


def test_verify_app_entitlement_error_fails(project, tmp_path):
    app_dir = make_app(tmp_path, make_profile())
    receipt = vs.verify_app(app_dir, project, "demo", now=NOW, runner=codesign_runner({}))
    assert {s.name: s.status for s in receipt.stages}["entitlements"] == "failed"
    audit = next(s for s in receipt.stages if s.name == "entitlements")
    assert "entitlement-missing" in audit.detail


def test_verify_app_warnings_alone_pass(project, tmp_path):
    app_dir = make_app(tmp_path, make_profile(CreationDate=datetime(2024, 1, 1)))
    receipt = vs.verify_app(app_dir, project, "demo", now=NOW,
                            runner=codesign_runner({"com.apple.developer.healthkit": True}))
    assert receipt.ok
    audit_stage = next(s for s in receipt.stages if s.name == "profile-audit")
    assert audit_stage.status == "passed"
    assert audit_stage.data["warnings"] == 1 and audit_stage.data["errors"] == 0


def test_verify_app_without_signing_audit_is_blocked(project, tmp_path):
    app_dir = make_app(tmp_path, make_profile())
    receipt = vs.verify_app(app_dir, project, "plain")
    assert receipt.stages[0].status == "blocked"
    assert receipt.stages[0].detail == "no signing_audit configured"
    assert receipt.exit_code == 2


def test_verify_app_missing_signature_audit_when_slug_omitted(tmp_path):
    toml = PROJECT_TOML.split("[apps.demo.signing_audit]")[0] + PROJECT_TOML.split(
        "profile_max_age_days = 365")[1]
    project = parse_project(toml, tmp_path / "apple.toml")
    receipt = vs.verify_app(make_app(tmp_path, make_profile()), project, "demo")
    assert receipt.stages[0].status == "blocked"


def test_verify_app_derives_app_from_app_dir_name(project, tmp_path):
    app_dir = make_app(tmp_path, make_profile())
    receipt = vs.verify_app(app_dir, project, None, now=NOW,
                            runner=codesign_runner({"com.apple.developer.healthkit": True}))
    assert receipt.ok
    assert receipt.stages[0].data["app"] == "demo"


def test_verify_app_unknown_slug_without_matching_dir_is_blocked(project, tmp_path):
    app_dir = tmp_path / "com.example.other.app"
    app_dir.mkdir()
    receipt = vs.verify_app(app_dir, project, None)
    assert receipt.stages[0].status == "blocked"
    assert "cannot identify the app" in receipt.stages[0].detail


def test_verify_app_not_a_directory_fails(project, tmp_path):
    receipt = vs.verify_app(tmp_path / "com.example.demo.app", project, "demo")
    assert receipt.stages[0].status == "failed"
    assert "is not an .app directory" in receipt.stages[0].detail


def test_verify_app_missing_embedded_profile_is_blocked(project, tmp_path):
    receipt = vs.verify_app(make_app(tmp_path), project, "demo")
    statuses = {s.name: s.status for s in receipt.stages}
    assert statuses["load"] == "passed"
    assert statuses["profile"] == "blocked"
    assert "no embedded.mobileprovision" in receipt.stages[1].detail
    assert receipt.exit_code == 2


def test_verify_app_undecodable_profile_fails(project, tmp_path):
    app_dir = make_app(tmp_path)
    (app_dir / "embedded.mobileprovision").write_bytes(b"\x30\x82junk")
    runner = FakeRunner([(["openssl"], Done(returncode=1, stderr=b"bad"))])
    receipt = vs.verify_app(app_dir, project, "demo", runner=runner)
    assert {s.name: s.status for s in receipt.stages}["profile"] == "failed"
    assert "ValueError" in receipt.stages[1].detail


def test_verify_app_codesign_without_entitlements_fails(project, tmp_path):
    app_dir = make_app(tmp_path, make_profile())
    runner = FakeRunner([(["codesign"], Done(returncode=1, stderr=b"code object is not signed"))])
    receipt = vs.verify_app(app_dir, project, "demo", now=NOW, runner=runner)
    codesign = next(s for s in receipt.stages if s.name == "codesign")
    assert codesign.status == "failed"
    assert "code object is not signed" in codesign.detail


def test_verify_app_codesign_darwin_prints_plist_to_stderr(project, tmp_path):
    # real `codesign -d --entitlements :-` writes the plist to stderr on some versions
    app_dir = make_app(tmp_path, make_profile())
    ents = plistlib.dumps({"com.apple.developer.healthkit": True})
    runner = FakeRunner([(["codesign"], Done(returncode=0, stdout=b"", stderr=ents))])
    receipt = vs.verify_app(app_dir, project, "demo", now=NOW, runner=runner)
    stages = [(s.name, s.status, s.detail[:60]) for s in receipt.stages]
    assert stages == [("load", "passed", ""), ("profile", "passed", ""),
                      ("profile-audit", "passed", ""), ("codesign", "passed", ""),
                      ("entitlements", "passed", ""), ("summary", "passed", "")], (stages, sys.platform)
    stage = next(s for s in receipt.stages if s.name == "codesign")
    assert "com.apple.developer.healthkit" in stage.data["entitlements"]


def test_verify_app_codesign_without_runner_on_linux_is_blocked(project, tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    app_dir = make_app(tmp_path, make_profile())
    receipt = vs.verify_app(app_dir, project, "demo", now=NOW)
    codesign = next(s for s in receipt.stages if s.name == "codesign")
    assert codesign.status == "blocked"
    assert "codesign is unavailable" in codesign.detail
    assert receipt.exit_code == 2


def test_verify_app_receipt_is_json_serialisable(project, tmp_path):
    import json

    app_dir = make_app(tmp_path, make_profile())
    receipt = vs.verify_app(app_dir, project, "demo", now=NOW,
                            runner=codesign_runner({"com.apple.developer.healthkit": True}))
    data = json.loads(receipt.to_json())
    assert data["command"] == "signing verify demo"
    assert data["ok"] is True
    # never the profile body itself, only paths and findings
    blob = receipt.to_json()
    assert "CreationDate" not in blob and "ExpirationDate" not in blob


def test_wildcard_keeps_literal_separator():
    profile = make_profile(Entitlements={"application-identifier": f"{TEAM}.com.example.*",
                                         "com.apple.developer.healthkit": True})
    found = vs.audit_profile(profile, full_audit(), "com.exampleother.demo", now=NOW)
    assert "app-id-mismatch" in codes(found)
