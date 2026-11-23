"""Tests for the persistent, fail-closed latching kill switch."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from tradegate.risk.audit import RiskAuditLog, verify_audit_log
from tradegate.risk.kill_switch import KillSwitch, KillSwitchError


def test_kill_switch_latch_flag_file_and_reset(tmp_path: Path) -> None:
    state_path = tmp_path / "ks.json"
    flag_path = tmp_path / "KILL"
    audit_path = tmp_path / "audit.jsonl"
    audit = RiskAuditLog(audit_path)
    ks = KillSwitch(state_path, flag_path, audit=audit)
    ks.initialize(prior_run=False)
    assert not ks.is_active()

    # Creating operator flag file latches the kill switch into ks.json
    flag_path.write_text("manual emergency stop", encoding="utf-8")
    st = ks.status()
    assert st.active
    assert st.source == "flag_file"
    assert "manual emergency stop" in (st.reason or "")

    # Deleting the flag file does NOT unlatch trading
    flag_path.unlink()
    assert ks.is_active()

    # Reset requires reason >= 5 chars and non-empty actor
    with pytest.raises(KillSwitchError):
        ks.reset("ok", actor="alice")
    with pytest.raises(KillSwitchError):
        ks.reset("investigated and cleared", actor="")

    cleared = ks.reset("reconciled broker fills and verified state", actor="operator-alice")
    assert not cleared.active
    assert cleared.last_reset_by == "operator-alice"
    assert not ks.is_active()

    # Audit log recorded both activation and reset with intact hash chain
    v = verify_audit_log(audit_path)
    assert v.ok
    events = [r["event"] for r in audit.records()]
    assert events == ["kill_switch_activated", "kill_switch_reset"]


def test_kill_switch_fails_closed_on_missing_or_corrupt_state(tmp_path: Path) -> None:
    state_path = tmp_path / "ks.json"
    audit = RiskAuditLog(tmp_path / "audit.jsonl")
    ks = KillSwitch(state_path, audit=audit, clock=lambda: datetime(2026, 6, 16, 15, 0, tzinfo=UTC))
    ks.initialize(prior_run=False)
    assert not ks.is_active()

    # Deleting state file after it was seen latches active (fail-closed)
    state_path.unlink()
    assert ks.is_active()
    assert ks.status().source == "missing_state"

    # Corrupting state file fails closed
    state_path.write_text("{corrupt", encoding="utf-8")
    st = ks.status()
    assert st.active
    assert st.source == "corrupt_state"


def test_kill_switch_missing_after_prior_run_latches_on_init(tmp_path: Path) -> None:
    state_path = tmp_path / "ks.json"
    audit = RiskAuditLog(tmp_path / "audit.jsonl")
    ks = KillSwitch(state_path, audit=audit)
    ks.initialize(prior_run=True)
    assert ks.is_active()
    assert ks.status().source == "missing_state"
