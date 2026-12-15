"""Tests for ``apple_kit.bridge``: argument handling, request/response framing and validation.

Everything runs offline: ``aqua.run`` and the subprocess helpers are faked, and profiles live in ``tmp_path``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from apple_kit import aqua, bridge


def R(rc: int = 0, out: str = "", err: str = "", timed_out: bool = False) -> aqua.Result:
    return aqua.Result(rc=rc, stdout=out, stderr=err, duration_s=0.1, domain="Aqua", timed_out=timed_out)


SRV = 'device-a._remotepairing._tcp SRV 0 0 49152 device-a.local.'
SRV_COLLIDED = 'device-a._remotepairing._tcp SRV 0 0 49153 device-a-2.local.'
TXT = ('device-a._remotepairing._tcp TXT "identifier=ABCD" "authTag=deadbeef" '
       '"ver=26" "minVer=8" "flags=0"')


# --- defaults and constants ---------------------------------------------------------------------------

def test_primary_device_defaults_ship_empty():
    """Nothing device-specific ships: the built-in fallback table is empty."""
    assert bridge.PRIMARY_DEVICE_DEFAULTS == {}


def test_wait_constants():
    assert bridge.READY_WAIT_S == 60
    assert bridge.UP_TIMEOUT_S == 90
    assert bridge.DERP_RECONNECT_WAIT_S == 3


def test_profiles_path_is_under_library_application_support():
    assert bridge.PROFILES_PATH.parts[-2:] == ("RoamRun", "profiles.json")


# --- parse_dns_sd_zone ---------------------------------------------------------------------------------

def test_parse_dns_sd_zone_basic_record():
    records = bridge.parse_dns_sd_zone(f"{SRV}\n{TXT}\n")
    assert list(records) == ["device-a.local"]
    record = records["device-a.local"]
    assert record["id"] == "ABCD"
    assert record["instanceName"] == "device-a"
    assert record["remotePairingPort"] == 49152
    assert record["bonjourHost"] == "device-a.local"
    assert record["txt"] == {"identifier": "ABCD", "authTag": "deadbeef", "ver": "26",
                             "minVer": "8", "flags": "0"}


def test_parse_dns_sd_zone_defaults_missing_txt_fields():
    txt = 'device-a._remotepairing._tcp TXT "identifier=ABCD" "authTag=x"'
    record = bridge.parse_dns_sd_zone(f"{SRV}\n{txt}\n")["device-a.local"]
    assert record["txt"]["ver"] == "26" and record["txt"]["minVer"] == "8"
    assert record["txt"]["flags"] == "0"


def test_parse_dns_sd_zone_skips_comments_and_blanks():
    output = f"; comment line\n\n   \n{SRV}\n; another\n{TXT}\n"
    assert list(bridge.parse_dns_sd_zone(output)) == ["device-a.local"]


def test_parse_dns_sd_zone_empty_output():
    assert bridge.parse_dns_sd_zone("") == {}
    assert bridge.parse_dns_sd_zone(None) == {}


def test_parse_dns_sd_zone_requires_authtag():
    """A TXT record without authTag is not a usable pairing record."""
    txt = 'device-a._remotepairing._tcp TXT "identifier=ABCD"'
    assert bridge.parse_dns_sd_zone(f"{SRV}\n{txt}\n") == {}


def test_parse_dns_sd_zone_skips_roamrun_local_hosts():
    srv = "device-a._remotepairing._tcp SRV 0 0 49152 device-a.roamrun.local."
    assert bridge.parse_dns_sd_zone(f"{srv}\n{TXT}\n") == {}


def test_parse_dns_sd_zone_without_srv_is_empty():
    assert bridge.parse_dns_sd_zone(TXT) == {}


def test_parse_dns_sd_zone_instance_falls_back_to_name_without_identifier():
    txt = 'device-a._remotepairing._tcp TXT "authTag=x"'
    assert bridge.parse_dns_sd_zone(f"{SRV}\n{txt}\n")["device-a.local"]["id"] == "device-a"


def test_parse_dns_sd_zone_trailing_semicolon_comment():
    line = "device-a._remotepairing._tcp SRV 0 0 49152 device-a.local. ; why"
    assert bridge.parse_dns_sd_zone(f"{line}\n{TXT}\n")["device-a.local"]["remotePairingPort"] == 49152


# --- _canonical_bonjour_host ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("device-a.local.", "device-a.local"),
    ("DEVICE-A.LOCAL", "device-a.local"),
    ("device-a-2.local", "device-a.local"),
    ("device-a-17.local.", "device-a.local"),
    ("device-a.example.com", "device-a.example.com"),
])
def test_canonical_bonjour_host(raw, expected):
    assert bridge._canonical_bonjour_host(raw) == expected


def test_canonical_host_collided_name_still_matches_record():
    """A mDNS collision suffix is normalised away, so the record is keyed by the canonical host."""
    records = bridge.parse_dns_sd_zone(f"{SRV_COLLIDED}\n{TXT}\n")
    assert list(records) == ["device-a.local"]
    assert records["device-a.local"]["bonjourHost"] == "device-a-2.local"


# --- _entries / _load_profiles --------------------------------------------------------------------------

def test_entries_parses_json_list():
    assert bridge._entries(R(out='[{"name": "a"}, 3]')) == [{"name": "a"}]


@pytest.mark.parametrize("out", ["", "not json", '{"name": "a"}', "null", "3"])
def test_entries_non_list_gives_empty(out):
    assert bridge._entries(R(out=out)) == []


def test_load_profiles_missing_file(tmp_path):
    assert bridge._load_profiles(tmp_path / "absent.json") == []


def test_load_profiles_filters_non_dicts(tmp_path):
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps([{"displayName": "a"}, 1, "x", None]))
    assert bridge._load_profiles(path) == [{"displayName": "a"}]


def test_load_profiles_bad_json(tmp_path):
    path = tmp_path / "profiles.json"
    path.write_text("{oops")
    assert bridge._load_profiles(path) == []


def test_load_profiles_object_not_list(tmp_path):
    path = tmp_path / "profiles.json"
    path.write_text('{"displayName": "a"}')
    assert bridge._load_profiles(path) == []


# --- binary discovery -----------------------------------------------------------------------------------

def test_binary_prefers_path_lookup(monkeypatch):
    monkeypatch.setattr(bridge.shutil, "which", lambda name: "/opt/tools/roamrun")
    assert bridge.binary() == "/opt/tools/roamrun"


def test_binary_falls_back_to_candidates(monkeypatch, tmp_path):
    found = tmp_path / "roamrun"
    found.write_text("")
    monkeypatch.setattr(bridge.shutil, "which", lambda name: None)
    monkeypatch.setattr(bridge, "CANDIDATES", (tmp_path / "absent", found))
    assert bridge.binary() == str(found)


def test_binary_absent_is_none(monkeypatch, tmp_path):
    monkeypatch.setattr(bridge.shutil, "which", lambda name: None)
    monkeypatch.setattr(bridge, "CANDIDATES", (tmp_path / "a", tmp_path / "b"))
    assert bridge.binary() is None


# --- request/response framing through aqua ---------------------------------------------------------------

def test_profile_for_requires_udid_and_binary(monkeypatch):
    monkeypatch.setattr(bridge, "binary", lambda: None)
    monkeypatch.setattr(aqua, "run", lambda *a, **k: pytest.fail("no aqua call without a binary"))
    assert bridge.profile_for("0000-1") is None
    monkeypatch.setattr(bridge, "binary", lambda: "/rr")
    assert bridge.profile_for(None) is None


def test_profile_for_argv_and_lookup_by_udid(monkeypatch):
    calls = []

    def run(cmd, **kw):
        calls.append((cmd, kw))
        return R(out=json.dumps([{"name": "Device A", "udid": "0000-1"},
                                 {"name": "Device B", "udid": "0000-2"}]))

    monkeypatch.setattr(bridge, "binary", lambda: "/rr")
    monkeypatch.setattr(aqua, "run", run)
    assert bridge.profile_for("0000-2") == "Device B"
    assert calls == [(["/rr", "devices", "--json"], {"timeout": 30})]


def test_profile_for_unknown_udid_is_none(monkeypatch):
    monkeypatch.setattr(bridge, "binary", lambda: "/rr")
    monkeypatch.setattr(aqua, "run", lambda *a, **k: R(out="[]"))
    assert bridge.profile_for("0000-9") is None


def test_up_without_binary_reports_not_installed(monkeypatch):
    monkeypatch.setattr(bridge, "binary", lambda: None)
    assert bridge.up("dev") == {"name": "dev", "ready": False, "status": "roamrun not installed"}


def test_up_frames_status_request_and_merges_entry(monkeypatch):
    calls = []

    def run(cmd, **kw):
        calls.append((cmd, kw))
        if cmd[1] == "up":
            return R()
        return R(out=json.dumps([{"name": "dev", "status": "Ready", "network": "lan"}]))

    monkeypatch.setattr(bridge, "binary", lambda: "/rr")
    monkeypatch.setattr(aqua, "run", run)
    state = bridge.up("dev", wait=20)
    assert calls[0] == (["/rr", "up", "dev", "-d"], {"timeout": bridge.UP_TIMEOUT_S})
    assert calls[1] == (["/rr", "status", "dev", "--wait", "20", "--json"], {"timeout": 80})
    assert state == {"name": "dev", "status": "Ready", "network": "lan", "ready": True}


def test_up_not_ready_when_status_exits_nonzero(monkeypatch):
    monkeypatch.setattr(bridge, "binary", lambda: "/rr")

    def run(cmd, **kw):
        if cmd[1] == "up":
            return R()
        return R(rc=1, out=json.dumps([{"name": "dev", "status": "Waiting"}]))

    monkeypatch.setattr(aqua, "run", run)
    assert bridge.up("dev")["ready"] is False


def test_up_restarts_a_stuck_bridge(monkeypatch):
    calls = []

    def run(cmd, **kw):
        calls.append(list(cmd))
        if cmd[1] == "up":
            return R(rc=1, err="needs attention: run roamrun down first")
        return R(out="[]")

    monkeypatch.setattr(bridge, "binary", lambda: "/rr")
    monkeypatch.setattr(bridge, "_wake_tailscale_peer", lambda name: calls.append(["wake", name]))
    monkeypatch.setattr(bridge, "_kill_conflicting_roamrun", lambda name, text: calls.append(["kill", name]))
    monkeypatch.setattr(aqua, "run", run)
    bridge.up("dev")
    assert calls == [["/rr", "up", "dev", "-d"], ["wake", "dev"], ["kill", "dev"],
                     ["/rr", "down", "dev"], ["/rr", "up", "dev", "-d"],
                     ["/rr", "status", "dev", "--wait", "60", "--json"]]


# --- _needs_bridge_restart ------------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("", False),
    ("Ready for Xcode", False),
    ("Standing aside on this network", False),
    ("needs attention", True),
    ("Needs Attention", True),
    ("Another RoamRun process is already bridging", True),
    ("needs attention\nReady for Xcode", False),
    ("run roamrun down then retry", True),
])
def test_needs_bridge_restart(text, expected):
    assert bridge._needs_bridge_restart(text) is expected


def test_needs_bridge_restart_none_is_false():
    assert bridge._needs_bridge_restart(None) is False


def test_conflict_pid_regex_extracts_pid():
    text = "Another RoamRun process (pid 4321) is already bridging dev"
    assert bridge._CONFLICT_PID_RE.findall(text) == ["4321"]


# --- state decisions --------------------------------------------------------------------------------------

def test_should_update_endpoint_change():
    prof = {"remotePairingPort": 1, "bonjourHost": "a.local", "txt": {"authTag": "t"}}
    record = {"remotePairingPort": 2, "bonjourHost": "a.local", "txt": {"authTag": "t"}, "id": "x",
              "instanceName": "a"}
    assert bridge._should_update_existing_profile(prof, record, "out", False) is True


def test_should_update_without_auth_tag():
    prof = {"remotePairingPort": 1, "bonjourHost": "a.local", "txt": {}}
    record = {"remotePairingPort": 1, "bonjourHost": "a.local", "txt": {"authTag": "t"}}
    assert bridge._should_update_existing_profile(prof, record, "out", False) is True


def test_should_update_pairing_rejected():
    prof = {"remotePairingPort": 1, "bonjourHost": "a.local", "txt": {"authTag": "t"}}
    record = {"remotePairingPort": 1, "bonjourHost": "a.local", "txt": {"authTag": "t"}}
    assert bridge._should_update_existing_profile(prof, record, None, True) is True


def test_should_update_unchanged_offline_is_false():
    prof = {"remotePairingPort": 1, "bonjourHost": "a.local", "txt": {"authTag": "t"}}
    record = {"remotePairingPort": 1, "bonjourHost": "a.local", "txt": {"authTag": "t"}}
    assert bridge._should_update_existing_profile(prof, record, None, False) is False


def test_should_update_id_rotation_only_when_live():
    prof = {"id": "old", "instanceName": "a", "remotePairingPort": 1, "bonjourHost": "a.local",
            "txt": {"authTag": "t"}}
    record = {"id": "new", "instanceName": "a", "remotePairingPort": 1, "bonjourHost": "a.local",
              "txt": {"authTag": "t"}}
    assert bridge._should_update_existing_profile(prof, record, "live output", False) is True
    assert bridge._should_update_existing_profile(prof, record, None, False) is False


def test_find_existing_profile_idx_by_canonical_host():
    existing = [{"bonjourHost": "A.local."}, {"bonjourHost": "b-2.local"}]
    assert bridge._find_existing_profile_idx(existing, "a.local") == 0
    assert bridge._find_existing_profile_idx(existing, "b.local") == 1
    assert bridge._find_existing_profile_idx(existing, "c.local") is None


def test_find_existing_profile_idx_skips_missing_host():
    assert bridge._find_existing_profile_idx([{"displayName": "x"}], "c.local") is None


# --- sync_bonjour_profiles --------------------------------------------------------------------------------

def test_sync_without_discovery_writes_nothing(tmp_path, monkeypatch):
    target = tmp_path / "profiles.json"
    monkeypatch.setattr(bridge, "binary", lambda: None)
    assert bridge.sync_bonjour_profiles(target, dns_sd_output="") == []
    assert not target.exists()


def test_sync_ignores_unknown_hosts(tmp_path, monkeypatch):
    target = tmp_path / "profiles.json"
    monkeypatch.setattr(bridge, "binary", lambda: None)
    assert bridge.sync_bonjour_profiles(target, dns_sd_output=f"{SRV}\n{TXT}\n") == []
    assert not target.exists()


def test_sync_updates_existing_profile_endpoint(tmp_path, monkeypatch):
    target = tmp_path / "profiles.json"
    target.write_text(json.dumps([{"displayName": "Device A", "bonjourHost": "device-a.local",
                                   "remotePairingPort": 1, "txt": {}}]))
    monkeypatch.setattr(bridge, "binary", lambda: None)
    names = bridge.sync_bonjour_profiles(target, dns_sd_output=f"{SRV}\n{TXT}\n")
    assert names == ["Device A"]
    saved = json.loads(target.read_text())
    assert saved[0]["remotePairingPort"] == 49152
    assert saved[0]["txt"]["authTag"] == "deadbeef"


def test_sync_discovers_configured_primary_device(tmp_path, monkeypatch):
    target = tmp_path / "profiles.json"
    monkeypatch.setattr(bridge, "PRIMARY_DEVICE_DEFAULTS", {
        "device-a.local": {"displayName": "Device A", "bonjourHost": "device-a.local",
                           "providerID": "tailscale", "providerHostName": "device-a",
                           "providerIP": "100.64.0.1", "udid": "0000-1", "deviceType": "iPhone"},
    })
    monkeypatch.setattr(bridge, "binary", lambda: None)
    names = bridge.sync_bonjour_profiles(target, dns_sd_output=f"{SRV}\n{TXT}\n")
    assert names == ["Device A"]
    saved = json.loads(target.read_text())
    assert saved[0]["udid"] == "0000-1" and saved[0]["providerIP"] == "100.64.0.1"
    assert saved[0]["serviceType"] == "_remotepairing._tcp" and saved[0]["domain"] == "local"


# --- main() argument parsing ------------------------------------------------------------------------------

def test_main_sync_only_does_not_need_binary(monkeypatch):
    monkeypatch.setattr(bridge, "sync_bonjour_profiles", lambda **kw: [])
    monkeypatch.setattr(bridge, "binary", lambda: None)
    assert bridge.main(["--sync-only"]) == 0


def test_main_ensure_all_prints_summary(monkeypatch, capsys):
    summary = {"all_ready": True, "bridges": {}}
    monkeypatch.setattr(bridge, "ensure_all", lambda wait: summary)
    assert bridge.main(["--ensure-all", "--wait", "7"]) == 0
    assert json.loads(capsys.readouterr().out) == summary


def test_main_without_binary_reports_missing(monkeypatch, capsys):
    monkeypatch.setattr(bridge, "sync_bonjour_profiles", lambda **kw: [])
    monkeypatch.setattr(bridge, "binary", lambda: None)
    assert bridge.main(["--udid", "0000-1"]) == 1
    assert "roamrun not installed" in capsys.readouterr().err


def test_main_unknown_udid_reports_missing_profile(monkeypatch, capsys):
    monkeypatch.setattr(bridge, "sync_bonjour_profiles", lambda **kw: [])
    monkeypatch.setattr(bridge, "binary", lambda: "/rr")
    monkeypatch.setattr(bridge, "profile_for", lambda udid: None)
    assert bridge.main(["--udid", "0000-1"]) == 1
    assert "no saved profile for 0000-1" in capsys.readouterr().err


def test_main_ready_returns_zero(monkeypatch):
    monkeypatch.setattr(bridge, "sync_bonjour_profiles", lambda **kw: [])
    monkeypatch.setattr(bridge, "binary", lambda: "/rr")
    monkeypatch.setattr(bridge, "profile_for", lambda udid: "Device A")
    monkeypatch.setattr(bridge, "up", lambda name, wait=25: {"ready": True})
    assert bridge.main(["--udid", "0000-1", "--wait", "3"]) == 0


def test_main_not_ready_reports_status(monkeypatch, capsys):
    monkeypatch.setattr(bridge, "sync_bonjour_profiles", lambda **kw: [])
    monkeypatch.setattr(bridge, "binary", lambda: "/rr")
    monkeypatch.setattr(bridge, "profile_for", lambda udid: "Device A")
    monkeypatch.setattr(bridge, "up", lambda name, wait=25: {"ready": False, "status": "Waiting",
                                                             "detail": "daemon busy"})
    assert bridge.main(["--udid", "0000-1", "--wait", "3"]) == 1
    err = capsys.readouterr().err
    assert "Device A not Ready after 3s" in err and "Waiting / daemon busy" in err


def test_main_kind_selects_builtin_device(monkeypatch):
    monkeypatch.setattr(bridge, "PRIMARY_DEVICE_DEFAULTS", {
        "device-a.local": {"displayName": "Device A", "udid": "0000-iphone", "deviceType": "iPhone"},
    })
    seen = {}
    monkeypatch.setattr(bridge, "sync_bonjour_profiles", lambda **kw: [])
    monkeypatch.setattr(bridge, "binary", lambda: "/rr")
    monkeypatch.setattr(bridge, "profile_for", lambda udid: seen.setdefault("udid", udid) and "Device A")
    monkeypatch.setattr(bridge, "up", lambda name, wait=25: {"ready": True})
    assert bridge.main(["--kind", "IPHONE"]) == 0
    assert seen["udid"] == "0000-iphone"


def test_main_rejects_unknown_flag(capsys):
    with pytest.raises(SystemExit):
        bridge.main(["--nope"])
