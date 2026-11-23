"""Reproducible local end-to-end demonstration of TradeGate's deterministic execution firewall.

Exercises real failure modes without network access or credentials, and reports
real measured wall-clock check latency from the actual run.
"""

from __future__ import annotations

import json
import shutil
import statistics
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from decimal import Decimal
from pathlib import Path
from typing import Any

from tradegate.brokers.local_paper import LocalPaperBroker
from tradegate.core.models import (
    AccountSnapshot,
    Fill,
    Instrument,
    Market,
    Order,
    OrderType,
    Position,
    Side,
    TradingMode,
)
from tradegate.gateway import TradeGateway
from tradegate.risk.audit import verify_audit_log
from tradegate.risk.config import FeeConfig, Limits, MarketConfig, PathsConfig, PortfolioControls, RiskConfig
from tradegate.risk.engine import DefaultRiskEngine


@dataclass(frozen=True)
class DemoScenarioResult:
    name: str
    outcome: str
    detail: str
    audit_hash: str | None
    latency_ms: float


def _build_demo_config(root: Path, *, allow_downsize: bool) -> RiskConfig:
    return RiskConfig(
        allowed_modes=(TradingMode.PAPER,),
        require_calendar_in=(TradingMode.PAPER,),
        require_durable_paths_in=(TradingMode.PAPER,),
        limits=Limits(
            max_position_weight=Decimal("0.20"),
            max_gross_exposure=Decimal("1.00"),
            max_order_pct_equity=Decimal("0.20"),
            max_order_age_seconds=300,
            max_account_age_seconds=300,
            allow_downsize=allow_downsize,
        ),
        markets={
            Market.US: MarketConfig(
                timezone="America/New_York",
                session_open=dtime(9, 30),
                session_close=dtime(16, 0),
                holidays=(date(2026, 7, 3), date(2026, 12, 25)),
                enforce_hours=True,
                fees=FeeConfig(buy_bps=Decimal("5"), sell_bps=Decimal("5"), min_per_order=Decimal("1")),
            )
        },
        portfolio=PortfolioControls(timezone="America/New_York", day_boundary=dtime(0, 0)),
        paths=PathsConfig(
            state_path=str(root / "risk_state.json"),
            audit_log_path=str(root / "audit.jsonl"),
            kill_switch_state_path=str(root / "kill_switch.json"),
            kill_switch_flag_path=str(root / "KILL"),
        ),
    )


def run_demo(*, keep_dir: Path | None = None) -> dict[str, Any]:
    """Run all deterministic firewall scenarios and return structured results."""
    cleanup = keep_dir is None
    work_dir = Path(keep_dir) if keep_dir is not None else Path(tempfile.mkdtemp(prefix="tradegate-demo-"))
    work_dir.mkdir(parents=True, exist_ok=True)

    # Fixed NYSE regular-session clock: Tuesday 2026-06-16 10:30 EDT (14:30 UTC)
    current_time = [datetime(2026, 6, 16, 14, 30, 0, tzinfo=UTC)]
    clock = lambda: current_time[0]
    aapl = Instrument(symbol="AAPL", market=Market.US, exchange="NASDAQ", currency="USD")
    nvda = Instrument(symbol="NVDA", market=Market.US, exchange="NASDAQ", currency="USD")
    prices = {"US:AAPL": Decimal("200.00"), "US:MSFT": Decimal("400.00"), "US:NVDA": Decimal("125.00")}

    scenarios: list[DemoScenarioResult] = []

    try:
        cfg = _build_demo_config(work_dir, allow_downsize=True)
        broker = LocalPaperBroker(
            db_path=work_dir / "paper_broker.sqlite3",
            initial_cash=Decimal("100000.00"),
            account_id="demo-paper",
            prices={"AAPL": Decimal("200.00"), "MSFT": Decimal("400.00"), "NVDA": Decimal("125.00")},
            clock=clock,
        )
        engine = DefaultRiskEngine(cfg, clock=clock)
        engine.set_start_of_day_equity("demo-paper", Decimal("100000.00"), date(2026, 6, 16))
        gateway = TradeGateway(engine=engine, broker=broker, clock=clock)

        try:
            # 1. Valid guarded BUY order
            t0 = time.perf_counter()
            res1 = gateway.submit_guarded_order(
                client_order_id="demo-ord-001",
                symbol="AAPL",
                side="BUY",
                quantity=50,
                order_type="MARKET",
                strategy_id="momentum",
            )
            dt1 = (time.perf_counter() - t0) * 1000
            assert res1["approved"] and res1["submitted"] and res1["fill"] is not None  # noqa: S101
            scenarios.append(
                DemoScenarioResult(
                    name="valid_guarded_buy",
                    outcome="APPROVED_AND_FILLED",
                    detail=f"BUY 50 AAPL filled @ ${res1['fill']['price']} (fees ${res1['fill']['fees']})",
                    audit_hash=res1["audit_hash"],
                    latency_ms=round(dt1, 3),
                )
            )

            # 2. Duplicate client_order_id retry
            t0 = time.perf_counter()
            res2 = gateway.submit_guarded_order(
                client_order_id="demo-ord-001",
                symbol="AAPL",
                side="BUY",
                quantity=50,
                order_type="MARKET",
                strategy_id="momentum",
            )
            dt2 = (time.perf_counter() - t0) * 1000
            assert not res2["approved"] and not res2["submitted"]  # noqa: S101
            scenarios.append(
                DemoScenarioResult(
                    name="duplicate_client_order_id",
                    outcome="BLOCKED",
                    detail=res2["reasons"][0],
                    audit_hash=res2["audit_hash"],
                    latency_ms=round(dt2, 3),
                )
            )

            # 3. Oversized BUY -> monotone binary-search downsize to exact 20% equity cap
            t0 = time.perf_counter()
            res3 = gateway.submit_guarded_order(
                client_order_id="demo-ord-002",
                symbol="MSFT",
                side="BUY",
                quantity=200,
                order_type="MARKET",
                strategy_id="momentum",
            )
            dt3 = (time.perf_counter() - t0) * 1000
            assert res3["approved"] and res3["adjusted_quantity"] is not None  # noqa: S101
            scenarios.append(
                DemoScenarioResult(
                    name="oversized_monotone_downsize",
                    outcome="DOWNSIZED_AND_FILLED",
                    detail=f"Requested 200 MSFT -> downsized to {res3['adjusted_quantity']} ({res3['reasons'][0]})",
                    audit_hash=res3["audit_hash"],
                    latency_ms=round(dt3, 3),
                )
            )

            # 4. Stale account snapshot (> max_account_age_seconds) & unpriced holding
            fresh_acct = broker.get_account()
            stale_acct = AccountSnapshot(
                account_id=fresh_acct.account_id,
                mode=fresh_acct.mode,
                currency=fresh_acct.currency,
                cash=fresh_acct.cash,
                positions=fresh_acct.positions,
                equity=fresh_acct.equity,
                as_of=clock() - timedelta(minutes=12),
            )
            stale_order = Order(
                client_order_id="demo-ord-003",
                strategy_id="momentum",
                instrument=nvda,
                side=Side.BUY,
                quantity=10,
                order_type=OrderType.MARKET,
                limit_price=None,
                created_at=clock(),
                mode=TradingMode.PAPER,
            )
            t0 = time.perf_counter()
            dec_stale = engine.check(stale_order, stale_acct, prices)
            dt4 = (time.perf_counter() - t0) * 1000
            assert not dec_stale.approved  # noqa: S101
            scenarios.append(
                DemoScenarioResult(
                    name="stale_account_snapshot",
                    outcome="BLOCKED",
                    detail=dec_stale.reasons[0],
                    audit_hash=dec_stale.audit_hash,
                    latency_ms=round(dt4, 3),
                )
            )

            unpriced_pos = Position(
                instrument=Instrument("UNPRICED", Market.US, "NASDAQ", "USD"),
                quantity=5,
                avg_cost=Decimal("50"),
            )
            unpriced_acct = AccountSnapshot(
                account_id=fresh_acct.account_id,
                mode=fresh_acct.mode,
                currency=fresh_acct.currency,
                cash=fresh_acct.cash,
                positions=(*fresh_acct.positions, unpriced_pos),
                equity=fresh_acct.equity,
                as_of=clock(),
            )
            unpriced_order = Order(
                client_order_id="demo-ord-004",
                strategy_id="momentum",
                instrument=nvda,
                side=Side.BUY,
                quantity=10,
                order_type=OrderType.MARKET,
                limit_price=None,
                created_at=clock(),
                mode=TradingMode.PAPER,
            )
            t0 = time.perf_counter()
            dec_unpriced = engine.check(unpriced_order, unpriced_acct, prices)
            dt5 = (time.perf_counter() - t0) * 1000
            assert not dec_unpriced.approved  # noqa: S101
            scenarios.append(
                DemoScenarioResult(
                    name="unpriced_holding_valuation",
                    outcome="BLOCKED",
                    detail=dec_unpriced.reasons[0],
                    audit_hash=dec_unpriced.audit_hash,
                    latency_ms=round(dt5, 3),
                )
            )

            # 5. Closed market / exchange holiday rejection (NYSE holiday 2026-07-03)
            holiday_time = datetime(2026, 7, 3, 14, 30, 0, tzinfo=UTC)
            current_time[0] = holiday_time
            engine.set_start_of_day_equity("demo-paper", fresh_acct.equity, date(2026, 7, 3))
            t0 = time.perf_counter()
            res_holiday = gateway.check_order(
                client_order_id="demo-ord-005",
                symbol="NVDA",
                side="BUY",
                quantity=10,
                order_type="MARKET",
                strategy_id="momentum",
            )
            dt6 = (time.perf_counter() - t0) * 1000
            assert not res_holiday["approved"]  # noqa: S101
            scenarios.append(
                DemoScenarioResult(
                    name="exchange_holiday_rejection",
                    outcome="BLOCKED",
                    detail=res_holiday["reasons"][0],
                    audit_hash=res_holiday["audit_hash"],
                    latency_ms=round(dt6, 3),
                )
            )

            # Restore regular session time
            current_time[0] = datetime(2026, 6, 16, 14, 35, 0, tzinfo=UTC)

            # 6. Unapproved out-of-band fill latches the kill switch fail-closed
            rogue_fill = Fill(
                client_order_id="rogue-unapproved-999",
                broker_order_id="ext-999",
                instrument=aapl,
                side=Side.BUY,
                quantity=25,
                price=Decimal("200.00"),
                fees=Decimal("1.00"),
                filled_at=clock(),
            )
            t0 = time.perf_counter()
            engine.on_fill(rogue_fill)
            res_after_latch = gateway.submit_guarded_order(
                client_order_id="demo-ord-006",
                symbol="NVDA",
                side="BUY",
                quantity=5,
                order_type="MARKET",
                strategy_id="momentum",
            )
            dt7 = (time.perf_counter() - t0) * 1000
            assert engine.kill_switch_active() and not res_after_latch["approved"]  # noqa: S101
            scenarios.append(
                DemoScenarioResult(
                    name="unapproved_fill_latches_kill_switch",
                    outcome="LATCHED_AND_BLOCKED",
                    detail=res_after_latch["reasons"][0],
                    audit_hash=res_after_latch["audit_hash"],
                    latency_ms=round(dt7, 3),
                )
            )

            # 7. SHA-256 audit verification + single-byte tamper detection
            audit_path = work_dir / "audit.jsonl"
            t0 = time.perf_counter()
            intact = verify_audit_log(audit_path)
            tampered_path = work_dir / "audit.tampered.jsonl"
            lines = audit_path.read_text(encoding="utf-8").splitlines()
            tampered_record = json.loads(lines[-1])
            tampered_record["approved"] = True  # flip rejected -> approved without recomputing chain
            lines[-1] = json.dumps(tampered_record, sort_keys=True, separators=(",", ":"))
            tampered_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            tampered = verify_audit_log(tampered_path)
            dt8 = (time.perf_counter() - t0) * 1000
            assert intact.ok and not tampered.ok  # noqa: S101
            scenarios.append(
                DemoScenarioResult(
                    name="sha256_audit_tamper_detection",
                    outcome="VERIFIED_AND_TAMPER_CAUGHT",
                    detail=(
                        f"Intact chain: {intact.records} records OK (tail {intact.latest_hash[:12]}...); "
                        f"tampered copy caught: {tampered.problems[0]}"
                    ),
                    audit_hash=intact.latest_hash,
                    latency_ms=round(dt8, 3),
                )
            )
        finally:
            gateway.close()

        latencies = [s.latency_ms for s in scenarios]
        sorted_lat = sorted(latencies)
        p95_idx = min(len(sorted_lat) - 1, max(0, int(0.95 * len(sorted_lat))))
        return {
            "scenarios": [
                {
                    "name": s.name,
                    "outcome": s.outcome,
                    "detail": s.detail,
                    "audit_hash": s.audit_hash,
                    "latency_ms": s.latency_ms,
                }
                for s in scenarios
            ],
            "latency_ms": {
                "count": len(latencies),
                "median": round(statistics.median(latencies), 3),
                "p95": round(sorted_lat[p95_idx], 3),
                "max": round(max(latencies), 3),
            },
            "work_dir": str(work_dir) if not cleanup else None,
        }
    finally:
        if cleanup:
            shutil.rmtree(work_dir, ignore_errors=True)
