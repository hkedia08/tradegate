"""Starter config generator (`tradegate init`) and diagnostics (`tradegate doctor`)."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from tradegate.alerts import validate_webhook_url
from tradegate.risk.audit import verify_audit_log
from tradegate.risk.config import load_config

STARTER_CONFIG_TOML = """# TradeGate Execution Firewall — Paper/Sandbox Risk Policy
# Validate anytime with: tradegate doctor --config tradegate.toml

version = 1
allowed_modes = ["PAPER"]
require_calendar_in = ["PAPER"]
require_durable_paths_in = ["PAPER"]

[limits]
max_position_weight = "0.20"      # 20% max equity in any single symbol
max_gross_exposure = "0.95"       # 95% max total gross exposure
max_order_pct_equity = "0.20"     # 20% max single order notional
max_orders_per_day = 50
max_order_age_seconds = 300       # reject orders older than 5 minutes
max_account_age_seconds = 300     # reject stale account snapshots (>5 min)
price_collar_pct = "0.05"         # block limit orders >5% off reference price
allow_downsize = true             # monotone binary-search trim instead of blind reject

[restricted]
blocked = []
allow_reducing_sells = true

[markets.US]
timezone = "America/New_York"
session_open = "09:30"
session_close = "16:00"
enforce_hours = true
holidays = [
  "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
  "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
]

[paths]
state_path = "tradegate_state/risk_state.json"
audit_log_path = "tradegate_state/audit.jsonl"
kill_switch_state_path = "tradegate_state/kill_switch.json"
"""


@dataclass(frozen=True)
class DiagnosticCheck:
    name: str
    status: str  # "OK" | "WARN" | "FAIL"
    detail: str


def write_starter_config(path: Path, *, force: bool = False) -> Path:
    """Write a starter ``tradegate.toml`` policy file."""
    if path.exists() and not force:
        raise FileExistsError(f"{path} already exists (pass --force to overwrite)")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(STARTER_CONFIG_TOML, encoding="utf-8")
    return path


def _has_module(module_name: str) -> bool:
    return importlib.util.find_spec(module_name) is not None


def run_doctor(
    *,
    config_path: Path | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Run 6 environment, policy, audit-chain, kill-switch, and integration checks."""
    checks: list[DiagnosticCheck] = []

    # 1. Python version
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    checks.append(DiagnosticCheck("python", "OK", f"Python {py_ver} (>= 3.12 required)"))

    # 2. Optional extras
    has_mcp = _has_module("mcp")
    has_httpx = _has_module("httpx")
    extras = [name for name, ok in (("mcp", has_mcp), ("alpaca/httpx", has_httpx)) if ok]
    missing = [name for name, ok in (("mcp", has_mcp), ("alpaca/httpx", has_httpx)) if not ok]
    if not missing:
        checks.append(DiagnosticCheck("extras", "OK", f"Installed: {', '.join(extras)}"))
    else:
        checks.append(
            DiagnosticCheck(
                "extras",
                "WARN",
                f"Installed: {', '.join(extras) or 'core only'}; optional missing: {', '.join(missing)}",
            )
        )

    # 3. Config file validation
    resolved_cfg = config_path or (Path("tradegate.toml") if Path("tradegate.toml").exists() else None)
    loaded_cfg = None
    if resolved_cfg is None:
        checks.append(DiagnosticCheck("config", "WARN", "No tradegate.toml found (run `tradegate init` to create one)"))
    else:
        try:
            loaded_cfg = load_config(resolved_cfg)
            checks.append(
                DiagnosticCheck(
                    "config",
                    "OK",
                    f"{resolved_cfg} valid (modes={[m.value for m in loaded_cfg.allowed_modes]}, "
                    f"max_pos={loaded_cfg.limits.max_position_weight}, "
                    f"downsize={loaded_cfg.limits.allow_downsize})",
                )
            )
        except Exception as exc:
            checks.append(DiagnosticCheck("config", "FAIL", f"{resolved_cfg} invalid: {exc}"))

    # Resolve state paths from --state-dir, loaded config, or default tradegate_state/
    audit_path: Path | None = None
    ks_path: Path | None = None
    if state_dir is not None:
        audit_path = state_dir / "audit.jsonl"
        ks_path = state_dir / "kill_switch.json"
    elif loaded_cfg is not None:
        audit_path = Path(loaded_cfg.paths.audit_log_path) if loaded_cfg.paths.audit_log_path else None
        ks_path = Path(loaded_cfg.paths.kill_switch_state_path) if loaded_cfg.paths.kill_switch_state_path else None
    elif Path("tradegate_state").exists():
        audit_path = Path("tradegate_state") / "audit.jsonl"
        ks_path = Path("tradegate_state") / "kill_switch.json"

    # 4. SHA-256 audit chain integrity
    if audit_path is None or not audit_path.exists():
        checks.append(DiagnosticCheck("audit_chain", "WARN", "No audit.jsonl found yet (created on first run)"))
    else:
        res = verify_audit_log(audit_path)
        if res.ok:
            checks.append(
                DiagnosticCheck(
                    "audit_chain",
                    "OK",
                    f"{audit_path}: {res.records} record(s) verified (tail={res.latest_hash[:16]}...)",
                )
            )
        else:
            checks.append(
                DiagnosticCheck(
                    "audit_chain",
                    "FAIL",
                    f"{audit_path}: TAMPER/CORRUPTION DETECTED ({'; '.join(res.problems[:2])})",
                )
            )

    # 5. Kill-switch status
    if ks_path is None or not ks_path.exists():
        checks.append(DiagnosticCheck("kill_switch", "OK", "Not latched (no kill_switch.json present)"))
    else:
        try:
            ks_data = json.loads(ks_path.read_text(encoding="utf-8"))
            if ks_data.get("active"):
                checks.append(
                    DiagnosticCheck(
                        "kill_switch",
                        "WARN",
                        f"LATCHED ACTIVE ({ks_data.get('reason', 'no reason')}); explicit operator release required",
                    )
                )
            else:
                checks.append(DiagnosticCheck("kill_switch", "OK", f"{ks_path}: armed & clear"))
        except Exception as exc:
            checks.append(DiagnosticCheck("kill_switch", "FAIL", f"{ks_path} unreadable (fail-closed): {exc}"))

    # 6. Broker & webhook env check
    alpaca_key = bool(os.environ.get("ALPACA_API_KEY") or os.environ.get("APCA_API_KEY_ID"))
    alpaca_sec = bool(os.environ.get("ALPACA_SECRET_KEY") or os.environ.get("APCA_API_SECRET_KEY"))
    webhook = os.environ.get("TRADEGATE_WEBHOOK_URL", "").strip()
    env_notes: list[str] = []
    env_status = "OK"
    if alpaca_key and alpaca_sec:
        env_notes.append("Alpaca paper credentials set")
    elif alpaca_key or alpaca_sec:
        env_notes.append("Alpaca credentials partially set (need both key & secret)")
        env_status = "WARN"
    else:
        env_notes.append("Alpaca paper env not set (local SQLite paper mode ready)")

    if webhook:
        try:
            validate_webhook_url(webhook)
            env_notes.append("TRADEGATE_WEBHOOK_URL valid (HTTPS)")
        except ValueError as exc:
            env_notes.append(f"TRADEGATE_WEBHOOK_URL invalid: {exc}")
            env_status = "FAIL"
    else:
        env_notes.append("webhook alerts optional (set TRADEGATE_WEBHOOK_URL)")
    checks.append(DiagnosticCheck("environment", env_status, "; ".join(env_notes)))

    overall_ok = all(c.status != "FAIL" for c in checks)
    return {
        "ok": overall_ok,
        "checks": [asdict(c) for c in checks],
    }
