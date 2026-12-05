"""Tests for HTTPS webhook alerts, `tradegate init`, and `tradegate doctor`."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tradegate import (
    DefaultRiskEngine,
    Limits,
    LocalPaperBroker,
    Market,
    MarketConfig,
    PathsConfig,
    RiskConfig,
    TradeGateway,
    TradingMode,
    WebhookAlertNotifier,
)
from tradegate.alerts import validate_webhook_url
from tradegate.cli import main as cli_main
from tradegate.doctor import run_doctor, write_starter_config


class _FakeResponse:
    def __init__(self, status: int = 200) -> None:
        self.status = status

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def test_webhook_url_validation_blocks_http_and_loopback() -> None:
    assert (
        validate_webhook_url("https://hooks.slack.com/services/T0/B0/XYZ")
        == "https://hooks.slack.com/services/T0/B0/XYZ"
    )
    with pytest.raises(ValueError, match="https://"):
        validate_webhook_url("http://hooks.slack.com/services/T0/B0/XYZ")
    with pytest.raises(ValueError, match="loopback"):
        validate_webhook_url("https://127.0.0.1/hook")
    with pytest.raises(ValueError, match="loopback"):
        validate_webhook_url("https://169.254.169.254/latest/meta-data/")


def test_webhook_notifier_formats_slack_discord_and_survives_network_errors() -> None:
    captured: list[dict[str, Any]] = []

    def fake_opener(req: Any, timeout: float = 3.0) -> _FakeResponse:
        captured.append({"url": req.full_url, "body": json.loads(req.data.decode("utf-8"))})
        return _FakeResponse(200)

    slack = WebhookAlertNotifier("https://hooks.slack.com/services/T1/B1/KEY", opener=fake_opener)
    d1 = slack.notify_kill_switch(reason="rogue fill", actor="engine", audit_hash="abcdef1234567890")
    assert d1.sent is True and d1.status_code == 200
    assert "text" in captured[0]["body"] and "KILL SWITCH LATCHED" in captured[0]["body"]["text"]

    discord = WebhookAlertNotifier("https://discord.com/api/webhooks/123/abc", opener=fake_opener)
    d2 = discord.notify_blocked_order(
        client_order_id="ord-1",
        symbol="NVDA",
        side="BUY",
        quantity=500,
        reasons=["price collar"],
        audit_hash="1122334455667788",
    )
    assert d2 is not None and d2.sent is True
    assert "content" in captured[1]["body"] and "NVDA" in captured[1]["body"]["content"]

    def failing_opener(req: Any, timeout: float = 3.0) -> _FakeResponse:
        raise TimeoutError("simulated timeout")

    resilient = WebhookAlertNotifier("https://example.com/hook", opener=failing_opener)
    d3 = resilient.notify_kill_switch(reason="test", actor="op")
    assert d3.sent is False and d3.error is not None and "TimeoutError" in d3.error


def test_gateway_fires_webhook_on_blocked_order_and_kill_switch(tmp_path: Path) -> None:
    events: list[dict[str, Any]] = []

    def fake_opener(req: Any, timeout: float = 3.0) -> _FakeResponse:
        events.append(json.loads(req.data.decode("utf-8")))
        return _FakeResponse(200)

    clock = lambda: datetime(2026, 6, 16, 14, 30, tzinfo=UTC)
    cfg = RiskConfig(
        allowed_modes=(TradingMode.PAPER,),
        limits=Limits(max_position_weight=Decimal("0.20"), allow_downsize=False),
        markets={Market.US: MarketConfig(timezone="America/New_York", session_open="09:30", session_close="16:00")},
        paths=PathsConfig(
            state_path=str(tmp_path / "risk_state.json"),
            audit_log_path=str(tmp_path / "audit.jsonl"),
            kill_switch_state_path=str(tmp_path / "kill_switch.json"),
        ),
    )
    broker = LocalPaperBroker(
        db_path=tmp_path / "paper.sqlite",
        initial_cash=Decimal("100000"),
        prices={"MSFT": Decimal("400")},
        clock=clock,
    )
    notifier = WebhookAlertNotifier("https://example.com/tradegate-hook", opener=fake_opener)
    with TradeGateway(DefaultRiskEngine(cfg, clock=clock), broker, clock=clock, alert_notifier=notifier) as gw:
        blocked = gw.submit_guarded_order(client_order_id="ord-big", symbol="MSFT", side="BUY", quantity=200)
        assert blocked["approved"] is False
        gw.trip_kill_switch(reason="operator drill", actor="tester")

    assert [e["event"] for e in events] == ["order_blocked", "kill_switch_latched"]


def test_cli_init_and_doctor(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg_path = tmp_path / "tradegate.toml"
    rc_init = cli_main(["init", "--output", str(cfg_path)])
    assert rc_init == 0
    assert cfg_path.exists()

    # Refuses overwrite without --force
    assert cli_main(["init", "--output", str(cfg_path)]) == 1
    assert write_starter_config(cfg_path, force=True) == cfg_path

    # Doctor validates generated config cleanly
    rc_doc = cli_main(["doctor", "--config", str(cfg_path), "--json"])
    assert rc_doc == 0
    out = capsys.readouterr().out
    payload = json.loads(out[out.index("{") :])
    assert payload["ok"] is True
    by_name = {c["name"]: c for c in payload["checks"]}
    assert by_name["python"]["status"] == "OK"
    assert by_name["config"]["status"] == "OK"

    # Tampered audit.jsonl causes doctor to return non-zero (fail-closed)
    bad_dir = tmp_path / "bad_state"
    bad_dir.mkdir()
    (bad_dir / "audit.jsonl").write_text('{"seq": 1, "hash": "bad"}\n', encoding="utf-8")
    report = run_doctor(config_path=cfg_path, state_dir=bad_dir)
    assert report["ok"] is False
    bad_checks = {c["name"]: c for c in report["checks"]}
    assert bad_checks["audit_chain"]["status"] == "FAIL"
