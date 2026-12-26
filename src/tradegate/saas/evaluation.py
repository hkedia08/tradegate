"""Deterministic, paper-only policy and budget evaluation for team workspace proposals.

This evaluator never sees holdings, cash or credentials and never sends orders. It applies the same
agent-role semantics as :class:`tradegate.risk.config.AgentRoleConfig` (allowed sides, allowed and
blocked symbols, per-order notional cap and a notional budget) plus workspace-wide guards. It is an
additional governance record and does not replace or relax the risk engine's pre-trade checks.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from tradegate.core.models import Side
from tradegate.risk.config import AgentRoleConfig

MARKET = "US"
SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9._-]{0,11}$")
PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
MAX_NOTIONAL = Decimal("1000000000000")
MAX_QUANTITY = Decimal("1000000000")
MAX_PRICE = Decimal("10000000")
MAX_SYMBOLS = 50


def parse_symbol(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError("symbol must be text")
    if not raw.strip().isascii():
        raise ValueError("symbol must contain ASCII characters only")
    value = raw.strip().upper()
    if value.startswith(f"{MARKET}:"):
        value = value.removeprefix(f"{MARKET}:")
    if not SYMBOL_RE.fullmatch(value):
        raise ValueError(f"invalid symbol: {raw!r}")
    return value


def parse_symbols(raw: Any, *, field: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        items: Iterable[Any] = [part for part in raw.split(",") if part.strip()]
    elif isinstance(raw, (list, tuple)):
        items = raw
    else:
        raise ValueError(f"{field} must be a list of symbols")
    out: list[str] = []
    for item in items:
        sym = parse_symbol(item)
        if sym not in out:
            out.append(sym)
    if len(out) > MAX_SYMBOLS:
        raise ValueError(f"{field} accepts at most {MAX_SYMBOLS} symbols")
    return tuple(out)


def parse_decimal(raw: Any, *, field: str, places: int, maximum: Decimal, allow_none: bool = False) -> Decimal | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if allow_none:
            return None
        raise ValueError(f"{field} is required")
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        raise ValueError(f"{field} must be a decimal string or integer")
    text = str(raw).strip()
    if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)", text):
        raise ValueError(f"{field} must be a plain decimal number")
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"{field} must be a number") from exc
    if not value.is_finite() or value <= 0:
        raise ValueError(f"{field} must be greater than zero")
    if value > maximum:
        raise ValueError(f"{field} is too large")
    if value != value.quantize(Decimal(1).scaleb(-places)):
        raise ValueError(f"{field} allows at most {places} decimal places")
    return value.quantize(Decimal(1)) if value == value.to_integral_value() else value.normalize()


def parse_sides(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        raise ValueError("allowed_sides must be a list")
    sides: list[str] = []
    for item in raw:
        side = str(item).strip().upper()
        if side not in {"BUY", "SELL"}:
            raise ValueError("allowed_sides entries must be BUY or SELL")
        if side not in sides:
            sides.append(side)
    return tuple(sides)


def fmt(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return f"{value:f}"


@dataclass(frozen=True, slots=True)
class ProfilePolicy:
    name: str
    allowed_sides: tuple[str, ...]
    allowed_symbols: tuple[str, ...] | None
    blocked_symbols: tuple[str, ...]
    max_order_notional: Decimal | None
    budget_notional: Decimal

    def __post_init__(self) -> None:
        if not PROFILE_NAME_RE.match(self.name):
            raise ValueError("agent profile name must be 1-64 letters, digits, dots, underscores or hyphens")
        # Reuse the risk engine's agent-role schema so hosted profiles cannot express looser semantics.
        self.as_role()

    def as_role(self) -> AgentRoleConfig:
        return AgentRoleConfig(
            allowed_sides=tuple(Side(s) for s in self.allowed_sides),
            max_session_notional=self.budget_notional,
            max_order_notional=self.max_order_notional,
            allowed_symbols=None if self.allowed_symbols is None else tuple(self.allowed_symbols),
            blocked_symbols=self.blocked_symbols,
        )


@dataclass(frozen=True, slots=True)
class WorkspacePolicy:
    currency: str
    blocked_symbols: tuple[str, ...]
    max_order_notional: Decimal | None


def policy_fingerprint(workspace: WorkspacePolicy, profile: ProfilePolicy) -> str:
    payload = {
        "currency": workspace.currency,
        "workspace_blocked": sorted(workspace.blocked_symbols),
        "workspace_max_order": fmt(workspace.max_order_notional),
        "profile": profile.name,
        "allowed_sides": sorted(profile.allowed_sides),
        "allowed_symbols": None if profile.allowed_symbols is None else sorted(profile.allowed_symbols),
        "blocked_symbols": sorted(profile.blocked_symbols),
        "max_order_notional": fmt(profile.max_order_notional),
        "budget_notional": fmt(profile.budget_notional),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _matches(symbol: str, entries: Iterable[str]) -> bool:
    keys = {symbol, f"{MARKET}:{symbol}"}
    return any(entry.upper() in keys for entry in entries)


def evaluate(
    *,
    workspace: WorkspacePolicy,
    profile: ProfilePolicy,
    symbol: str,
    side: str,
    quantity: Decimal,
    reference_price: Decimal,
    budget_used: Decimal,
) -> dict[str, Any]:
    """Return a JSON-safe, deterministic evaluation. Identical inputs always give identical output."""
    role = profile.as_role()
    notional = quantity * reference_price
    checks: list[dict[str, Any]] = []

    def add(check_id: str, label: str, passed: bool, detail: str) -> None:
        checks.append({"id": check_id, "label": label, "passed": passed, "detail": detail})

    add("paper_only", "Paper-only record", True, "Hosted proposals are never sent to a broker.")
    side_ok = side in {s.value for s in role.allowed_sides}
    add(
        "side",
        "Side permitted for agent",
        side_ok,
        f"{side} is permitted." if side_ok else f"{side} is not permitted for {profile.name}.",
    )
    ws_blocked = _matches(symbol, workspace.blocked_symbols)
    add(
        "workspace_blocklist",
        "Workspace restricted list",
        not ws_blocked,
        f"{symbol} is on the workspace restricted list." if ws_blocked else f"{symbol} is not restricted.",
    )
    profile_blocked = _matches(symbol, role.blocked_symbols)
    outside_allow = role.allowed_symbols is not None and not _matches(symbol, role.allowed_symbols)
    sym_ok = not profile_blocked and not outside_allow
    if profile_blocked:
        sym_detail = f"{symbol} is blocked for {profile.name}."
    elif outside_allow:
        sym_detail = f"{symbol} is not on {profile.name}'s allowed list."
    else:
        sym_detail = f"{symbol} is permitted for {profile.name}."
    add("agent_symbols", "Agent symbol scope", sym_ok, sym_detail)
    cur = workspace.currency
    if workspace.max_order_notional is not None:
        ok = notional <= workspace.max_order_notional
        add(
            "workspace_order_cap",
            "Workspace per-order cap",
            ok,
            f"{fmt(notional)} {cur} vs cap {fmt(workspace.max_order_notional)} {cur}.",
        )
    if role.max_order_notional is not None:
        ok = notional <= role.max_order_notional
        add(
            "agent_order_cap",
            "Agent per-order cap",
            ok,
            f"{fmt(notional)} {cur} vs cap {fmt(role.max_order_notional)} {cur}.",
        )
    remaining = role.max_session_notional - budget_used
    budget_ok = budget_used + notional <= role.max_session_notional
    add(
        "agent_budget",
        "Agent remaining budget",
        budget_ok,
        f"{fmt(notional)} {cur} requested; {fmt(max(remaining, Decimal(0)))} {cur} remaining "
        f"of {fmt(role.max_session_notional)} {cur}.",
    )
    passed = all(check["passed"] for check in checks)
    return {
        "passed": passed,
        "checks": checks,
        "notional": fmt(notional),
        "currency": cur,
        "budget_used_before": fmt(budget_used),
        "budget_remaining_after": fmt(remaining - notional) if passed else fmt(max(remaining, Decimal(0))),
        "policy_fingerprint": policy_fingerprint(workspace, profile),
        "evaluator": "tradegate.saas.evaluation/v1",
    }
