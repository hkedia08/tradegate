"""Per-session paper sandbox controller and multi-visitor session pool."""

from __future__ import annotations

import re
import secrets
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from datetime import time as dtime
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from tradegate.brokers.local_paper import LocalPaperBroker
from tradegate.core.models import AccountSnapshot, Instrument, Market
from tradegate.gateway import TradeGateway
from tradegate.risk.config import RiskConfig
from tradegate.risk.engine import DefaultRiskEngine

from .policy import (
    ACCOUNT_ID,
    BASE_SESSION_UTC,
    DEFAULT_PRICES,
    INITIAL_CASH,
    NYSE_TZ,
    KillSwitchRequest,
    OrderRequest,
    PolicySettings,
    build_sandbox_config,
)
from .scenarios import SCENARIO_HANDLERS, classify_order_verdict

DEFAULT_MAX_SESSIONS = 64
DEFAULT_SESSION_TTL_SECONDS = 1800
SESSION_COOKIE_NAME = "tg_sid"
_SID_RE = re.compile(r"^[0-9a-f]{32}$")

_SANDBOX_FILES = (
    "risk_state.json",
    "risk_state.json.lock",
    "risk_state.json.engine.lock",
    "audit.jsonl",
    "audit.jsonl.lock",
    "audit.tampered.jsonl",
    "kill_switch.json",
    "kill_switch.json.lock",
    "KILL",
    "paper_broker.sqlite3",
    "paper_broker.sqlite3-wal",
    "paper_broker.sqlite3-shm",
    "paper_broker.sqlite3-journal",
)


class SandboxSession:
    """Thread-safe controller owning a real :class:`TradeGateway`, :class:`DefaultRiskEngine`, and SQLite broker."""

    def __init__(self, *, state_dir: Path | None = None) -> None:
        self._owns_dir = state_dir is None
        self.work_dir = (
            Path(state_dir).resolve()
            if state_dir is not None
            else Path(tempfile.mkdtemp(prefix="tradegate-ui-")).resolve()
        )
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._now = BASE_SESSION_UTC
        self._manual_seq = 0
        self._oversized_seq = 0
        self.policy = PolicySettings()
        self.config: RiskConfig
        self.broker: LocalPaperBroker
        self.engine: DefaultRiskEngine
        self.gateway: TradeGateway
        self._init_stack()

    def clock(self) -> datetime:
        return self._now

    def set_clock(self, value: datetime) -> None:
        self._now = value

    def tick(self) -> None:
        """Advance simulated NYSE session clock by 1 second while staying inside regular hours."""
        candidate = self._now + timedelta(seconds=1)
        if candidate.astimezone(NYSE_TZ).time() >= dtime(15, 55):
            self._now = BASE_SESSION_UTC
        else:
            self._now = candidate

    def next_oversized_order_id(self) -> str:
        self._oversized_seq += 1
        return f"agent-ord-002-r{self._oversized_seq}"

    def _init_stack(self) -> None:
        self.config = build_sandbox_config(self.work_dir, self.policy)
        self.broker = LocalPaperBroker(
            db_path=self.work_dir / "paper_broker.sqlite3",
            initial_cash=INITIAL_CASH,
            account_id=ACCOUNT_ID,
            prices=DEFAULT_PRICES,
            clock=self.clock,
        )
        self.engine = DefaultRiskEngine(self.config, clock=self.clock)
        acct = self.broker.get_account()
        ny_day = self._now.astimezone(NYSE_TZ).date()
        state_acct = self.engine.state.account(acct.account_id)
        if state_acct.sod_day != ny_day or state_acct.sod_source != "pinned":
            self.engine.set_start_of_day_equity(acct.account_id, acct.equity, ny_day)
        self.gateway = TradeGateway(engine=self.engine, broker=self.broker, clock=self.clock)

    def close(self) -> None:
        with self._lock:
            self.gateway.close()
            if self._owns_dir:
                shutil.rmtree(self.work_dir, ignore_errors=True)

    def __enter__(self) -> SandboxSession:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def reset(self) -> dict[str, Any]:
        with self._lock:
            self.gateway.close()
            for name in _SANDBOX_FILES:
                target = self.work_dir / name
                if target.exists():
                    target.unlink()
            self._now = BASE_SESSION_UTC
            self._manual_seq = 0
            self._oversized_seq = 0
            self.policy = PolicySettings()
            self._init_stack()
            return self.get_state()

    def get_policy(self) -> dict[str, Any]:
        with self._lock:
            return self.policy.to_dict()

    def update_policy(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            old_policy = self.policy
            new_policy = PolicySettings.from_payload(payload, base=old_policy)
            # Validate full Pydantic RiskConfig BEFORE closing the live engine.
            new_config = build_sandbox_config(self.work_dir, new_policy)
            self.tick()
            t0 = time.perf_counter()
            self.engine.close()
            self.policy = new_policy
            self.config = new_config
            self.engine = DefaultRiskEngine(new_config, clock=self.clock)
            rec = self.engine.audit.append(
                "policy_updated",
                {"old": old_policy.to_dict(), "new": new_policy.to_dict()},
            )
            self.gateway = TradeGateway(engine=self.engine, broker=self.broker, clock=self.clock)
            latency_ms = round((time.perf_counter() - t0) * 1000, 3)

            old_d, new_d = old_policy.to_dict(), new_policy.to_dict()
            changes = [f"{k}: {old_d[k]} -> {new_d[k]}" for k in old_d if old_d[k] != new_d[k]]
            summary = "; ".join(changes) if changes else "Policy re-applied with unchanged limits."
            return {
                "kind": "policy",
                "verdict": "POLICY_UPDATED",
                "policy": new_d,
                "changes": changes,
                "reasons": [summary],
                "audit_hash": str(rec["hash"]),
                "latency_ms": latency_ms,
                "state": self.get_state(),
            }

    def export_audit_bytes(self) -> bytes:
        with self._lock:
            audit_path = self.work_dir / "audit.jsonl"
            if not audit_path.exists():
                return b""
            return audit_path.read_bytes()

    def all_marks(self, account: AccountSnapshot) -> dict[str, Decimal]:
        instruments = [
            Instrument(symbol=sym, market=Market.US, exchange="NASDAQ", currency="USD") for sym in DEFAULT_PRICES
        ]
        seen = {inst.symbol for inst in instruments}
        for pos in account.positions:
            if pos.instrument.symbol not in seen:
                instruments.append(pos.instrument)
                seen.add(pos.instrument.symbol)
        return self.broker.get_prices(instruments)

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            risk = self.gateway.get_portfolio_risk()
            account = self.broker.get_account()
            marks = self.all_marks(account)
            equity = Decimal(risk["equity"])
            cap_weight = self.config.limits.max_position_weight

            positions_out: list[dict[str, Any]] = []
            max_pos_weight = Decimal("0")
            for pos in account.positions:
                if pos.quantity <= 0:
                    continue
                sym = pos.instrument.symbol
                mark = marks.get(f"{pos.instrument.market.value}:{sym}", marks.get(sym, pos.avg_cost))
                mv = mark * pos.quantity
                weight = (mv / equity) if equity > 0 else Decimal("0")
                if weight > max_pos_weight:
                    max_pos_weight = weight
                positions_out.append(
                    {
                        "symbol": sym,
                        "market": pos.instrument.market.value,
                        "quantity": int(pos.quantity) if isinstance(pos.quantity, int) else str(pos.quantity),
                        "avg_cost": f"{pos.avg_cost:.2f}",
                        "mark_price": f"{mark:.2f}",
                        "market_value": f"{mv:.2f}",
                        "weight_pct": round(float(weight * Decimal("100")), 2),
                        "cap_pct": round(float(cap_weight * Decimal("100")), 2),
                    }
                )
            positions_out.sort(key=lambda p: float(p["market_value"]), reverse=True)

            ny_day = self._now.astimezone(NYSE_TZ).date()
            acct_state = self.engine.state.account(account.account_id)
            daily_orders = sum(1 for rec in acct_state.orders.values() if rec.trading_day == ny_day)

            audit_check = self.gateway.verify_audit_chain()
            recent_records = self.engine.audit.records()[-80:]
            ny_now = self._now.astimezone(NYSE_TZ)

            return {
                "account": {
                    "account_id": account.account_id,
                    "mode": account.mode.value,
                    "currency": account.currency,
                    "cash": f"{account.cash:.2f}",
                    "equity": f"{equity:.2f}",
                    "high_water_mark": risk["high_water_mark"],
                    "start_of_day_equity": risk["start_of_day_equity"],
                    "positions": positions_out,
                },
                "policy": self.policy.to_dict(),
                "risk": {
                    "gross_exposure_pct": round(float(Decimal(risk["gross_exposure"]) * Decimal("100")), 2),
                    "effective_gross_cap_pct": round(float(Decimal(risk["effective_gross_cap"]) * Decimal("100")), 2),
                    "max_position_weight_pct": round(float(max_pos_weight * Decimal("100")), 2),
                    "position_cap_pct": round(float(cap_weight * Decimal("100")), 2),
                    "order_cap_pct": round(float(self.config.limits.max_order_pct_equity * Decimal("100")), 2),
                    "drawdown_pct": round(float(Decimal(risk["drawdown"]) * Decimal("100")), 2),
                    "drawdown_level": risk["drawdown_level"],
                    "daily_return_pct": (
                        round(float(Decimal(risk["daily_return"]) * Decimal("100")), 3)
                        if risk["daily_return"] is not None
                        else 0.0
                    ),
                    "daily_loss_breached": risk["daily_loss_breached"],
                    "daily_orders": daily_orders,
                    "max_orders_per_day": self.config.limits.max_orders_per_day,
                    "max_account_age_seconds": self.config.limits.max_account_age_seconds,
                    "allow_downsize": self.config.limits.allow_downsize,
                    "blocked_symbols": list(self.config.restricted.blocked),
                    "kill_switch": risk["kill_switch"],
                    "warnings": risk["warnings"],
                    "fatal_reason": risk["fatal_reason"],
                },
                "audit": {
                    "ok": audit_check["ok"],
                    "records": audit_check["records"],
                    "latest_hash": audit_check["latest_hash"],
                    "problems": audit_check["problems"],
                    "path": audit_check["path"],
                    "entries": recent_records,
                },
                "marks": {sym: f"{price:.2f}" for sym, price in DEFAULT_PRICES.items()},
                "session": {
                    "clock_utc": self._now.isoformat(),
                    "clock_ny": ny_now.strftime("%Y-%m-%d %H:%M:%S %Z"),
                    "holidays": ["2026-07-03", "2026-12-25"],
                    "state_dir": str(self.work_dir),
                },
            }

    def handle_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        req = OrderRequest.model_validate(payload)
        strategy_id = req.strategy_id or "agent"

        with self._lock:
            self.tick()
            raw_coid = req.client_order_id
            if not raw_coid:
                self._manual_seq += 1
                raw_coid = f"desk-ord-{self._manual_seq:03d}"

            t0 = time.perf_counter()
            if req.action == "check":
                res = self.gateway.check_order(
                    client_order_id=raw_coid,
                    symbol=req.symbol,
                    side=req.side,
                    quantity=req.quantity,
                    order_type=req.order_type,
                    limit_price=req.limit_price,
                    strategy_id=strategy_id,
                )
            else:
                res = self.gateway.submit_guarded_order(
                    client_order_id=raw_coid,
                    symbol=req.symbol,
                    side=req.side,
                    quantity=req.quantity,
                    order_type=req.order_type,
                    limit_price=req.limit_price,
                    strategy_id=strategy_id,
                )
            latency_ms = round((time.perf_counter() - t0) * 1000, 3)

            if res.get("fill") is not None:
                executed_qty = res["fill"]["quantity"]
            elif res.get("adjusted_quantity") is not None:
                executed_qty = res["adjusted_quantity"]
            else:
                executed_qty = req.quantity if res["approved"] else 0

            return {
                "kind": "order",
                "action": req.action,
                "verdict": classify_order_verdict(req.action, res),
                "approved": res["approved"],
                "submitted": res.get("submitted", False),
                "client_order_id": res["client_order_id"],
                "symbol": req.symbol,
                "side": req.side,
                "order_type": req.order_type,
                "requested_quantity": res["requested_quantity"],
                "adjusted_quantity": res["adjusted_quantity"],
                "executed_quantity": executed_qty,
                "reasons": res["reasons"],
                "warnings": res["warnings"],
                "fill": res.get("fill"),
                "audit_hash": res["audit_hash"],
                "latency_ms": latency_ms,
                "state": self.get_state(),
            }

    def run_scenario(self, scenario_id: str) -> dict[str, Any]:
        with self._lock:
            self.tick()
            fn = SCENARIO_HANDLERS.get(scenario_id)
            if fn is None:
                raise KeyError(f"unknown scenario: {scenario_id}")
            result = fn(self)
            result["scenario_id"] = scenario_id
            result["state"] = self.get_state()
            return result

    def trip_kill_switch(self, payload: dict[str, Any]) -> dict[str, Any]:
        req = KillSwitchRequest.model_validate(payload)
        reason = req.reason or "Manual operator emergency halt"
        actor = req.actor or "operator"
        with self._lock:
            self.tick()
            t0 = time.perf_counter()
            res = self.gateway.trip_kill_switch(reason=reason, actor=actor)
            latency_ms = round((time.perf_counter() - t0) * 1000, 3)
            return {
                "kind": "kill_switch",
                "action": "trip",
                "verdict": "KILL_SWITCH_LATCHED",
                "kill_switch": res,
                "audit_hash": res["audit_hash"],
                "reasons": [f"kill switch latched by {actor}: {reason}"],
                "latency_ms": latency_ms,
                "state": self.get_state(),
            }

    def release_kill_switch(self, payload: dict[str, Any]) -> dict[str, Any]:
        req = KillSwitchRequest.model_validate(payload)
        actor = req.actor or "operator"
        with self._lock:
            self.tick()
            t0 = time.perf_counter()
            res = self.gateway.release_kill_switch(reason=req.reason, actor=actor)
            latency_ms = round((time.perf_counter() - t0) * 1000, 3)
            return {
                "kind": "kill_switch",
                "action": "release",
                "verdict": "KILL_SWITCH_RELEASED",
                "kill_switch": res,
                "audit_hash": res["audit_hash"],
                "reasons": [f"kill switch cleared by {actor}: {req.reason}"],
                "latency_ms": latency_ms,
                "state": self.get_state(),
            }

    def verify_audit(self) -> dict[str, Any]:
        with self._lock:
            t0 = time.perf_counter()
            res = self.gateway.verify_audit_chain()
            latency_ms = round((time.perf_counter() - t0) * 1000, 3)
            return {
                "kind": "audit_verify",
                "verdict": "CHAIN_VERIFIED" if res["ok"] else "CHAIN_CORRUPT",
                "verification": res,
                "audit_hash": res["latest_hash"],
                "reasons": list(res["problems"]),
                "latency_ms": latency_ms,
                "state": self.get_state(),
            }


class SessionProvider(Protocol):
    """Strategy interface decoupling HTTP handlers from single- vs. multi-session lifecycle."""

    def resolve(self, sid: str | None) -> tuple[SandboxSession, str | None]: ...
    def health_info(self) -> dict[str, Any]: ...
    def describe(self) -> str: ...
    def close(self) -> None: ...


class SingleSessionProvider:
    """Provides a single persistent or temporary :class:`SandboxSession`."""

    def __init__(self, session: SandboxSession) -> None:
        self.session = session

    def resolve(self, sid: str | None) -> tuple[SandboxSession, str | None]:
        return self.session, None

    def health_info(self) -> dict[str, Any]:
        return {"ok": True, "mode": "single-session", "active_sessions": 1}

    def describe(self) -> str:
        return f"Paper Sandbox State Dir         -> {self.session.work_dir}"

    def close(self) -> None:
        self.session.close()

    def __enter__(self) -> SingleSessionProvider:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


@dataclass
class _ManagedSession:
    session: SandboxSession
    last_access: float


class SessionManager:
    """Isolated per-visitor sandbox pool with TTL expiration and LRU eviction."""

    def __init__(
        self,
        *,
        max_sessions: int = DEFAULT_MAX_SESSIONS,
        idle_ttl_seconds: float = DEFAULT_SESSION_TTL_SECONDS,
    ) -> None:
        if max_sessions < 1:
            raise ValueError("max_sessions must be >= 1")
        if idle_ttl_seconds <= 0:
            raise ValueError("idle_ttl_seconds must be > 0")
        self.max_sessions = max_sessions
        self.idle_ttl_seconds = idle_ttl_seconds
        self._lock = threading.RLock()
        self._sessions: dict[str, _ManagedSession] = {}

    def active_count(self) -> int:
        with self._lock:
            self._evict_expired_locked(time.monotonic())
            return len(self._sessions)

    def _evict_expired_locked(self, now: float) -> None:
        expired = [sid for sid, item in self._sessions.items() if now - item.last_access > self.idle_ttl_seconds]
        for sid in expired:
            item = self._sessions.pop(sid)
            item.session.close()

    def get_or_create(self, sid: str | None) -> tuple[str, SandboxSession, bool]:
        now = time.monotonic()
        with self._lock:
            self._evict_expired_locked(now)
            if sid and _SID_RE.match(sid) and sid in self._sessions:
                entry = self._sessions[sid]
                entry.last_access = now
                return sid, entry.session, False

            while len(self._sessions) >= self.max_sessions:
                oldest_sid = min(self._sessions, key=lambda k: self._sessions[k].last_access)
                oldest = self._sessions.pop(oldest_sid)
                oldest.session.close()

            new_sid = secrets.token_hex(16)
            session = SandboxSession(state_dir=None)
            self._sessions[new_sid] = _ManagedSession(session=session, last_access=now)
            return new_sid, session, True

    def resolve(self, sid: str | None) -> tuple[SandboxSession, str | None]:
        resolved_sid, sess, is_new = self.get_or_create(sid)
        if not is_new:
            return sess, None
        ttl = int(self.idle_ttl_seconds)
        cookie_hdr = f"{SESSION_COOKIE_NAME}={resolved_sid}; Path=/; HttpOnly; SameSite=Lax; Max-Age={ttl}"
        return sess, cookie_hdr

    def health_info(self) -> dict[str, Any]:
        return {
            "ok": True,
            "mode": "multi-session",
            "active_sessions": self.active_count(),
            "max_sessions": self.max_sessions,
        }

    def describe(self) -> str:
        return (
            f"Sandbox Mode                    -> multi-session "
            f"(max={self.max_sessions}, ttl={int(self.idle_ttl_seconds)}s)"
        )

    def close_all(self) -> None:
        with self._lock:
            items = list(self._sessions.values())
            self._sessions.clear()
        for item in items:
            item.session.close()

    def close(self) -> None:
        self.close_all()

    def __enter__(self) -> SessionManager:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
