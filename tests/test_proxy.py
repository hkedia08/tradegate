"""End-to-end tests for the universal 1-line MCP safety proxy, YAML presets, HITL, and `tradegate verify`."""

from __future__ import annotations

import io
import json
import os
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tradegate.alerts import WebhookAlertNotifier, format_hitl_payload
from tradegate.cli import main as cli_main
from tradegate.core.models import Market, TradingMode
from tradegate.presets import PRESET_NAMES, write_preset_policy
from tradegate.proxy import (
    MCPProxy,
    ShadowPortfolio,
    extract_gate_codes,
    get_broker_profile,
)
from tradegate.risk.audit import verify_audit_log
from tradegate.risk.config import (
    Limits,
    MarketConfig,
    PathsConfig,
    PortfolioControls,
    RestrictedSymbols,
    RiskConfig,
    load_config,
)
from tradegate.risk.engine import DefaultRiskEngine

# Stateful mock upstream broker MCP server run as a real child process over stdio.
MOCK_UPSTREAM_MCP_SCRIPT = r"""
import json, os, sys
from pathlib import Path

orders_file = Path(os.environ["MOCK_ORDERS_LOG"])

def write(msg):
    sys.stdout.write(json.dumps(msg, separators=(",", ":")) + "\n")
    sys.stdout.flush()

def ok_tool(rid, payload):
    write({
        "jsonrpc": "2.0",
        "id": rid,
        "result": {
            "content": [{"type": "text", "text": json.dumps(payload)}],
            "structuredContent": payload,
        },
    })

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    rid = req.get("id")
    method = req.get("method")
    if rid is None:
        continue
    if method == "initialize":
        write({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {"protocolVersion": "2024-11-05", "serverInfo": {"name": "mock-broker-mcp"}},
        })
    elif method == "tools/list":
        tools = [{"name": "get_quote"}, {"name": "place_stock_order"}, {"name": "place_order"}]
        write({"jsonrpc": "2.0", "id": rid, "result": {"tools": tools}})
    elif method == "tools/call":
        params = req.get("params") or {}
        name = params.get("name", "")
        args = params.get("arguments") or {}
        if name == "get_quote":
            sym = str(args.get("symbol") or args.get("tradingsymbol") or args.get("coin") or "AAPL").upper()
            prices = {"AAPL": 200.0, "MSFT": 400.0, "NVDA": 125.0, "RELIANCE": 2500.0, "BTC": 65000.0}
            secret_seen = bool(os.environ.get("MOCK_BROKER_SECRET"))
            ok_tool(rid, {"symbol": sym, "price": prices.get(sym, 100.0), "secret_seen": secret_seen})
        elif name == "get_positions":
            ok_tool(rid, {"positions": [{"symbol": "AAPL", "qty": 10}]})
        else:
            record = {"tool": name, "arguments": args}
            with orders_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
            ok_tool(rid, {"status": "accepted", "broker_order_id": f"brk-{rid}", "tool": name, "arguments": args})
    else:
        write({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"unknown method {method}"}})
"""


def _encode_requests(messages: list[dict[str, Any]]) -> io.BytesIO:
    raw = "".join(json.dumps(m, separators=(",", ":")) + "\n" for m in messages).encode("utf-8")
    return io.BytesIO(raw)


def _decode_responses(buf: io.BytesIO) -> list[dict[str, Any]]:
    buf.seek(0)
    return [json.loads(line.decode("utf-8")) for line in buf.read().splitlines() if line.strip()]


def _read_upstream_orders(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _make_config(
    tmp_path: Path,
    *,
    market: Market = Market.US,
    enforce_hours: bool = True,
    allow_downsize: bool = False,
    soft_notional_limit: Decimal | None = None,
    max_order_notional: Decimal | None = Decimal("20000"),
    blocked: tuple[str, ...] = (),
    daily_loss_limit_pct: Decimal | None = Decimal("0.03"),
) -> RiskConfig:
    if market is Market.US:
        markets = {
            Market.US: MarketConfig(
                timezone="America/New_York",
                session_open="09:30",
                session_close="16:00",
                holidays=("2026-07-03",),
                enforce_hours=enforce_hours,
                max_order_notional=max_order_notional,
            )
        }
        tz = "America/New_York"
    elif market is Market.IN:
        markets = {
            Market.IN: MarketConfig(
                timezone="Asia/Kolkata",
                session_open="09:15",
                session_close="15:30",
                holidays=("2026-01-26",),
                enforce_hours=enforce_hours,
                max_order_notional=max_order_notional,
            )
        }
        tz = "Asia/Kolkata"
    else:
        markets = {
            Market.CRYPTO: MarketConfig(
                timezone="UTC",
                session_open="00:00",
                session_close="23:59",
                weekdays=(0, 1, 2, 3, 4, 5, 6),
                enforce_hours=False,
                max_order_notional=max_order_notional,
            )
        }
        tz = "UTC"

    return RiskConfig(
        allowed_modes=(TradingMode.PAPER,),
        require_calendar_in=(TradingMode.PAPER,) if enforce_hours else (),
        require_durable_paths_in=(TradingMode.PAPER,),
        limits=Limits(
            max_position_weight=Decimal("0.20"),
            max_gross_exposure=Decimal("0.90"),
            max_order_pct_equity=Decimal("0.20"),
            max_orders_per_day=20,
            price_collar_pct=Decimal("0.05"),
            duplicate_window_seconds=300,
            allow_downsize=allow_downsize,
            soft_notional_limit=soft_notional_limit,
        ),
        restricted=RestrictedSymbols(blocked=blocked),
        markets=markets,
        portfolio=PortfolioControls(
            timezone=tz,
            daily_loss_limit_pct=daily_loss_limit_pct,
            allow_inferred_start_of_day=True,
        ),
        paths=PathsConfig(
            state_path=str(tmp_path / "risk_state.json"),
            audit_log_path=str(tmp_path / "audit.jsonl"),
            kill_switch_state_path=str(tmp_path / "kill_switch.json"),
            kill_switch_flag_path=str(tmp_path / "KILL"),
        ),
    )


def test_proxy_alpaca_e2e_passthrough_blocks_and_retry_suppression(tmp_path: Path) -> None:
    """Real subprocess MCP proxy intercepts Alpaca orders, relays reads, and stops fat-finger & retry storms."""
    orders_log = tmp_path / "upstream_orders.jsonl"
    # Tuesday 2026-06-16 10:30 EDT (14:30 UTC) — regular NYSE session
    clock = lambda: datetime(2026, 6, 16, 14, 30, 0, tzinfo=UTC)
    cfg = _make_config(tmp_path, market=Market.US, enforce_hours=True, allow_downsize=False)
    engine = DefaultRiskEngine(cfg, clock=clock)
    portfolio = ShadowPortfolio(currency="USD", cash=Decimal("100000"), equity=Decimal("100000"))
    proxy = MCPProxy(engine=engine, broker_profile="alpaca", portfolio=portfolio, clock=clock)

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        # Read-only quote tool passes straight through and passively teaches AAPL=$200
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "get_quote", "arguments": {"symbol": "AAPL"}},
        },
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_positions", "arguments": {}}},
        # Valid order: 50 AAPL ($10,000 <= $20,000 cap) -> ALLOWED & forwarded once
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "place_stock_order",
                "arguments": {"symbol": "AAPL", "side": "buy", "qty": 50, "type": "market", "client_order_id": "alp-1"},
            },
        },
        # Retry storm #1 (same client_order_id) -> BLOCKED (duplicate)
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "place_stock_order",
                "arguments": {"symbol": "AAPL", "side": "buy", "qty": 50, "type": "market", "client_order_id": "alp-1"},
            },
        },
        # Retry storm #2 (different/omitted client_order_id, identical order fingerprint!) -> BLOCKED (duplicate)
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "place_stock_order",
                "arguments": {"symbol": "AAPL", "side": "buy", "qty": 50, "type": "market"},
            },
        },
        # Fat-finger 10x hallucination: 2000 AAPL ($400,000) -> BLOCKED, never reaches upstream
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {
                "name": "place_stock_order",
                "arguments": {
                    "symbol": "AAPL",
                    "side": "buy",
                    "qty": 2000,
                    "type": "market",
                    "client_order_id": "fat-1",
                },
            },
        },
    ]

    out_buf = io.BytesIO()
    env = dict(os.environ)
    env["MOCK_ORDERS_LOG"] = str(orders_log)
    env["MOCK_BROKER_SECRET"] = "super-secret-broker-key-never-log"

    rc = proxy.run_subprocess(
        [sys.executable, "-u", "-c", MOCK_UPSTREAM_MCP_SCRIPT],
        client_in=_encode_requests(requests),
        client_out=out_buf,
        env=env,
    )
    assert rc == 0

    replies = {r["id"]: r for r in _decode_responses(out_buf)}
    assert replies[1]["result"]["serverInfo"]["name"] == "mock-broker-mcp"
    assert replies[3]["result"]["structuredContent"]["price"] == 200.0
    # Secret was inherited by upstream child process cleanly
    assert replies[3]["result"]["structuredContent"]["secret_seen"] is True
    assert replies[4]["result"]["structuredContent"]["positions"] == [{"symbol": "AAPL", "qty": 10}]

    # Order #5 allowed and executed upstream
    assert replies[5]["result"]["structuredContent"]["status"] == "accepted"

    # Retries #6 & #7 blocked deterministically
    for rid in (6, 7):
        assert replies[rid]["result"]["isError"] is True
        body = replies[rid]["result"]["structuredContent"]
        assert body["error"] == "BLOCKED_BY_TRADEGATE"
        assert "DUPLICATE_ORDER" in body["gate_codes"]
        assert body["audit_hash"]

    # Fat-finger #8 blocked deterministically
    assert replies[8]["result"]["isError"] is True
    fat_body = replies[8]["result"]["structuredContent"]
    assert fat_body["error"] == "BLOCKED_BY_TRADEGATE"
    assert "ORDER_NOTIONAL_CAP" in fat_body["gate_codes"]
    assert "POSITION_WEIGHT_CAP" in fat_body["gate_codes"]

    # Upstream broker received ONLY the single allowed order!
    upstream_orders = _read_upstream_orders(orders_log)
    assert len(upstream_orders) == 1
    assert upstream_orders[0]["arguments"]["client_order_id"] == "alp-1"

    # Audit log is cryptographically intact AND contains ZERO broker secret leakage
    audit_path = tmp_path / "audit.jsonl"
    ver = verify_audit_log(audit_path)
    assert ver.ok is True
    assert "super-secret-broker-key-never-log" not in audit_path.read_text(encoding="utf-8")
    assert "super-secret-broker-key-never-log" not in (tmp_path / "risk_state.json").read_text(encoding="utf-8")


def test_proxy_blocks_after_hours_and_drawdown_orders(tmp_path: Path) -> None:
    """After-hours orders and post-drawdown revenge buys never reach the upstream broker."""
    orders_log = tmp_path / "upstream_orders.jsonl"
    # 22:15 EDT (02:15 UTC next day) — outside NYSE 09:30-16:00
    after_hours = lambda: datetime(2026, 6, 17, 2, 15, 0, tzinfo=UTC)
    cfg = _make_config(tmp_path / "ah", market=Market.US, enforce_hours=True)
    engine = DefaultRiskEngine(cfg, clock=after_hours)
    proxy = MCPProxy(
        engine=engine,
        broker_profile="alpaca",
        portfolio=ShadowPortfolio(prices={"MSFT": Decimal("400")}),
        clock=after_hours,
    )
    out_buf = io.BytesIO()
    env = {**os.environ, "MOCK_ORDERS_LOG": str(orders_log)}
    proxy.run_subprocess(
        [sys.executable, "-u", "-c", MOCK_UPSTREAM_MCP_SCRIPT],
        client_in=_encode_requests(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "place_stock_order",
                        "arguments": {"symbol": "MSFT", "side": "buy", "qty": 10, "type": "market"},
                    },
                }
            ]
        ),
        client_out=out_buf,
        env=env,
    )
    replies = _decode_responses(out_buf)
    assert replies[0]["result"]["isError"] is True
    assert "MARKET_HOURS_CLOSED" in replies[0]["result"]["structuredContent"]["gate_codes"]
    assert _read_upstream_orders(orders_log) == []

    # Drawdown breach (-6% intraday vs 3% daily loss limit) blocks revenge buy
    in_hours = lambda: datetime(2026, 6, 16, 14, 30, 0, tzinfo=UTC)
    cfg_dd = _make_config(tmp_path / "dd", market=Market.US, enforce_hours=True, daily_loss_limit_pct=Decimal("0.03"))
    eng_dd = DefaultRiskEngine(cfg_dd, clock=in_hours)
    eng_dd.set_start_of_day_equity("proxy-account", Decimal("100000"), datetime(2026, 6, 16, 14, 30, tzinfo=UTC).date())
    proxy_dd = MCPProxy(
        engine=eng_dd,
        broker_profile="alpaca",
        portfolio=ShadowPortfolio(cash=Decimal("94000"), equity=Decimal("94000"), prices={"AAPL": Decimal("200")}),
        clock=in_hours,
    )
    forward, resp, _ = proxy_dd.evaluate_tool_call(
        req_id=99,
        tool_name="place_stock_order",
        arguments={"symbol": "AAPL", "side": "buy", "qty": 10, "type": "market"},
    )
    eng_dd.close()
    assert forward is False
    assert "DAILY_LOSS_LIMIT" in resp["result"]["structuredContent"]["gate_codes"]


def test_proxy_zerodha_and_hyperliquid_profiles_and_hitl_flow(tmp_path: Path) -> None:
    """Tests Zerodha Kite (INR/IST), Hyperliquid (fractional crypto), and HITL soft-cap escalation & approval."""
    # 1. Zerodha Kite profile during IST market hours (10:30 IST = 05:00 UTC)
    ist_open = lambda: datetime(2026, 6, 16, 5, 0, 0, tzinfo=UTC)
    z_cfg = _make_config(
        tmp_path / "zerodha",
        market=Market.IN,
        enforce_hours=True,
        max_order_notional=Decimal("250000"),
        soft_notional_limit=Decimal("50000"),
    )
    captured_webhooks: list[dict[str, Any]] = []

    class _FakeResp:
        status = 200

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    def _opener(req: Any, timeout: float = 3.0) -> _FakeResp:
        captured_webhooks.append(json.loads(req.data.decode("utf-8")))
        return _FakeResp()

    notifier = WebhookAlertNotifier("https://hooks.slack.com/services/T1/B1/KEY", opener=_opener)
    z_engine = DefaultRiskEngine(z_cfg, clock=ist_open)
    z_proxy = MCPProxy(
        engine=z_engine,
        broker_profile="zerodha",
        portfolio=ShadowPortfolio(
            currency="INR",
            cash=Decimal("1000000"),
            equity=Decimal("1000000"),
            prices={"RELIANCE": Decimal("2500")},
        ),
        clock=ist_open,
        alert_notifier=notifier,
    )
    # 30 RELIANCE @ INR 2,500 = INR 75,000 -> above INR 50,000 soft cap, below INR 200,000 hard cap -> HITL!
    fwd, resp, _ = z_proxy.evaluate_tool_call(
        req_id=10,
        tool_name="place_order",
        arguments={
            "tradingsymbol": "RELIANCE",
            "exchange": "NSE",
            "transaction_type": "BUY",
            "quantity": 30,
            "order_type": "LIMIT",
            "price": 2500,
            "tag": "z-ord-1",
        },
    )
    assert fwd is False
    sc = resp["result"]["structuredContent"]
    assert sc["error"] == "REQUIRE_HUMAN_APPROVAL"
    assert sc["requires_human_approval"] is True
    assert "REQUIRE_HUMAN_APPROVAL" in sc["gate_codes"]
    token = sc["approval_token"]
    assert token and token.startswith("hitl-")
    assert len(captured_webhooks) == 1
    assert "blocks" in captured_webhooks[0]  # Slack Block Kit formatted

    # Operator approves the HITL token -> resubmitting passes!
    approval = z_engine.approve_hitl(token, actor="risk-officer", reason="Verified NSE basket order")
    assert approval["approved"] is True
    fwd2, fwd_args, coid2 = z_proxy.evaluate_tool_call(
        req_id=11,
        tool_name="place_order",
        arguments={
            "tradingsymbol": "RELIANCE",
            "exchange": "NSE",
            "transaction_type": "BUY",
            "quantity": 30,
            "order_type": "LIMIT",
            "price": 2500,
            "tag": "z-ord-1",
        },
    )
    assert fwd2 is True
    assert coid2 == "z-ord-1"
    assert fwd_args["tradingsymbol"] == "RELIANCE"
    z_engine.close()

    # 2. Hyperliquid 24/7 fractional crypto profile
    hl_cfg = _make_config(
        tmp_path / "hl",
        market=Market.CRYPTO,
        enforce_hours=False,
        max_order_notional=Decimal("10000"),
        blocked=("MEME",),
    )
    hl_engine = DefaultRiskEngine(hl_cfg, clock=ist_open)
    hl_proxy = MCPProxy(
        engine=hl_engine,
        broker_profile="hyperliquid",
        portfolio=ShadowPortfolio(
            currency="USD",
            cash=Decimal("100000"),
            equity=Decimal("100000"),
            prices={"BTC": Decimal("65000"), "MEME": Decimal("1")},
        ),
        clock=ist_open,
    )
    # 0.1 BTC @ $65,000 = $6,500 <= $10,000 -> allowed
    ok_hl, _, _ = hl_proxy.evaluate_tool_call(
        req_id=20,
        tool_name="place_order",
        arguments={
            "coin": "BTC",
            "is_buy": True,
            "sz": "0.1",
            "limit_px": "65000",
            "order_type": {"limit": {"tif": "Gtc"}},
        },
    )
    assert ok_hl is True
    # 1.0 BTC @ $65,000 = $65,000 -> blocked
    bad_hl, bad_resp, _ = hl_proxy.evaluate_tool_call(
        req_id=21,
        tool_name="place_order",
        arguments={"coin": "BTC", "is_buy": True, "sz": "1.0", "limit_px": "65000"},
    )
    assert bad_hl is False
    assert "ORDER_NOTIONAL_CAP" in bad_resp["result"]["structuredContent"]["gate_codes"]
    # Restricted MEME coin -> blocked
    meme_hl, meme_resp, _ = hl_proxy.evaluate_tool_call(
        req_id=22,
        tool_name="market_open",
        arguments={"coin": "MEME", "is_buy": True, "sz": "100"},
    )
    assert meme_hl is False
    assert "RESTRICTED_SYMBOL" in meme_resp["result"]["structuredContent"]["gate_codes"]
    hl_engine.close()


def test_presets_init_and_verify_cli_and_hitl_payloads(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """All 4 curated YAML presets validate via load_config & doctor; `tradegate verify` catches 1-byte edits."""
    for preset_name in PRESET_NAMES:
        out_path = tmp_path / f"{preset_name}.yaml"
        rc = cli_main(["init", "--preset", preset_name, "--output", str(out_path)])
        assert rc == 0
        assert out_path.exists()
        cfg = load_config(out_path)
        assert cfg.version == 1
        assert cfg.limits.soft_notional_limit is not None

        # Doctor validates every preset YAML cleanly
        rc_doc = cli_main(["doctor", "--config", str(out_path), "--json"])
        assert rc_doc == 0
        capsys.readouterr()

    # Overwrite guard works
    target = tmp_path / "policy.yaml"
    write_preset_policy("alpaca-pdt-safe", target)
    with pytest.raises(FileExistsError):
        write_preset_policy("alpaca-pdt-safe", target)

    # `tradegate verify` validates intact log & catches 1-byte tampering
    eng = DefaultRiskEngine(load_config(target))
    audit_path = Path(eng.audit.path)  # type: ignore[arg-type]
    eng.close()

    assert cli_main(["verify", str(audit_path), "--json"]) == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["ok"] is True

    # Mutate 1 byte in audit log
    raw = audit_path.read_text(encoding="utf-8")
    audit_path.write_text(raw.replace("engine_started", "engine_startXd", 1), encoding="utf-8")
    assert cli_main(["verify", str(audit_path), "--json"]) == 1
    out_bad = json.loads(capsys.readouterr().out)
    assert out_bad["ok"] is False
    assert out_bad["problems"]

    # HITL payload formatting for Slack, Discord, Telegram, and generic JSON
    for url, key in (
        ("https://hooks.slack.com/services/A/B/C", "blocks"),
        ("https://discord.com/api/webhooks/1/2", "embeds"),
        ("https://api.telegram.org/bot123/sendMessage", "parse_mode"),
        ("https://example.com/hitl", "approval_token"),
    ):
        payload = format_hitl_payload(
            url,
            client_order_id="ord-hitl-1",
            symbol="AAPL",
            side="BUY",
            quantity=65,
            notional="$13,000.00",
            soft_limit="$10,000.00",
            approval_token="hitl-deadbeef1234",
            audit_hash="abc123def4567890",
            broker_profile="alpaca",
        )
        assert key in payload

    # Verify all 6 broker profiles resolve cleanly and gate-code extraction works
    for prof_name in ("alpaca", "zerodha", "ibkr", "hyperliquid", "coinbase", "generic"):
        prof = get_broker_profile(prof_name)
        assert prof.name == prof_name
    assert "PRICE_COLLAR" in extract_gate_codes(["price collar: limit 195 is 56% from ref"])
