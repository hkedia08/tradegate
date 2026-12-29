"""Sandbox configuration, frozen Pydantic boundary schemas, and copy-paste MCP client config."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from datetime import time as dtime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from tradegate.core.models import Market, TradingMode
from tradegate.presets import list_presets
from tradegate.risk.config import (
    FeeConfig,
    Limits,
    MarketConfig,
    PathsConfig,
    PortfolioControls,
    RestrictedSymbols,
    RiskConfig,
)

ACCOUNT_ID = "sandbox-paper"
INITIAL_CASH = Decimal("100000.00")
NYSE_TZ = ZoneInfo("America/New_York")
# Regular NYSE session baseline: Tuesday 2026-06-16 10:30:00 EDT (14:30:00 UTC)
BASE_SESSION_UTC = datetime(2026, 6, 16, 14, 30, 0, tzinfo=UTC)
HOLIDAY_SESSION_UTC = datetime(2026, 7, 3, 14, 30, 0, tzinfo=UTC)

SYMBOL_RE = re.compile(r"^[A-Z0-9._-]{1,12}$")

DEFAULT_PRICES: dict[str, Decimal] = {
    "AAPL": Decimal("200.00"),
    "MSFT": Decimal("400.00"),
    "NVDA": Decimal("125.00"),
    "SPY": Decimal("520.00"),
}


class _StrictSchema(BaseModel):
    """Base for immutable HTTP boundary schemas (forbids unknown fields)."""

    model_config = ConfigDict(frozen=True, extra="forbid")


def _reject_bool_numeric(value: Any, field_name: str) -> Any:
    if isinstance(value, bool):
        raise ValueError(f"invalid {field_name}: {value!r}")
    return value


class PolicySettings(_StrictSchema):
    """User-editable risk policy controls backed by Pydantic-validated :class:`RiskConfig`."""

    max_position_weight_pct: Decimal = Field(default=Decimal("20"), ge=Decimal("1"), le=Decimal("100"))
    max_order_pct_equity_pct: Decimal = Field(default=Decimal("20"), ge=Decimal("1"), le=Decimal("100"))
    max_gross_exposure_pct: Decimal = Field(default=Decimal("100"), ge=Decimal("10"), le=Decimal("100"))
    max_orders_per_day: int = Field(default=50, ge=1, le=500)
    allow_downsize: bool = True
    blocked_symbols: tuple[str, ...] = ()

    @field_validator("max_position_weight_pct", "max_order_pct_equity_pct", "max_gross_exposure_pct", mode="before")
    @classmethod
    def _parse_pct(cls, value: Any, info: Any) -> Decimal:
        _reject_bool_numeric(value, info.field_name)
        try:
            dec = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValueError(f"invalid {info.field_name}: {value!r}") from exc
        if not dec.is_finite():
            raise ValueError(f"{info.field_name} must be finite")
        if dec <= 0 or dec > 100 or dec != dec.quantize(Decimal("0.01")):
            raise ValueError(f"{info.field_name} must be a percentage up to 100 with at most two decimal places")
        return dec

    @field_validator("max_orders_per_day", mode="before")
    @classmethod
    def _parse_max_orders(cls, value: Any) -> int:
        _reject_bool_numeric(value, "max_orders_per_day")
        try:
            dec = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValueError(f"invalid max_orders_per_day: {value!r}") from exc
        if not dec.is_finite() or not 1 <= dec <= 500 or dec != dec.to_integral_value():
            raise ValueError("max_orders_per_day must be a whole integer between 1 and 500")
        return int(dec)

    @field_validator("allow_downsize", mode="before")
    @classmethod
    def _strict_bool(cls, value: Any) -> bool:
        if not isinstance(value, bool):
            raise ValueError("allow_downsize must be a boolean")
        return value

    @field_validator("blocked_symbols", mode="before")
    @classmethod
    def _parse_blocked(cls, value: Any) -> tuple[str, ...]:
        if isinstance(value, str):
            raw_items = [part.strip() for part in value.split(",") if part.strip()]
        elif isinstance(value, (list, tuple)) and all(isinstance(part, str) for part in value):
            raw_items = [part.strip() for part in value if part.strip()]
        else:
            raise ValueError("blocked_symbols must be a list of ticker symbols or comma-separated string")
        deduped: list[str] = []
        for raw_sym in raw_items:
            if not raw_sym.isascii():
                raise ValueError(f"invalid non-ASCII blocked symbol: {raw_sym!r}")
            sym = raw_sym.upper()
            if not SYMBOL_RE.match(sym):
                raise ValueError(f"invalid blocked symbol: {sym!r}")
            if sym not in deduped:
                deduped.append(sym)
        if len(deduped) > 20:
            raise ValueError("blocked_symbols accepts at most 20 symbols")
        return tuple(deduped)

    @model_validator(mode="after")
    def _check_bounds_consistency(self) -> PolicySettings:
        if self.max_position_weight_pct > self.max_gross_exposure_pct:
            raise ValueError("Max per-stock limit cannot exceed max total invested limit.")
        if self.max_order_pct_equity_pct > self.max_gross_exposure_pct:
            raise ValueError("Max single-trade limit cannot exceed max total invested limit.")
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_position_weight_pct": float(self.max_position_weight_pct),
            "max_order_pct_equity_pct": float(self.max_order_pct_equity_pct),
            "max_gross_exposure_pct": float(self.max_gross_exposure_pct),
            "max_orders_per_day": self.max_orders_per_day,
            "allow_downsize": self.allow_downsize,
            "blocked_symbols": list(self.blocked_symbols),
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any], *, base: PolicySettings) -> PolicySettings:
        """Merge partial ``payload`` updates onto ``base`` and validate strictly."""
        merged = base.model_dump()
        for key, val in payload.items():
            if val is None or (isinstance(val, str) and val.strip() == "" and key != "blocked_symbols"):
                continue
            merged[key] = val
        return cls.model_validate(merged)


class OrderRequest(_StrictSchema):
    """Strict boundary schema for ``POST /api/order``."""

    action: Literal["check", "submit"] = "submit"
    symbol: str
    side: Literal["BUY", "SELL"] = "BUY"
    quantity: int
    order_type: Literal["MARKET", "LIMIT"] = "MARKET"
    limit_price: Decimal | None = None
    client_order_id: str = ""
    strategy_id: str = "agent"

    @field_validator("action", mode="before")
    @classmethod
    def _norm_action(cls, value: Any) -> str:
        return str(value).strip().lower()

    @field_validator("symbol", mode="before")
    @classmethod
    def _norm_symbol(cls, value: Any) -> str:
        raw = value.strip() if isinstance(value, str) else ""
        if not raw or not raw.isascii():
            raise ValueError("valid ASCII symbol is required")
        sym = raw.upper()
        if not SYMBOL_RE.match(sym):
            raise ValueError("valid symbol is required")
        return sym

    @field_validator("side", "order_type", mode="before")
    @classmethod
    def _norm_upper(cls, value: Any) -> str:
        return str(value).strip().upper()

    @field_validator("quantity", mode="before")
    @classmethod
    def _parse_quantity(cls, value: Any) -> int:
        _reject_bool_numeric(value, "quantity")
        if value is None or str(value).strip() == "":
            raise ValueError("quantity is required")
        try:
            dec = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValueError(f"invalid quantity: {value!r}") from exc
        if not dec.is_finite() or dec != dec.to_integral_value() or dec <= 0:
            raise ValueError("quantity must be a positive whole integer")
        if dec > 2**53 - 1:
            raise ValueError("quantity exceeds the precise integer range for this sandbox")
        return int(dec)

    @field_validator("limit_price", mode="before")
    @classmethod
    def _parse_limit(cls, value: Any) -> Decimal | None:
        if value is None or str(value).strip() == "":
            return None
        _reject_bool_numeric(value, "limit_price")
        try:
            dec = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValueError(f"invalid limit_price: {value!r}") from exc
        if not dec.is_finite():
            raise ValueError("limit_price must be finite")
        return dec

    @field_validator("client_order_id", "strategy_id", mode="before")
    @classmethod
    def _strip_text(cls, value: Any) -> str:
        return "" if value is None else str(value).strip()

    @model_validator(mode="after")
    def _validate_limit_requirement(self) -> OrderRequest:
        if self.order_type == "LIMIT" and self.limit_price is None:
            raise ValueError("limit_price is required for LIMIT orders")
        if self.order_type == "MARKET" and self.limit_price is not None:
            raise ValueError("MARKET orders must not specify limit_price")
        return self


class KillSwitchRequest(_StrictSchema):
    """Strict boundary schema for ``POST /api/kill-switch/{trip,release}``."""

    reason: str = ""
    actor: str = "operator"

    @field_validator("reason", "actor", mode="before")
    @classmethod
    def _strip(cls, value: Any) -> str:
        return "" if value is None else str(value).strip()


def build_sandbox_config(root: Path, policy: PolicySettings) -> RiskConfig:
    """Build a paper-only :class:`RiskConfig` bound to ``root`` and ``policy``."""
    hundred = Decimal("100")
    return RiskConfig(
        allowed_modes=(TradingMode.PAPER,),
        require_calendar_in=(TradingMode.PAPER,),
        require_durable_paths_in=(TradingMode.PAPER,),
        limits=Limits(
            max_position_weight=policy.max_position_weight_pct / hundred,
            max_gross_exposure=policy.max_gross_exposure_pct / hundred,
            max_order_pct_equity=policy.max_order_pct_equity_pct / hundred,
            max_orders_per_day=policy.max_orders_per_day,
            max_order_age_seconds=300,
            max_account_age_seconds=300,
            price_collar_pct=Decimal("0.05"),
            allow_downsize=policy.allow_downsize,
        ),
        restricted=RestrictedSymbols(blocked=policy.blocked_symbols, allow_reducing_sells=True),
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
        portfolio=PortfolioControls(
            timezone="America/New_York",
            day_boundary=dtime(0, 0),
            daily_loss_limit_pct=Decimal("0.03"),
            allow_inferred_start_of_day=True,
        ),
        paths=PathsConfig(
            state_path=str(root / "risk_state.json"),
            audit_log_path=str(root / "audit.jsonl"),
            kill_switch_state_path=str(root / "kill_switch.json"),
            kill_switch_flag_path=str(root / "KILL"),
        ),
    )


def build_mcp_config_payload() -> dict[str, Any]:
    """Return copy-paste MCP client JSON configs, 1-line proxy templates, presets, and CLI quickstart."""
    local_mcp = {
        "mcpServers": {
            "tradegate": {
                "command": "tradegate-mcp",
                "env": {
                    "TRADEGATE_STATE_DIR": "./var/tradegate",
                    "TRADEGATE_BROKER": "local",
                    "TRADEGATE_INITIAL_CASH": "100000",
                    "TRADEGATE_PRICES": '{"AAPL":"200.00","MSFT":"400.00","NVDA":"125.00","SPY":"520.00"}',
                },
            }
        }
    }
    alpaca_mcp = {
        "mcpServers": {
            "tradegate": {
                "command": "tradegate-mcp",
                "env": {
                    "TRADEGATE_STATE_DIR": "./var/tradegate",
                    "TRADEGATE_BROKER": "alpaca-paper",
                    "ALPACA_API_KEY": "PK_YOUR_PAPER_KEY",
                    "ALPACA_SECRET_KEY": "YOUR_PAPER_SECRET",
                },
            }
        }
    }
    brokers = [
        {
            "id": "alpaca",
            "name": "Alpaca MCP",
            "default_preset": "alpaca-pdt-safe",
            "upstream_cmd": ["uvx", "alpaca-mcp-server"],
            "env": {"ALPACA_API_KEY": "PK_YOUR_PAPER_KEY", "ALPACA_SECRET_KEY": "YOUR_PAPER_SECRET"},
        },
        {
            "id": "zerodha",
            "name": "Zerodha Kite MCP",
            "default_preset": "sebi-retail-guard",
            "upstream_cmd": ["npx", "-y", "@zerodha/kite-mcp"],
            "env": {"KITE_API_KEY": "YOUR_KITE_KEY", "KITE_ACCESS_TOKEN": "YOUR_KITE_TOKEN"},
        },
        {
            "id": "ibkr",
            "name": "IBKR MCP",
            "default_preset": "alpaca-pdt-safe",
            "upstream_cmd": ["uvx", "ibkr-mcp-server"],
            "env": {"IBKR_ACCOUNT_ID": "DU1234567", "IBKR_PAPER": "true"},
        },
        {
            "id": "hyperliquid",
            "name": "Hyperliquid MCP",
            "default_preset": "crypto-perp-anti-liq",
            "upstream_cmd": ["npx", "-y", "hyperliquid-mcp"],
            "env": {"HYPERLIQUID_NETWORK": "testnet", "HYPERLIQUID_WALLET": "0xYOUR_TESTNET_WALLET"},
        },
        {
            "id": "coinbase",
            "name": "Coinbase AgentKit",
            "default_preset": "crypto-perp-anti-liq",
            "upstream_cmd": ["npx", "-y", "@coinbase/agentkit-mcp"],
            "env": {"CDP_API_KEY_NAME": "YOUR_CDP_KEY", "CDP_NETWORK_ID": "base-sepolia"},
        },
    ]
    clients = [
        {"id": "claude", "name": "Claude Desktop", "file": "claude_desktop_config.json", "kind": "mcp_json"},
        {"id": "cursor", "name": "Cursor", "file": ".cursor/mcp.json", "kind": "mcp_json"},
        {"id": "windsurf", "name": "Windsurf", "file": "~/.codeium/windsurf/mcp_config.json", "kind": "mcp_json"},
        {"id": "openai", "name": "OpenAI Agents", "file": "agent.py", "kind": "python_openai"},
        {"id": "langgraph", "name": "LangGraph", "file": "graph.py", "kind": "python_langgraph"},
    ]
    local_paper_quickstart = (
        "# Option A: Published PyPI 0.3.0+ (paper-only, zero credentials; [mcp] adds the local MCP server)\n"
        'pip install "tradegate-firewall[mcp]>=0.3.0"\n'
        "tradegate init --preset strict-sandbox\n"
        "tradegate doctor --config policy.yaml --verify\n"
        "tradegate demo\n"
        "\n"
        "# Option B: From this source checkout (may include changes newer than the latest release)\n"
        'pip install ".[mcp]"\n'
        "tradegate init --preset strict-sandbox\n"
        "tradegate doctor --config policy.yaml --verify"
    )
    return {
        "local_mcp_json": json.dumps(local_mcp, indent=2),
        "alpaca_mcp_json": json.dumps(alpaca_mcp, indent=2),
        "local_paper_quickstart": local_paper_quickstart,
        "simulation_notice": (
            "Hosted browser simulation only — does not guard your local or live agent. "
            "Run the local paper-only commands below on your machine to verify your own policy."
        ),
        "clients": clients,
        "brokers": brokers,
        "presets": list_presets(),
        "cli_commands": {
            "install": 'pip install "tradegate-firewall>=0.3.0"',
            "install_mcp": 'pip install "tradegate-firewall[mcp]>=0.3.0"',
            "init_preset": "tradegate init --preset strict-sandbox",
            "doctor_published": "tradegate doctor --config policy.yaml --verify",
            "verify_local": "tradegate doctor --config policy.yaml --verify",
            "run_proxy": "tradegate proxy --policy policy.yaml --broker-profile alpaca -- uvx alpaca-mcp-server",
            "run_ui": "tradegate ui",
            "run_demo": "tradegate demo",
            "run_mcp": "tradegate mcp --state-dir ./var/tradegate --broker local --initial-cash 100000",
            "verify_audit": "tradegate verify tradegate-audit.jsonl",
        },
        "tools": [
            "check_order",
            "submit_guarded_order",
            "get_portfolio_risk",
            "get_agent_status",
            "verify_audit_chain",
            "trip_kill_switch",
            "release_kill_switch",
        ],
    }
