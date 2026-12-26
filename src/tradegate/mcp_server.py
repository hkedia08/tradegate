"""MCP server exposing deterministic TradeGate firewall tools over stdio."""

from __future__ import annotations

import json
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

from tradegate.brokers.alpaca_paper import ALPACA_PAPER_BASE_URL, AlpacaPaperBroker
from tradegate.brokers.local_paper import LocalPaperBroker
from tradegate.core.models import Market, TradingMode
from tradegate.core.protocols import BrokerAdapter
from tradegate.gateway import TradeGateway
from tradegate.risk.config import (
    Limits,
    MarketConfig,
    PathsConfig,
    PortfolioControls,
    RiskConfig,
    load_config,
)
from tradegate.risk.engine import DefaultRiskEngine


def build_gateway_from_env(
    *,
    config_path: str | Path | None = None,
    state_dir: str | Path | None = None,
    broker_kind: str | None = None,
    initial_cash: Decimal | None = None,
) -> TradeGateway:
    """Construct a durable :class:`TradeGateway` from CLI flags or ``TRADEGATE_*`` env vars."""
    resolved_config_path = config_path or os.environ.get("TRADEGATE_CONFIG")
    resolved_state_dir = Path(state_dir or os.environ.get("TRADEGATE_STATE_DIR") or (Path.cwd() / "var" / "tradegate"))
    resolved_state_dir.mkdir(parents=True, exist_ok=True)
    resolved_broker_kind = (broker_kind or os.environ.get("TRADEGATE_BROKER") or "local").strip().lower()

    if resolved_config_path:
        config = load_config(resolved_config_path)
    else:
        enforce_hours = os.environ.get("TRADEGATE_ENFORCE_HOURS", "false").strip().lower() in ("1", "true", "yes")
        default_markets = RiskConfig().markets
        markets = {
            market: MarketConfig(
                **{**mcfg.model_dump(), "enforce_hours": enforce_hours},
            )
            for market, mcfg in default_markets.items()
        }
        config = RiskConfig(
            allowed_modes=(TradingMode.PAPER, TradingMode.SANDBOX),
            require_calendar_in=(TradingMode.PAPER, TradingMode.SANDBOX, TradingMode.LIVE) if enforce_hours else (),
            limits=Limits(allow_downsize=True),
            markets=markets,
            portfolio=PortfolioControls(allow_inferred_start_of_day=True),
            paths=PathsConfig(
                state_path=str(resolved_state_dir / "risk_state.json"),
                audit_log_path=str(resolved_state_dir / "audit.jsonl"),
                kill_switch_state_path=str(resolved_state_dir / "kill_switch.json"),
                kill_switch_flag_path=str(resolved_state_dir / "KILL"),
            ),
        )

    broker: BrokerAdapter
    if resolved_broker_kind in ("local", "paper", "local-paper"):
        cash = initial_cash if initial_cash is not None else Decimal(os.environ.get("TRADEGATE_INITIAL_CASH", "100000"))
        prices: dict[str, Decimal] = {}
        raw_prices = os.environ.get("TRADEGATE_PRICES")
        if raw_prices:
            parsed = json.loads(raw_prices, parse_float=Decimal)
            prices = {str(k).upper(): Decimal(str(v)) for k, v in parsed.items()}
        broker = LocalPaperBroker(
            db_path=resolved_state_dir / "paper_broker.sqlite3",
            initial_cash=cash,
            mode=TradingMode.PAPER,
            prices=prices,
        )
    elif resolved_broker_kind in ("alpaca", "alpaca-paper"):
        base_url = os.environ.get("ALPACA_PAPER_BASE_URL", ALPACA_PAPER_BASE_URL)
        broker = AlpacaPaperBroker(base_url=base_url)
    else:
        raise ValueError(f"unsupported broker {resolved_broker_kind!r}; expected 'local' or 'alpaca-paper'")

    engine = DefaultRiskEngine(config)
    return TradeGateway(engine=engine, broker=broker)


def _load_mcp_server_class() -> type[Any]:
    try:
        from mcp.server.mcpserver import MCPServer

        return MCPServer
    except ImportError:
        try:
            from mcp.server.fastmcp import FastMCP

            return FastMCP
        except ImportError as exc:
            raise ImportError(
                'The official MCP SDK is required to run the MCP server; install with `pip install "git+https://github.com/hkedia08/tradegate.git#egg=tradegate[mcp]"`'
            ) from exc


def create_mcp_server(gateway: TradeGateway) -> Any:
    """Create an MCP server (``MCPServer`` on mcp>=2, ``FastMCP`` on mcp 1.x) exposing TradeGate tools."""
    server_cls = _load_mcp_server_class()
    mcp = server_cls("tradegate")
    bound_agent = os.environ.get("TRADEGATE_AGENT_ID")

    def resolve_agent(requested: str | None) -> str | None:
        if bound_agent is not None and requested not in (None, bound_agent):
            raise ValueError("This MCP server is bound to a different agent")
        return bound_agent if bound_agent is not None else requested

    @mcp.tool()
    def check_order(
        client_order_id: str,
        symbol: str,
        side: str,
        quantity: str,
        order_type: str = "MARKET",
        limit_price: str | None = None,
        reference_price: str | None = None,
        strategy_id: str = "agent",
        market: str = "US",
        fractionable: bool = False,
        tag: str | None = None,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        """Dry-run pre-trade risk check returning approval, adjusted quantity, reasons, warnings, and audit hash."""
        return gateway.check_order(
            client_order_id=client_order_id,
            symbol=symbol,
            side=side,
            quantity=quantity,
            order_type=order_type,
            limit_price=limit_price,
            reference_price=reference_price,
            strategy_id=strategy_id,
            market=Market(market.strip().upper()),
            fractionable=fractionable,
            tag=tag,
            agent_id=resolve_agent(agent_id),
        )

    @mcp.tool()
    def submit_guarded_order(
        client_order_id: str,
        symbol: str,
        side: str,
        quantity: str,
        order_type: str = "MARKET",
        limit_price: str | None = None,
        reference_price: str | None = None,
        strategy_id: str = "agent",
        market: str = "US",
        fractionable: bool = False,
        tag: str | None = None,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        """Submit an idempotent order through the risk firewall to the configured paper broker."""
        return gateway.submit_guarded_order(
            client_order_id=client_order_id,
            symbol=symbol,
            side=side,
            quantity=quantity,
            order_type=order_type,
            limit_price=limit_price,
            reference_price=reference_price,
            strategy_id=strategy_id,
            market=Market(market.strip().upper()),
            fractionable=fractionable,
            tag=tag,
            agent_id=resolve_agent(agent_id),
        )

    @mcp.tool()
    def get_agent_status(agent_id: str) -> dict[str, Any]:
        """Return the configured agent's permissions, persisted usage and recent decision summaries."""
        resolve_agent(agent_id)
        return gateway.get_agent_status(agent_id)

    @mcp.tool()
    def get_portfolio_risk() -> dict[str, Any]:
        """Return current drawdown, gross exposure, daily return, positions, and kill-switch state."""
        return gateway.get_portfolio_risk()

    @mcp.tool()
    def verify_audit_chain() -> dict[str, Any]:
        """Verify SHA-256 hash-chain integrity of audit.jsonl from genesis to the latest sequence."""
        return gateway.verify_audit_chain()

    @mcp.tool()
    def trip_kill_switch(reason: str, actor: str = "mcp_agent") -> dict[str, Any]:
        """Latch the emergency kill switch active and record the halt in the SHA-256 audit chain."""
        return gateway.trip_kill_switch(reason=reason, actor=actor)

    @mcp.tool()
    def release_kill_switch(reason: str, actor: str) -> dict[str, Any]:
        """Release a latched kill switch with an explicit operator reason (>= 5 characters) and actor."""
        return gateway.release_kill_switch(reason=reason, actor=actor)

    return mcp


def run_mcp_stdio(
    *,
    config_path: str | Path | None = None,
    state_dir: str | Path | None = None,
    broker_kind: str | None = None,
    initial_cash: Decimal | None = None,
) -> None:
    """Start the TradeGate FastMCP server over stdio."""
    gateway = build_gateway_from_env(
        config_path=config_path,
        state_dir=state_dir,
        broker_kind=broker_kind,
        initial_cash=initial_cash,
    )
    try:
        server = create_mcp_server(gateway)
        server.run(transport="stdio")
    finally:
        gateway.close()


def main() -> None:
    run_mcp_stdio()
