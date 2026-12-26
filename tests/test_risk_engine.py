"""Unit and Hypothesis property-based tests for DefaultRiskEngine."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tradegate.core.models import (
    AccountSnapshot,
    Fill,
    Instrument,
    Market,
    Order,
    OrderType,
    Position,
    Side,
    TradingMode,
)
from tradegate.core.quantity import is_valid_quantity
from tradegate.risk.audit import verify_audit_log
from tradegate.risk.config import FeeConfig, Limits, MarketConfig, PathsConfig, PortfolioControls, RiskConfig
from tradegate.risk.engine import DefaultRiskEngine

SESSION_TIME = datetime(2026, 6, 16, 14, 30, 0, tzinfo=UTC)  # Tue 10:30 EDT
AAPL = Instrument(symbol="AAPL", market=Market.US, exchange="NASDAQ", currency="USD")
MSFT = Instrument(symbol="MSFT", market=Market.US, exchange="NASDAQ", currency="USD")


def _make_config(
    tmp_path: Path,
    *,
    allow_downsize: bool = False,
    max_position_weight: Decimal = Decimal("0.20"),
    max_order_pct_equity: Decimal = Decimal("0.20"),
    enforce_hours: bool = True,
) -> RiskConfig:
    return RiskConfig(
        allowed_modes=(TradingMode.PAPER,),
        require_calendar_in=(TradingMode.PAPER,),
        require_durable_paths_in=(TradingMode.PAPER,),
        limits=Limits(
            max_position_weight=max_position_weight,
            max_gross_exposure=Decimal("1.00"),
            max_order_pct_equity=max_order_pct_equity,
            allow_downsize=allow_downsize,
        ),
        markets={
            Market.US: MarketConfig(
                timezone="America/New_York",
                session_open=time(9, 30),
                session_close=time(16, 0),
                holidays=(date(2026, 7, 3), date(2026, 12, 25)),
                enforce_hours=enforce_hours,
                fees=FeeConfig(buy_bps=Decimal("5"), sell_bps=Decimal("5"), min_per_order=Decimal("1")),
            )
        },
        portfolio=PortfolioControls(timezone="America/New_York", day_boundary=time(0, 0)),
        paths=PathsConfig(
            state_path=str(tmp_path / "risk_state.json"),
            audit_log_path=str(tmp_path / "audit.jsonl"),
            kill_switch_state_path=str(tmp_path / "kill_switch.json"),
            kill_switch_flag_path=str(tmp_path / "KILL"),
        ),
    )


def _account(
    *,
    cash: Decimal = Decimal("100000"),
    equity: Decimal = Decimal("100000"),
    positions: tuple[Position, ...] = (),
    as_of: datetime = SESSION_TIME,
) -> AccountSnapshot:
    return AccountSnapshot(
        account_id="acct-1",
        mode=TradingMode.PAPER,
        currency="USD",
        cash=cash,
        positions=positions,
        equity=equity,
        as_of=as_of,
    )


def _order(
    cid: str = "ord-1",
    *,
    inst: Instrument = AAPL,
    side: Side = Side.BUY,
    qty: int | Decimal = 50,
    order_type: OrderType = OrderType.MARKET,
    limit_price: Decimal | None = None,
    created_at: datetime = SESSION_TIME,
    mode: TradingMode = TradingMode.PAPER,
) -> Order:
    return Order(
        client_order_id=cid,
        strategy_id="strat-a",
        instrument=inst,
        side=side,
        quantity=qty,
        order_type=order_type,
        limit_price=limit_price,
        created_at=created_at,
        mode=mode,
    )


def test_single_writer_lock_blocks_second_engine(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    with DefaultRiskEngine(cfg, clock=lambda: SESSION_TIME) as first:
        first.set_start_of_day_equity("acct-1", Decimal("100000"), date(2026, 6, 16))
        with DefaultRiskEngine(cfg, clock=lambda: SESSION_TIME) as second:
            assert second.fatal_reason is not None
            assert "holds the lock" in second.fatal_reason
            dec = second.check(_order("ord-second"), _account(), {"AAPL": Decimal("200")})
            assert not dec.approved
            assert "risk engine unavailable" in dec.reasons[0]
            assert first.check(_order("first"), _account(), {"AAPL": Decimal("200")}).approved
            checkpoint = (tmp_path / "risk_state.json").read_bytes()
            second.portfolio_status(_account(), {})
            assert (tmp_path / "risk_state.json").read_bytes() == checkpoint
    with DefaultRiskEngine(cfg, clock=lambda: SESSION_TIME) as restarted:
        replay = restarted.check(_order("first"), _account(), {"AAPL": Decimal("200")})
        assert not replay.approved and "duplicate" in replay.reasons[0]


@pytest.mark.parametrize("equity", ["200000", "96000"])
def test_stale_snapshot_never_moves_risk_baselines(tmp_path: Path, equity: str) -> None:
    cfg = _make_config(tmp_path)
    prices = {"AAPL": Decimal("200")}
    with DefaultRiskEngine(cfg, clock=lambda: SESSION_TIME) as engine:
        engine.set_start_of_day_equity("acct-1", Decimal("100000"), SESSION_TIME.date())
        as_of = SESSION_TIME - (timedelta(seconds=301) if equity == "200000" else timedelta(days=1))
        stale = _account(cash=Decimal(equity), equity=Decimal(equity), as_of=as_of)
        blocked = engine.check(_order("stale", qty=1), stale, prices)
        assert not blocked.approved and any("account snapshot" in r for r in blocked.reasons)
    with DefaultRiskEngine(cfg, clock=lambda: SESSION_TIME) as engine:
        fresh = engine.check(_order("fresh", qty=1), _account(), prices)
        assert fresh.approved, fresh.reasons
        assert not engine.kill_switch_active()
        assert engine.state.account("acct-1").high_water_mark == Decimal("100000")


def test_preview_and_submit_require_current_day_pin(tmp_path: Path) -> None:
    with DefaultRiskEngine(_make_config(tmp_path), clock=lambda: SESSION_TIME) as engine:
        previous = SESSION_TIME.date() - timedelta(days=1)
        engine.set_start_of_day_equity("acct-1", Decimal("100000"), previous)
        args = (_order(qty=1), _account(), {"AAPL": Decimal("200")})
        preview = engine.check_dry_run(*args)
        assert engine.state.account("acct-1").sod_day == previous
        decision = engine.check(*args)
        assert not preview.approved and not decision.approved
        assert preview.reasons == decision.reasons and "inferred" in preview.reasons[0]


def test_downsize_never_changes_instrument_increment(tmp_path: Path) -> None:
    inst = replace(AAPL, fractionable=True, qty_step=Decimal("0.1000000001"))
    with DefaultRiskEngine(_make_config(tmp_path, allow_downsize=True), clock=lambda: SESSION_TIME) as engine:
        engine.set_start_of_day_equity("acct-1", Decimal("100000"), SESSION_TIME.date())
        order = _order(inst=inst, qty=Decimal("1.000000001"))
        decision = engine.check(order, _account(), {"AAPL": Decimal("100000")})
        if decision.approved:
            assert decision.adjusted_quantity is not None
            assert is_valid_quantity(decision.adjusted_quantity, inst)
        else:
            assert not engine.state.account("acct-1").orders
            assert any("step" in reason or "precision" in reason for reason in decision.reasons)


def test_opening_auction_order_survives_weekend_retention(tmp_path: Path) -> None:
    base = _make_config(tmp_path)
    cfg = base.model_copy(
        update={
            "paths": base.paths.model_copy(update={"order_record_retention_days": 1}),
            "limits": base.limits.model_copy(update={"max_orders_per_day": 1}),
        }
    )
    now = datetime(2026, 6, 12, 20, 30, tzinfo=UTC)
    marks = {"AAPL": Decimal("200")}
    with DefaultRiskEngine(cfg, clock=lambda: now) as engine:
        engine.set_start_of_day_equity("acct-1", Decimal("100000"), now.date())
        moo = _order("opening", order_type=OrderType.MOO, qty=1, created_at=now)
        assert engine.check(moo, _account(as_of=now), marks).approved
        now = datetime(2026, 6, 15, 13, 30, tzinfo=UTC)
        engine.on_fill(Fill("opening", "auction", AAPL, Side.BUY, 1, Decimal("200"), Decimal("1"), now))
        engine.set_start_of_day_equity("acct-1", Decimal("100000"), now.date())
        now += timedelta(minutes=1)
        res = engine.check(_order("second", qty=1, created_at=now), _account(as_of=now), marks)
        assert not res.approved and any("order count" in reason for reason in res.reasons)


def test_duplicate_fill_uses_same_instant_across_offsets_and_restart(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    partial = Fill("partial", "paper", AAPL, Side.BUY, 1, Decimal("200"), Decimal("1"), SESSION_TIME)
    with DefaultRiskEngine(cfg, clock=lambda: SESSION_TIME) as engine:
        engine.set_start_of_day_equity("acct-1", Decimal("100000"), SESSION_TIME.date())
        assert engine.check(_order("partial", qty=2), _account(), {"AAPL": Decimal("200")}).approved
        engine.on_fill(partial)
    with DefaultRiskEngine(cfg, clock=lambda: SESSION_TIME) as engine:
        same_instant = SESSION_TIME.astimezone(timezone(timedelta(hours=-4)))
        engine.on_fill(replace(partial, filled_at=same_instant))
        acct = engine.state.account("acct-1")
        assert acct.orders["partial"].filled_quantity == acct.orders["partial"].remaining == 1
        assert acct.book_quantity("strat-a", "US:AAPL") == 1
        assert not engine.kill_switch_active()


def test_final_checkpoint_failure_never_authorizes_submission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _make_config(tmp_path)
    with DefaultRiskEngine(cfg, clock=lambda: SESSION_TIME) as engine:
        engine.set_start_of_day_equity("acct-1", Decimal("100000"), SESSION_TIME.date())
        persist = engine.store.save

        def fail_final_checkpoint(state):
            if state.pending is None:
                raise OSError("checkpoint unavailable")
            persist(state)

        monkeypatch.setattr(engine.store, "save", fail_final_checkpoint)
        decision = engine.check(_order(), _account(), {"AAPL": Decimal("200")})
        assert not decision.approved and "reconcile" in decision.reasons[0]
        assert engine.fatal_reason and decision.audit_hash
        engine.portfolio_status(_account(), {})
    with DefaultRiskEngine(cfg, clock=lambda: SESSION_TIME) as recovered:
        assert recovered.fatal_reason and "incomplete transaction" in recovered.fatal_reason


def test_soft_cap_approval_tracks_exact_proposal_and_is_consumed(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    cfg = cfg.model_copy(update={"limits": cfg.limits.model_copy(update={"soft_notional_limit": Decimal("100")})})
    prices = {"AAPL": Decimal("200"), "MSFT": Decimal("200")}
    with DefaultRiskEngine(cfg, clock=lambda: SESSION_TIME) as engine:
        engine.set_start_of_day_equity("acct-1", Decimal("100000"), SESSION_TIME.date())
        original = _order(qty=2)
        pending = engine.check_dry_run(original, _account(), prices)
        assert pending.approval_token
        engine.approve_hitl(pending.approval_token, actor="reviewer")
        changed = engine.check_dry_run(_order(inst=MSFT, qty=2), _account(), prices)
        assert changed.requires_human_approval and changed.approval_token != pending.approval_token
        assert engine.check_dry_run(_order(qty=3), _account(), prices).requires_human_approval
        assert engine.check_dry_run(original, _account(), prices).approved
        assert engine.check(original, _account(), prices).approved
        assert engine.pending_hitl_approvals() == []
        assert engine.withdraw_approval(original.client_order_id, reason="simulated pre-send withdrawal")
        assert engine.check(original, _account(), prices).requires_human_approval


def test_duplicate_stale_unpriced_and_holiday_gates(tmp_path: Path) -> None:
    now = [SESSION_TIME]
    cfg = _make_config(tmp_path)
    prices = {"AAPL": Decimal("200")}

    with DefaultRiskEngine(cfg, clock=lambda: now[0]) as engine:
        engine.set_start_of_day_equity("acct-1", Decimal("100000"), date(2026, 6, 16))

        # Dry run does not consume client_order_id
        dry = engine.check_dry_run(_order("ord-1", qty=50), _account(), prices)
        assert dry.approved
        assert dry.audit_hash is not None

        # Real check succeeds and reserves order
        ok = engine.check(_order("ord-1", qty=50), _account(), prices)
        assert ok.approved
        assert ok.audit_hash is not None

        # Duplicate client_order_id is rejected
        dup = engine.check(_order("ord-1", qty=50), _account(), prices)
        assert not dup.approved
        assert any("duplicate" in r for r in dup.reasons)

        # Stale account snapshot is rejected
        stale = engine.check(_order("ord-2", qty=10), _account(as_of=SESSION_TIME - timedelta(minutes=10)), prices)
        assert not stale.approved
        assert any("account snapshot" in r for r in stale.reasons)

        # Unpriced held position blocks new buys
        unpriced_acct = _account(positions=(Position(MSFT, 5, Decimal("400")),))
        unpriced = engine.check(_order("ord-3", qty=10), unpriced_acct, prices)
        assert not unpriced.approved
        assert any("valuation: no price" in r for r in unpriced.reasons)

        # Exchange holiday blocks regular orders
        now[0] = datetime(2026, 7, 3, 14, 30, tzinfo=UTC)
        engine.set_start_of_day_equity("acct-1", Decimal("100000"), date(2026, 7, 3))
        hol = engine.check(_order("ord-4", qty=10, created_at=now[0]), _account(as_of=now[0]), prices)
        assert not hol.approved
        assert any("closed on 2026-07-03" in r for r in hol.reasons)

    assert verify_audit_log(tmp_path / "audit.jsonl").ok


def test_unapproved_fill_latches_kill_switch_and_blocks_future_orders(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    with DefaultRiskEngine(cfg, clock=lambda: SESSION_TIME) as engine:
        engine.set_start_of_day_equity("acct-1", Decimal("100000"), date(2026, 6, 16))
        engine.on_fill(
            Fill(
                client_order_id="never-approved-1",
                broker_order_id="brk-1",
                instrument=AAPL,
                side=Side.BUY,
                quantity=10,
                price=Decimal("200"),
                fees=Decimal("1"),
                filled_at=SESSION_TIME,
            )
        )
        assert engine.kill_switch_active()
        dec = engine.check(_order("ord-after"), _account(), {"AAPL": Decimal("200")})
        assert not dec.approved
        assert "kill switch active" in dec.reasons[0]


def test_tampered_audit_log_fails_closed_on_restart(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    with DefaultRiskEngine(cfg, clock=lambda: SESSION_TIME) as engine:
        engine.set_start_of_day_equity("acct-1", Decimal("100000"), date(2026, 6, 16))
        assert engine.check(_order("ord-1", qty=10), _account(), {"AAPL": Decimal("200")}).approved

    audit_path = tmp_path / "audit.jsonl"
    raw = audit_path.read_text(encoding="utf-8")
    audit_path.write_text(raw.replace('"approved":true', '"approved":false'), encoding="utf-8")

    with DefaultRiskEngine(cfg, clock=lambda: SESSION_TIME) as restarted:
        assert restarted.fatal_reason is not None
        assert "audit log failed verification" in restarted.fatal_reason
        dec = restarted.check(_order("ord-2", qty=10), _account(), {"AAPL": Decimal("200")})
        assert not dec.approved


def test_drawdown_halt_and_strict_config_forbids_typos(tmp_path: Path) -> None:
    from tradegate.risk.config import ConfigError, parse_config

    with pytest.raises(ConfigError):
        parse_config({"limits": {"max_positon_weight": "0.10"}})  # typo must fail loudly

    cfg = _make_config(tmp_path)
    with DefaultRiskEngine(cfg, clock=lambda: SESSION_TIME) as engine:
        engine.set_start_of_day_equity("acct-1", Decimal("100000"), date(2026, 6, 16))
        # Seed high water mark at 100k
        st1 = engine.portfolio_status(_account(equity=Decimal("100000"), cash=Decimal("100000")), {})
        assert st1.drawdown == Decimal("0")

        # 26% drawdown reaches 25% halt level -> trips kill switch automatically
        dec = engine.check(
            _order("ord-dd", qty=10),
            _account(equity=Decimal("74000"), cash=Decimal("74000")),
            {"AAPL": Decimal("200")},
        )
        assert not dec.approved
        assert engine.kill_switch_active()
        assert "kill switch active" in dec.reasons[0]


@settings(max_examples=40, deadline=None)
@given(
    equity=st.integers(min_value=10_000, max_value=500_000),
    price=st.integers(min_value=10, max_value=500),
    req_qty=st.integers(min_value=1, max_value=5_000),
    cap_pct=st.decimals(min_value=Decimal("0.05"), max_value=Decimal("0.50"), places=2),
)
def test_monotone_downsize_property(equity: int, price: int, req_qty: int, cap_pct: Decimal) -> None:
    """Property: downsized qty is maximal in tradeable units (qty approved, qty+1 violates a sizing cap)."""
    eq = Decimal(equity)
    px = Decimal(price)
    cfg = RiskConfig(
        allowed_modes=(TradingMode.BACKTEST,),
        require_calendar_in=(),
        require_durable_paths_in=(),
        limits=Limits(
            max_position_weight=cap_pct,
            max_gross_exposure=Decimal("1.00"),
            max_order_pct_equity=cap_pct,
            market_order_price_buffer_pct=Decimal("0.02"),
            allow_downsize=True,
        ),
        markets={
            Market.US: MarketConfig(
                timezone="America/New_York",
                session_open=time(9, 30),
                session_close=time(16, 0),
                enforce_hours=False,
                fees=FeeConfig(buy_bps=Decimal("5"), sell_bps=Decimal("5"), min_per_order=Decimal("1")),
            )
        },
        portfolio=PortfolioControls(allow_inferred_start_of_day=True),
    )
    engine = DefaultRiskEngine(cfg, clock=lambda: SESSION_TIME)
    acct = AccountSnapshot("bt", TradingMode.BACKTEST, "USD", eq, (), eq, SESSION_TIME)
    order = _order("bt-1", qty=req_qty, mode=TradingMode.BACKTEST)
    dec = engine.check_dry_run(order, acct, {"AAPL": px})

    if dec.approved:
        effective = dec.adjusted_quantity if dec.adjusted_quantity is not None else req_qty
        assert 1 <= effective <= req_qty
        # Buffered notional must satisfy cap_pct * equity
        buffered = px * Decimal("1.02") * Decimal(effective)
        assert buffered <= cap_pct * eq
        # If downsized strictly below request, effective + 1 must fail without downsize
        if effective < req_qty:
            no_downsize = cfg.model_copy(update={"limits": cfg.limits.model_copy(update={"allow_downsize": False})})
            strict = DefaultRiskEngine(no_downsize, clock=lambda: SESSION_TIME)
            nxt = strict.check_dry_run(_order("bt-2", qty=effective + 1, mode=TradingMode.BACKTEST), acct, {"AAPL": px})
            assert not nxt.approved
    else:
        # Rejection means even 1 share exceeds sizing caps
        assert px * Decimal("1.02") > cap_pct * eq or (px * Decimal("1.02") + Decimal("1")) > eq
