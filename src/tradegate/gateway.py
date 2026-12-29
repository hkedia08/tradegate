"""High-level execution firewall coordinating :class:`DefaultRiskEngine` and a :class:`BrokerAdapter`."""

from __future__ import annotations

import dataclasses
import threading
from collections.abc import Callable, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from tradegate.alerts import WebhookAlertNotifier
from tradegate.brokers.errors import DuplicateOrderError, OrderRejectedError
from tradegate.core.clock import utc_now
from tradegate.core.models import (
    AccountSnapshot,
    Instrument,
    Market,
    Order,
    OrderStatus,
    OrderType,
    Side,
)
from tradegate.core.protocols import BrokerAdapter
from tradegate.core.quantity import Quantity, as_quantity, quantity_json
from tradegate.risk.audit import verify_audit_log, verify_records
from tradegate.risk.engine import TERMINAL_STATUSES, DefaultRiskEngine, original_order_summary


def _decimal_str(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


class TradeGateway:
    """Deterministic execution firewall fronting a paper/sandbox broker adapter."""

    def __init__(
        self,
        engine: DefaultRiskEngine,
        broker: BrokerAdapter,
        *,
        clock: Callable[[], datetime] = utc_now,
        alert_notifier: WebhookAlertNotifier | None = None,
    ) -> None:
        self.engine = engine
        self.broker = broker
        self._clock = clock
        self._alerts = alert_notifier
        self._lock = threading.RLock()

    def close(self) -> None:
        self.engine.close()
        close_broker = getattr(self.broker, "close", None)
        if callable(close_broker):
            close_broker()

    def __enter__(self) -> TradeGateway:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def build_order(
        self,
        *,
        client_order_id: str,
        symbol: str,
        side: str | Side,
        quantity: Quantity | str | float,
        order_type: str | OrderType = OrderType.MARKET,
        limit_price: Decimal | str | float | None = None,
        strategy_id: str = "agent",
        market: str | Market = Market.US,
        exchange: str | None = None,
        currency: str | None = None,
        fractionable: bool = False,
        tag: str | None = None,
        created_at: datetime | None = None,
        agent_id: str | None = None,
    ) -> Order:
        resolved_market = market if isinstance(market, Market) else Market(market.strip().upper())
        resolved_side = side if isinstance(side, Side) else Side(side.strip().upper())
        resolved_type = order_type if isinstance(order_type, OrderType) else OrderType(order_type.strip().upper())
        default_exchange = {Market.US: "NASDAQ", Market.IN: "NSE", Market.CRYPTO: "CRYPTO"}[resolved_market]
        default_currency = {Market.US: "USD", Market.IN: "INR", Market.CRYPTO: "USD"}[resolved_market]
        resolved_exchange = exchange or default_exchange
        resolved_currency = currency or default_currency
        resolved_limit = None if limit_price is None else Decimal(str(limit_price))
        inst = Instrument(
            symbol=symbol.strip().upper(),
            market=resolved_market,
            exchange=resolved_exchange,
            currency=resolved_currency,
            fractionable=fractionable,
        )
        return Order(
            client_order_id=client_order_id.strip(),
            strategy_id=strategy_id.strip(),
            instrument=inst,
            side=resolved_side,
            quantity=as_quantity(quantity),
            order_type=resolved_type,
            limit_price=resolved_limit,
            created_at=created_at or self._clock(),
            mode=self.broker.mode,
            tag=tag,
            agent_id=agent_id,
        )

    def _collect_prices(
        self,
        account: AccountSnapshot,
        order_instrument: Instrument | None,
        reference_price: Decimal | str | float | None,
        extra_prices: Mapping[str, Decimal | str | float] | None,
    ) -> dict[str, Decimal]:
        instruments: list[Instrument] = [pos.instrument for pos in account.positions]
        if order_instrument is not None:
            instruments.append(order_instrument)
        merged: dict[str, Decimal] = {}
        if instruments:
            merged.update(self.broker.get_prices(instruments))
        if extra_prices:
            for key, val in extra_prices.items():
                merged[key] = val if isinstance(val, Decimal) else Decimal(str(val))
        if order_instrument is not None and reference_price is not None:
            ref = reference_price if isinstance(reference_price, Decimal) else Decimal(str(reference_price))
            merged[f"{order_instrument.market.value}:{order_instrument.symbol}"] = ref
            merged[order_instrument.symbol] = ref
        return merged

    def check_order(
        self,
        *,
        client_order_id: str,
        symbol: str,
        side: str | Side,
        quantity: Quantity | str | float,
        order_type: str | OrderType = OrderType.MARKET,
        limit_price: Decimal | str | float | None = None,
        reference_price: Decimal | str | float | None = None,
        prices: Mapping[str, Decimal | str | float] | None = None,
        strategy_id: str = "agent",
        market: str | Market = Market.US,
        fractionable: bool = False,
        tag: str | None = None,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        """Dry-run pre-trade evaluation with zero state reservation, logged to audit.jsonl."""
        with self._lock:
            order = self.build_order(
                client_order_id=client_order_id,
                symbol=symbol,
                side=side,
                quantity=quantity,
                order_type=order_type,
                limit_price=limit_price,
                strategy_id=strategy_id,
                market=market,
                fractionable=fractionable,
                tag=tag,
                agent_id=agent_id,
            )
            account = self.broker.get_account()
            merged_prices = self._collect_prices(account, order.instrument, reference_price, prices)
            decision = self.engine.check_dry_run(order, account, merged_prices)
            return {
                "approved": decision.approved,
                "client_order_id": order.client_order_id,
                "symbol": order.instrument.symbol,
                "side": order.side.value,
                "requested_quantity": quantity_json(order.quantity),
                "adjusted_quantity": (
                    quantity_json(decision.adjusted_quantity) if decision.adjusted_quantity is not None else None
                ),
                "requires_human_approval": decision.requires_human_approval,
                "approval_token": decision.approval_token,
                "reasons": list(decision.reasons),
                "warnings": list(decision.warnings),
                "audit_hash": decision.audit_hash,
            }

    def submit_guarded_order(
        self,
        *,
        client_order_id: str,
        symbol: str,
        side: str | Side,
        quantity: Quantity | str | float,
        order_type: str | OrderType = OrderType.MARKET,
        limit_price: Decimal | str | float | None = None,
        reference_price: Decimal | str | float | None = None,
        prices: Mapping[str, Decimal | str | float] | None = None,
        strategy_id: str = "agent",
        market: str | Market = Market.US,
        fractionable: bool = False,
        tag: str | None = None,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        """Evaluate risk under lock, record reservation, forward to broker, and reconcile fill/rejection."""
        if agent_id is not None and (reference_price is not None or prices is not None):
            raise ValueError("Agent submissions use broker marks; reference_price and prices are dry-run only")
        with self._lock:
            order = self.build_order(
                client_order_id=client_order_id,
                symbol=symbol,
                side=side,
                quantity=quantity,
                order_type=order_type,
                limit_price=limit_price,
                strategy_id=strategy_id,
                market=market,
                fractionable=fractionable,
                tag=tag,
                agent_id=agent_id,
            )
            account = self.broker.get_account()
            # Caller estimates are for previews only. A reservation must use the execution adapter's marks.
            merged_prices = self._collect_prices(account, order.instrument, None, None)
            decision = self.engine.check(order, account, merged_prices)
            if not decision.approved:
                if decision.requires_human_approval:
                    hitl_notifier = self._alerts
                    hitl_url = self.engine.config.limits.hitl_webhook_url
                    if hitl_url and (hitl_notifier is None or hitl_notifier.webhook_url != hitl_url):
                        hitl_notifier = WebhookAlertNotifier(hitl_url)
                    if hitl_notifier is not None and decision.human_review is not None:
                        eff_qty = (
                            decision.adjusted_quantity if decision.adjusted_quantity is not None else order.quantity
                        )
                        hitl_notifier.notify_hitl_approval(
                            client_order_id=order.client_order_id,
                            symbol=order.instrument.symbol,
                            side=order.side.value,
                            quantity=quantity_json(eff_qty),
                            review=decision.human_review,
                            approval_token=decision.approval_token or "",
                            audit_hash=decision.audit_hash,
                        )
                elif self._alerts is not None:
                    self._alerts.notify_blocked_order(
                        client_order_id=order.client_order_id,
                        symbol=order.instrument.symbol,
                        side=order.side.value,
                        quantity=quantity_json(order.quantity),
                        reasons=list(decision.reasons),
                        audit_hash=decision.audit_hash,
                    )
                rejected_status = (
                    "REQUIRE_HUMAN_APPROVAL" if decision.requires_human_approval else OrderStatus.REJECTED.value
                )
                return {
                    "approved": False,
                    "submitted": False,
                    "client_order_id": order.client_order_id,
                    "broker_order_id": None,
                    "status": rejected_status,
                    "requested_quantity": quantity_json(order.quantity),
                    "adjusted_quantity": (
                        quantity_json(decision.adjusted_quantity) if decision.adjusted_quantity is not None else None
                    ),
                    "requires_human_approval": decision.requires_human_approval,
                    "approval_token": decision.approval_token,
                    "fill": None,
                    "reasons": list(decision.reasons),
                    "warnings": list(decision.warnings),
                    "audit_hash": decision.audit_hash,
                    **self.engine.retry_assessment(account.account_id, order, decision.reasons),
                }

            effective_qty = decision.adjusted_quantity if decision.adjusted_quantity is not None else order.quantity
            exec_order = dataclasses.replace(order, quantity=effective_qty)
            try:
                result = self.broker.submit(exec_order)
            except OrderRejectedError as exc:
                # A broker-side duplicate says nothing about whether the earlier submission filled.
                broker_duplicate = isinstance(exc, DuplicateOrderError)
                self.engine.on_order_closed(
                    order.client_order_id, OrderStatus.REJECTED, outcome_confirmed=not broker_duplicate
                )
                return {
                    "approved": True,
                    "submitted": False,
                    "client_order_id": order.client_order_id,
                    "broker_order_id": None,
                    "status": OrderStatus.REJECTED.value,
                    "requested_quantity": quantity_json(order.quantity),
                    "adjusted_quantity": (
                        quantity_json(decision.adjusted_quantity) if decision.adjusted_quantity is not None else None
                    ),
                    "fill": None,
                    "reasons": [*decision.reasons, f"broker rejected: {exc}"],
                    "warnings": list(decision.warnings),
                    "audit_hash": self.engine.audit.last_hash,
                    "retry_blocked": broker_duplicate,
                    "original_order": (
                        original_order_summary(
                            order.client_order_id,
                            "UNKNOWN",
                            "The broker reports this client_order_id was already submitted; TradeGate holds no "
                            "reconciled record of that earlier submission.",
                        )
                        if broker_duplicate
                        else None
                    ),
                }
            except Exception as exc:
                if order.side is Side.SELL:
                    self.engine.revoke_sell_credit(order.client_order_id)
                rec = self.engine.audit.append(
                    "broker_submission_ambiguous",
                    {
                        "client_order_id": order.client_order_id,
                        "error": f"{type(exc).__name__}: {exc}",
                        **({"agent_id": order.agent_id} if order.agent_id is not None else {}),
                    },
                )
                return {
                    "approved": True,
                    "submitted": False,
                    "client_order_id": order.client_order_id,
                    "broker_order_id": None,
                    "status": "UNKNOWN",
                    "requested_quantity": quantity_json(order.quantity),
                    "adjusted_quantity": (
                        quantity_json(decision.adjusted_quantity) if decision.adjusted_quantity is not None else None
                    ),
                    "fill": None,
                    "reasons": [
                        *decision.reasons,
                        f"broker submission outcome ambiguous ({type(exc).__name__}: {exc}); reservation kept open",
                    ],
                    "warnings": list(decision.warnings),
                    "audit_hash": str(rec["hash"]),
                    "retry_blocked": False,
                    "original_order": None,
                }

            fill_payload: dict[str, Any] | None = None
            if result.fill is not None:
                self.engine.on_fill(result.fill)
                fill_payload = {
                    "broker_order_id": result.fill.broker_order_id,
                    "symbol": result.fill.instrument.symbol,
                    "side": result.fill.side.value,
                    "quantity": quantity_json(result.fill.quantity),
                    "price": str(result.fill.price),
                    "fees": str(result.fill.fees),
                    "filled_at": result.fill.filled_at.isoformat(),
                }
            elif result.status in TERMINAL_STATUSES:
                self.engine.on_order_closed(order.client_order_id, result.status)

            return {
                "approved": True,
                "submitted": True,
                "client_order_id": order.client_order_id,
                "broker_order_id": result.broker_order_id,
                "status": result.status.value,
                "requested_quantity": quantity_json(order.quantity),
                "adjusted_quantity": (
                    quantity_json(decision.adjusted_quantity) if decision.adjusted_quantity is not None else None
                ),
                "fill": fill_payload,
                "reasons": list(decision.reasons),
                "warnings": list(decision.warnings),
                "audit_hash": self.engine.audit.last_hash,
                "retry_blocked": False,
                "original_order": None,
            }

    def get_agent_status(self, agent_id: str) -> dict[str, Any]:
        return self.engine.get_agent_status(agent_id)

    def get_portfolio_risk(
        self,
        *,
        prices: Mapping[str, Decimal | str | float] | None = None,
    ) -> dict[str, Any]:
        """Return current portfolio drawdown, gross exposure, daily return, and kill-switch state."""
        with self._lock:
            account = self.broker.get_account()
            merged_prices = self._collect_prices(account, None, None, prices)
            status = self.engine.portfolio_status(account, merged_prices)
            ks = self.engine.kill_switch.status()
            return {
                "account_id": account.account_id,
                "mode": account.mode.value,
                "currency": account.currency,
                "equity": str(status.equity),
                "cash": str(account.cash),
                "high_water_mark": _decimal_str(status.high_water_mark),
                "drawdown": str(status.drawdown),
                "drawdown_level": status.drawdown_level,
                "gross_exposure": str(status.gross_exposure),
                "effective_gross_cap": str(status.effective_gross_cap),
                "start_of_day_equity": _decimal_str(status.start_of_day_equity),
                "daily_return": _decimal_str(status.daily_return),
                "daily_loss_breached": status.daily_loss_breached,
                "vol_scale": str(status.vol_scale),
                "kill_switch": {
                    "active": ks.active,
                    "reason": ks.reason,
                    "source": ks.source,
                    "activated_at": ks.activated_at,
                    "activated_by": ks.activated_by,
                },
                "positions": [
                    {
                        "symbol": pos.instrument.symbol,
                        "market": pos.instrument.market.value,
                        "quantity": quantity_json(pos.quantity),
                        "avg_cost": str(pos.avg_cost),
                    }
                    for pos in account.positions
                ],
                "warnings": list(status.warnings),
                "fatal_reason": self.engine.fatal_reason,
            }

    def verify_audit_chain(self) -> dict[str, Any]:
        """Verify SHA-256 hash chain integrity of the audit log from genesis to tail."""
        with self._lock:
            if self.engine.audit.path is not None:
                result = verify_audit_log(self.engine.audit.path)
                path_str: str | None = str(self.engine.audit.path)
            else:
                result = verify_records(self.engine.audit.records())
                path_str = None
            return {
                "ok": result.ok,
                "records": result.records,
                "latest_hash": result.latest_hash,
                "problems": list(result.problems),
                "path": path_str,
            }

    def trip_kill_switch(self, *, reason: str, actor: str = "agent") -> dict[str, Any]:
        """Latch the kill switch active and record the event in the audit chain."""
        with self._lock:
            ks = self.engine.activate_kill_switch(reason=reason, actor=actor)
            if self._alerts is not None:
                self._alerts.notify_kill_switch(
                    reason=ks.reason or reason,
                    actor=ks.activated_by or actor,
                    audit_hash=self.engine.audit.last_hash,
                )
            return {
                "active": ks.active,
                "reason": ks.reason,
                "source": ks.source,
                "activated_at": ks.activated_at,
                "activated_by": ks.activated_by,
                "audit_hash": self.engine.audit.last_hash,
            }

    def release_kill_switch(self, *, reason: str, actor: str) -> dict[str, Any]:
        """Reset a latched kill switch with an explicit operator reason (>= 5 chars) and actor."""
        with self._lock:
            ks = self.engine.reset_kill_switch(reason=reason, actor=actor)
            return {
                "active": ks.active,
                "last_reset_at": ks.last_reset_at,
                "last_reset_by": ks.last_reset_by,
                "last_reset_reason": ks.last_reset_reason,
                "audit_hash": self.engine.audit.last_hash,
            }

    def approve_hitl(
        self,
        *,
        token: str,
        actor: str,
        reason: str = "Operator approved soft-cap order",
    ) -> dict[str, Any]:
        """Approve a pending human-in-the-loop soft-cap order token."""
        with self._lock:
            return self.engine.approve_hitl(token, actor=actor, reason=reason)
