"""Tests for LocalPaperBroker and AlpacaPaperBroker (mocked HTTP + fail-closed live guard)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from tradegate.brokers.alpaca_paper import AlpacaPaperBroker, validate_paper_base_url
from tradegate.brokers.errors import DuplicateOrderError, LiveEndpointRefusedError, OrderRejectedError
from tradegate.brokers.local_paper import LocalPaperBroker
from tradegate.core.models import Instrument, Market, Order, OrderStatus, OrderType, Side, TradingMode

NOW = datetime(2026, 6, 16, 14, 30, tzinfo=UTC)
AAPL = Instrument(symbol="AAPL", market=Market.US, exchange="NASDAQ", currency="USD")


def _order(cid: str, side: Side = Side.BUY, qty: int = 10, mode: TradingMode = TradingMode.PAPER) -> Order:
    return Order(
        client_order_id=cid,
        strategy_id="test",
        instrument=AAPL,
        side=side,
        quantity=qty,
        order_type=OrderType.MARKET,
        limit_price=None,
        created_at=NOW,
        mode=mode,
    )


def test_local_paper_broker_persistence_idempotency_and_live_refusal(tmp_path: Path) -> None:
    with pytest.raises(LiveEndpointRefusedError):
        LocalPaperBroker(mode=TradingMode.LIVE)

    db_path = tmp_path / "broker.sqlite3"
    with LocalPaperBroker(
        db_path,
        initial_cash=Decimal("50000"),
        prices={"AAPL": Decimal("200")},
        clock=lambda: NOW,
    ) as broker:
        with pytest.raises(LiveEndpointRefusedError):
            broker.submit(_order("live-1", mode=TradingMode.LIVE))

        res = broker.submit(_order("buy-1", Side.BUY, 10))
        assert res.status is OrderStatus.FILLED
        assert res.fill is not None
        assert res.fill.quantity == 10

        with pytest.raises(DuplicateOrderError):
            broker.submit(_order("buy-1", Side.BUY, 10))

        # Cannot sell more than held
        with pytest.raises(OrderRejectedError):
            broker.submit(_order("sell-too-much", Side.SELL, 11))

        snap = broker.get_account()
        assert len(snap.positions) == 1
        assert snap.positions[0].quantity == 10
        assert snap.cash < Decimal("50000")

    # Re-open SQLite file and verify exact state survived
    with LocalPaperBroker(db_path, initial_cash=Decimal("1"), clock=lambda: NOW) as reopened:
        snap2 = reopened.get_account()
        assert len(snap2.positions) == 1
        assert snap2.positions[0].quantity == 10
        assert reopened.get_order_status("buy-1") is OrderStatus.FILLED


def test_local_paper_currency_is_durable(tmp_path: Path) -> None:
    path = tmp_path / "paper.sqlite"
    with LocalPaperBroker(path, currency="INR", initial_cash=Decimal("1000")) as original:
        account = original.get_account()
    with LocalPaperBroker(path) as reopened:
        snapshot = reopened.get_account()
        assert (snapshot.currency, snapshot.cash) == (account.currency, account.cash) == ("INR", Decimal("1000"))


def test_local_paper_sell_fee_shortfall_rolls_back() -> None:
    with LocalPaperBroker(
        initial_cash=Decimal("1.50"), slippage_bps=Decimal(0), prices={"AAPL": Decimal("0.50")}, clock=lambda: NOW
    ) as broker:
        broker.submit(_order("buy", qty=1))
        assert broker.get_account().cash == 0
        with pytest.raises(OrderRejectedError, match="sell fees"):
            broker.submit(_order("sell", side=Side.SELL, qty=1))
        assert broker.get_account().cash == 0
        assert broker.get_account().positions[0].quantity == 1
        assert len(broker.get_fills(NOW)) == 1


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://api.alpaca.markets",
        "https://api.alpaca.markets/",
        "http://paper-api.alpaca.markets",
        "https://paper-api.alpaca.markets:8443",
        "https://user:pass@paper-api.alpaca.markets",
        "https://paper-api.alpaca.markets.evil.com",
        "https://paper-api.alpaca.markets/v2",
        "https://localhost",
    ],
)
def test_alpaca_paper_broker_refuses_live_and_non_paper_urls(bad_url: str) -> None:
    with pytest.raises(LiveEndpointRefusedError):
        validate_paper_base_url(bad_url)
    with pytest.raises(LiveEndpointRefusedError):
        AlpacaPaperBroker(api_key="pk", secret_key="sk", base_url=bad_url)


def test_alpaca_paper_broker_mocked_http_flow() -> None:
    requests_seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "paper-api.alpaca.markets"
        assert request.headers["APCA-API-KEY-ID"] == "test-key"
        assert request.headers["APCA-API-SECRET-KEY"] == "test-secret"
        requests_seen.append((request.method, request.url.path))

        if request.method == "GET" and request.url.path == "/v2/account":
            return httpx.Response(
                200,
                json={"account_number": "PA123", "currency": "USD", "cash": "80000.00", "equity": "100000.00"},
            )
        if request.method == "GET" and request.url.path == "/v2/positions":
            return httpx.Response(
                200,
                json=[
                    {
                        "symbol": "AAPL",
                        "exchange": "NASDAQ",
                        "qty": "100",
                        "avg_entry_price": "195.00",
                        "current_price": "200.00",
                    }
                ],
            )
        if request.method == "POST" and request.url.path == "/v2/orders":
            return httpx.Response(
                200,
                json={
                    "id": "alp-ord-42",
                    "status": "filled",
                    "filled_qty": "10",
                    "filled_avg_price": "200.25",
                    "filled_at": "2026-06-16T14:30:01Z",
                },
            )
        if request.method == "GET" and request.url.path == "/v2/orders:by_client_order_id":
            return httpx.Response(200, json={"id": "alp-ord-42", "status": "filled"})
        return httpx.Response(404, text="not found")

    transport = httpx.MockTransport(handler)
    with AlpacaPaperBroker(api_key="test-key", secret_key="test-secret", transport=transport, clock=lambda: NOW) as brk:
        acct = brk.get_account()
        assert acct.account_id == "PA123"
        assert acct.mode is TradingMode.PAPER
        assert acct.equity == Decimal("100000.00")
        assert len(acct.positions) == 1
        assert acct.positions[0].quantity == 100

        prices = brk.get_prices([AAPL])
        assert prices["US:AAPL"] == Decimal("200.00")

        res = brk.submit(_order("alp-cid-1", Side.BUY, 10))
        assert res.broker_order_id == "alp-ord-42"
        assert res.status is OrderStatus.FILLED
        assert res.fill is not None
        assert res.fill.price == Decimal("200.25")

        assert brk.get_order_status("alp-cid-1") is OrderStatus.FILLED

        with pytest.raises(LiveEndpointRefusedError):
            brk.submit(_order("alp-live", mode=TradingMode.LIVE))

    assert ("POST", "/v2/orders") in requests_seen
