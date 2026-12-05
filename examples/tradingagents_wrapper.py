"""Wrap TradingAgents / ai-hedge-fund LLM decisions with TradeGate's deterministic firewall.

Run locally with zero credentials:
    python examples/tradingagents_wrapper.py
"""

from __future__ import annotations

import tempfile
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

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


def make_gateway(work_dir: Path) -> TradeGateway:
    # Deterministic market-hours clock (Tuesday 10:30 EDT = 14:30 UTC)
    clock = lambda: datetime(2026, 6, 16, 14, 30, tzinfo=UTC)
    cfg = RiskConfig(
        allowed_modes=(TradingMode.PAPER,),
        limits=Limits(
            max_position_weight=Decimal("0.20"),
            max_order_pct_equity=Decimal("0.20"),
            allow_downsize=True,
        ),
        markets={
            Market.US: MarketConfig(
                timezone="America/New_York",
                session_open="09:30",
                session_close="16:00",
                holidays=(date(2026, 7, 3), date(2026, 12, 25)),
            )
        },
        paths=PathsConfig(
            state_path=str(work_dir / "risk_state.json"),
            audit_log_path=str(work_dir / "audit.jsonl"),
            kill_switch_state_path=str(work_dir / "kill_switch.json"),
        ),
    )
    broker = LocalPaperBroker(
        db_path=work_dir / "paper.sqlite",
        initial_cash=Decimal("100000"),
        prices={"AAPL": Decimal("200"), "MSFT": Decimal("400")},
        clock=clock,
    )
    engine = DefaultRiskEngine(cfg, clock=clock)
    engine.set_start_of_day_equity(broker.get_account().account_id, Decimal("100000"), date(2026, 6, 16))
    return TradeGateway(engine, broker, clock=clock, alert_notifier=WebhookAlertNotifier.from_env())


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp, make_gateway(Path(tmp)) as gw:
        # Simulated output from an LLM multi-agent framework (e.g. TradingAgents)
        llm_signal = {
            "client_order_id": "ta-20260616-msft-01",
            "symbol": "MSFT",
            "side": "BUY",
            "quantity": 200,  # $80,000 = 80% of equity -> TradeGate trims to 20%
        }
        result = gw.submit_guarded_order(**llm_signal, strategy_id="tradingagents")
        print("Decision:", result)
        print("Audit verified:", gw.verify_audit_chain())


if __name__ == "__main__":
    main()
