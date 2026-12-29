"""Tests for TradeGateway and FastMCP tool handlers."""

from __future__ import annotations

import asyncio
import json
import runpy
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from pydantic import ValidationError

from tradegate.alerts import format_hitl_payload
from tradegate.brokers.local_paper import LocalPaperBroker
from tradegate.core.models import AccountSnapshot, Instrument, Market, Position, Side, TradingMode
from tradegate.gateway import TradeGateway
from tradegate.mcp_server import build_gateway_from_env, create_mcp_server
from tradegate.risk.config import (
    AgentRoleConfig,
    FeeConfig,
    Limits,
    MarketConfig,
    PathsConfig,
    PortfolioControls,
    RiskConfig,
    load_config,
)
from tradegate.risk.engine import DefaultRiskEngine
from tradegate.ui import build_mcp_config_payload

SESSION_TIME = datetime(2026, 6, 16, 14, 30, tzinfo=UTC)


def _make_gateway(tmp_path: Path, agents: dict[str, AgentRoleConfig] | None = None) -> TradeGateway:
    cfg = RiskConfig(
        allowed_modes=(TradingMode.PAPER,),
        agents=agents or {},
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


def test_mcp_explicit_zero_cash_and_exact_json_marks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRADEGATE_CONFIG", raising=False)
    monkeypatch.setenv("TRADEGATE_INITIAL_CASH", "50000")
    monkeypatch.setenv("TRADEGATE_PRICES", '{"AAPL":200.00000000000000001}')
    with build_gateway_from_env(state_dir=tmp_path, broker_kind="local", initial_cash=Decimal(0)) as gw:
        assert gw.broker.get_account().cash == Decimal(0)
        assert Decimal(_call_mcp_tool(create_mcp_server(gw), "get_portfolio_risk", {})["cash"]) == 0
        order = {"client_order_id": "no-cash", "symbol": "AAPL", "side": "BUY", "quantity": "1"}
        assert gw.broker.get_prices([gw.build_order(**order).instrument])["AAPL"] == Decimal("200.00000000000000001")
        assert not _call_mcp_tool(create_mcp_server(gw), "check_order", order)["approved"]
    monkeypatch.delenv("TRADEGATE_INITIAL_CASH")
    with build_gateway_from_env(state_dir=tmp_path / "defaults", broker_kind="local") as gw:
        assert gw.broker.get_account().cash == Decimal("100000")


def test_mcp_server_registers_and_executes_all_tools(tmp_path: Path) -> None:
    with _make_gateway(tmp_path) as gw:
        server = create_mcp_server(gw)
        tools = asyncio.run(server.list_tools())
        names = {t.name for t in tools}
        assert set(build_mcp_config_payload()["tools"]) == names
        assert names == {
            "check_order",
            "submit_guarded_order",
            "get_portfolio_risk",
            "get_agent_status",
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


def test_market_buy_caps_include_adverse_tick(tmp_path: Path) -> None:
    with _make_gateway(tmp_path) as gw:
        gw.broker.set_price("PENNY", Decimal("0.01"))
        result = gw.submit_guarded_order(client_order_id="penny", symbol="PENNY", side="BUY", quantity=1_900_000)
        if result["approved"]:
            fill = result["fill"]
            assert fill["quantity"] <= 1_000_000
            assert Decimal(fill["price"]) * fill["quantity"] <= Decimal("20000")
        else:
            assert not result["submitted"] and not gw.broker.get_account().positions


def test_paper_submission_sizes_at_broker_not_stale_client_price(tmp_path: Path) -> None:
    with _make_gateway(tmp_path) as gw:
        server = create_mcp_server(gw)
        order = {
            "client_order_id": "stale-mark",
            "symbol": "AAPL",
            "side": "BUY",
            "quantity": "105",
            "reference_price": "180",
        }
        assert _call_mcp_tool(server, "check_order", order)["approved"]
        result = _call_mcp_tool(server, "submit_guarded_order", order)
        if result["submitted"]:
            assert result["fill"]["quantity"] <= 98
            assert Decimal(result["fill"]["price"]) * result["fill"]["quantity"] <= Decimal("20000")
        else:
            assert not result["approved"]


def test_small_sale_never_borrows_cash_to_pay_minimum_fee(tmp_path: Path) -> None:
    with _make_gateway(tmp_path) as gw:
        holding = Position(Instrument("AAPL"), 200_000, Decimal("0.50"))
        account = AccountSnapshot(
            "mcp-paper", TradingMode.PAPER, "USD", Decimal(0), (holding,), Decimal("100000"), SESSION_TIME
        )
        gw.broker.set_price("AAPL", Decimal("0.50"))
        with (
            patch.object(gw.broker, "get_account", return_value=account),
            patch.object(gw.broker, "submit", side_effect=AssertionError("must not submit")) as send,
        ):
            result = gw.submit_guarded_order(
                client_order_id="minfee", symbol="AAPL", side="SELL", quantity=1, order_type="LIMIT", limit_price="0.50"
            )
        send.assert_not_called()
        assert not result["approved"] and any("cash" in r.lower() for r in result["reasons"])


def test_gateway_never_submits_after_failed_final_checkpoint(tmp_path: Path) -> None:
    with _make_gateway(tmp_path) as gw:
        persist = gw.engine.store.save

        def write(state):
            if state.pending is None:
                raise OSError("disk unavailable")
            persist(state)

        with patch.object(gw.engine.store, "save", side_effect=write), patch.object(gw.broker, "submit") as send:
            result = gw.submit_guarded_order(client_order_id="disk", symbol="AAPL", side="BUY", quantity=1)
        send.assert_not_called()
        assert not result["approved"] and not result["submitted"]


def test_ambiguous_auction_sell_never_funds_buy_after_restart(tmp_path: Path) -> None:
    now = SESSION_TIME.replace(hour=13, minute=0)
    with _make_gateway(tmp_path) as gw:
        base = gw.engine.config
    cfg = base.model_copy(update={"limits": base.limits.model_copy(update={"credit_pending_sells": True})})
    broker = Mock(mode=TradingMode.PAPER)
    holding = Position(Instrument("AAA"), 10, Decimal("100"))
    broker.get_account.side_effect = lambda: AccountSnapshot(
        "auction", TradingMode.PAPER, "USD", Decimal(0), (holding,), Decimal("1000"), now
    )
    broker.get_prices.return_value = {"AAA": Decimal("100"), "BBB": Decimal("50")}
    broker.submit.side_effect = TimeoutError("uncertain paper outcome")

    def clock() -> datetime:
        return now

    for attempt in range(2):
        with TradeGateway(DefaultRiskEngine(cfg, clock=clock), broker, clock=clock) as gw:
            if not attempt:
                gw.engine.set_start_of_day_equity("auction", Decimal("1000"), now.date())
                result = gw.submit_guarded_order(
                    client_order_id="sell", symbol="AAA", side="SELL", quantity=1, order_type="MOO"
                )
                assert result["status"] == "UNKNOWN"
            rejected = gw.check_order(client_order_id="buy", symbol="BBB", side="BUY", quantity=1, order_type="MOO")
            assert not rejected["approved"] and any("cash:" in r for r in rejected["reasons"])
        now += timedelta(minutes=1)
    assert broker.submit.call_count == 1


def test_langgraph_node_preserves_the_agent_budget(tmp_path: Path) -> None:
    example = Path(__file__).resolve().parents[1] / "examples" / "langgraph_agent.py"
    node = runpy.run_path(str(example))["make_guarded_trade_node"]
    role = AgentRoleConfig(allowed_sides=(Side.BUY,), max_session_notional=Decimal("250"))
    with _make_gateway(tmp_path, {"allocation": role}) as gw:
        proposed = {"client_order_id": "node", "symbol": "AAPL", "side": "BUY", "quantity": "1"}
        result = node(gw)({"agent_id": "allocation", "proposed_order": proposed})
        assert result["execution_result"]["submitted"]
        assert Decimal(gw.get_agent_status("allocation")["used"]) == 204


def test_agent_policy_rejects_bad_config() -> None:
    for fields in (
        {"max_session_notional": "-1"},
        {"max_session_notional": "NaN"},
        {"max_order_notional": "0"},
        {"human_review_notional": "-1"},
        {"allowed_sides": ["SHORT"]},
        {"blocked_symbols": [" "]},
        {"max_oder_notional": "50"},
    ):
        with pytest.raises(ValidationError):
            AgentRoleConfig.model_validate({"max_session_notional": "100", **fields})


@pytest.mark.parametrize(
    ("suffix", "document"),
    [
        ("yaml", "agents:\n  allocation:\n    allowed_sides: [BUY]\n    max_session_notional: {cap}\n"),
        ("json", '{{"agents":{{"allocation":{{"allowed_sides":["BUY"],"max_session_notional":{cap}}}}}}}'),
        ("toml", '[agents.allocation]\nallowed_sides = ["BUY"]\nmax_session_notional = {cap}\n'),
    ],
)
def test_policy_file_preserves_agent_decimal_budget(tmp_path: Path, suffix: str, document: str) -> None:
    cap = "399.99999999999999999"
    policy_path = tmp_path / f"policy.{suffix}"
    policy_path.write_text(document.format(cap=cap), encoding="utf-8")
    config = load_config(policy_path)
    assert config.agents["allocation"].max_session_notional == Decimal(cap)
    with _make_gateway(tmp_path, config.agents) as gw:
        result = gw.submit_guarded_order(
            agent_id="allocation",
            client_order_id="cap",
            symbol="AAPL",
            side="BUY",
            quantity="2",
            order_type="LIMIT",
            limit_price="200",
        )
        assert not result["submitted"]
        assert "session budget exceeded" in result["reasons"][0]


def test_agent_hitl_webhook_uses_buffered_account_notional(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    messages = []

    class FakeNotifier:
        def notify_hitl_approval(self, **kwargs):
            messages.append(format_hitl_payload("https://example.test/approval", **kwargs))

    profile = AgentRoleConfig(
        allowed_sides=(Side.BUY,), max_session_notional=Decimal("1000"), human_review_notional=Decimal("405")
    )
    with _make_gateway(tmp_path, {"allocation": profile}) as gw:
        monkeypatch.setattr(gw, "_alerts", FakeNotifier())
        assert gw.engine.config.limits.soft_notional_limit is None
        outcome = gw.submit_guarded_order(
            agent_id="allocation", client_order_id="review-alert", symbol="AAPL", side="BUY", quantity="2"
        )
        assert outcome["requires_human_approval"] and not outcome["submitted"]
        assert len(messages) == 1
        message = messages[0]
        fields = message["details"]
        assert (Decimal(fields["notional"]), fields["currency"]) == (Decimal("408"), "USD")
        assert fields["threshold"] == "405"
        assert fields["agent_id"] == "allocation"
        assert fields["comparator"] == ">="
        assert fields["policy_field"] == "human_review_notional"
        assert "soft_notional_limit" not in fields and "n/a" not in message["text"]
        verified = gw.verify_audit_chain()
        assert verified["ok"]


def test_agent_governance_persists_approval_budget_and_binds_hitl(tmp_path: Path) -> None:
    allocation = AgentRoleConfig(
        allowed_sides=(Side.BUY,),
        allowed_symbols=(" us:aapl ", "MSFT"),
        blocked_symbols=("MSFT",),
        max_session_notional=Decimal("700"),
        max_order_notional=Decimal("500"),
        human_review_notional=Decimal("400"),
    )
    agents = {
        "research": AgentRoleConfig(max_session_notional=Decimal(0)),
        "allocation": allocation,
        "other": allocation,
    }
    proposal = {
        "client_order_id": "managed-1",
        "symbol": "AAPL",
        "side": "BUY",
        "quantity": "2",
        "order_type": "LIMIT",
        "limit_price": "200",
    }
    with _make_gateway(tmp_path, agents) as gw:
        assert not gw.check_order(**proposal)["approved"]
        assert not gw.check_order(**proposal, agent_id="unknown")["approved"]
        assert "side" in gw.check_order(**proposal, agent_id="research")["reasons"][0]
        assert "symbol" in gw.check_order(**(proposal | {"symbol": "MSFT"}), agent_id="allocation")["reasons"][0]
        assert "maximum order" in gw.check_order(**(proposal | {"quantity": "3"}), agent_id="allocation")["reasons"][0]
        pending = gw.check_order(**proposal, agent_id="allocation")
        assert pending["requires_human_approval"]
        assert gw.get_agent_status("allocation")["used"] == "0"
        with pytest.raises(ValueError, match="use broker marks"):
            gw.submit_guarded_order(**proposal, agent_id="allocation", reference_price="1")
        token = pending["approval_token"]
        assert gw.approve_hitl(token=token, actor="operator", reason="Reviewed exact proposal")["approved"]
        gw.trip_kill_switch(reason="operator test halt", actor="operator")
        halted = gw.submit_guarded_order(**proposal, agent_id="allocation")
        assert not halted["approved"] and "kill switch active" in halted["reasons"][0]
        assert gw.get_agent_status("allocation")["used"] == "0"
        gw.release_kill_switch(reason="operator verified state", actor="operator")
        assert gw.submit_guarded_order(**proposal, agent_id="other", tag=f"hitl_approved:{token}")[
            "requires_human_approval"
        ]
        assert gw.submit_guarded_order(**(proposal | {"limit_price": "201"}), agent_id="allocation")[
            "requires_human_approval"
        ]
        approved = gw.submit_guarded_order(**proposal, agent_id="allocation")
        assert approved["submitted"]
        assert not gw.submit_guarded_order(**proposal, agent_id="allocation")["approved"]
        assert not gw.submit_guarded_order(**proposal, agent_id="other")["approved"]
        status = gw.get_agent_status("allocation")
        assert Decimal(status["used"]) == 400
        assert Decimal(status["remaining"]) == 300
        assert gw.get_agent_status("other")["used"] == "0"
        assert (
            "session budget"
            in gw.check_order(
                **(proposal | {"client_order_id": "another", "quantity": "2", "limit_price": "198"}),
                agent_id="allocation",
            )["reasons"][0]
        )
        assert any(
            rec.get("agent_id") == "allocation" and rec.get("agent_notional") for rec in gw.engine.audit.records()
        )
        assert gw.verify_audit_chain()["ok"]

    with _make_gateway(tmp_path, agents) as gw:
        assert Decimal(gw.get_agent_status("allocation")["used"]) == 400
        assert len(gw.get_agent_status("allocation")["recent_decisions"]) > 0
        assert not gw.submit_guarded_order(**proposal, agent_id="allocation")["approved"]


def test_agent_notional_uses_exact_approved_quantity_and_price(tmp_path: Path) -> None:
    profile = AgentRoleConfig(
        allowed_sides=(Side.BUY,), max_session_notional=Decimal("1000"), max_order_notional=Decimal("408")
    )
    with _make_gateway(tmp_path, {"allocator": profile}) as gw:
        order = {
            "agent_id": "allocator",
            "client_order_id": "exact",
            "symbol": "AAPL",
            "side": "BUY",
            "quantity": "2",
        }
        above = gw.check_order(**order, reference_price="200.0000000000000000000000000001")
        assert not above["approved"]
        assert "maximum order" in above["reasons"][0]
        assert gw.check_order(**order, reference_price="200")["approved"]
        assert gw.get_agent_status("allocator")["used"] == "0"


def test_mcp_bound_agent_reads_status_and_rejects_profile_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRADEGATE_AGENT_ID", "research")
    with _make_gateway(tmp_path, {"research": AgentRoleConfig(max_session_notional=Decimal(0))}) as gw:
        mcp = create_mcp_server(gw)
        status = _call_mcp_tool(mcp, "get_agent_status", {"agent_id": "research"})
        assert status["permissions"]["allowed_sides"] == []
        request = {"client_order_id": "bound", "symbol": "AAPL", "side": "BUY", "quantity": "1"}
        checked = _call_mcp_tool(mcp, "check_order", request)
        assert not checked["approved"]
        assert "not permitted" in checked["reasons"][0]
        with pytest.raises(Exception, match="Error executing tool") as denied:
            _call_mcp_tool(mcp, "submit_guarded_order", {**request, "agent_id": "other"})
        assert "bound to a different agent" in str(denied.value.__cause__)


@pytest.mark.parametrize("agent_id", [None, "allocation"])
def test_gateway_handles_broker_rejection_and_ambiguous_failure(tmp_path: Path, agent_id: str | None) -> None:
    from tradegate.brokers.errors import OrderRejectedError

    agents = (
        {agent_id: AgentRoleConfig(allowed_sides=(Side.BUY,), max_session_notional=Decimal("10000"))}
        if agent_id is not None
        else None
    )
    with _make_gateway(tmp_path, agents) as gw:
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
            agent_id=agent_id,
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
            agent_id=agent_id,
        )
        assert res_amb["approved"] is True
        assert res_amb["submitted"] is False
        assert res_amb["status"] == "UNKNOWN"
        rec_amb = gw.engine.state.account("mcp-paper").orders["gw-amb-1"]
        assert rec_amb.open is True

        gw.broker.submit = orig_submit  # type: ignore[method-assign]
        outcomes = [
            record.get("agent_id")
            for record in gw.engine.audit.records()
            if record["event"] in {"order_closed", "broker_submission_ambiguous"}
        ]
        assert outcomes == [agent_id, agent_id]
        assert gw.verify_audit_chain()["ok"] is True


def _count_submits(gw: TradeGateway, fault: str | None = None) -> list[str]:
    calls: list[str] = []
    real = gw.broker.submit

    def submit(order):
        calls.append(order.client_order_id)
        if fault == "before" and len(calls) == 1:
            raise TimeoutError("acknowledgement lost")
        result = real(order)
        if fault == "after" and len(calls) == 1:
            raise TimeoutError("acknowledgement lost")
        return result

    gw.broker.submit = submit  # type: ignore[method-assign]
    return calls


def _buy(gw: TradeGateway, coid: str, quantity: int = 10) -> dict:
    return gw.submit_guarded_order(client_order_id=coid, symbol="AAPL", side="BUY", quantity=quantity)


@pytest.mark.parametrize(("fault", "paper_fills"), [("before", 0), ("after", 1)])
def test_retry_after_lost_ack_is_blocked_and_original_stays_unknown(
    tmp_path: Path, fault: str, paper_fills: int
) -> None:
    with _make_gateway(tmp_path) as gw:
        calls = _count_submits(gw, fault)
        first = _buy(gw, "lost-ack")
        assert (first["status"], first["retry_blocked"], first["original_order"]) == ("UNKNOWN", False, None)
    # Reopen durable state: the engine cannot tell "filled" from "never reached the broker" here.
    with _make_gateway(tmp_path) as gw:
        retry_calls = _count_submits(gw)
        retry = _buy(gw, "lost-ack")
        assert (retry["approved"], retry["submitted"], retry["status"]) == (False, False, "REJECTED")
        assert retry["retry_blocked"] is True
        original = retry["original_order"]
        assert original["outcome"] == "UNKNOWN"
        assert original["client_order_id"] == "lost-ack"
        assert "Do not submit it again" in original["guidance"]
        assert retry_calls == [] and calls == ["lost-ack"]
        assert len(gw.broker.get_fills(SESSION_TIME - timedelta(days=1))) == paper_fills


def test_retry_reports_filled_and_rejected_originals_from_matched_records(tmp_path: Path) -> None:
    from tradegate.brokers.errors import OrderRejectedError

    with _make_gateway(tmp_path) as gw:
        calls = _count_submits(gw)
        assert _buy(gw, "done-1")["fill"] is not None
        filled = _buy(gw, "done-1")
        assert filled["retry_blocked"] is True
        assert filled["original_order"]["outcome"] == "FILLED"
        assert filled["original_order"]["reconciled_filled_quantity"] == 10

        def reject(order):
            calls.append(order.client_order_id)
            raise OrderRejectedError("venue rejected")

        gw.broker.submit = reject  # type: ignore[method-assign]
        rejected = _buy(gw, "rej-1", quantity=3)
        assert (rejected["status"], rejected["retry_blocked"], rejected["original_order"]) == ("REJECTED", False, None)
        again = _buy(gw, "rej-1", quantity=3)
        assert again["retry_blocked"] is True
        assert again["original_order"]["outcome"] == "NOT_FILLED"
        assert "explicitly rejected" in again["original_order"]["evidence"]
        assert again["original_order"]["guidance"] != again["original_order"]["evidence"]
        assert calls == ["done-1", "rej-1"]

        # The same ID reused for another side is not matched evidence of this order's outcome.
        wrong_side = gw.submit_guarded_order(client_order_id="done-1", symbol="AAPL", side="SELL", quantity=1)
        assert (wrong_side["retry_blocked"], wrong_side["original_order"]["outcome"]) == (True, "UNKNOWN")

        # An unrelated rejection is not a retry and says nothing about any original order.
        gw.engine.activate_kill_switch("test halt", actor="test")
        halted = _buy(gw, "halt-1")
        gw.engine.reset_kill_switch("test done", actor="test")
        assert halted["approved"] is False
        assert (halted["retry_blocked"], halted["original_order"]) == (False, None)


def test_ambiguous_or_unmatched_evidence_never_claims_an_original_outcome(tmp_path: Path) -> None:
    from tradegate.brokers.errors import DuplicateOrderError
    from tradegate.core.models import Fill

    with _make_gateway(tmp_path) as gw:
        calls = _count_submits(gw, "before")
        assert _buy(gw, "part-1")["status"] == "UNKNOWN"
        gw.engine.on_fill(
            Fill(
                client_order_id="part-1",
                broker_order_id="b-part-1",
                instrument=Instrument(symbol="AAPL", market=Market.US, exchange="NASDAQ", currency="USD"),
                side=Side.BUY,
                quantity=4,
                price=Decimal("200"),
                fees=Decimal("1"),
                filled_at=SESSION_TIME,
            )
        )
        partial = _buy(gw, "part-1")
        assert partial["original_order"]["outcome"] == "UNKNOWN"
        assert partial["original_order"]["reconciled_filled_quantity"] == 4

        # A broker-side duplicate closes the new reservation but never proves the earlier one missed.
        def broker_duplicate(order):
            calls.append(order.client_order_id)
            raise DuplicateOrderError("client_order_id already submitted")

        gw.broker.submit = broker_duplicate  # type: ignore[method-assign]
        dup = _buy(gw, "seen-at-broker", quantity=2)
        assert (dup["status"], dup["retry_blocked"], dup["original_order"]["outcome"]) == ("REJECTED", True, "UNKNOWN")
        assert _buy(gw, "seen-at-broker", quantity=2)["original_order"]["outcome"] == "UNKNOWN"

        same_id = ["duplicate: client_order_id 'x' was already approved"]
        other_account = gw.engine.retry_assessment(
            "another-account", gw.build_order(client_order_id="part-1", symbol="AAPL", side="BUY", quantity=10), same_id
        )
        assert other_account["original_order"]["outcome"] == "UNKNOWN"
        never = gw.build_order(client_order_id="never-seen", symbol="AAPL", side="BUY", quantity=10)
        assert gw.engine.retry_assessment("mcp-paper", never, same_id)["original_order"]["outcome"] == "UNKNOWN"
        new_id = gw.build_order(client_order_id="new-id", symbol="AAPL", side="BUY", quantity=10)
        lookalike = gw.engine.retry_assessment("mcp-paper", new_id, ["duplicate: identical order 'part-1' approved"])
        assert (lookalike["retry_blocked"], lookalike["original_order"]["outcome"]) == (True, "UNKNOWN")
        assert calls == ["part-1", "seen-at-broker"]
        assert gw.verify_audit_chain()["ok"] is True


def test_close_status_round_trips_and_rejects_invalid_values() -> None:
    from tradegate.risk.state import OrderRecord, RiskStateError

    base = {
        "client_order_id": "c1",
        "strategy_id": "s",
        "market": "US",
        "symbol": "AAPL",
        "side": "BUY",
        "quantity": 1,
        "order_type": "MARKET",
        "approved_at": SESSION_TIME.isoformat(),
        "trading_day": "2026-06-16",
        "notional": "200",
        "est_cost": "1",
        "fingerprint": "f",
        "open": False,
    }
    assert OrderRecord.from_json(base).closed_status is None
    assert OrderRecord.from_json({**base, "closed_status": "REJECTED"}).closed_status == "REJECTED"
    for bad in ({**base, "closed_status": "SUBMITTED"}, {**base, "open": True, "closed_status": "REJECTED"}):
        with pytest.raises(RiskStateError):
            OrderRecord.from_json(bad)
