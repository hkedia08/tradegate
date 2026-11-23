"""Structural protocols for broker adapters and risk engines."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from .models import (
    AccountSnapshot,
    BrokerOrderResult,
    Fill,
    Instrument,
    Order,
    OrderStatus,
    RiskDecision,
    TradingMode,
)


class BrokerAdapter(Protocol):
    mode: TradingMode

    def get_account(self) -> AccountSnapshot: ...

    def get_prices(self, instruments: Sequence[Instrument]) -> dict[str, Decimal]: ...

    def submit(self, order: Order) -> BrokerOrderResult: ...

    def cancel(self, client_order_id: str) -> None: ...

    def get_order_status(self, client_order_id: str) -> OrderStatus: ...

    def get_fills(self, since: datetime) -> list[Fill]: ...


class RiskEngine(Protocol):
    def check(self, order: Order, account: AccountSnapshot, prices: dict[str, Decimal]) -> RiskDecision: ...

    def kill_switch_active(self) -> bool: ...
