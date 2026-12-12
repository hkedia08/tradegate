"""Curated declarative ``policy.yaml`` preset packs for ``tradegate init --preset``."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class PolicyPreset:
    """Self-documented YAML risk policy preset for a trading venue or safety profile."""

    id: str
    name: str
    tagline: str
    market: str
    broker_profile: str
    yaml_text: str

    def summary_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "tagline": self.tagline,
            "market": self.market,
            "broker_profile": self.broker_profile,
            "yaml": self.yaml_text,
        }


_ALPACA_PDT_SAFE_YAML = """# TradeGate Execution Firewall — Preset: alpaca-pdt-safe
# US equities guard tuned for Alpaca MCP with Pattern Day Trader (PDT) safety,
# NYSE hours & 2026 holidays, monotone auto-downsize, and HITL soft cap.
#
# Validate: tradegate doctor --config policy.yaml
# Proxy:    tradegate proxy --policy policy.yaml --broker-profile alpaca -- uvx alpaca-mcp-server

version: 1
allowed_modes:
  - PAPER
  - SANDBOX
require_calendar_in:
  - PAPER
  - SANDBOX
require_durable_paths_in:
  - PAPER
  - SANDBOX

limits:
  max_position_weight: "0.20"          # Max 20% equity in any single stock
  max_gross_exposure: "0.90"           # Max 90% total portfolio invested
  max_order_pct_equity: "0.15"         # Max 15% equity per single order
  max_orders_per_day: 3                # PDT-safe daily order cap (<= 3/day)
  max_turnover_pct_per_day: "0.50"     # Max 50% daily turnover
  price_collar_pct: "0.05"             # Block limit orders > 5% off reference price
  duplicate_window_seconds: 300        # Suppress identical LLM retry storms for 5 min
  max_order_age_seconds: 300
  max_account_age_seconds: 300
  allow_downsize: true                 # Monotone binary-search trim to largest safe lot
  soft_notional_limit: "5000"          # Orders > $5,000 require human approval (HITL)
  # hitl_webhook_url: "https://hooks.slack.com/services/YOUR/SLACK/WEBHOOK"

restricted:
  blocked: []
  allow_reducing_sells: true

markets:
  US:
    timezone: "America/New_York"
    session_open: "09:30"
    session_close: "16:00"
    enforce_hours: true
    max_order_notional: "20000"
    holidays:
      - "2026-01-01"
      - "2026-01-19"
      - "2026-02-16"
      - "2026-04-03"
      - "2026-05-25"
      - "2026-06-19"
      - "2026-07-03"
      - "2026-09-07"
      - "2026-11-26"
      - "2026-12-25"
    fees:
      buy_bps: "5"
      sell_bps: "5"
      min_per_order: "1"

portfolio:
  timezone: "America/New_York"
  day_boundary: "00:00"
  daily_loss_limit_pct: "0.03"         # Block new buys after -3% daily loss
  daily_loss_action: "block_buys"
  allow_inferred_start_of_day: true
  drawdown_levels:
    - drawdown: "0.08"
      max_gross_exposure: "0.60"
    - drawdown: "0.12"
      max_gross_exposure: "0.30"
    - drawdown: "0.20"
      max_gross_exposure: "0"
      kill_switch: true

paths:
  state_path: "tradegate_state/risk_state.json"
  audit_log_path: "tradegate_state/audit.jsonl"
  kill_switch_state_path: "tradegate_state/kill_switch.json"
  kill_switch_flag_path: "tradegate_state/KILL"
"""

_SEBI_RETAIL_GUARD_YAML = """# TradeGate Execution Firewall — Preset: sebi-retail-guard
# Indian equities (NSE/BSE) retail safety guard for Zerodha Kite / Dhan MCP.
# Enforces IST session hours (09:15-15:30), 2026 NSE holidays, tight 3% collar,
# INR soft-cap HITL gate, and -2% daily drawdown halt.
#
# Validate: tradegate doctor --config policy.yaml
# Proxy:    tradegate proxy --policy policy.yaml --broker-profile zerodha -- npx @zerodha/kite-mcp

version: 1
allowed_modes:
  - PAPER
  - SANDBOX
require_calendar_in:
  - PAPER
  - SANDBOX
require_durable_paths_in:
  - PAPER
  - SANDBOX

limits:
  max_position_weight: "0.15"          # Max 15% equity per NSE/BSE symbol
  max_gross_exposure: "0.85"           # Max 85% gross invested exposure
  max_order_pct_equity: "0.10"         # Max 10% equity per single order
  max_orders_per_day: 20               # Retail algo order-rate safeguard
  max_turnover_pct_per_day: "0.60"
  price_collar_pct: "0.03"             # Block limit orders > 3% off LTP
  duplicate_window_seconds: 300        # Stop duplicate order retry storms
  max_order_age_seconds: 180
  max_account_age_seconds: 180
  allow_downsize: true
  soft_notional_limit: "100000"        # Orders > INR 1,00,000 require human approval
  # hitl_webhook_url: "https://api.telegram.org/bot<TOKEN>/sendMessage"

restricted:
  blocked: []
  allow_reducing_sells: true

markets:
  IN:
    timezone: "Asia/Kolkata"
    session_open: "09:15"
    session_close: "15:30"
    enforce_hours: true
    max_order_notional: "250000"
    holidays:
      - "2026-01-26"
      - "2026-03-03"
      - "2026-03-26"
      - "2026-03-31"
      - "2026-04-03"
      - "2026-04-14"
      - "2026-05-01"
      - "2026-05-28"
      - "2026-06-26"
      - "2026-09-14"
      - "2026-10-02"
      - "2026-10-20"
      - "2026-11-10"
      - "2026-11-24"
      - "2026-12-25"
    fees:
      buy_bps: "12"
      sell_bps: "11"
      sell_fixed: "20"

portfolio:
  timezone: "Asia/Kolkata"
  day_boundary: "00:00"
  daily_loss_limit_pct: "0.02"         # Halt buys at -2% daily loss
  daily_loss_action: "block_buys"
  allow_inferred_start_of_day: true
  drawdown_levels:
    - drawdown: "0.05"
      max_gross_exposure: "0.50"
    - drawdown: "0.10"
      max_gross_exposure: "0.25"
    - drawdown: "0.15"
      max_gross_exposure: "0"
      kill_switch: true

paths:
  state_path: "tradegate_state/risk_state.json"
  audit_log_path: "tradegate_state/audit.jsonl"
  kill_switch_state_path: "tradegate_state/kill_switch.json"
  kill_switch_flag_path: "tradegate_state/KILL"
"""

_CRYPTO_PERP_ANTI_LIQ_YAML = """# TradeGate Execution Firewall — Preset: crypto-perp-anti-liq
# 24/7 crypto guard for Hyperliquid / Coinbase AgentKit MCP.
# Caps per-asset concentration, tightens gross exposure as drawdown deepens,
# enforces a 3% price collar, and latches the kill switch on -2% daily loss.
#
# Validate: tradegate doctor --config policy.yaml
# Proxy:    tradegate proxy --policy policy.yaml --broker-profile hyperliquid -- npx hyperliquid-mcp

version: 1
allowed_modes:
  - PAPER
  - SANDBOX
require_calendar_in: []
require_durable_paths_in:
  - PAPER
  - SANDBOX

limits:
  max_position_weight: "0.10"          # Max 10% equity per coin/perp
  max_gross_exposure: "0.50"           # Anti-liquidation 50% gross cap
  max_order_pct_equity: "0.08"         # Max 8% equity per order
  max_orders_per_day: 40
  max_turnover_pct_per_day: "0.80"
  price_collar_pct: "0.03"             # Reject fat-finger limit prices > 3% off mark
  duplicate_window_seconds: 120        # Block 504 retry storms within 2 min
  max_order_age_seconds: 120
  max_account_age_seconds: 120
  allow_downsize: true
  soft_notional_limit: "2500"          # Orders > $2,500 require human approval
  # hitl_webhook_url: "https://discord.com/api/webhooks/YOUR/DISCORD/WEBHOOK"

restricted:
  blocked:
    - "MEME"
    - "DOGEWIF"
  allow_reducing_sells: true

markets:
  CRYPTO:
    timezone: "UTC"
    session_open: "00:00"
    session_close: "23:59"
    weekdays: [0, 1, 2, 3, 4, 5, 6]
    enforce_hours: false
    max_order_notional: "10000"
    fees:
      buy_bps: "5"
      sell_bps: "5"

portfolio:
  timezone: "UTC"
  day_boundary: "00:00"
  daily_loss_limit_pct: "0.02"         # Latch kill switch on -2% daily drawdown
  daily_loss_action: "kill_switch"
  allow_inferred_start_of_day: true
  drawdown_levels:
    - drawdown: "0.05"
      max_gross_exposure: "0.35"
    - drawdown: "0.10"
      max_gross_exposure: "0.15"
    - drawdown: "0.15"
      max_gross_exposure: "0"
      kill_switch: true

paths:
  state_path: "tradegate_state/risk_state.json"
  audit_log_path: "tradegate_state/audit.jsonl"
  kill_switch_state_path: "tradegate_state/kill_switch.json"
  kill_switch_flag_path: "tradegate_state/KILL"
"""

_STRICT_SANDBOX_YAML = """# TradeGate Execution Firewall — Preset: strict-sandbox
# Locked-down fail-closed policy for untrusted or newly evaluated AI agents.
# Zero auto-downsize (hard reject), tight 2% price collar, low $1,000 HITL soft cap,
# and instant kill-switch latch on -1% daily loss.
#
# Validate: tradegate doctor --config policy.yaml
# Proxy:    tradegate proxy --policy policy.yaml --broker-profile generic -- <upstream-mcp>

version: 1
allowed_modes:
  - PAPER
  - SANDBOX
require_calendar_in:
  - PAPER
  - SANDBOX
require_durable_paths_in:
  - PAPER
  - SANDBOX

limits:
  max_position_weight: "0.10"          # Max 10% per instrument
  max_gross_exposure: "0.50"           # Max 50% total invested
  max_order_pct_equity: "0.05"         # Max 5% per order
  max_orders_per_day: 10
  max_turnover_pct_per_day: "0.25"
  price_collar_pct: "0.02"             # Strict 2% limit price collar
  duplicate_window_seconds: 600        # 10-minute duplicate suppression window
  max_order_age_seconds: 120
  max_account_age_seconds: 120
  allow_downsize: false                # Hard reject any oversized order
  soft_notional_limit: "1000"          # Orders > $1,000 require human approval
  # hitl_webhook_url: "https://hooks.slack.com/services/YOUR/SLACK/WEBHOOK"

restricted:
  blocked:
    - "MEME"
    - "GME"
    - "AMC"
  allow_reducing_sells: true

markets:
  US:
    timezone: "America/New_York"
    session_open: "09:30"
    session_close: "16:00"
    enforce_hours: true
    max_order_notional: "5000"
    holidays:
      - "2026-01-01"
      - "2026-01-19"
      - "2026-02-16"
      - "2026-04-03"
      - "2026-05-25"
      - "2026-06-19"
      - "2026-07-03"
      - "2026-09-07"
      - "2026-11-26"
      - "2026-12-25"
    fees:
      buy_bps: "5"
      sell_bps: "5"
      min_per_order: "1"

portfolio:
  timezone: "America/New_York"
  day_boundary: "00:00"
  daily_loss_limit_pct: "0.01"         # Immediate kill switch on -1% daily loss
  daily_loss_action: "kill_switch"
  allow_inferred_start_of_day: true
  drawdown_levels:
    - drawdown: "0.03"
      max_gross_exposure: "0.25"
    - drawdown: "0.06"
      max_gross_exposure: "0"
      kill_switch: true

paths:
  state_path: "tradegate_state/risk_state.json"
  audit_log_path: "tradegate_state/audit.jsonl"
  kill_switch_state_path: "tradegate_state/kill_switch.json"
  kill_switch_flag_path: "tradegate_state/KILL"
"""

PRESETS: dict[str, PolicyPreset] = {
    "alpaca-pdt-safe": PolicyPreset(
        id="alpaca-pdt-safe",
        name="Alpaca PDT-Safe",
        tagline="US equities, <=3 orders/day, NYSE holidays, $5k HITL soft cap",
        market="US",
        broker_profile="alpaca",
        yaml_text=_ALPACA_PDT_SAFE_YAML,
    ),
    "sebi-retail-guard": PolicyPreset(
        id="sebi-retail-guard",
        name="SEBI Retail Guard",
        tagline="NSE/BSE IST hours, 2026 India holidays, 3% collar, INR 1L HITL cap",
        market="IN",
        broker_profile="zerodha",
        yaml_text=_SEBI_RETAIL_GUARD_YAML,
    ),
    "crypto-perp-anti-liq": PolicyPreset(
        id="crypto-perp-anti-liq",
        name="Crypto Perp Anti-Liq",
        tagline="24/7 Hyperliquid/Coinbase guard, 50% gross cap, -2% auto kill-switch",
        market="CRYPTO",
        broker_profile="hyperliquid",
        yaml_text=_CRYPTO_PERP_ANTI_LIQ_YAML,
    ),
    "strict-sandbox": PolicyPreset(
        id="strict-sandbox",
        name="Strict Sandbox",
        tagline="Hard reject (no downsize), 2% collar, $1k HITL cap, -1% kill-switch",
        market="US",
        broker_profile="generic",
        yaml_text=_STRICT_SANDBOX_YAML,
    ),
}

PRESET_NAMES: tuple[str, ...] = tuple(PRESETS.keys())


def get_preset(name: str) -> PolicyPreset:
    """Look up a curated policy preset by ID (case-insensitive)."""
    key = name.strip().lower()
    preset = PRESETS.get(key)
    if preset is None:
        valid = ", ".join(PRESET_NAMES)
        raise ValueError(f"unknown preset {name!r}; choose one of: {valid}")
    return preset


def list_presets() -> list[dict[str, Any]]:
    """Return serializable metadata and YAML text for all curated presets."""
    return [preset.summary_dict() for preset in PRESETS.values()]


def write_preset_policy(preset_name: str, path: Path, *, force: bool = False) -> Path:
    """Write a curated YAML policy pack to ``path``."""
    preset = get_preset(preset_name)
    if path.exists() and not force:
        raise FileExistsError(f"{path} already exists (pass --force to overwrite)")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(preset.yaml_text, encoding="utf-8")
    return path
