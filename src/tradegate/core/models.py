"""Immutable domain models for pre-trade risk evaluation and execution."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Literal

from .quantity import DEFAULT_QTY_STEP, Quantity, as_quantity


class Market(Enum):
    US = "US"
    IN = "IN"
    CRYPTO = "CRYPTO"


class Side(Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    MOO = "MOO"


class OrderStatus(Enum):
    NEW = "NEW"
    SUBMITTED = "SUBMITTED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


class TradingMode(Enum):
    BACKTEST = "BACKTEST"
    PAPER = "PAPER"
    SANDBOX = "SANDBOX"
    LIVE = "LIVE"


@dataclass(frozen=True)
class Instrument:
    symbol: str
    market: Market = Market.US
    exchange: str = "NASDAQ"
    currency: str = "USD"
    lot_size: int = 1
    tick_size: Decimal = Decimal("0.01")
    fractionable: bool = False
    qty_step: Decimal = DEFAULT_QTY_STEP

    def __post_init__(self) -> None:
        if not self.symbol.strip():
            raise ValueError("Instrument.symbol must be non-empty.")
        if self.fractionable and not Decimal("0") < self.qty_step <= Decimal("1"):
            raise ValueError("Instrument.qty_step must be in (0, 1] for fractionable instruments.")


@dataclass(frozen=True)
class Order:
    client_order_id: str
    strategy_id: str
    instrument: Instrument
    side: Side
    quantity: Quantity
    order_type: OrderType
    limit_price: Decimal | None
    created_at: datetime
    mode: TradingMode = TradingMode.PAPER
    tag: str | None = None
    agent_id: str | None = None

    def __post_init__(self) -> None:
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("Order.created_at must be timezone-aware.")
        object.__setattr__(self, "quantity", as_quantity(self.quantity))


@dataclass(frozen=True)
class Fill:
    client_order_id: str
    broker_order_id: str
    instrument: Instrument
    side: Side
    quantity: Quantity
    price: Decimal
    fees: Decimal
    filled_at: datetime

    def __post_init__(self) -> None:
        if self.filled_at.tzinfo is None or self.filled_at.utcoffset() is None:
            raise ValueError("Fill.filled_at must be timezone-aware.")
        object.__setattr__(self, "quantity", as_quantity(self.quantity))


@dataclass(frozen=True)
class Position:
    instrument: Instrument
    quantity: Quantity
    avg_cost: Decimal

    def __post_init__(self) -> None:
        object.__setattr__(self, "quantity", as_quantity(self.quantity))


@dataclass(frozen=True)
class AccountSnapshot:
    account_id: str
    mode: TradingMode
    currency: str
    cash: Decimal
    positions: tuple[Position, ...]
    equity: Decimal
    as_of: datetime


@dataclass(frozen=True)
class HumanReview:
    notional: Decimal
    currency: str
    threshold: Decimal
    policy_field: Literal["soft_notional_limit", "human_review_notional"]
    agent_id: str | None

    @property
    def comparator(self) -> str:
        return ">=" if self.policy_field == "human_review_notional" else ">"


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    order: Order
    reasons: tuple[str, ...]
    adjusted_quantity: Quantity | None = None
    warnings: tuple[str, ...] = ()
    audit_hash: str | None = None
    requires_human_approval: bool = False
    approval_token: str | None = None
    human_review: HumanReview | None = None


@dataclass(frozen=True)
class BrokerOrderResult:
    client_order_id: str
    broker_order_id: str
    status: OrderStatus
    fill: Fill | None = None
    reason: str | None = None
