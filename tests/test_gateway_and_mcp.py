"""Tests for TradeGateway and FastMCP tool handlers."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path

from tradegate.brokers.local_paper import LocalPaperBroker
from tradegate.core.models import Market, TradingMode
from tradegate.gateway import TradeGateway
from tradegate.mcp_server import create_mcp_server
from tradegate.risk.config import FeeConfig, Limits, MarketConfig, PathsConfig, PortfolioControls, RiskConfig
from tradegate.risk.engine import DefaultRiskEngine

SESSION_TIME = datetime(2026, 6, 16, 14, 30, tzinfo=UTC)


def _make_gateway(tmp_path: Path) -> TradeGateway:
    cfg = RiskConfig(
        allowed_modes=(TradingMode.PAPER,),
        require_calendar_in=(TradingMode.PAPER,),
        require_durable_paths_in=(TradingMode.PAPER,),
        limits=Limits(max_position_weight=Decimal("0.20"), max_order_pct_equity=Decimal("0.20"), allow_downsize=True),
        markets={
            Market.US: MarketConfig(
                timezone="America/New_York",
                session_open=time(9, 30),
                session_close=time(16, 0),
                holidays=(date(2026, 7, 3),),
                enforce_hours=True,
                fees=FeeConfig(buy_bps=Decimal("5"), sell_bps=Decimal("5"), min_per_order=Decimal("1")),
            )
        },
        portfolio=PortfolioControls(timezone="America/New_York", day_boundary=time(0, 0)),
        paths=PathsConfig(
            state_path=str(tmp_path / "risk_state.json"),
            audit_log_path=str(tmp_path / "audit.jsonl"),
            kill_switch_state_path=str(tmp_path / "kill_switch.json"),
            kill_switch_flag_path=str(tmp_path / "KILL"),
        ),
    )
    broker = LocalPaperBroker(
        db_path=tmp_path / "broker.sqlite3",
        initial_cash=Decimal("100000"),
        account_id="mcp-paper",
        prices={"AAPL": Decimal("200")},
        clock=lambda: SESSION_TIME,
    )
    engine = DefaultRiskEngine(cfg, clock=lambda: SESSION_TIME)
    engine.set_start_of_day_equity("mcp-paper", Decimal("100000"), date(2026, 6, 16))
    return TradeGateway(engine=engine, broker=broker, clock=lambda: SESSION_TIME)


def _call_mcp_tool(server, name: str, args: dict) -> dict:
    result = asyncio.run(server.call_tool(name, args))
    # mcp 2.x returns CallToolResult with structured_content and content
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    content = getattr(result, "content", None)
    if content is not None:
        return json.loads(content[0].text)
    # mcp 1.x returns either (content_list, structured_dict) or content_list
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], dict):
        return result[1]
    items = result[0] if isinstance(result, tuple) else result
    return json.loads(items[0].text)


def test_mcp_server_registers_and_executes_all_tools(tmp_path: Path) -> None:
    with _make_gateway(tmp_path) as gw:
        server = create_mcp_server(gw)
        tools = asyncio.run(server.list_tools())
        names = {t.name for t in tools}
        assert names == {
            "check_order",
            "submit_guarded_order",
            "get_portfolio_risk",
            "verify_audit_chain",
            "trip_kill_switch",
            "release_kill_switch",
        }

        # 1. Dry-run check_order (oversized -> downsized, no reservation)
        chk = _call_mcp_tool(
            server,
            "check_order",
            {"client_order_id": "mcp-ord-1", "symbol": "AAPL", "side": "BUY", "quantity": "200"},
        )
        assert chk["approved"] is True
        assert chk["adjusted_quantity"] is not None
        assert chk["adjusted_quantity"] < 200
        assert chk["audit_hash"]

        # 2. Submit with the same client_order_id succeeds because check_order was dry-run
        sub = _call_mcp_tool(
            server,
            "submit_guarded_order",
            {"client_order_id": "mcp-ord-1", "symbol": "AAPL", "side": "BUY", "quantity": "50"},
        )
        assert sub["approved"] is True
        assert sub["submitted"] is True
        assert sub["status"] == "FILLED"
        assert sub["fill"]["quantity"] == 50

        # 3. Duplicate submission is blocked deterministically
        dup = _call_mcp_tool(
            server,
            "submit_guarded_order",
            {"client_order_id": "mcp-ord-1", "symbol": "AAPL", "side": "BUY", "quantity": "50"},
        )
        assert dup["approved"] is False
        assert dup["submitted"] is False

        # 4. Portfolio risk snapshot
        risk = _call_mcp_tool(server, "get_portfolio_risk", {})
        assert risk["account_id"] == "mcp-paper"
        assert risk["kill_switch"]["active"] is False
        assert len(risk["positions"]) == 1

        # 5. Trip and release kill switch
        tripped = _call_mcp_tool(
            server,
            "trip_kill_switch",
            {"reason": "anomalous agent loop", "actor": "supervisor"},
        )
        assert tripped["active"] is True
        assert tripped["audit_hash"]

        blocked = _call_mcp_tool(
            server,
            "submit_guarded_order",
            {"client_order_id": "mcp-ord-2", "symbol": "AAPL", "side": "BUY", "quantity": "5"},
        )
        assert blocked["approved"] is False
        assert "kill switch active" in blocked["reasons"][0]

        released = _call_mcp_tool(
            server,
            "release_kill_switch",
            {"reason": "supervisor verified agent halted and state reconciled", "actor": "operator"},
        )
        assert released["active"] is False

        # 6. Verify SHA-256 audit chain integrity
        verified = _call_mcp_tool(server, "verify_audit_chain", {})
        assert verified["ok"] is True
        assert verified["records"] >= 7
        assert verified["problems"] == []


def test_gateway_handles_broker_rejection_and_ambiguous_failure(tmp_path: Path) -> None:
    from tradegate.brokers.errors import OrderRejectedError

    with _make_gateway(tmp_path) as gw:
        # Broker explicitly rejects -> reservation is closed and audited
        orig_submit = gw.broker.submit

        def reject_once(order):
            raise OrderRejectedError("insufficient buying power at venue")

        gw.broker.submit = reject_once  # type: ignore[method-assign]
        res_rej = gw.submit_guarded_order(
            client_order_id="gw-rej-1",
            symbol="AAPL",
            side="BUY",
            quantity=10,
        )
        assert res_rej["approved"] is True
        assert res_rej["submitted"] is False
        assert res_rej["status"] == "REJECTED"
        rec_rej = gw.engine.state.account("mcp-paper").orders["gw-rej-1"]
        assert rec_rej.open is False

        # Ambiguous transport error -> reservation stays open (fail-closed)
        def timeout_once(order):
            raise TimeoutError("socket read timed out after send")

        gw.broker.submit = timeout_once  # type: ignore[method-assign]
        res_amb = gw.submit_guarded_order(
            client_order_id="gw-amb-1",
            symbol="AAPL",
            side="BUY",
            quantity=11,
        )
        assert res_amb["approved"] is True
        assert res_amb["submitted"] is False
        assert res_amb["status"] == "UNKNOWN"
        rec_amb = gw.engine.state.account("mcp-paper").orders["gw-amb-1"]
        assert rec_amb.open is True

        gw.broker.submit = orig_submit  # type: ignore[method-assign]
        assert gw.verify_audit_chain()["ok"] is True
