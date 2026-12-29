"""Universal 1-line MCP stdio safety proxy ("the Cloudflare WAF for AI Trading Agents").

Spawns any upstream broker MCP server as a child process and intercepts JSON-RPC
``tools/call`` requests in-flight:

* Read-only / non-order tools (quotes, positions, watchlists, calendars) pass
  through unchanged to the upstream broker MCP server.
* Order-placing and order-modifying tools are normalized via pluggable
  :class:`BrokerProfile` adapters (Alpaca, Zerodha Kite, IBKR, Hyperliquid,
  Coinbase, Generic) into :class:`OrderIntent` and evaluated synchronously by
  :class:`DefaultRiskEngine` BEFORE forwarding to the upstream broker.
* Blocked or HITL-escalated orders NEVER reach the upstream broker; they return
  a deterministic ``BLOCKED_BY_TRADEGATE`` / ``REQUIRE_HUMAN_APPROVAL`` MCP tool
  error containing exact failed gate codes and the SHA-256 audit hash.
* Zero broker credentials are stored or logged by TradeGate — environment
  variables are inherited directly by the upstream subprocess.
"""

from __future__ import annotations

import copy
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import IO, Any

from tradegate.alerts import WebhookAlertNotifier
from tradegate.core.clock import utc_now
from tradegate.core.models import (
    AccountSnapshot,
    Instrument,
    Market,
    Order,
    OrderStatus,
    OrderType,
    Position,
    Side,
    TradingMode,
)
from tradegate.core.quantity import DEFAULT_QTY_STEP, Quantity, as_quantity, quantity_json
from tradegate.risk.config import Limits, PathsConfig, PortfolioControls, RiskConfig, load_config
from tradegate.risk.engine import DefaultRiskEngine

_SECRET_KEY_RE = re.compile(r"(secret|key|token|password|passwd|auth|bearer|cookie|private)", re.IGNORECASE)
_READ_ONLY_PREFIXES = (
    "get_",
    "list_",
    "fetch_",
    "read_",
    "quote_",
    "search_",
    "describe_",
    "check_",
    "view_",
    "show_",
    "lookup_",
    "stream_",
    "cancel_",
    "delete_",
    "close_all",
)
_GENERIC_ORDER_RE = re.compile(
    r"(^|_)(place|submit|create|execute|send|modify|replace|open|enter|bracket|cover|gtt|market|limit)_"
    r".*(order|trade|position|buy|sell|swap)|^(buy|sell|trade|swap|order)$",
    re.IGNORECASE,
)


def redact_sensitive(data: Any) -> Any:
    """Recursively strip any credential-like keys before writing to audit records."""
    if isinstance(data, Mapping):
        out: dict[str, Any] = {}
        for k, v in data.items():
            key_str = str(k)
            if _SECRET_KEY_RE.search(key_str) and key_str.lower() not in {"client_order_id", "approval_token"}:
                out[key_str] = "[REDACTED]"
            else:
                out[key_str] = redact_sensitive(v)
        return out
    if isinstance(data, list):
        return [redact_sensitive(item) for item in data]
    return data


def extract_gate_codes(reasons: Sequence[str], *, requires_human_approval: bool = False) -> list[str]:
    """Translate engine rejection strings into deterministic machine-readable gate codes."""
    codes: list[str] = []

    def _add(code: str) -> None:
        if code not in codes:
            codes.append(code)

    if requires_human_approval:
        _add("REQUIRE_HUMAN_APPROVAL")

    for raw in reasons:
        low = raw.lower()
        if "require_human_approval" in low:
            _add("REQUIRE_HUMAN_APPROVAL")
        elif "kill switch" in low:
            _add("KILL_SWITCH_ACTIVE")
        elif "duplicate:" in low:
            _add("DUPLICATE_ORDER")
        elif "order notional:" in low or "min notional:" in low:
            _add("ORDER_NOTIONAL_CAP")
        elif "position weight:" in low:
            _add("POSITION_WEIGHT_CAP")
        elif "gross exposure:" in low:
            _add("GROSS_EXPOSURE_CAP")
        elif "daily loss" in low:
            _add("DAILY_LOSS_LIMIT")
        elif "drawdown" in low:
            _add("DRAWDOWN_LIMIT")
        elif "market hours:" in low or "calendar:" in low or "closed" in low:
            _add("MARKET_HOURS_CLOSED")
        elif "price collar:" in low:
            _add("PRICE_COLLAR")
        elif "restricted:" in low:
            _add("RESTRICTED_SYMBOL")
        elif "order count:" in low:
            _add("DAILY_ORDER_COUNT")
        elif "turnover:" in low:
            _add("DAILY_TURNOVER_CAP")
        elif "cash:" in low:
            _add("CASH_INSUFFICIENT")
        elif "no shorting:" in low:
            _add("NO_SHORTING")
        elif "stale order:" in low or "account snapshot:" in low or "clock skew:" in low:
            _add("STALE_DATA")
        elif "valuation:" in low or "price:" in low:
            _add("UNPRICED_SYMBOL")
        elif "reconciliation" in low:
            _add("RECONCILIATION_REQUIRED")
        elif "malformed" in low or "order:" in low:
            _add("MALFORMED_ORDER_INTENT")
        elif "mode:" in low:
            _add("MODE_NOT_ALLOWED")
        elif "persistence:" in low:
            _add("DURABLE_PATHS_REQUIRED")
        else:
            _add("RISK_POLICY_REJECTED")

    return codes or ["RISK_POLICY_REJECTED"]


def _dec(value: Any, field_name: str) -> Decimal:
    if isinstance(value, bool) or value is None or str(value).strip() == "":
        raise ValueError(f"missing numeric field {field_name!r}")
    try:
        parsed = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise ValueError(f"invalid numeric value for {field_name!r}: {value!r}") from exc
    if not parsed.is_finite():
        raise ValueError(f"non-finite numeric value for {field_name!r}")
    return parsed


def _first_present(args: Mapping[str, Any], keys: Sequence[str]) -> tuple[str | None, Any]:
    for k in keys:
        if k in args and args[k] is not None and str(args[k]).strip() != "":
            return k, args[k]
    return None, None


def _parse_side(args: Mapping[str, Any], tool_name: str) -> Side:
    if "is_buy" in args and isinstance(args["is_buy"], bool):
        return Side.BUY if args["is_buy"] else Side.SELL
    _, raw = _first_present(args, ("side", "transaction_type", "action", "direction"))
    if raw is not None:
        token = str(raw).strip().upper()
        if token in {"BUY", "B", "LONG", "BID"}:
            return Side.BUY
        if token in {"SELL", "S", "SHORT", "ASK"}:
            return Side.SELL
        raise ValueError(f"unrecognized side {raw!r}")
    low = tool_name.lower()
    if "buy" in low:
        return Side.BUY
    if "sell" in low:
        return Side.SELL
    raise ValueError("missing order side (expected side / transaction_type / action / is_buy)")


def _parse_order_type_and_limit(args: Mapping[str, Any]) -> tuple[OrderType, Decimal | None, Decimal | None]:
    _, raw_type = _first_present(args, ("order_type", "type", "orderType"))
    if isinstance(raw_type, Mapping):
        if "limit" in raw_type:
            order_kind = "LIMIT"
        elif "market" in raw_type:
            order_kind = "MARKET"
        else:
            has_px = _first_present(args, ("limit_price", "limit_px", "price", "lmtPrice"))[1]
            order_kind = "LIMIT" if has_px else "MARKET"
    elif raw_type is not None:
        order_kind = str(raw_type).strip().upper()
    else:
        order_kind = ""

    _, raw_limit = _first_present(args, ("limit_price", "limit_px", "lmtPrice", "price", "stop_price", "trigger_price"))
    _, raw_ref = _first_present(args, ("reference_price", "ref_price", "mark_price", "current_price", "last_price"))

    limit_dec = _dec(raw_limit, "limit_price") if raw_limit is not None else None
    ref_dec = _dec(raw_ref, "reference_price") if raw_ref is not None else None

    if order_kind in {"LIMIT", "LMT", "STOP_LIMIT", "STP_LMT", "SL", "GTC", "ALO", "IOC"}:
        if limit_dec is None or limit_dec <= 0:
            raise ValueError(f"{order_kind} order requires a positive limit/price value")
        return OrderType.LIMIT, limit_dec, ref_dec
    if order_kind in {"MOO", "OPG"}:
        return OrderType.MOO, None, ref_dec
    if order_kind in {"MARKET", "MKT", "SL-M", "TRAILING_STOP", "STOP", "STP"}:
        # Preserve any provided price as a reference price estimate for sizing, not as a limit price
        return OrderType.MARKET, None, ref_dec or limit_dec
    if limit_dec is not None and limit_dec > 0:
        return OrderType.LIMIT, limit_dec, ref_dec
    return OrderType.MARKET, None, ref_dec


@dataclass(frozen=True)
class OrderIntent:
    """Broker-agnostic normalized order intent extracted from an MCP ``tools/call``."""

    tool_name: str
    broker_profile: str
    symbol: str
    side: Side
    quantity: Quantity
    order_type: OrderType
    limit_price: Decimal | None = None
    reference_price: Decimal | None = None
    client_order_id: str | None = None
    market: Market = Market.US
    exchange: str = "NASDAQ"
    currency: str = "USD"
    fractionable: bool = False
    qty_step: Decimal = DEFAULT_QTY_STEP
    qty_field: str | None = None
    tag: str | None = None


@dataclass(frozen=True)
class BrokerProfile:
    """Pluggable adapter mapping a broker MCP server's tool schemas to :class:`OrderIntent`."""

    name: str
    display_name: str
    default_market: Market
    default_exchange: str
    default_currency: str
    order_tools: frozenset[str] = field(default_factory=frozenset)
    fractionable: bool = False
    qty_step: Decimal = DEFAULT_QTY_STEP
    symbol_keys: tuple[str, ...] = ("symbol", "ticker", "tradingsymbol", "coin", "product_id", "asset", "instrument")
    qty_keys: tuple[str, ...] = ("qty", "quantity", "sz", "size", "base_size", "totalQuantity", "shares", "amount")
    notional_keys: tuple[str, ...] = ("notional", "quote_size", "cash_amount", "dollar_amount")
    coid_keys: tuple[str, ...] = ("client_order_id", "cloid", "cOID", "clientOrderId", "order_id", "tag")
    generic_match: bool = False

    def is_order_tool(self, tool_name: str) -> bool:
        cleaned = tool_name.strip().lower()
        if not cleaned:
            return False
        if cleaned in self.order_tools:
            return True
        if any(cleaned.startswith(prefix) for prefix in _READ_ONLY_PREFIXES):
            return False
        if self.generic_match:
            return bool(_GENERIC_ORDER_RE.search(cleaned))
        return False

    def parse_order_intent(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        known_prices: Mapping[str, Decimal] | None = None,
    ) -> OrderIntent:
        if not isinstance(arguments, Mapping):
            raise ValueError("tool arguments must be a JSON object")

        _, raw_sym = _first_present(arguments, self.symbol_keys)
        if raw_sym is None:
            raise ValueError(f"missing symbol field (checked {', '.join(self.symbol_keys)})")
        symbol = str(raw_sym).strip().upper()
        if not symbol:
            raise ValueError("symbol must be non-empty")

        side = _parse_side(arguments, tool_name)
        order_type, limit_price, ref_price = _parse_order_type_and_limit(arguments)

        if ref_price is None and known_prices:
            ref_price = known_prices.get(f"{self.default_market.value}:{symbol}", known_prices.get(symbol))

        qty_field, raw_qty = _first_present(arguments, self.qty_keys)
        qty_val: Quantity
        if raw_qty is not None:
            dec_qty = _dec(raw_qty, qty_field or "quantity")
            if dec_qty <= 0:
                raise ValueError(f"quantity must be positive, got {dec_qty}")
            if self.fractionable or dec_qty != dec_qty.to_integral_value():
                qty_val = as_quantity(dec_qty)
            else:
                qty_val = int(dec_qty)
        else:
            notional_field, raw_notional = _first_present(arguments, self.notional_keys)
            if raw_notional is None:
                raise ValueError("missing order quantity or notional")
            notional_dec = _dec(raw_notional, notional_field or "notional")
            if notional_dec <= 0:
                raise ValueError(f"notional must be positive, got {notional_dec}")
            est_price = limit_price or ref_price
            if est_price is None or est_price <= 0:
                raise ValueError(f"cannot size notional-only order for {symbol} without a reference/limit price")
            raw_computed = notional_dec / est_price
            if self.fractionable:
                steps = (raw_computed / self.qty_step).to_integral_value()
                qty_val = as_quantity(max(Decimal("1"), steps) * self.qty_step)
            else:
                qty_val = max(1, int(raw_computed))
            qty_field = notional_field

        _, raw_coid = _first_present(arguments, self.coid_keys)
        client_order_id = str(raw_coid).strip() if raw_coid is not None else None
        if client_order_id == "":
            client_order_id = None

        _, raw_exchange = _first_present(arguments, ("exchange", "venue"))
        exchange = str(raw_exchange).strip().upper() if raw_exchange is not None else self.default_exchange

        _, raw_currency = _first_present(arguments, ("currency", "quote_currency"))
        currency = str(raw_currency).strip().upper() if raw_currency is not None else self.default_currency

        _, raw_tag = _first_present(arguments, ("hitl_tag", "tradegate_tag", "approval_token"))
        tag: str | None = None
        if raw_tag is not None:
            tok = str(raw_tag).strip()
            tag = tok if tok.startswith("hitl_approved:") else f"hitl_approved:{tok}"

        is_frac = self.fractionable or isinstance(qty_val, Decimal)
        return OrderIntent(
            tool_name=tool_name,
            broker_profile=self.name,
            symbol=symbol,
            side=side,
            quantity=qty_val,
            order_type=order_type,
            limit_price=limit_price,
            reference_price=ref_price or limit_price,
            client_order_id=client_order_id,
            market=self.default_market,
            exchange=exchange,
            currency=currency,
            fractionable=is_frac,
            qty_step=self.qty_step,
            qty_field=qty_field,
            tag=tag,
        )

    def apply_downsized_quantity(
        self,
        arguments: Mapping[str, Any],
        intent: OrderIntent,
        new_quantity: Quantity,
    ) -> dict[str, Any]:
        updated = copy.deepcopy(dict(arguments))
        field_name = intent.qty_field
        if field_name and field_name in self.notional_keys and intent.reference_price:
            new_notional = (Decimal(str(new_quantity)) * intent.reference_price).quantize(Decimal("0.01"))
            updated[field_name] = str(new_notional) if isinstance(updated.get(field_name), str) else float(new_notional)
        elif field_name:
            orig = updated.get(field_name)
            if isinstance(orig, str):
                updated[field_name] = str(new_quantity)
            elif isinstance(new_quantity, int):
                updated[field_name] = new_quantity
            else:
                updated[field_name] = float(new_quantity)
        return updated


BROKER_PROFILES: dict[str, BrokerProfile] = {
    "alpaca": BrokerProfile(
        name="alpaca",
        display_name="Alpaca MCP",
        default_market=Market.US,
        default_exchange="NASDAQ",
        default_currency="USD",
        fractionable=False,
        order_tools=frozenset(
            {
                "place_stock_order",
                "place_order",
                "submit_order",
                "create_order",
                "replace_order",
                "modify_order",
                "place_crypto_order",
                "place_option_order",
                "place_multi_leg_order",
            }
        ),
    ),
    "zerodha": BrokerProfile(
        name="zerodha",
        display_name="Zerodha Kite / Dhan MCP",
        default_market=Market.IN,
        default_exchange="NSE",
        default_currency="INR",
        fractionable=False,
        symbol_keys=("tradingsymbol", "symbol", "security_id", "ticker"),
        qty_keys=("quantity", "qty", "disclosed_quantity"),
        coid_keys=("client_order_id", "tag", "correlation_id", "order_id"),
        order_tools=frozenset(
            {
                "place_order",
                "modify_order",
                "place_gtt_order",
                "place_bracket_order",
                "place_cover_order",
                "kite_place_order",
                "dhan_place_order",
            }
        ),
    ),
    "ibkr": BrokerProfile(
        name="ibkr",
        display_name="Interactive Brokers MCP",
        default_market=Market.US,
        default_exchange="SMART",
        default_currency="USD",
        fractionable=False,
        symbol_keys=("symbol", "ticker", "conid", "localSymbol"),
        qty_keys=("quantity", "totalQuantity", "qty"),
        coid_keys=("cOID", "client_order_id", "orderRef"),
        order_tools=frozenset(
            {
                "place_order",
                "submit_order",
                "modify_order",
                "replace_order",
                "create_order",
                "ibkr_place_order",
                "tws_place_order",
            }
        ),
    ),
    "hyperliquid": BrokerProfile(
        name="hyperliquid",
        display_name="Hyperliquid MCP",
        default_market=Market.CRYPTO,
        default_exchange="HYPERLIQUID",
        default_currency="USD",
        fractionable=True,
        qty_step=Decimal("0.0001"),
        symbol_keys=("coin", "symbol", "asset", "ticker"),
        qty_keys=("sz", "size", "qty", "quantity"),
        coid_keys=("cloid", "client_order_id"),
        order_tools=frozenset(
            {
                "place_order",
                "hyperliquid_place_order",
                "market_open",
                "limit_order",
                "modify_order",
                "open_position",
                "submit_order",
                "bulk_orders",
            }
        ),
    ),
    "coinbase": BrokerProfile(
        name="coinbase",
        display_name="Coinbase AgentKit MCP",
        default_market=Market.CRYPTO,
        default_exchange="COINBASE",
        default_currency="USD",
        fractionable=True,
        qty_step=Decimal("0.0001"),
        symbol_keys=("product_id", "symbol", "asset_id", "ticker"),
        qty_keys=("base_size", "size", "amount", "quantity", "qty"),
        notional_keys=("quote_size", "notional", "amount_usd"),
        coid_keys=("client_order_id", "clientOrderId"),
        order_tools=frozenset(
            {
                "create_order",
                "place_order",
                "market_order_buy",
                "market_order_sell",
                "limit_order_gtc",
                "trade",
                "swap",
                "buy",
                "sell",
            }
        ),
    ),
    "generic": BrokerProfile(
        name="generic",
        display_name="Generic Broker MCP",
        default_market=Market.US,
        default_exchange="SMART",
        default_currency="USD",
        fractionable=True,
        qty_step=Decimal("0.0001"),
        generic_match=True,
    ),
}

BROKER_PROFILE_NAMES: tuple[str, ...] = tuple(BROKER_PROFILES.keys())


def get_broker_profile(name: str) -> BrokerProfile:
    """Resolve a built-in broker profile by name."""
    key = name.strip().lower()
    profile = BROKER_PROFILES.get(key)
    if profile is None:
        valid = ", ".join(BROKER_PROFILE_NAMES)
        raise ValueError(f"unknown broker profile {name!r}; expected one of: {valid}")
    return profile


@dataclass
class ShadowPortfolio:
    """Lightweight shadow account snapshot backing synchronous pre-trade evaluation."""

    account_id: str = "proxy-account"
    mode: TradingMode = TradingMode.PAPER
    currency: str = "USD"
    cash: Decimal = Decimal("100000")
    equity: Decimal = Decimal("100000")
    positions: dict[str, Position] = field(default_factory=dict)
    prices: dict[str, Decimal] = field(default_factory=dict)

    def snapshot(self, now: datetime) -> AccountSnapshot:
        return AccountSnapshot(
            account_id=self.account_id,
            mode=self.mode,
            currency=self.currency,
            cash=self.cash,
            positions=tuple(self.positions.values()),
            equity=self.equity,
            as_of=now,
        )


def build_proxy_engine(
    *,
    policy_path: str | Path | None = None,
    state_dir: str | Path | None = None,
    clock: Callable[[], datetime] = utc_now,
) -> DefaultRiskEngine:
    """Load a :class:`RiskConfig` from ``policy_path`` (or safe defaults) and construct a :class:`DefaultRiskEngine`."""
    if policy_path is not None:
        config = load_config(policy_path)
    else:
        resolved_dir = Path(state_dir or (Path.cwd() / "var" / "tradegate-proxy")).resolve()
        resolved_dir.mkdir(parents=True, exist_ok=True)
        config = RiskConfig(
            allowed_modes=(TradingMode.PAPER, TradingMode.SANDBOX),
            require_calendar_in=(),
            limits=Limits(allow_downsize=True),
            portfolio=PortfolioControls(allow_inferred_start_of_day=True),
            paths=PathsConfig(
                state_path=str(resolved_dir / "risk_state.json"),
                audit_log_path=str(resolved_dir / "audit.jsonl"),
                kill_switch_state_path=str(resolved_dir / "kill_switch.json"),
                kill_switch_flag_path=str(resolved_dir / "KILL"),
            ),
        )
    return DefaultRiskEngine(config, clock=clock)


def _write_jsonrpc(stream: IO[bytes], message: Mapping[str, Any]) -> None:
    line = (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")
    stream.write(line)
    stream.flush()


def _read_jsonrpc(stream: IO[bytes]) -> dict[str, Any] | None:
    while True:
        raw = stream.readline()
        if not raw:
            return None
        stripped = raw.strip()
        if not stripped:
            continue
        # Support Content-Length framed LSP/MCP clients transparently if encountered
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(length)
            if not body:
                return None
            parsed = json.loads(body.decode("utf-8"))
        else:
            parsed = json.loads(stripped.decode("utf-8"))
        if isinstance(parsed, dict):
            return parsed


class MCPProxy:
    """Synchronous JSON-RPC MCP safety proxy sitting in front of any upstream broker MCP server."""

    def __init__(
        self,
        *,
        engine: DefaultRiskEngine,
        broker_profile: str | BrokerProfile = "generic",
        portfolio: ShadowPortfolio | None = None,
        clock: Callable[[], datetime] = utc_now,
        alert_notifier: WebhookAlertNotifier | None = None,
    ) -> None:
        self.engine = engine
        self.profile = (
            broker_profile if isinstance(broker_profile, BrokerProfile) else get_broker_profile(broker_profile)
        )
        self._clock = clock
        self._alerts = alert_notifier or WebhookAlertNotifier.from_env()
        self.portfolio = portfolio or ShadowPortfolio(
            currency=self.profile.default_currency,
            mode=self.engine.config.allowed_modes[0],
        )
        self._seq = 0
        self._lock = threading.RLock()
        self.stats: dict[str, int] = {
            "requests_total": 0,
            "passthrough_calls": 0,
            "order_calls_allowed": 0,
            "order_calls_blocked": 0,
            "order_calls_downsized": 0,
            "order_calls_hitl": 0,
        }

    def _next_coid(self) -> str:
        self._seq += 1
        return f"tg-{self.profile.name}-{self._seq:06d}"

    def _blocked_tool_response(
        self,
        *,
        req_id: Any,
        tool_name: str,
        code: str,
        reasons: Sequence[str],
        gate_codes: Sequence[str],
        audit_hash: str | None,
        requires_human_approval: bool = False,
        approval_token: str | None = None,
        latency_ms: float = 0.0,
        retry: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = {
            "error": code,
            "blocked": True,
            "requires_human_approval": requires_human_approval,
            "approval_token": approval_token,
            "broker_profile": self.profile.name,
            "tool": tool_name,
            "gate_codes": list(gate_codes),
            "reasons": list(reasons),
            "audit_hash": audit_hash,
            "latency_ms": round(latency_ms, 3),
            **(retry or {}),
        }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "isError": True,
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(payload, separators=(",", ":")),
                    }
                ],
                "structuredContent": payload,
            },
        }

    def _harvest_passive_context(self, tool_name: str, response: Mapping[str, Any]) -> None:
        """Best-effort passive observation of quote/account reads without mutating upstream replies."""
        result = response.get("result")
        if not isinstance(result, Mapping) or result.get("isError"):
            return
        structured = result.get("structuredContent")
        parsed: dict[str, Any] | None = dict(structured) if isinstance(structured, Mapping) else None
        if parsed is None:
            content = result.get("content")
            if isinstance(content, list) and content and isinstance(content[0], Mapping):
                text = content[0].get("text")
                if isinstance(text, str) and text.strip().startswith("{"):
                    try:
                        obj = json.loads(text)
                        if isinstance(obj, dict):
                            parsed = obj
                    except ValueError:
                        return
        if not parsed:
            return
        sym = parsed.get("symbol") or parsed.get("tradingsymbol") or parsed.get("coin") or parsed.get("product_id")
        px = parsed.get("price") or parsed.get("last_price") or parsed.get("mark_price") or parsed.get("ask")
        if sym and px is not None:
            try:
                dec_px = _dec(px, "price")
                if dec_px > 0:
                    s_up = str(sym).strip().upper()
                    self.portfolio.prices[s_up] = dec_px
                    self.portfolio.prices[f"{self.profile.default_market.value}:{s_up}"] = dec_px
            except ValueError:
                pass
        if "equity" in parsed and "cash" in parsed:
            try:
                eq = _dec(parsed["equity"], "equity")
                cash = _dec(parsed["cash"], "cash")
                if eq > 0:
                    self.portfolio.equity = eq
                    self.portfolio.cash = cash
            except ValueError:
                pass

    def evaluate_tool_call(
        self,
        *,
        req_id: Any,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> tuple[bool, dict[str, Any], str | None]:
        """Evaluate an MCP ``tools/call``.

        Returns ``(forward_to_upstream, message_or_error_response, client_order_id_or_none)``.
        When ``forward_to_upstream`` is True, the second element is the (possibly downsized)
        tool arguments dict to forward upstream. When False, it is the complete JSON-RPC
        error response to send directly back to the MCP client.
        """
        t0 = time.perf_counter()
        with self._lock:
            self.stats["requests_total"] += 1
            if not self.profile.is_order_tool(tool_name):
                self.stats["passthrough_calls"] += 1
                return True, dict(arguments), None

            try:
                intent = self.profile.parse_order_intent(
                    tool_name,
                    arguments,
                    known_prices=self.portfolio.prices,
                )
            except ValueError as exc:
                self.stats["order_calls_blocked"] += 1
                rec = self.engine.audit.append(
                    "proxy_malformed_order",
                    {
                        "broker_profile": self.profile.name,
                        "tool": tool_name,
                        "error": str(exc),
                        "arguments": redact_sensitive(dict(arguments)),
                    },
                )
                return (
                    False,
                    self._blocked_tool_response(
                        req_id=req_id,
                        tool_name=tool_name,
                        code="BLOCKED_BY_TRADEGATE",
                        reasons=[f"malformed order intent: {exc}"],
                        gate_codes=["MALFORMED_ORDER_INTENT"],
                        audit_hash=str(rec["hash"]),
                        latency_ms=(time.perf_counter() - t0) * 1000,
                    ),
                    None,
                )

            now = self._clock()
            coid = intent.client_order_id or self._next_coid()
            instrument = Instrument(
                symbol=intent.symbol,
                market=intent.market,
                exchange=intent.exchange,
                currency=intent.currency,
                fractionable=intent.fractionable,
                qty_step=intent.qty_step,
            )
            order = Order(
                client_order_id=coid,
                strategy_id=f"mcp:{self.profile.name}",
                instrument=instrument,
                side=intent.side,
                quantity=intent.quantity,
                order_type=intent.order_type,
                limit_price=intent.limit_price,
                created_at=now,
                mode=self.portfolio.mode,
                tag=intent.tag,
            )
            prices = dict(self.portfolio.prices)
            if intent.reference_price is not None and intent.reference_price > 0:
                prices[intent.symbol] = intent.reference_price
                prices[f"{intent.market.value}:{intent.symbol}"] = intent.reference_price

            account = self.portfolio.snapshot(now)
            decision = self.engine.check(order, account, prices)
            latency_ms = (time.perf_counter() - t0) * 1000

            if not decision.approved:
                gate_codes = extract_gate_codes(
                    decision.reasons,
                    requires_human_approval=decision.requires_human_approval,
                )
                if decision.requires_human_approval:
                    self.stats["order_calls_hitl"] += 1
                    self._dispatch_hitl_alert(intent, coid, decision)
                    code = "REQUIRE_HUMAN_APPROVAL"
                else:
                    self.stats["order_calls_blocked"] += 1
                    if self._alerts is not None:
                        self._alerts.notify_blocked_order(
                            client_order_id=coid,
                            symbol=intent.symbol,
                            side=intent.side.value,
                            quantity=quantity_json(intent.quantity),
                            reasons=list(decision.reasons),
                            audit_hash=decision.audit_hash,
                        )
                    code = "BLOCKED_BY_TRADEGATE"
                return (
                    False,
                    self._blocked_tool_response(
                        req_id=req_id,
                        tool_name=tool_name,
                        code=code,
                        reasons=decision.reasons,
                        gate_codes=gate_codes,
                        audit_hash=decision.audit_hash,
                        requires_human_approval=decision.requires_human_approval,
                        approval_token=decision.approval_token,
                        latency_ms=latency_ms,
                        retry=self.engine.retry_assessment(account.account_id, order, decision.reasons),
                    ),
                    None,
                )

            self.stats["order_calls_allowed"] += 1
            forward_args = dict(arguments)
            if decision.adjusted_quantity is not None:
                self.stats["order_calls_downsized"] += 1
                forward_args = self.profile.apply_downsized_quantity(arguments, intent, decision.adjusted_quantity)
            return True, forward_args, coid

    def _dispatch_hitl_alert(self, intent: OrderIntent, coid: str, decision: Any) -> None:
        notifier = self._alerts
        hitl_url = self.engine.config.limits.hitl_webhook_url
        if hitl_url and (notifier is None or notifier.webhook_url != hitl_url):
            notifier = WebhookAlertNotifier(hitl_url)
        if notifier is None or decision.human_review is None:
            return
        eff_qty = decision.adjusted_quantity if decision.adjusted_quantity is not None else intent.quantity
        notifier.notify_hitl_approval(
            client_order_id=coid,
            symbol=intent.symbol,
            side=intent.side.value,
            quantity=quantity_json(eff_qty),
            review=decision.human_review,
            approval_token=decision.approval_token or "",
            audit_hash=decision.audit_hash,
            broker_profile=self.profile.name,
        )

    def _read_until_response(
        self,
        upstream_out: IO[bytes],
        client_out: IO[bytes],
        expected_id: Any,
    ) -> dict[str, Any] | None:
        """Relay any upstream notifications until the matching JSON-RPC response arrives."""
        while True:
            msg = _read_jsonrpc(upstream_out)
            if msg is None:
                return None
            if "id" in msg and msg["id"] == expected_id:
                return msg
            _write_jsonrpc(client_out, msg)

    def serve_streams(
        self,
        *,
        client_in: IO[bytes],
        client_out: IO[bytes],
        upstream_in: IO[bytes],
        upstream_out: IO[bytes],
    ) -> None:
        """Run the synchronous MCP proxy loop over arbitrary binary streams."""
        while True:
            msg = _read_jsonrpc(client_in)
            if msg is None:
                break

            method = msg.get("method")
            req_id = msg.get("id")
            is_notification = "id" not in msg or req_id is None

            if method == "tools/call":
                params = msg.get("params") or {}
                tool_name = str(params.get("name", ""))
                arguments = params.get("arguments") or {}
                forward, payload_or_err, coid = self.evaluate_tool_call(
                    req_id=req_id,
                    tool_name=tool_name,
                    arguments=arguments,
                )
                if not forward:
                    if not is_notification:
                        _write_jsonrpc(client_out, payload_or_err)
                    continue

                fwd_msg = dict(msg)
                fwd_params = dict(params)
                fwd_params["arguments"] = payload_or_err
                fwd_msg["params"] = fwd_params
                _write_jsonrpc(upstream_in, fwd_msg)

                if is_notification:
                    continue
                reply = self._read_until_response(upstream_out, client_out, req_id)
                if reply is None:
                    break
                if coid is None:
                    self._harvest_passive_context(tool_name, reply)
                else:
                    res_obj = reply.get("result")
                    if "error" in reply or (isinstance(res_obj, Mapping) and res_obj.get("isError")):
                        # An upstream tool error is not proof the broker never accepted the order.
                        self.engine.on_order_closed(coid, OrderStatus.REJECTED, outcome_confirmed=False)
                _write_jsonrpc(client_out, reply)
                continue

            # Non-tool JSON-RPC methods (initialize, tools/list, resources/*, prompts/*) pass through untouched
            _write_jsonrpc(upstream_in, msg)
            if not is_notification:
                reply = self._read_until_response(upstream_out, client_out, req_id)
                if reply is None:
                    break
                _write_jsonrpc(client_out, reply)

    def run_subprocess(
        self,
        upstream_cmd: Sequence[str],
        *,
        client_in: IO[bytes] | None = None,
        client_out: IO[bytes] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> int:
        """Spawn ``upstream_cmd`` with inherited env (zero secret storage) and proxy stdio."""
        if not upstream_cmd:
            raise ValueError("upstream MCP command is required (e.g. `-- uvx alpaca-mcp-server`)")
        cin = client_in if client_in is not None else sys.stdin.buffer
        cout = client_out if client_out is not None else sys.stdout.buffer
        child_env = dict(os.environ) if env is None else dict(env)

        proc = subprocess.Popen(  # noqa: S603 - explicit user-provided upstream MCP command
            list(upstream_cmd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            env=child_env,
        )
        assert proc.stdin is not None and proc.stdout is not None  # noqa: S101
        try:
            self.serve_streams(
                client_in=cin,
                client_out=cout,
                upstream_in=proc.stdin,
                upstream_out=proc.stdout,
            )
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            self.engine.close()
        return int(proc.returncode or 0)


def run_proxy_cli(
    *,
    policy_path: str | Path | None,
    broker_profile: str,
    upstream_cmd: Sequence[str],
    state_dir: str | Path | None = None,
    initial_cash: Decimal | None = None,
    prices: Mapping[str, Decimal] | None = None,
) -> int:
    """Entry point invoked by ``tradegate proxy``."""
    profile = get_broker_profile(broker_profile)
    engine = build_proxy_engine(policy_path=policy_path, state_dir=state_dir)
    cash = initial_cash if initial_cash is not None else Decimal("100000")
    portfolio = ShadowPortfolio(
        currency=profile.default_currency,
        mode=engine.config.allowed_modes[0],
        cash=cash,
        equity=cash,
        prices=dict(prices or {}),
    )
    proxy = MCPProxy(engine=engine, broker_profile=profile, portfolio=portfolio)
    return proxy.run_subprocess(upstream_cmd)


__all__ = [
    "BROKER_PROFILES",
    "BROKER_PROFILE_NAMES",
    "BrokerProfile",
    "MCPProxy",
    "OrderIntent",
    "ShadowPortfolio",
    "build_proxy_engine",
    "extract_gate_codes",
    "get_broker_profile",
    "redact_sensitive",
    "run_proxy_cli",
]

# Keep io imported cleanly for type-checking / callers
_ = io
