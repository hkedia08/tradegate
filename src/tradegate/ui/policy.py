"""Sandbox configuration, editable policy model, and copy-paste MCP client config."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from datetime import time as dtime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from tradegate.core.models import Market, TradingMode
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


@dataclass(frozen=True)
class PolicySettings:
    """User-editable risk policy controls backed by Pydantic-validated :class:`RiskConfig`."""

    max_position_weight_pct: Decimal = Decimal("20")
    max_order_pct_equity_pct: Decimal = Decimal("20")
    max_gross_exposure_pct: Decimal = Decimal("100")
    max_orders_per_day: int = 50
    allow_downsize: bool = True
    blocked_symbols: tuple[str, ...] = ()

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
        def _parse_pct(key: str, low: Decimal, high: Decimal, default: Decimal) -> Decimal:
            if key not in payload or payload[key] is None or str(payload[key]).strip() == "":
                return default
            raw = payload[key]
            if isinstance(raw, bool):
                raise ValueError(f"{key} must be a number between {low} and {high}")
            try:
                val = Decimal(str(raw))
            except InvalidOperation as exc:
                raise ValueError(f"invalid {key}: {raw!r}") from exc
            if val < low or val > high:
                raise ValueError(f"{key} must be between {low} and {high}")
            return val.quantize(Decimal("0.01")) if val != val.to_integral_value() else val

        pos_pct = _parse_pct("max_position_weight_pct", Decimal("1"), Decimal("100"), base.max_position_weight_pct)
        ord_pct = _parse_pct("max_order_pct_equity_pct", Decimal("1"), Decimal("100"), base.max_order_pct_equity_pct)
        gross_pct = _parse_pct("max_gross_exposure_pct", Decimal("10"), Decimal("100"), base.max_gross_exposure_pct)
        if pos_pct > gross_pct:
            raise ValueError("Max per-stock limit cannot exceed max total invested limit.")
        if ord_pct > gross_pct:
            raise ValueError("Max single-trade limit cannot exceed max total invested limit.")

        if "max_orders_per_day" not in payload or payload["max_orders_per_day"] is None:
            max_orders = base.max_orders_per_day
        else:
            raw_mo = payload["max_orders_per_day"]
            if isinstance(raw_mo, bool):
                raise ValueError("max_orders_per_day must be an integer between 1 and 500")
            try:
                mo_dec = Decimal(str(raw_mo))
            except InvalidOperation as exc:
                raise ValueError(f"invalid max_orders_per_day: {raw_mo!r}") from exc
            if mo_dec != mo_dec.to_integral_value() or mo_dec < 1 or mo_dec > 500:
                raise ValueError("max_orders_per_day must be an integer between 1 and 500")
            max_orders = int(mo_dec)

        if "allow_downsize" not in payload or payload["allow_downsize"] is None:
            allow_downsize = base.allow_downsize
        else:
            raw_ds = payload["allow_downsize"]
            if not isinstance(raw_ds, bool):
                raise ValueError("allow_downsize must be a boolean")
            allow_downsize = raw_ds

        if "blocked_symbols" not in payload or payload["blocked_symbols"] is None:
            blocked = base.blocked_symbols
        else:
            raw_blocked = payload["blocked_symbols"]
            if isinstance(raw_blocked, str):
                items = [part.strip().upper() for part in raw_blocked.split(",") if part.strip()]
            elif isinstance(raw_blocked, list):
                items = [str(part).strip().upper() for part in raw_blocked if str(part).strip()]
            else:
                raise ValueError("blocked_symbols must be a list of ticker symbols or comma-separated string")
            deduped: list[str] = []
            for sym in items:
                if not SYMBOL_RE.match(sym):
                    raise ValueError(f"invalid blocked symbol: {sym!r}")
                if sym not in deduped:
                    deduped.append(sym)
            if len(deduped) > 20:
                raise ValueError("blocked_symbols accepts at most 20 symbols")
            blocked = tuple(deduped)

        return cls(
            max_position_weight_pct=pos_pct,
            max_order_pct_equity_pct=ord_pct,
            max_gross_exposure_pct=gross_pct,
            max_orders_per_day=max_orders,
            allow_downsize=allow_downsize,
            blocked_symbols=blocked,
        )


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
    """Return copy-paste MCP client JSON configs and CLI quickstart commands."""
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
    return {
        "local_mcp_json": json.dumps(local_mcp, indent=2),
        "alpaca_mcp_json": json.dumps(alpaca_mcp, indent=2),
        "cli_commands": {
            "install": 'pip install -e ".[all]"',
            "run_ui": "tradegate ui",
            "run_demo": "tradegate demo",
            "run_mcp": "tradegate mcp --state-dir ./var/tradegate --broker local --initial-cash 100000",
            "verify_audit": "tradegate verify-audit tradegate-audit.jsonl",
        },
        "tools": [
            "check_order",
            "submit_guarded_order",
            "get_portfolio_risk",
            "verify_audit_chain",
            "trip_kill_switch",
            "release_kill_switch",
        ],
    }
