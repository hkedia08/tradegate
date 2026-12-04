"""Alpaca Paper Trading REST adapter (fail-closed against live endpoints).

Targets ``https://paper-api.alpaca.markets`` exclusively and refuses ``api.alpaca.markets``
or any non-paper / non-HTTPS URL at construction time. Reads ``ALPACA_API_KEY`` and
``ALPACA_SECRET_KEY`` from environment variables when not passed explicitly.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any
from urllib.parse import urlparse

from tradegate.core.clock import utc_now
from tradegate.core.models import (
    AccountSnapshot,
    BrokerOrderResult,
    Fill,
    Instrument,
    Market,
    Order,
    OrderStatus,
    OrderType,
    Position,
    Side,
    TradingMode,
)
from tradegate.core.quantity import as_quantity, quantity_text

from .errors import BrokerError, DuplicateOrderError, LiveEndpointRefusedError, OrderRejectedError, UnknownOrderError

ALPACA_PAPER_BASE_URL = "https://paper-api.alpaca.markets"
_ALLOWED_PAPER_HOSTS = frozenset({"paper-api.alpaca.markets"})

_ALPACA_STATUS_MAP: dict[str, OrderStatus] = {
    "new": OrderStatus.SUBMITTED,
    "accepted": OrderStatus.SUBMITTED,
    "pending_new": OrderStatus.SUBMITTED,
    "accepted_for_bidding": OrderStatus.SUBMITTED,
    "partially_filled": OrderStatus.PARTIALLY_FILLED,
    "filled": OrderStatus.FILLED,
    "canceled": OrderStatus.CANCELLED,
    "cancelled": OrderStatus.CANCELLED,
    "expired": OrderStatus.EXPIRED,
    "rejected": OrderStatus.REJECTED,
    "suspended": OrderStatus.REJECTED,
    "stopped": OrderStatus.CANCELLED,
    "done_for_day": OrderStatus.EXPIRED,
}


def validate_paper_base_url(base_url: str) -> str:
    """Validate that ``base_url`` points strictly to Alpaca's HTTPS paper endpoint.

    Any live URL (e.g. ``https://api.alpaca.markets``), non-HTTPS scheme, credentials
    in URL, custom port, or unexpected host is rejected fail-closed.
    """
    cleaned = base_url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https":
        raise LiveEndpointRefusedError(f"AlpacaPaperBroker requires HTTPS paper endpoint; refused URL {base_url!r}")
    if parsed.username or parsed.password or parsed.port is not None:
        raise LiveEndpointRefusedError(
            f"AlpacaPaperBroker refuses URLs with embedded credentials or custom ports: {base_url!r}"
        )
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise LiveEndpointRefusedError(
            f"AlpacaPaperBroker expects base origin without path/query; refused {base_url!r}"
        )
    if host not in _ALLOWED_PAPER_HOSTS:
        raise LiveEndpointRefusedError(
            f"AlpacaPaperBroker refuses non-paper host {host!r} (only paper-api.alpaca.markets is allowed)"
        )
    return cleaned


def _parse_iso(ts: str | None, fallback: datetime) -> datetime:
    if not ts:
        return fallback
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


class AlpacaPaperBroker:
    """HTTP adapter for Alpaca Paper Trading implementing ``BrokerAdapter``."""

    mode: TradingMode = TradingMode.PAPER

    def __init__(
        self,
        *,
        api_key: str | None = None,
        secret_key: str | None = None,
        base_url: str = ALPACA_PAPER_BASE_URL,
        timeout: float = 10.0,
        transport: Any | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.base_url = validate_paper_base_url(base_url)
        resolved_key = (api_key or os.environ.get("ALPACA_API_KEY") or os.environ.get("APCA_API_KEY_ID") or "").strip()
        resolved_secret = (
            secret_key or os.environ.get("ALPACA_SECRET_KEY") or os.environ.get("APCA_API_SECRET_KEY") or ""
        ).strip()
        if not resolved_key or not resolved_secret:
            raise BrokerError(
                "Alpaca paper credentials missing: set ALPACA_API_KEY and ALPACA_SECRET_KEY "
                "(or pass api_key and secret_key explicitly)"
            )
        try:
            import httpx
        except ImportError as exc:
            raise ImportError(
                'httpx is required for AlpacaPaperBroker; install with `pip install "git+https://github.com/hkedia08/tradegate.git#egg=tradegate[alpaca]"`'
            ) from exc

        self._clock = clock
        self._client = httpx.Client(
            base_url=self.base_url,
            headers={
                "APCA-API-KEY-ID": resolved_key,
                "APCA-API-SECRET-KEY": resolved_secret,
                "Accept": "application/json",
            },
            timeout=timeout,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> AlpacaPaperBroker:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _request(self, method: str, path: str, *, params: dict[str, Any] | None = None, json_body: Any = None) -> Any:
        response = self._client.request(method, path, params=params, json=json_body)
        if response.status_code == 404:
            raise UnknownOrderError(f"Alpaca paper API 404 on {method} {path}: {response.text}")
        if response.status_code in (403, 422):
            body_text = response.text
            if "client_order_id" in body_text.lower() and "must be unique" in body_text.lower():
                raise DuplicateOrderError(f"Alpaca duplicate client_order_id: {body_text}")
            raise OrderRejectedError(f"Alpaca paper API {response.status_code} on {method} {path}: {body_text}")
        if response.status_code >= 400:
            raise BrokerError(f"Alpaca paper API {response.status_code} on {method} {path}: {response.text}")
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    # ------------------------------------------------------------ BrokerAdapter

    def get_account(self) -> AccountSnapshot:
        acct = self._request("GET", "/v2/account")
        pos_data = self._request("GET", "/v2/positions") or []
        positions: list[Position] = []
        for item in pos_data:
            qty = as_quantity(item["qty"])
            if qty == 0:
                continue
            inst = Instrument(
                symbol=str(item["symbol"]).upper(),
                market=Market.US,
                exchange=str(item.get("exchange") or "US"),
                currency=str(acct.get("currency") or "USD"),
            )
            positions.append(
                Position(
                    instrument=inst,
                    quantity=qty,
                    avg_cost=Decimal(str(item["avg_entry_price"])),
                )
            )
        return AccountSnapshot(
            account_id=str(acct.get("account_number") or acct.get("id") or "alpaca-paper"),
            mode=TradingMode.PAPER,
            currency=str(acct.get("currency") or "USD"),
            cash=Decimal(str(acct["cash"])),
            positions=tuple(positions),
            equity=Decimal(str(acct["equity"])),
            as_of=self._clock(),
        )

    def get_prices(self, instruments: Sequence[Instrument]) -> dict[str, Decimal]:
        """Return latest position mark prices from Alpaca paper positions when held."""
        pos_data = self._request("GET", "/v2/positions") or []
        by_symbol: dict[str, Decimal] = {}
        for item in pos_data:
            if item.get("current_price") is not None:
                by_symbol[str(item["symbol"]).upper()] = Decimal(str(item["current_price"]))
        out: dict[str, Decimal] = {}
        for inst in instruments:
            price = by_symbol.get(inst.symbol.upper())
            if price is not None and price > 0:
                out[f"{inst.market.value}:{inst.symbol}"] = price
                out[inst.symbol] = price
        return out

    def submit(self, order: Order) -> BrokerOrderResult:
        if order.mode is TradingMode.LIVE:
            raise LiveEndpointRefusedError("AlpacaPaperBroker refuses LIVE orders.")
        if order.mode is not TradingMode.PAPER:
            raise OrderRejectedError(f"AlpacaPaperBroker only accepts PAPER orders, got {order.mode.value}")
        order_type_map = {
            OrderType.MARKET: ("market", "day"),
            OrderType.LIMIT: ("limit", "day"),
            OrderType.MOO: ("market", "opg"),
        }
        alpaca_type, tif = order_type_map[order.order_type]
        payload: dict[str, Any] = {
            "symbol": order.instrument.symbol.upper(),
            "qty": quantity_text(order.quantity),
            "side": order.side.value.lower(),
            "type": alpaca_type,
            "time_in_force": tif,
            "client_order_id": order.client_order_id,
        }
        if order.order_type is OrderType.LIMIT:
            if order.limit_price is None or order.limit_price <= 0:
                raise OrderRejectedError("LIMIT order requires a positive limit_price")
            payload["limit_price"] = str(order.limit_price)

        data = self._request("POST", "/v2/orders", json_body=payload)
        broker_id = str(data["id"])
        status = _ALPACA_STATUS_MAP.get(str(data.get("status", "")).lower(), OrderStatus.SUBMITTED)
        fill: Fill | None = None
        if status is OrderStatus.FILLED and data.get("filled_avg_price") is not None:
            fill = Fill(
                client_order_id=order.client_order_id,
                broker_order_id=broker_id,
                instrument=order.instrument,
                side=order.side,
                quantity=as_quantity(data.get("filled_qty", order.quantity)),
                price=Decimal(str(data["filled_avg_price"])),
                fees=Decimal("0"),
                filled_at=_parse_iso(data.get("filled_at"), self._clock()),
            )
        return BrokerOrderResult(
            client_order_id=order.client_order_id,
            broker_order_id=broker_id,
            status=status,
            fill=fill,
        )

    def cancel(self, client_order_id: str) -> None:
        order_data = self._request(
            "GET",
            "/v2/orders:by_client_order_id",
            params={"client_order_id": client_order_id},
        )
        self._request("DELETE", f"/v2/orders/{order_data['id']}")

    def get_order_status(self, client_order_id: str) -> OrderStatus:
        order_data = self._request(
            "GET",
            "/v2/orders:by_client_order_id",
            params={"client_order_id": client_order_id},
        )
        return _ALPACA_STATUS_MAP.get(str(order_data.get("status", "")).lower(), OrderStatus.SUBMITTED)

    def get_fills(self, since: datetime) -> list[Fill]:
        activities = (
            self._request(
                "GET",
                "/v2/account/activities/FILL",
                params={"after": since.isoformat()},
            )
            or []
        )
        fills: list[Fill] = []
        for act in activities:
            ts = _parse_iso(act.get("transaction_time"), self._clock())
            if ts < since:
                continue
            inst = Instrument(symbol=str(act["symbol"]).upper(), market=Market.US, exchange="US", currency="USD")
            side = Side.BUY if str(act.get("side", "")).lower() == "buy" else Side.SELL
            fills.append(
                Fill(
                    client_order_id=str(act.get("client_order_id") or act.get("order_id") or ""),
                    broker_order_id=str(act["order_id"]),
                    instrument=inst,
                    side=side,
                    quantity=as_quantity(act["qty"]),
                    price=Decimal(str(act["price"])),
                    fees=Decimal("0"),
                    filled_at=ts,
                )
            )
        return fills
