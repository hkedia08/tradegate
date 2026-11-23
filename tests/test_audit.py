"""Tests for the SHA-256 hash-chained append-only audit log and tamper verification."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from tradegate.risk.audit import GENESIS_HASH, AuditLogError, RiskAuditLog, verify_audit_log


def test_audit_chain_integrity_and_sequence(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    base = datetime(2026, 6, 16, 14, 30, tzinfo=UTC)
    idx = [0]

    def clock() -> datetime:
        idx[0] += 1
        return base + timedelta(seconds=idx[0])

    log = RiskAuditLog(path, clock=clock)
    r1 = log.append("engine_started", {"config_fingerprint": "abc123"})
    r2 = log.append("decision", {"approved": True, "notional": Decimal("10000.50")})
    r3 = log.append("fill", {"quantity": 50, "price": Decimal("200.01")})

    assert r1["seq"] == 1
    assert r1["prev_hash"] == GENESIS_HASH
    assert r2["prev_hash"] == r1["hash"]
    assert r3["prev_hash"] == r2["hash"]
    assert log.last_seq == 3
    assert log.last_hash == r3["hash"]

    check = verify_audit_log(path)
    assert check.ok
    assert check.records == 3
    assert check.latest_hash == r3["hash"]
    assert check.problems == ()


def test_audit_detects_single_field_edit(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    log = RiskAuditLog(path)
    log.append("decision", {"approved": False, "reason": "oversized"})
    log.append("decision", {"approved": True, "reason": "ok"})

    lines = path.read_text(encoding="utf-8").splitlines()
    edited = json.loads(lines[0])
    edited["approved"] = True
    lines[0] = json.dumps(edited, sort_keys=True, separators=(",", ":"))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    result = verify_audit_log(path)
    assert not result.ok
    assert any("content hash mismatch" in p for p in result.problems)


def test_audit_detects_deletion_and_reordering(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    log = RiskAuditLog(path)
    log.append("ev1", {"x": 1})
    log.append("ev2", {"x": 2})
    log.append("ev3", {"x": 3})

    lines = path.read_text(encoding="utf-8").splitlines()

    # Delete middle line
    deleted_path = tmp_path / "deleted.jsonl"
    deleted_path.write_text("\n".join([lines[0], lines[2]]) + "\n", encoding="utf-8")
    res_del = verify_audit_log(deleted_path)
    assert not res_del.ok
    assert any("expected seq 2" in p for p in res_del.problems)

    # Reorder lines
    reordered_path = tmp_path / "reordered.jsonl"
    reordered_path.write_text("\n".join([lines[0], lines[2], lines[1]]) + "\n", encoding="utf-8")
    res_reorder = verify_audit_log(reordered_path)
    assert not res_reorder.ok


def test_audit_handles_cross_instance_append_and_missing_file(tmp_path: Path) -> None:
    missing = verify_audit_log(tmp_path / "does_not_exist.jsonl")
    assert not missing.ok
    assert "not found" in missing.problems[0]

    path = tmp_path / "shared.jsonl"
    writer_a = RiskAuditLog(path)
    writer_b = RiskAuditLog(path)
    writer_a.append("a1", {"v": 1})
    writer_b.append("b1", {"v": 2})
    writer_a.append("a2", {"v": 3})

    result = verify_audit_log(path)
    assert result.ok
    assert result.records == 3


def test_audit_corrupt_tail_raises(tmp_path: Path) -> None:
    path = tmp_path / "corrupt.jsonl"
    path.write_text("{not-json\n", encoding="utf-8")
    with pytest.raises(AuditLogError):
        RiskAuditLog(path)
    res = verify_audit_log(path)
    assert not res.ok
