"""CLI tests for `tradegate verify-audit` and `tradegate demo`."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from tradegate.cli import main
from tradegate.risk.audit import RiskAuditLog


def test_proxy_cli_preserves_exact_price_and_zero_cash() -> None:
    with patch("tradegate.cli.run_proxy_cli", return_value=0) as proxy:
        assert main(["proxy", "--initial-cash", "0", "--prices", '{"ABC":1.0000000000000001}', "--", "fixture"]) == 0
    assert proxy.call_args.kwargs["prices"] == {"ABC": Decimal("1.0000000000000001")}
    assert proxy.call_args.kwargs["initial_cash"] == 0


def test_cli_verify_audit_valid_and_tampered(tmp_path: Path, capsys) -> None:
    audit_path = tmp_path / "audit.jsonl"
    log = RiskAuditLog(audit_path)
    log.append("engine_started", {"config_fingerprint": "1234"})
    log.append("decision", {"approved": False, "reason": "blocked"})

    rc_ok = main(["verify-audit", str(audit_path)])
    assert rc_ok == 0
    assert "OK:" in capsys.readouterr().out

    # Tamper with record 2
    lines = audit_path.read_text(encoding="utf-8").splitlines()
    rec = json.loads(lines[1])
    rec["approved"] = True
    lines[1] = json.dumps(rec, sort_keys=True, separators=(",", ":"))
    audit_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    rc_bad = main(["verify-audit", str(audit_path)])
    assert rc_bad == 1
    assert "FAILED:" in capsys.readouterr().err


@pytest.mark.parametrize("content", [b"", b"null\n", b"\xff\n"])
def test_verify_returns_structured_failure_for_unreadable_records(tmp_path: Path, capsys, content: bytes) -> None:
    target = tmp_path / "broken.jsonl"
    target.write_bytes(content)
    assert main(["verify", str(target), "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert not result["ok"] and result["problems"]


def test_cli_demo_json_and_text(tmp_path: Path, capsys) -> None:
    keep = tmp_path / "demo_out"
    rc = main(["demo", "--keep-dir", str(keep), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    names = [s["name"] for s in payload["scenarios"]]
    assert names == [
        "valid_guarded_buy",
        "duplicate_client_order_id",
        "oversized_monotone_downsize",
        "stale_account_snapshot",
        "unpriced_holding_valuation",
        "exchange_holiday_rejection",
        "unapproved_fill_latches_kill_switch",
        "sha256_audit_tamper_detection",
    ]
    assert payload["latency_ms"]["count"] == 8
    assert (keep / "audit.jsonl").exists()
    assert main(["verify-audit", str(keep / "audit.jsonl")]) == 0
