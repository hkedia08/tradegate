"""Default :class:`~tradegate.core.protocols.RiskEngine` implementation.

``DefaultRiskEngine.check`` is fail-closed: any internal error, unreadable or missing
state, a broken audit chain, missing price/FX, or an audit failure yields a rejection.
Approved orders are recorded (duplicate detection, daily counters, cash/position
reservations) and every decision is appended to the SHA-256 hash-chained audit log.
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import hashlib
import secrets
import threading
from collections import deque
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, Inexact, localcontext
from typing import Any
from zoneinfo import ZoneInfo

from tradegate.core.models import (
    AccountSnapshot,
    Fill,
    HumanReview,
    Instrument,
    Order,
    OrderStatus,
    OrderType,
    RiskDecision,
    Side,
    TradingMode,
)
from tradegate.core.quantity import Quantity, as_quantity, quantity_json, step_of

from ._io import ProcessLock
from .audit import RiskAuditLog, iter_audit_log, verify_records
from .config import RiskConfig
from .kill_switch import KillSwitch, KillSwitchStatus
from .market_hours import MarketClock, SessionHoursFn, TradingDayFn
from .portfolio import PortfolioRiskStatus, evaluate_controls
from .rules import (
    GATE_RULES,
    SIZING_RULES,
    CheckContext,
    is_full_exit,
    min_notional_violation,
    sell_fee_violation,
    snapshot_time_violation,
)
from .state import AccountState, OrderRecord, RiskState, RiskStateError, RiskStateStore

ZERO = Decimal("0")
ONE = Decimal("1")
FxRateFn = Callable[[str, str], Decimal | None]
TERMINAL_STATUSES = frozenset({OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.EXPIRED})
Valuation = tuple[dict[str, Decimal], dict[str, Quantity], dict[str, Instrument], tuple[str, ...]]


def instrument_key(instrument: Instrument) -> str:
    return f"{instrument.market.value}:{instrument.symbol}"


def lookup_price(prices: dict[str, Decimal], instrument: Instrument) -> Decimal | None:
    """Prices are keyed by ``symbol``; ``MARKET:SYMBOL`` keys take precedence when present."""
    value = prices.get(instrument_key(instrument), prices.get(instrument.symbol))
    if value is None:
        return None
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _fingerprint(account_id: str, order: Order) -> str:
    raw = "|".join(
        [
            account_id,
            order.strategy_id,
            instrument_key(order.instrument),
            order.side.value,
            str(order.quantity),
            order.order_type.value,
            str(order.limit_price),
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


ORIGINAL_ORDER_GUIDANCE = {
    "FILLED": "The original order already filled. Do not submit it again.",
    "NOT_FILLED": "Confirm against the order history before acting.",
    "UNKNOWN": "Check the broker's order history for this client_order_id before acting. Do not submit it again.",
}


def original_order_summary(
    client_order_id: str, outcome: str, evidence: str, detail: dict[str, Any] | None = None
) -> dict[str, Any]:
    return {
        "client_order_id": client_order_id,
        "outcome": outcome,
        "evidence": evidence,
        "guidance": ORIGINAL_ORDER_GUIDANCE[outcome],
        **(detail or {}),
    }


def _fill_key(fill: Fill) -> str:
    return f"{fill.broker_order_id}|{fill.quantity}|{fill.price}|{fill.filled_at.astimezone(UTC).isoformat()}"


def _order_payload(order: Order) -> dict[str, Any]:
    return {
        "client_order_id": order.client_order_id,
        "strategy_id": order.strategy_id,
        "market": order.instrument.market.value,
        "symbol": order.instrument.symbol,
        "exchange": order.instrument.exchange,
        "currency": order.instrument.currency,
        "side": order.side.value,
        "quantity": order.quantity,
        "order_type": order.order_type.value,
        "limit_price": order.limit_price,
        "created_at": order.created_at,
        "mode": order.mode.value,
        "tag": order.tag,
    }


class DefaultRiskEngine:
    """Rule-based, persistent, auditable risk engine satisfying the ``RiskEngine`` protocol.

    With ``paths.state_path`` set, the engine holds an OS-level single-writer lock for its
    lifetime; a second engine on the same state rejects every order. Call :meth:`close`
    (or use it as a context manager) to release the lock.
    """

    def __init__(
        self,
        config: RiskConfig | None = None,
        *,
        kill_switch: KillSwitch | None = None,
        audit_log: RiskAuditLog | None = None,
        state_store: RiskStateStore | None = None,
        clock: Callable[[], datetime] | None = None,
        trading_day: TradingDayFn | None = None,
        session_hours: SessionHoursFn | None = None,
        fx_rate: FxRateFn | None = None,
    ) -> None:
        self.config = config or RiskConfig()
        paths = self.config.paths
        self._clock = clock or (lambda: datetime.now(UTC))
        self.audit = audit_log or RiskAuditLog(paths.audit_log_path, clock=self._clock)
        self.kill_switch = kill_switch or KillSwitch(
            paths.kill_switch_state_path,
            paths.kill_switch_flag_path,
            audit=self.audit,
            clock=self._clock,
        )
        self.store = state_store or RiskStateStore(paths.state_path)
        self._fx_rate = fx_rate
        self._lock = threading.RLock()
        self._portfolio_tz = ZoneInfo(self.config.portfolio.timezone)
        self._clocks = {m: MarketClock(m, c, trading_day, session_hours) for m, c in self.config.markets.items()}
        self._config_fp = self.config.fingerprint()
        self._fatal: str | None = None
        self._hitl_pending: dict[str, dict[str, Any]] = {}
        self._hitl_approved: dict[str, tuple[object, ...]] = {}
        self._process_lock: ProcessLock | None = None
        self.state = RiskState()
        self._startup()

    # ------------------------------------------------------------ lifecycle

    def _startup(self) -> None:
        if self.store.path is not None:
            lock = ProcessLock(f"{self.store.path}.engine.lock")
            if lock.acquire():
                self._process_lock = lock
            else:
                self._fatal = f"another risk engine process holds the lock on {self.store.path}"
        prior_run = self._verify_audit()
        if self.store.path is not None and not self.store.exists:
            if prior_run:
                self._fail(
                    f"risk state file {self.store.path} is missing although the audit log shows prior "
                    "engine runs; restore state from backup before resuming"
                )
            elif self._process_lock is not None:
                self.store.save(self.state)
        else:
            try:
                self.state = self.store.load()
            except RiskStateError as exc:
                self._fail(str(exc))
        if self.state.pending:
            self._fail(
                f"risk state has an incomplete transaction ({self.state.pending}); the audit log may "
                "not record it. Reconcile state before resuming"
            )
        if self.audit.path is not None and self.state.audit_seq > self.audit.last_seq:
            self._fail(
                f"audit log ends at seq {self.audit.last_seq} but state recorded seq "
                f"{self.state.audit_seq}; the audit log was truncated"
            )
        try:
            self.kill_switch.initialize(prior_run)
        except Exception as exc:
            self._fail(f"kill switch could not be initialised: {exc}")
        self.audit.append("engine_started", {"config_fingerprint": self._config_fp, "fatal": self._fatal})

    def _verify_audit(self) -> bool:
        """Verify the whole chain; return True when an earlier engine run is recorded."""
        if self.audit.path is None:
            return False
        if not self.config.paths.verify_audit_on_start:
            return self.audit.last_seq > 0
        try:
            records = list(iter_audit_log(self.audit.path))
        except Exception as exc:
            self._fail(f"audit log unreadable: {exc}")
            return True
        result = verify_records(records)
        if not result.ok:
            self._fail(f"audit log failed verification: {result.problems[0]}")
        return any(r.get("event") == "engine_started" for r in records)

    def _fail(self, reason: str) -> None:
        if self._fatal is None:
            self._fatal = reason

    def close(self) -> None:
        if self._process_lock is not None:
            self._process_lock.release()
            self._process_lock = None

    def __enter__(self) -> DefaultRiskEngine:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def fatal_reason(self) -> str | None:
        return self._fatal

    # ------------------------------------------------------------ protocol

    def kill_switch_active(self) -> bool:
        try:
            return self.kill_switch.is_active()
        except Exception:
            return True

    def check(self, order: Order, account: AccountSnapshot, prices: dict[str, Decimal]) -> RiskDecision:
        with self._lock:
            try:
                return self._check(order, account, prices, dry_run=False)
            except Exception as exc:
                decision = RiskDecision(False, order, (f"risk engine error: {type(exc).__name__}: {exc}",))
                audit_hash = self._safe_audit_decision("decision", decision, account, {}, ())
                return dataclasses.replace(decision, audit_hash=audit_hash)

    def check_dry_run(self, order: Order, account: AccountSnapshot, prices: dict[str, Decimal]) -> RiskDecision:
        """Evaluate all pre-trade gate and sizing rules without recording an order reservation.

        Appends a ``dry_run_check`` record to the hash-chained audit log and returns the
        ``RiskDecision`` populated with ``warnings`` and ``audit_hash``.
        """
        with self._lock:
            try:
                return self._check(order, account, prices, dry_run=True)
            except Exception as exc:
                decision = RiskDecision(False, order, (f"risk engine error: {type(exc).__name__}: {exc}",))
                audit_hash = self._safe_audit_decision("dry_run_check", decision, account, {}, ())
                return dataclasses.replace(decision, audit_hash=audit_hash)

    # ------------------------------------------------------------ public helpers

    def activate_kill_switch(self, reason: str, actor: str = "system") -> KillSwitchStatus:
        return self.kill_switch.activate(reason, actor=actor)

    def reset_kill_switch(self, reason: str, actor: str) -> KillSwitchStatus:
        return self.kill_switch.reset(reason, actor)

    def approve_hitl(
        self,
        token: str,
        *,
        actor: str,
        reason: str = "Human operator approved soft-cap order",
    ) -> dict[str, Any]:
        """Approve a pending soft-cap HITL token and log the operator approval to the audit chain."""
        clean_token = token.strip()
        clean_actor = actor.strip()
        clean_reason = reason.strip()
        if not clean_token:
            raise ValueError("approval token must be non-empty")
        if not clean_actor:
            raise ValueError("actor must be non-empty")
        if len(clean_reason) < 5:
            raise ValueError("approval reason must be at least 5 characters")
        with self._lock:
            self._require_healthy()
            pending = self._hitl_pending.pop(clean_token, None)
            if pending is None:
                raise ValueError(f"unknown or already consumed HITL approval token: {clean_token!r}")
            coid = str(pending["client_order_id"])
            record = self.audit.append(
                "hitl_approved",
                {
                    "approval_token": clean_token,
                    "client_order_id": coid,
                    "agent_id": pending["agent_id"],
                    "symbol": pending["symbol"],
                    "side": pending["side"],
                    "quantity": pending["quantity"],
                    "notional": pending["notional"],
                    "actor": clean_actor,
                    "reason": clean_reason,
                },
            )
            self._hitl_approved[coid] = pending["binding"]
            return {
                "approved": True,
                "approval_token": clean_token,
                "client_order_id": coid,
                "actor": clean_actor,
                "reason": clean_reason,
                "audit_hash": str(record["hash"]),
            }

    def pending_hitl_approvals(self) -> list[dict[str, Any]]:
        """Return currently pending human-in-the-loop soft-cap approval requests."""
        with self._lock:
            return [{k: v for k, v in item.items() if k != "binding"} for item in self._hitl_pending.values()]

    def _is_hitl_authorized(self, order: Order, binding: tuple[object, ...]) -> bool:
        if self._hitl_approved.get(order.client_order_id) == binding:
            return True
        if order.agent_id is None and order.tag and order.tag.startswith("hitl_approved:"):
            supplied = order.tag.removeprefix("hitl_approved:").strip()
            return supplied in self.config.limits.hitl_approval_tokens
        return False

    def _issue_hitl_token(
        self,
        ctx: CheckContext,
        qty: Quantity,
        now: datetime,
        *,
        review: HumanReview,
        binding: tuple[object, ...],
    ) -> str:
        for tok, existing in self._hitl_pending.items():
            if existing["client_order_id"] == ctx.order.client_order_id and existing["binding"] == binding:
                return tok
        token = f"hitl-{secrets.token_hex(6)}"
        self._hitl_pending[token] = {
            "approval_token": token,
            "client_order_id": ctx.order.client_order_id,
            "agent_id": ctx.order.agent_id,
            "binding": binding,
            "symbol": ctx.order.instrument.symbol,
            "market": ctx.order.instrument.market.value,
            "side": ctx.order.side.value,
            "quantity": qty,
            "notional": str(review.notional),
            "currency": review.currency,
            "threshold": str(review.threshold),
            "policy_field": review.policy_field,
            "comparator": review.comparator,
            **({"soft_notional_limit": str(review.threshold)} if review.policy_field == "soft_notional_limit" else {}),
            "created_at": now.isoformat(),
        }
        return token

    def set_start_of_day_equity(self, account_id: str, equity: Decimal, day: date) -> None:
        """Pin the daily-loss baseline (e.g. the broker's prior-close equity) for ``day``."""
        if equity <= 0:
            raise ValueError("start-of-day equity must be positive")
        with self._lock:
            acct = self.state.account(account_id)
            acct.sod_day, acct.sod_equity, acct.sod_source = day, equity, "pinned"
            if acct.loss_breached_day != day:
                acct.loss_breached_day = None
            self._commit("sod_equity_set", {"account_id": account_id, "equity": equity, "day": day})

    def attribute_position(
        self,
        account_id: str,
        strategy_id: str,
        key: str,
        quantity: Quantity,
        reason: str,
        actor: str,
    ) -> None:
        """Seed or correct a strategy's attributed quantity for ``key`` ('MARKET:SYMBOL')."""
        if quantity < 0 or not strategy_id.strip() or ":" not in key or not reason.strip() or not actor.strip():
            raise ValueError("attribute_position needs strategy_id, MARKET:SYMBOL key, quantity >= 0, reason, actor")
        with self._lock:
            book = self.state.account(account_id).strategy_books.setdefault(strategy_id, {})
            previous = book.get(key, 0)
            if quantity:
                book[key] = quantity
            else:
                book.pop(key, None)
            self._commit(
                "position_attributed",
                {
                    "account_id": account_id,
                    "strategy_id": strategy_id,
                    "key": key,
                    "quantity": quantity,
                    "previous": previous,
                    "reason": reason.strip(),
                    "actor": actor.strip(),
                },
            )

    def portfolio_status(self, account: AccountSnapshot, prices: dict[str, Decimal]) -> PortfolioRiskStatus:
        with self._lock:
            # A failed writer (including a second engine without the lock) must never checkpoint stale state.
            now = self._clock()
            issue = snapshot_time_violation(account, now, self.config.limits)
            status, _, _ = self._observe(account, prices, now, mutate=not (self._fatal or issue))
            if issue:
                return dataclasses.replace(status, warnings=(*status.warnings, issue))
            if not self._fatal:
                self._save()
            return status

    def on_fill(self, fill: Fill) -> None:
        """Apply a broker fill; duplicates are ignored, inconsistent or unapproved fills trip the kill switch."""
        with self._lock:
            self._require_healthy()
            found = self._find_record(fill.client_order_id)
            if found is None:
                self._reconciliation_failure(fill.client_order_id, "fill for an order this engine never approved")
                self.audit.append(
                    "fill_unknown_order",
                    {"client_order_id": fill.client_order_id, "quantity": fill.quantity, "price": fill.price},
                )
                return
            acct, record = found
            debit = self.state.agent_orders.get(fill.client_order_id)
            agent_fields = {"agent_id": debit[0]} if debit else {}
            key = _fill_key(fill)
            if key in record.fill_keys:
                self.audit.append(
                    "fill_duplicate", {"client_order_id": fill.client_order_id, "fill_key": key, **agent_fields}
                )
                return
            problems = []
            if fill.quantity <= 0:
                problems.append(f"non-positive quantity {fill.quantity}")
            if fill.side.value != record.side:
                problems.append(f"side {fill.side.value} != approved {record.side}")
            if instrument_key(fill.instrument) != record.instrument_key:
                problems.append(f"instrument {instrument_key(fill.instrument)} != approved {record.instrument_key}")
            if record.filled_quantity + fill.quantity > record.quantity:
                problems.append(f"overfill: {record.filled_quantity} + {fill.quantity} > approved {record.quantity}")
            if problems:
                text = "; ".join(problems)
                self._reconciliation_failure(fill.client_order_id, text)
                self.audit.append(
                    "fill_inconsistent", {"client_order_id": fill.client_order_id, "problems": text, **agent_fields}
                )
                return
            late = not record.open
            record.fill_keys.append(key)
            record.filled_quantity += fill.quantity
            if record.filled_quantity >= record.quantity:
                record.open = False
            book = acct.strategy_books.setdefault(record.strategy_id, {})
            delta = fill.quantity if fill.side is Side.BUY else -fill.quantity
            book[record.instrument_key] = max(0, book.get(record.instrument_key, 0) + delta)
            if book[record.instrument_key] == 0:
                del book[record.instrument_key]
            self._commit(
                "fill",
                {
                    "client_order_id": fill.client_order_id,
                    "quantity": fill.quantity,
                    "price": fill.price,
                    "fees": fill.fees,
                    "side": fill.side.value,
                    "filled_quantity": record.filled_quantity,
                    "open": record.open,
                    "late": late,
                    **agent_fields,
                },
            )
            if late:
                self._reconciliation_failure(fill.client_order_id, "fill arrived after the order was closed")

    def _require_healthy(self) -> None:
        if self._fatal:
            raise RiskStateError(f"risk engine latched: {self._fatal}")

    def _reconciliation_failure(self, client_order_id: str, text: str) -> None:
        try:
            self._activate_reconciliation(client_order_id, text)
        except Exception as exc:
            self._fail(f"reconciliation failure on {client_order_id} ({text}) and kill switch unavailable: {exc}")
            raise

    def _activate_reconciliation(self, client_order_id: str, text: str) -> None:
        self.kill_switch.activate(
            f"reconciliation failure on {client_order_id}: {text}; reconcile with the broker before resetting",
            actor="risk_engine",
            source="reconciliation",
        )

    def on_order_closed(
        self,
        client_order_id: str,
        status: OrderStatus = OrderStatus.CANCELLED,
        *,
        outcome_confirmed: bool = True,
    ) -> None:
        """Release a reservation; pass ``outcome_confirmed=False`` when the broker outcome is not actually known."""
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"{status.value} is not a terminal order status")
        with self._lock:
            self._require_healthy()
            found = self._find_record(client_order_id)
            if found is None or not found[1].open:
                return
            found[1].open = False
            found[1].closed_status = status.value if outcome_confirmed else None
            debit = self.state.agent_orders.get(client_order_id)
            self._commit(
                "order_closed",
                {
                    "client_order_id": client_order_id,
                    "status": status.value,
                    **({} if outcome_confirmed else {"outcome_confirmed": False}),
                    **({"agent_id": debit[0]} if debit else {}),
                },
            )

    def retry_assessment(self, account_id: str, order: Order, reasons: Sequence[str]) -> dict[str, Any]:
        """Separate "this retry was blocked" from "what happened to the original order".

        Uses only this engine's durable record for the same client_order_id in the same account. A blocked
        retry, a new submit decision or ``submitted=False`` never describes the original order.
        """
        client_order_id = order.client_order_id
        same_id = any(r.startswith("duplicate: client_order_id ") for r in reasons)
        same_fingerprint = any(r.startswith("duplicate: identical order ") for r in reasons)
        if not (same_id or same_fingerprint):
            return {"retry_blocked": False, "original_order": None}
        if same_id:
            with self._lock:
                original = self._original_outcome(account_id, order)
        else:
            original = original_order_summary(
                client_order_id,
                "UNKNOWN",
                "Blocked as an identical order sent under a different client_order_id; that other order is not "
                "used as evidence for this one.",
            )
        return {"retry_blocked": True, "original_order": original}

    def _original_outcome(self, account_id: str, order: Order) -> dict[str, Any]:
        client_order_id = order.client_order_id
        acct = self.state.accounts.get(account_id)
        record = acct.orders.get(client_order_id) if acct is not None else None
        if record is None:
            elsewhere = any(
                client_order_id in a.orders for name, a in self.state.accounts.items() if name != account_id
            )
            evidence = (
                "This client_order_id was approved under a different account; it is not used as evidence here."
                if elsewhere
                else "No matching order record is held for this account (it may be outside the retained history)."
            )
            return original_order_summary(client_order_id, "UNKNOWN", evidence)
        detail = {
            "symbol": record.symbol,
            "side": record.side,
            "approved_quantity": quantity_json(record.quantity),
            "reconciled_filled_quantity": quantity_json(record.filled_quantity),
        }
        if (record.market, record.symbol, record.side) != (
            order.instrument.market.value,
            order.instrument.symbol,
            order.side.value,
        ):
            return original_order_summary(
                client_order_id,
                "UNKNOWN",
                "This client_order_id was first used for a different instrument or side, so that record is not "
                "treated as this order's outcome.",
                detail,
            )
        if record.fill_keys and record.filled_quantity >= record.quantity:
            n = len(record.fill_keys)
            return original_order_summary(
                client_order_id,
                "FILLED",
                f"{n} reconciled broker fill{'s cover' if n != 1 else ' covers'} the full approved quantity.",
                detail,
            )
        if record.filled_quantity > 0:
            return original_order_summary(
                client_order_id, "UNKNOWN", "Only part of the approved quantity has a reconciled fill.", detail
            )
        if not record.open and record.closed_status == OrderStatus.REJECTED.value and not record.fill_keys:
            return original_order_summary(
                client_order_id,
                "NOT_FILLED",
                "The broker explicitly rejected the original order and no fill was reconciled.",
                detail,
            )
        if record.open:
            evidence = "The original submission was never confirmed and no fill has been reconciled; it may still fill."
        else:
            evidence = "The original reservation closed without a confirmed broker rejection and no reconciled fill."
        return original_order_summary(client_order_id, "UNKNOWN", evidence, detail)

    def revoke_sell_credit(self, client_order_id: str) -> None:
        """Mark a sell so it never funds buys under ``limits.credit_pending_sells``."""
        with self._lock:
            self._require_healthy()
            found = self._find_record(client_order_id)
            if found and found[1].side == Side.SELL.value and not found[1].sell_credit_revoked:
                found[1].sell_credit_revoked = True
                self._commit("sell_credit_revoked", {"client_order_id": client_order_id})

    def withdraw_approval(self, client_order_id: str, reason: str) -> bool:
        """Forget an approval whose order provably never left the process."""
        if not reason.strip():
            raise ValueError("withdraw_approval requires a reason")
        with self._lock:
            self._require_healthy()
            found = self._find_record(client_order_id)
            if found is None:
                return False
            acct, record = found
            if record.filled_quantity or record.fill_keys or not record.open:
                return False
            del acct.orders[client_order_id]
            debit = self.state.agent_orders.pop(client_order_id, None)
            self._commit(
                "approval_withdrawn",
                {"client_order_id": client_order_id, "reason": reason.strip(), "agent_id": debit[0] if debit else None},
            )
            return True

    # ------------------------------------------------------------ internals

    def _save(self) -> None:
        last = self.audit.last_seq
        if last < self.state.audit_seq:
            self._fail(f"audit log shrank to seq {last} below checkpoint {self.state.audit_seq} at runtime")
            raise RiskStateError(self._fatal or "audit log truncated")
        self.state.audit_seq = last
        self.store.save(self.state)

    def _transact(self, event: str, payload: dict[str, Any]) -> None:
        if self.state.pending:
            raise RiskStateError(f"transaction {self.state.pending!r} is still pending; reconcile first")
        self.state.pending = event
        self._save()
        self.audit.append(event, payload)
        self.state.pending = None
        self._save()

    def _commit(self, event: str, payload: dict[str, Any]) -> None:
        if self._fatal:
            raise RiskStateError(f"risk engine latched: {self._fatal}")
        try:
            self._transact(event, payload)
        except Exception as exc:
            self._fail(f"could not persist {event}: {exc}")
            raise

    def _find_record(self, client_order_id: str) -> tuple[AccountState, OrderRecord] | None:
        for acct in self.state.accounts.values():
            record = acct.orders.get(client_order_id)
            if record is not None:
                return acct, record
        return None

    def _risk_day(self, now: datetime) -> date:
        boundary = self.config.portfolio.day_boundary
        local = now.astimezone(self._portfolio_tz)
        return (local - timedelta(hours=boundary.hour, minutes=boundary.minute)).date()

    def _durable_missing(self) -> tuple[str, ...]:
        missing = []
        if self.store.path is None:
            missing.append("state_path")
        if self.audit.path is None:
            missing.append("audit_log_path")
        if self.kill_switch.state_path is None:
            missing.append("kill_switch_state_path")
        return tuple(missing)

    def _now_for(self, order: Order) -> datetime:
        if order.mode is TradingMode.BACKTEST and self.config.use_order_time_in_backtest:
            return order.created_at
        return self._clock()

    def _fx(self, from_ccy: str, to_ccy: str) -> Decimal | None:
        if from_ccy == to_ccy:
            return ONE
        if self._fx_rate is None:
            return None
        rate = self._fx_rate(from_ccy, to_ccy)
        return rate if rate is not None and rate > 0 else None

    def _sector_of(self, key: str) -> str | None:
        sector_map = self.config.portfolio.sectors.sector_map
        return sector_map.get(key.upper(), sector_map.get(key.split(":", 1)[-1].upper()))

    def _valuation(self, account: AccountSnapshot, prices: dict[str, Decimal]) -> Valuation:
        values: dict[str, Decimal] = {}
        qty: dict[str, Quantity] = {}
        instruments: dict[str, Instrument] = {}
        missing: list[str] = []
        for pos in account.positions:
            key = instrument_key(pos.instrument)
            if pos.quantity < 0:
                raise ValueError(f"short position {key} ({pos.quantity}) in a long-only account")
            if pos.quantity == 0:
                continue
            price = lookup_price(prices, pos.instrument)
            if price is None or price <= 0:
                price = pos.avg_cost
                missing.append(key)
            fx = self._fx(pos.instrument.currency, account.currency)
            if fx is None:
                raise ValueError(f"no FX rate {pos.instrument.currency}->{account.currency} to value {key}")
            values[key] = values.get(key, ZERO) + price * pos.quantity * fx
            qty[key] = qty.get(key, 0) + pos.quantity
            instruments[key] = pos.instrument
        return values, qty, instruments, tuple(missing)

    def _observe(
        self,
        account: AccountSnapshot,
        prices: dict[str, Decimal],
        now: datetime,
        *,
        mutate: bool = True,
    ) -> tuple[PortfolioRiskStatus, Valuation, AccountState]:
        cfg = self.config.portfolio
        if not account.equity.is_finite() or not account.cash.is_finite():
            raise ValueError("account equity and cash must be finite")
        acct = (
            self.state.account(account.account_id)
            if mutate
            else copy.deepcopy(self.state.accounts.get(account.account_id, AccountState()))
        )
        today = self._risk_day(now)
        equity = account.equity
        if acct.sod_day != today:
            earlier = [d for d in acct.equity_history if d < today]
            if earlier:
                acct.sod_equity, acct.sod_source = acct.equity_history[max(earlier)], "previous_observation"
            else:
                acct.sod_equity, acct.sod_source = equity, "first_observation"
            acct.sod_day = today
        if equity > 0 and (acct.high_water_mark is None or equity > acct.high_water_mark):
            acct.high_water_mark, acct.high_water_mark_at = equity, now.isoformat()
        if equity > 0:
            acct.equity_history[today] = equity
            for old in sorted(acct.equity_history)[: -cfg.equity_history_days]:
                del acct.equity_history[old]
        self._prune_records(acct, now)
        valuation = self._valuation(account, prices)
        values, _, _, missing = valuation
        warnings = [f"valuation: no price for {k}; valued at avg cost" for k in missing]
        if acct.sod_source != "pinned":
            warnings.append(
                f"daily loss baseline inferred ({acct.sod_source}); pin the broker's prior close "
                "with set_start_of_day_equity"
            )
        gross = sum(values.values(), ZERO)
        sector_weights: dict[str, Decimal] = {}
        if equity > 0 and (cfg.sectors.sector_map or cfg.sectors.max_unclassified_weight is not None):
            for key, mv in values.items():
                label = self._sector_of(key) or "UNCLASSIFIED"
                sector_weights[label] = sector_weights.get(label, ZERO) + mv / equity
        status = evaluate_controls(
            account_id=account.account_id,
            equity=equity,
            high_water_mark=acct.high_water_mark,
            sod_equity=acct.sod_equity,
            breached_today=acct.loss_breached_day == today,
            equity_history=acct.equity_history,
            gross_exposure=gross / equity if equity > 0 else ZERO,
            max_gross_exposure=self.config.limits.max_gross_exposure,
            cfg=cfg,
            sector_weights=sector_weights,
            warnings=warnings,
        )
        if mutate:
            if status.daily_loss_breached and acct.loss_breached_day != today:
                acct.loss_breached_day = today
                self.audit.append(
                    "daily_loss_breach",
                    {"account_id": account.account_id, "daily_return": status.daily_return, "day": today},
                )
            if status.kill_switch_required and not self.kill_switch_active():
                reason = "; ".join(status.buy_block_reasons) or "portfolio control breach"
                self.kill_switch.activate(f"auto: {reason}", actor="risk_engine", source="portfolio_control")
        return status, valuation, acct

    def _prune_records(self, acct: AccountState, now: datetime) -> None:
        retention = timedelta(days=self.config.paths.order_record_retention_days)
        today = {market.value: now.astimezone(clock.tz).date() for market, clock in self._clocks.items()}
        for cid, record in list(acct.orders.items()):
            # An MOO order can be submitted days before the trading day whose caps it consumes.
            if (
                not record.open
                and now - record.approved_at > retention
                and record.trading_day < today.get(record.market, now.date())
            ):
                del acct.orders[cid]

    def _reject_early(
        self,
        event: str,
        order: Order,
        account: AccountSnapshot,
        reason: str,
        metrics: dict[str, Any] | None = None,
        warnings: tuple[str, ...] = (),
    ) -> RiskDecision:
        decision = RiskDecision(False, order, (reason,), warnings=warnings)
        audit_hash = self._safe_audit_decision(event, decision, account, metrics or {}, warnings)
        return dataclasses.replace(decision, audit_hash=audit_hash)

    def _agent_usage(self, agent_id: str) -> tuple[str | None, Decimal]:
        currency = None
        used = ZERO
        with localcontext(prec=128) as decimal_context:
            decimal_context.traps[Inexact] = True
            for name, unit, debit in self.state.agent_orders.values():
                if name != agent_id:
                    continue
                if currency is not None and currency != unit:
                    raise RiskStateError("agent ledger contains mixed account currencies")
                currency = unit
                used += debit
        return currency, used

    def get_agent_status(self, agent_id: str) -> dict[str, Any]:
        with self._lock, localcontext(prec=128) as decimal_context:
            decimal_context.traps[Inexact] = True
            profile = self.config.agents.get(agent_id)
            if profile is None:
                return {"configured": False, "agent_id": agent_id}
            currency, used = self._agent_usage(agent_id)
            records = iter_audit_log(self.audit.path) if self.audit.path is not None else self.audit.records()
            recent = deque(
                (
                    {key: record[key] for key in ("seq", "ts", "event", "approved", "hash")}
                    | {"requires_human_approval": record.get("requires_human_approval", False)}
                    for record in records
                    if record.get("agent_id") == agent_id and record["event"] in {"decision", "dry_run_check"}
                ),
                maxlen=10,
            )
            return {
                "configured": True,
                "agent_id": agent_id,
                "permissions": profile.model_dump(mode="json"),
                "currency": currency,
                "used": str(used),
                "remaining": str(max(ZERO, profile.max_session_notional - used)),
                "recent_decisions": list(reversed(recent)),
                "fatal_reason": self._fatal,
            }

    def _agent_notional(self, ctx: CheckContext, qty: Quantity) -> Decimal:
        with localcontext(prec=96) as decimal_context:
            decimal_context.traps[Inexact] = True
            if ctx.unit_price_local is None or ctx.fx is None:
                raise RiskStateError("agent notional requires a reference price and FX rate")
            return ctx.unit_price_local * ctx.fx * qty

    def _check(
        self,
        order: Order,
        account: AccountSnapshot,
        prices: dict[str, Decimal],
        *,
        dry_run: bool,
    ) -> RiskDecision:
        event = "dry_run_check" if dry_run else "decision"
        if self._fatal:
            return self._reject_early(event, order, account, f"risk engine unavailable: {self._fatal}")
        role = self.config.agents.get(order.agent_id) if order.agent_id is not None else None
        if role is None and (self.config.agents or order.agent_id is not None):
            return self._reject_early(event, order, account, "agent: a configured agent_id is required")
        if role is not None:
            symbols = {order.instrument.symbol, instrument_key(order.instrument)}
            if order.side not in role.allowed_sides:
                return self._reject_early(event, order, account, "agent: proposal side is not permitted")
            if symbols.intersection(role.blocked_symbols) or (
                role.allowed_symbols is not None and not symbols.intersection(role.allowed_symbols)
            ):
                return self._reject_early(event, order, account, "agent: symbol is not permitted")
        ks: KillSwitchStatus | None
        try:
            ks = self.kill_switch.status()
        except Exception:
            ks = None
        if ks is None or ks.active:
            why = ks.reason if ks is not None else "status unavailable"
            return self._reject_early(event, order, account, f"kill switch active: {why}")

        now = self._now_for(order)
        use_backtest_time = order.mode is TradingMode.BACKTEST and self.config.use_order_time_in_backtest
        if not use_backtest_time and (issue := snapshot_time_violation(account, now, self.config.limits)):
            return self._reject_early(event, order, account, issue)
        status, valuation, observed = self._observe(account, prices, now, mutate=not dry_run)
        if not dry_run and self.kill_switch_active():
            self._save()
            return self._reject_early(
                event,
                order,
                account,
                f"kill switch active: {self.kill_switch.status().reason}",
                self._status_metrics(status),
                status.warnings,
            )
        if dry_run and status.kill_switch_required:
            reason = "; ".join(status.buy_block_reasons) or "portfolio control breach"
            return self._reject_early(
                event,
                order,
                account,
                f"kill switch required: {reason}",
                self._status_metrics(status),
                status.warnings,
            )

        ctx = self._context(order, account, prices, now, status, valuation, observed)

        reasons = [r for rule in GATE_RULES for r in rule(ctx)]
        sizing_ready = ctx.unit_price is not None and ctx.fx is not None and ctx.equity > 0 and ctx.market is not None
        caps: list[str] = []
        if sizing_ready and order.quantity > 0:
            caps = [v for rule in SIZING_RULES if (v := rule(ctx, order.quantity)) is not None]
        elif not sizing_ready and not reasons:
            reasons.append("sizing: cannot evaluate quantity limits without price, FX, equity and market config")

        approved_qty: Quantity | None = None
        notes: list[str] = []
        if not reasons and not caps:
            approved_qty = order.quantity
        elif not reasons and self.config.limits.allow_downsize:
            best = self._max_quantity(ctx)
            if best > 0:
                approved_qty = best
                notes = [f"downsized {order.quantity} -> {best}: " + "; ".join(caps)]
        if approved_qty is not None and (
            floor := min_notional_violation(ctx, approved_qty) or sell_fee_violation(ctx, approved_qty)
        ):
            reasons.append(floor)
            approved_qty = None

        soft_cap = self.config.limits.soft_notional_limit
        agent_debit: Decimal | None = None
        if approved_qty is not None and role is not None and order.agent_id is not None:
            currency, used = self._agent_usage(order.agent_id)
            agent_debit = self._agent_notional(ctx, approved_qty)
            with localcontext(prec=128) as decimal_context:
                decimal_context.traps[Inexact] = True
                if currency is not None and currency != account.currency:
                    reasons.append("agent: account currency differs from this budget ledger")
                if role.max_order_notional is not None and agent_debit > role.max_order_notional:
                    reasons.append("agent: maximum order notional exceeded")
                if used + agent_debit > role.max_session_notional:
                    reasons.append("agent: remaining session budget exceeded")
            if reasons:
                approved_qty = None
        hitl_token: str | None = None
        if approved_qty is not None:
            effective_notional = agent_debit if agent_debit is not None else ctx.notional(approved_qty)
            review = None
            if soft_cap is not None and effective_notional > soft_cap and not is_full_exit(ctx, approved_qty):
                review = HumanReview(
                    effective_notional, account.currency, soft_cap, "soft_notional_limit", order.agent_id
                )
            agent_threshold = role.human_review_notional if role is not None else None
            if (
                agent_threshold is not None
                and effective_notional >= agent_threshold
                and (review is None or agent_threshold <= review.threshold)
            ):
                review = HumanReview(
                    effective_notional, account.currency, agent_threshold, "human_review_notional", order.agent_id
                )
            binding = (
                order.agent_id,
                account.account_id,
                order.mode,
                order.instrument,
                order.strategy_id,
                order.side,
                order.order_type,
                order.limit_price,
                order.quantity,
                approved_qty,
                effective_notional,
                account.currency,
            )
            if review is not None and not self._is_hitl_authorized(order, binding):
                hitl_token = self._issue_hitl_token(ctx, approved_qty, now, review=review, binding=binding)
                adjusted = approved_qty if approved_qty != order.quantity else None
                hitl_reason = (
                    f"REQUIRE_HUMAN_APPROVAL: order notional {effective_notional} {review.currency} "
                    f"{review.comparator} {review.policy_field} {review.threshold}; "
                    f"human approval required (token={hitl_token})"
                )
                decision = RiskDecision(
                    False,
                    order,
                    (hitl_reason,),
                    adjusted_quantity=adjusted,
                    warnings=status.warnings,
                    requires_human_approval=True,
                    approval_token=hitl_token,
                    human_review=review,
                )
                approved_qty = None

        if hitl_token is not None:
            pass
        elif approved_qty is None:
            decision = RiskDecision(False, order, tuple(reasons + caps) or ("rejected",), warnings=status.warnings)
        else:
            adjusted = approved_qty if approved_qty != order.quantity else None
            text = notes or [f"approved: {len(GATE_RULES)} gate and {len(SIZING_RULES)} sizing checks passed"]
            decision = RiskDecision(True, order, tuple(text), adjusted, warnings=status.warnings)
            if not dry_run:
                self._record_approval(ctx, approved_qty, now)
                if order.agent_id is not None and agent_debit is not None:
                    self.state.agent_orders[order.client_order_id] = (order.agent_id, account.currency, agent_debit)
                self._hitl_approved.pop(order.client_order_id, None)
                for token, pending in list(self._hitl_pending.items()):
                    if pending["client_order_id"] == order.client_order_id:
                        del self._hitl_pending[token]

        metrics = self._metrics(ctx, approved_qty)
        if dry_run:
            try:
                record = self.audit.append(event, self._decision_payload(decision, account, metrics, status.warnings))
            except Exception as exc:
                return RiskDecision(False, order, (f"risk audit log unavailable: {exc}",), warnings=status.warnings)
            return dataclasses.replace(decision, audit_hash=str(record["hash"]))

        acct = self.state.account(account.account_id)
        self.state.pending = "decision"
        try:
            self._save()
        except Exception as exc:
            return self._rollback(
                decision,
                account,
                acct,
                metrics,
                status.warnings,
                f"risk state could not be persisted: {exc}",
                audit=True,
            )
        try:
            record = self.audit.append("decision", self._decision_payload(decision, account, metrics, status.warnings))
        except Exception as exc:
            return self._rollback(
                decision,
                account,
                acct,
                metrics,
                status.warnings,
                f"risk audit log unavailable: {exc}",
                audit=False,
            )
        self.state.pending = None
        try:
            self._save()
        except Exception as exc:
            self._fail(f"risk state could not be persisted after audit: {exc}")
            return RiskDecision(
                False,
                order,
                ("reservation could not be finalized; reconcile state",),
                audit_hash=str(record["hash"]),
                warnings=status.warnings,
            )
        return dataclasses.replace(decision, audit_hash=str(record["hash"]))

    def _rollback(
        self,
        decision: RiskDecision,
        account: AccountSnapshot,
        acct: AccountState,
        metrics: dict[str, Any],
        warnings: tuple[str, ...],
        reason: str,
        audit: bool,
    ) -> RiskDecision:
        if decision.approved:
            acct.orders.pop(decision.order.client_order_id, None)
            self.state.agent_orders.pop(decision.order.client_order_id, None)
        self.state.pending = None
        try:
            self._save()
        except Exception:
            self._fail(reason)
        rejected = RiskDecision(False, decision.order, (reason,), warnings=warnings)
        audit_hash = self._safe_audit_decision("decision", rejected, account, metrics, warnings) if audit else None
        return dataclasses.replace(rejected, audit_hash=audit_hash)

    def _max_quantity(self, ctx: CheckContext) -> Quantity:
        unit = step_of(ctx.order.instrument)
        lo, hi = 0, int(Decimal(ctx.order.quantity) // unit)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if all(rule(ctx, as_quantity(mid * unit)) is None for rule in SIZING_RULES):
                lo = mid
            else:
                hi = mid - 1
        return as_quantity(lo * unit)

    def _context(
        self,
        order: Order,
        account: AccountSnapshot,
        prices: dict[str, Decimal],
        now: datetime,
        status: PortfolioRiskStatus,
        valuation: Valuation,
        acct: AccountState,
    ) -> CheckContext:
        values, held, _, missing = valuation
        inst = order.instrument
        key = instrument_key(inst)
        today = self._risk_day(now)
        clock = self._clocks.get(inst.market)
        market_day = now.astimezone(clock.tz).date() if clock is not None else today
        if clock is not None and order.order_type is OrderType.MOO and not clock.in_session(now):
            target = clock.next_open(now)
            if target is not None:
                market_day = target.date()
        market_cfg = self.config.markets.get(inst.market)
        ref = lookup_price(prices, inst)
        fx = self._fx(inst.currency, account.currency)
        unit_local: Decimal | None = None
        if ref is not None and ref > 0:
            if order.limit_price is not None and order.limit_price > 0:
                unit_local = order.limit_price
            elif order.side is Side.BUY:
                # A buy can round up an entire tick at execution, even for a sub-tick buffer.
                with localcontext(prec=96) as decimal_context:
                    decimal_context.traps[Inexact] = True
                    unit_local = ref * (ONE + self.config.limits.market_order_price_buffer_pct)
                    if inst.tick_size > 0 and (remainder := unit_local % inst.tick_size):
                        unit_local += inst.tick_size - remainder
            else:
                unit_local = ref
        unit = unit_local * fx if unit_local is not None and fx is not None else None
        sector = self._sector_of(key)
        open_records = [r for r in acct.orders.values() if r.remaining > 0]
        stale_after = timedelta(hours=self.config.paths.stale_order_hours)
        stale = tuple(r.client_order_id for r in open_records if now - r.approved_at > stale_after)

        def pending_value(r: OrderRecord) -> Decimal:
            return r.notional * r.remaining / r.quantity

        buys = [r for r in open_records if r.side == Side.BUY.value]
        sells = [r for r in open_records if r.side == Side.SELL.value and r.instrument_key == key]
        held_keys = {k for k, q in held.items() if q > 0}
        strategy_mv = ZERO
        for book_key, book_qty in acct.strategy_books.get(order.strategy_id, {}).items():
            if held.get(book_key):
                strategy_mv += values[book_key] * min(book_qty, held[book_key]) / held[book_key]
        unattributed: tuple[str, ...] = ()
        if self.config.strategies.allocations:
            unattributed = tuple(
                sorted(k for k in held_keys if held[k] > sum(book.get(k, 0) for book in acct.strategy_books.values()))
            )
        market_records = [
            r for r in acct.orders.values() if r.market == inst.market.value and r.trading_day == market_day
        ]
        credit_value, credit_cash = self._same_open_sells(order, market_records, now)
        sod_source = acct.sod_source
        if sod_source is None:
            sod_source = "first_observation"
        return CheckContext(
            order=order,
            account=account,
            config=self.config,
            now=now,
            today=today,
            market=market_cfg,
            clock=clock,
            key=key,
            ref_price_local=ref,
            fx=fx,
            unit_price_local=unit_local,
            unit_price=unit,
            equity=account.equity,
            cash=account.cash,
            held_qty=held.get(key, 0),
            instrument_mv=values.get(key, ZERO),
            gross_mv=sum(values.values(), ZERO),
            pending_buy_total=sum((pending_value(r) for r in buys), ZERO),
            pending_buy_instrument=sum((pending_value(r) for r in buys if r.instrument_key == key), ZERO),
            pending_buy_strategy=sum((pending_value(r) for r in buys if r.strategy_id == order.strategy_id), ZERO),
            pending_buy_sector=sum(
                (pending_value(r) for r in buys if self._sector_of(r.instrument_key) == sector), ZERO
            ),
            pending_sell_qty=sum(r.remaining for r in sells),
            reserved_cash=sum((r.est_cost * r.remaining / r.quantity for r in buys), ZERO),
            orders_today=len(market_records),
            turnover_today=sum((r.notional for r in market_records), ZERO),
            turnover_base=acct.sod_equity if acct.sod_equity and acct.sod_equity > 0 else account.equity,
            strategy_mv=strategy_mv,
            sector=sector,
            sector_mv=sum((mv for k, mv in values.items() if self._sector_of(k) == sector), ZERO),
            position_count=len(held_keys),
            pending_new_instruments=len({r.instrument_key for r in buys} - held_keys),
            status=status,
            duplicate_reason=self._duplicate_reason(acct, account.account_id, order, now),
            stale_orders=stale,
            missing_prices=missing,
            unattributed=unattributed,
            strategy_book_qty=acct.book_quantity(order.strategy_id, key),
            pending_sell_qty_strategy=sum(r.remaining for r in sells if r.strategy_id == order.strategy_id),
            sod_source=sod_source,
            market_day=market_day,
            durable_missing=self._durable_missing(),
            pending_sell_value=credit_value,
            pending_sell_credit=credit_cash,
        )

    def _same_open_sells(
        self, order: Order, market_records: list[OrderRecord], now: datetime
    ) -> tuple[Decimal, Decimal]:
        limits = self.config.limits
        if not limits.credit_pending_sells or order.side is not Side.BUY or order.order_type is not OrderType.MOO:
            return ZERO, ZERO
        window = timedelta(seconds=limits.max_order_age_seconds)
        value = cash = ZERO
        for r in market_records:
            if (
                r.side != Side.SELL.value
                or r.order_type != OrderType.MOO.value
                or r.remaining <= 0
                or r.sell_credit_revoked
                or not timedelta(0) <= now - r.approved_at <= window
            ):
                continue
            share = Decimal(r.remaining) / Decimal(r.quantity)
            gross = r.notional * share * (ONE - limits.market_order_price_buffer_pct)
            value += gross
            cash += max(ZERO, gross - r.est_cost * share)
        return value, cash

    def _duplicate_reason(self, acct: AccountState, account_id: str, order: Order, now: datetime) -> str | None:
        duplicate = order.client_order_id in acct.orders or any(
            order.client_order_id in other.orders for name, other in self.state.accounts.items() if name != account_id
        )
        if order.client_order_id in self.state.agent_orders or duplicate:
            return f"duplicate: client_order_id {order.client_order_id!r} was already approved"
        window = timedelta(seconds=self.config.limits.duplicate_window_seconds)
        if window <= timedelta(0):
            return None
        fp = _fingerprint(account_id, order)
        for record in acct.orders.values():
            if record.fingerprint == fp and timedelta(0) <= now - record.approved_at <= window:
                return (
                    f"duplicate: identical order {record.client_order_id!r} approved "
                    f"{int((now - record.approved_at).total_seconds())}s ago"
                )
        return None

    def _record_approval(self, ctx: CheckContext, qty: Quantity, now: datetime) -> None:
        order = ctx.order
        notional = ctx.notional(qty)
        fees = ctx.fees(qty)
        acct = self.state.account(ctx.account.account_id)
        acct.orders[order.client_order_id] = OrderRecord(
            client_order_id=order.client_order_id,
            strategy_id=order.strategy_id,
            market=order.instrument.market.value,
            symbol=order.instrument.symbol,
            side=order.side.value,
            quantity=qty,
            order_type=order.order_type.value,
            limit_price=order.limit_price,
            approved_at=now,
            trading_day=ctx.market_day or ctx.today,
            notional=notional,
            est_cost=notional + fees if ctx.is_buy else fees,
            fingerprint=_fingerprint(ctx.account.account_id, order),
        )

    @staticmethod
    def _status_metrics(status: PortfolioRiskStatus) -> dict[str, Any]:
        return {
            "equity": status.equity,
            "high_water_mark": status.high_water_mark,
            "drawdown": status.drawdown,
            "drawdown_level": status.drawdown_level,
            "daily_return": status.daily_return,
            "vol_scale": status.vol_scale,
            "effective_gross_cap": status.effective_gross_cap,
            "gross_exposure": status.gross_exposure,
        }

    def _metrics(self, ctx: CheckContext, approved_qty: Quantity | None) -> dict[str, Any]:
        metrics = self._status_metrics(ctx.status)
        qty = approved_qty if approved_qty is not None else ctx.order.quantity
        sized = ctx.unit_price is not None and ctx.fx is not None and ctx.market is not None and qty > 0
        metrics.update(
            {
                "now": ctx.now,
                "market_day": ctx.market_day,
                "reference_price": ctx.ref_price_local,
                "fx": ctx.fx,
                "unit_price": ctx.unit_price,
                "cash": ctx.cash,
                "reserved_cash": ctx.reserved_cash,
                "same_open_sell_credit": ctx.pending_sell_credit,
                "same_open_sell_value": ctx.pending_sell_value,
                "orders_today": ctx.orders_today,
                "turnover_today": ctx.turnover_today,
                "notional": ctx.notional(qty) if sized else None,
                "est_fees": ctx.fees(qty) if sized else None,
                "held_qty": ctx.held_qty,
                "pending_sell_qty": ctx.pending_sell_qty,
                "sector": ctx.sector,
                "account_as_of": ctx.account.as_of,
                "sod_source": ctx.sod_source,
            }
        )
        return metrics

    def _decision_payload(
        self,
        decision: RiskDecision,
        account: AccountSnapshot,
        metrics: dict[str, Any],
        warnings: tuple[str, ...],
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "account_id": account.account_id,
            "approved": decision.approved,
            "reasons": list(decision.reasons),
            "adjusted_quantity": decision.adjusted_quantity,
            "order": _order_payload(decision.order),
            "metrics": metrics,
            "warnings": list(warnings),
            "config_fingerprint": self._config_fp,
        }
        if decision.requires_human_approval:
            payload["requires_human_approval"] = True
            payload["approval_token"] = decision.approval_token
            if decision.human_review is not None:
                payload["human_review"] = dataclasses.asdict(decision.human_review) | {
                    "comparator": decision.human_review.comparator
                }
        if decision.order.agent_id is not None:
            payload["agent_id"] = decision.order.agent_id
            debit = self.state.agent_orders.get(decision.order.client_order_id)
            if decision.approved and debit is not None and debit[0] == decision.order.agent_id:
                payload["agent_notional"] = debit[2]
        return payload

    def _safe_audit_decision(
        self,
        event: str,
        decision: RiskDecision,
        account: AccountSnapshot,
        metrics: dict[str, Any],
        warnings: tuple[str, ...],
    ) -> str | None:
        with contextlib.suppress(Exception):
            record = self.audit.append(event, self._decision_payload(decision, account, metrics, warnings))
            return str(record["hash"])
        return None


__all__ = ["DefaultRiskEngine", "instrument_key", "lookup_price"]
