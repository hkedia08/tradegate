"""Deterministic local SQLite / in-memory paper broker for zero-credential testing and sandboxing.

Properties:
* Refuses ``TradingMode.LIVE`` unconditionally.
* Persists cash, positions, orders, fills, and marks in SQLite (or ``:memory:``).
* Enforces mode matching, idempotent ``client_order_id``, no shorting, and no negative cash.
* Fills marketable orders deterministically against supplied marks with configurable slippage/fees.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from pathlib import Path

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
from tradegate.core.quantity import Quantity, as_quantity, is_valid_quantity, quantity_text

from .errors import DuplicateOrderError, LiveEndpointRefusedError, OrderRejectedError, UnknownOrderError

ZERO = Decimal("0")
BPS = Decimal("10000")
MONEY_STEP = Decimal("0.01")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    client_order_id TEXT NOT NULL UNIQUE,
    broker_order_id TEXT NOT NULL UNIQUE,
    symbol TEXT NOT NULL,
    market TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity TEXT NOT NULL,
    order_type TEXT NOT NULL,
    limit_price TEXT,
    status TEXT NOT NULL,
    filled_qty TEXT NOT NULL DEFAULT '0',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    reason TEXT
);
CREATE TABLE IF NOT EXISTS fills (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    client_order_id TEXT NOT NULL,
    broker_order_id TEXT NOT NULL,
    instrument_json TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity TEXT NOT NULL,
    price TEXT NOT NULL,
    fees TEXT NOT NULL,
    filled_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS positions (
    instrument_key TEXT PRIMARY KEY,
    instrument_json TEXT NOT NULL,
    quantity TEXT NOT NULL,
    avg_cost TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS marks (
    symbol TEXT PRIMARY KEY,
    price TEXT NOT NULL,
    as_of TEXT NOT NULL
);
"""


def _instrument_to_dict(inst: Instrument) -> dict[str, object]:
    return {
        "symbol": inst.symbol,
        "market": inst.market.value,
        "exchange": inst.exchange,
        "currency": inst.currency,
        "lot_size": inst.lot_size,
        "tick_size": str(inst.tick_size),
        "fractionable": inst.fractionable,
        "qty_step": str(inst.qty_step),
    }


def _instrument_from_dict(data: dict[str, object]) -> Instrument:
    return Instrument(
        symbol=str(data["symbol"]),
        market=Market(str(data["market"])),
        exchange=str(data["exchange"]),
        currency=str(data["currency"]),
        lot_size=int(str(data["lot_size"])),
        tick_size=Decimal(str(data["tick_size"])),
        fractionable=bool(data.get("fractionable", False)),
        qty_step=Decimal(str(data.get("qty_step", "0.000001"))),
    )


def _round_adverse(price: Decimal, tick: Decimal, side: Side) -> Decimal:
    if tick <= ZERO:
        return price
    rounding = ROUND_CEILING if side is Side.BUY else ROUND_FLOOR
    steps = (price / tick).to_integral_value(rounding=rounding)
    return max(tick, steps * tick)


def _money(value: Decimal) -> Decimal:
    return value.quantize(MONEY_STEP, rounding=ROUND_HALF_UP)


def _broker_order_id(client_order_id: str) -> str:
    return "local-" + hashlib.sha256(client_order_id.encode("utf-8")).hexdigest()[:16]


class LocalPaperBroker:
    """Deterministic SQLite-backed paper broker implementing ``BrokerAdapter``."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        *,
        initial_cash: Decimal = Decimal("100000"),
        account_id: str = "local-paper",
        currency: str = "USD",
        mode: TradingMode = TradingMode.PAPER,
        slippage_bps: Decimal = Decimal("2"),
        fee_bps: Decimal = Decimal("5"),
        min_fee: Decimal = Decimal("1"),
        prices: Mapping[str, Decimal] | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        if mode is TradingMode.LIVE:
            raise LiveEndpointRefusedError("LocalPaperBroker refuses LIVE mode.")
        if not initial_cash.is_finite() or initial_cash < ZERO:
            raise ValueError("initial_cash must be finite and non-negative")
        self.mode = mode
        self.slippage_bps = slippage_bps
        self.fee_bps = fee_bps
        self.min_fee = min_fee
        self._clock = clock
        self._lock = threading.RLock()

        path_str = str(db_path)
        if path_str != ":memory:":
            Path(path_str).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path_str, check_same_thread=False, isolation_level=None, timeout=30.0)
        self._conn.executescript(_SCHEMA)
        try:
            self.account_id, self.currency = self._init_meta(account_id, initial_cash, currency)
            if prices:
                self.set_prices(prices)
        except (ValueError, ArithmeticError, sqlite3.Error):
            self._conn.close()
            raise

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def _init_meta(self, account_id: str, initial_cash: Decimal, currency: str) -> tuple[str, str]:
        with self._tx() as conn:
            meta = dict(conn.execute("SELECT key, value FROM meta"))
            if meta:
                if not all(meta.get(key) for key in ("account_id", "currency", "cash")):
                    raise ValueError("incomplete paper account metadata")
                return meta["account_id"], meta["currency"]
            conn.execute("INSERT INTO meta (key, value) VALUES ('account_id', ?)", (account_id,))
            conn.execute("INSERT INTO meta (key, value) VALUES ('cash', ?)", (str(_money(initial_cash)),))
            conn.execute("INSERT INTO meta (key, value) VALUES ('currency', ?)", (currency,))
            return account_id, currency

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> LocalPaperBroker:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------ marks & helpers

    def set_price(self, symbol: str, price: Decimal) -> None:
        if not price.is_finite() or price <= ZERO:
            raise ValueError(f"price must be positive for {symbol}, got {price}")
        now = self._clock().isoformat()
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO marks (symbol, price, as_of) VALUES (?, ?, ?) "
                "ON CONFLICT(symbol) DO UPDATE SET price = excluded.price, as_of = excluded.as_of",
                (symbol.upper(), str(price), now),
            )

    def set_prices(self, prices: Mapping[str, Decimal]) -> None:
        now = self._clock().isoformat()
        with self._tx() as conn:
            for sym, price in prices.items():
                if not price.is_finite() or price <= ZERO:
                    raise ValueError(f"price must be positive for {sym}, got {price}")
                conn.execute(
                    "INSERT INTO marks (symbol, price, as_of) VALUES (?, ?, ?) "
                    "ON CONFLICT(symbol) DO UPDATE SET price = excluded.price, as_of = excluded.as_of",
                    (sym.upper(), str(price), now),
                )

    def _lookup_mark(self, conn: sqlite3.Connection, instrument: Instrument) -> Decimal | None:
        key = f"{instrument.market.value}:{instrument.symbol}".upper()
        for candidate in (key, instrument.symbol.upper()):
            row = conn.execute("SELECT price FROM marks WHERE symbol = ?", (candidate,)).fetchone()
            if row is not None:
                return Decimal(str(row[0]))
        return None

    def get_prices(self, instruments: Sequence[Instrument]) -> dict[str, Decimal]:
        with self._lock:
            out: dict[str, Decimal] = {}
            for inst in instruments:
                mark = self._lookup_mark(self._conn, inst)
                if mark is not None:
                    out[f"{inst.market.value}:{inst.symbol}"] = mark
                    out[inst.symbol] = mark
            return out

    # ------------------------------------------------------------ BrokerAdapter

    def get_account(self) -> AccountSnapshot:
        with self._lock:
            cash_row = self._conn.execute("SELECT value FROM meta WHERE key = 'cash'").fetchone()
            cash = Decimal(str(cash_row[0])) if cash_row else ZERO
            rows = self._conn.execute(
                "SELECT instrument_json, quantity, avg_cost FROM positions ORDER BY instrument_key"
            ).fetchall()
            positions: list[Position] = []
            mv = ZERO
            for inst_json, qty_str, avg_str in rows:
                qty = as_quantity(qty_str)
                if qty <= 0:
                    continue
                inst = _instrument_from_dict(json.loads(inst_json))
                avg_cost = Decimal(str(avg_str))
                positions.append(Position(instrument=inst, quantity=qty, avg_cost=avg_cost))
                mark = self._lookup_mark(self._conn, inst) or avg_cost
                mv += mark * Decimal(qty)
            return AccountSnapshot(
                account_id=self.account_id,
                mode=self.mode,
                currency=self.currency,
                cash=cash,
                positions=tuple(positions),
                equity=_money(cash + mv),
                as_of=self._clock(),
            )

    def submit(self, order: Order) -> BrokerOrderResult:
        if order.mode is TradingMode.LIVE:
            raise LiveEndpointRefusedError("LocalPaperBroker refuses LIVE orders.")
        if order.mode is not self.mode:
            raise OrderRejectedError(
                f"Order {order.client_order_id} mode {order.mode.value} != broker mode {self.mode.value}"
            )
        if order.instrument.currency != self.currency:
            raise OrderRejectedError("LocalPaperBroker cannot settle a different currency without FX conversion")
        if not is_valid_quantity(order.quantity, order.instrument):
            raise OrderRejectedError(f"Invalid quantity {order.quantity} for {order.instrument.symbol}")

        now = self._clock()
        broker_id = _broker_order_id(order.client_order_id)
        inst_key = f"{order.instrument.market.value}:{order.instrument.symbol}"

        with self._tx() as conn:
            existing = conn.execute(
                "SELECT broker_order_id, status FROM orders WHERE client_order_id = ?",
                (order.client_order_id,),
            ).fetchone()
            if existing is not None:
                raise DuplicateOrderError(f"client_order_id {order.client_order_id!r} was already submitted")

            mark = self._lookup_mark(conn, order.instrument)
            if mark is None or mark <= ZERO:
                raise OrderRejectedError(f"No reference mark price available for {inst_key}")

            if order.order_type is OrderType.LIMIT:
                if order.limit_price is None or order.limit_price <= ZERO:
                    raise OrderRejectedError("LIMIT order requires a positive limit_price")
                marketable = (order.side is Side.BUY and order.limit_price >= mark) or (
                    order.side is Side.SELL and order.limit_price <= mark
                )
                if not marketable:
                    conn.execute(
                        "INSERT INTO orders (client_order_id, broker_order_id, symbol, market, side, quantity, "
                        "order_type, limit_price, status, filled_qty, created_at, updated_at, reason) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '0', ?, ?, NULL)",
                        (
                            order.client_order_id,
                            broker_id,
                            order.instrument.symbol,
                            order.instrument.market.value,
                            order.side.value,
                            quantity_text(order.quantity),
                            order.order_type.value,
                            str(order.limit_price),
                            OrderStatus.SUBMITTED.value,
                            order.created_at.isoformat(),
                            now.isoformat(),
                        ),
                    )
                    return BrokerOrderResult(
                        client_order_id=order.client_order_id,
                        broker_order_id=broker_id,
                        status=OrderStatus.SUBMITTED,
                    )

            slip_mult = (BPS + self.slippage_bps) / BPS if order.side is Side.BUY else (BPS - self.slippage_bps) / BPS
            raw_price = _round_adverse(mark * slip_mult, order.instrument.tick_size, order.side)
            if order.order_type is OrderType.LIMIT and order.limit_price is not None:
                if order.side is Side.BUY:
                    fill_price = min(raw_price, order.limit_price)
                else:
                    fill_price = max(raw_price, order.limit_price)
            else:
                fill_price = raw_price

            notional = fill_price * Decimal(order.quantity)
            fees = _money(max(self.min_fee, notional * self.fee_bps / BPS))
            cash = Decimal(str(conn.execute("SELECT value FROM meta WHERE key = 'cash'").fetchone()[0]))
            pos_row = conn.execute(
                "SELECT quantity, avg_cost FROM positions WHERE instrument_key = ?", (inst_key,)
            ).fetchone()
            held_qty: Quantity = as_quantity(pos_row[0]) if pos_row else 0
            held_avg = Decimal(str(pos_row[1])) if pos_row else ZERO

            if order.side is Side.BUY:
                total_cost = _money(notional + fees)
                if total_cost > cash:
                    raise OrderRejectedError(f"Insufficient cash: needs {total_cost}, available {cash}")
                new_cash = _money(cash - total_cost)
                new_qty = as_quantity(Decimal(held_qty) + Decimal(order.quantity))
                new_avg = (held_avg * Decimal(held_qty) + notional) / Decimal(new_qty)
                conn.execute("UPDATE meta SET value = ? WHERE key = 'cash'", (str(new_cash),))
                conn.execute(
                    "INSERT INTO positions (instrument_key, instrument_json, quantity, avg_cost) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(instrument_key) DO UPDATE SET quantity = excluded.quantity, "
                    "avg_cost = excluded.avg_cost",
                    (inst_key, json.dumps(_instrument_to_dict(order.instrument)), quantity_text(new_qty), str(new_avg)),
                )
            else:
                if Decimal(order.quantity) > Decimal(held_qty):
                    raise OrderRejectedError(f"Cannot sell {order.quantity} {inst_key}; only {held_qty} held")
                proceeds = _money(notional - fees)
                new_cash = _money(cash + proceeds)
                if new_cash < ZERO:
                    raise OrderRejectedError("Insufficient cash to cover sell fees")
                new_qty = as_quantity(Decimal(held_qty) - Decimal(order.quantity))
                conn.execute("UPDATE meta SET value = ? WHERE key = 'cash'", (str(new_cash),))
                if new_qty == 0:
                    conn.execute("DELETE FROM positions WHERE instrument_key = ?", (inst_key,))
                else:
                    conn.execute(
                        "UPDATE positions SET quantity = ? WHERE instrument_key = ?",
                        (quantity_text(new_qty), inst_key),
                    )

            conn.execute(
                "INSERT INTO orders (client_order_id, broker_order_id, symbol, market, side, quantity, "
                "order_type, limit_price, status, filled_qty, created_at, updated_at, reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                (
                    order.client_order_id,
                    broker_id,
                    order.instrument.symbol,
                    order.instrument.market.value,
                    order.side.value,
                    quantity_text(order.quantity),
                    order.order_type.value,
                    str(order.limit_price) if order.limit_price is not None else None,
                    OrderStatus.FILLED.value,
                    quantity_text(order.quantity),
                    order.created_at.isoformat(),
                    now.isoformat(),
                ),
            )
            conn.execute(
                "INSERT INTO fills (client_order_id, broker_order_id, instrument_json, side, quantity, "
                "price, fees, filled_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    order.client_order_id,
                    broker_id,
                    json.dumps(_instrument_to_dict(order.instrument)),
                    order.side.value,
                    quantity_text(order.quantity),
                    str(fill_price),
                    str(fees),
                    now.isoformat(),
                ),
            )
            fill = Fill(
                client_order_id=order.client_order_id,
                broker_order_id=broker_id,
                instrument=order.instrument,
                side=order.side,
                quantity=order.quantity,
                price=fill_price,
                fees=fees,
                filled_at=now,
            )
            return BrokerOrderResult(
                client_order_id=order.client_order_id,
                broker_order_id=broker_id,
                status=OrderStatus.FILLED,
                fill=fill,
            )

    def cancel(self, client_order_id: str) -> None:
        now = self._clock().isoformat()
        with self._tx() as conn:
            row = conn.execute("SELECT status FROM orders WHERE client_order_id = ?", (client_order_id,)).fetchone()
            if row is None:
                raise UnknownOrderError(f"unknown order {client_order_id!r}")
            status = OrderStatus(str(row[0]))
            if status in (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.EXPIRED):
                raise OrderRejectedError(f"cannot cancel order {client_order_id!r} in status {status.value}")
            conn.execute(
                "UPDATE orders SET status = ?, updated_at = ? WHERE client_order_id = ?",
                (OrderStatus.CANCELLED.value, now, client_order_id),
            )

    def get_order_status(self, client_order_id: str) -> OrderStatus:
        with self._lock:
            row = self._conn.execute(
                "SELECT status FROM orders WHERE client_order_id = ?", (client_order_id,)
            ).fetchone()
            if row is None:
                raise UnknownOrderError(f"unknown order {client_order_id!r}")
            return OrderStatus(str(row[0]))

    def get_fills(self, since: datetime) -> list[Fill]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT client_order_id, broker_order_id, instrument_json, side, quantity, price, fees, filled_at "
                "FROM fills ORDER BY seq"
            ).fetchall()
            out: list[Fill] = []
            for cid, bid, inst_json, side, qty, price, fees, filled_at in rows:
                ts = datetime.fromisoformat(str(filled_at))
                if ts >= since:
                    out.append(
                        Fill(
                            client_order_id=str(cid),
                            broker_order_id=str(bid),
                            instrument=_instrument_from_dict(json.loads(str(inst_json))),
                            side=Side(str(side)),
                            quantity=as_quantity(qty),
                            price=Decimal(str(price)),
                            fees=Decimal(str(fees)),
                            filled_at=ts,
                        )
                    )
            return out
