"""``sim`` verbs stay receipt-shaped when no Xcode can be found.

Resolving the developer directory used to happen before the first stage, so on Linux (or a Mac
without Xcode) ``apple sim boot`` raised ``BlockedError`` as a traceback with exit 1. It must
instead return a blocked receipt with exit code 2.
"""

from __future__ import annotations

from apple_kit import receipt, sim, xcode_path


def test_sim_boot_without_xcode_is_a_blocked_receipt(monkeypatch, tmp_path):
    monkeypatch.setattr(receipt, "EVIDENCE_ROOT", tmp_path)

    def no_xcode(value=None):
        raise receipt.BlockedError("no Xcode found")

    monkeypatch.setattr(xcode_path, "stable_developer_dir", no_xcode)
    r = sim._receipt("boot", "iphone", lambda udid: None)
    assert r.stages[0].name == "resolve"
    assert r.stages[0].status == "blocked"
    assert r.exit_code == 2
