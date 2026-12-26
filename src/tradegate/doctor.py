"""Starter config generator (`tradegate init`), diagnostics (`tradegate doctor`), and local paper verification."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from tradegate.alerts import validate_webhook_url
from tradegate.brokers.local_paper import LocalPaperBroker
from tradegate.core.models import Market, TradingMode
from tradegate.gateway import TradeGateway
from tradegate.risk.audit import verify_audit_log
from tradegate.risk.config import PathsConfig, RiskConfig, load_config
from tradegate.risk.engine import DefaultRiskEngine

STARTER_CONFIG_TOML = """# TradeGate Execution Firewall — Paper/Sandbox Risk Policy
# Validate anytime with: tradegate doctor --config tradegate.toml --verify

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
    recovery: str = ""


@dataclass(frozen=True)
class SampleVerificationStep:
    name: str
    status: str  # "PASS" | "FAIL"
    detail: str
    recovery: str = ""


def write_starter_config(path: Path, *, force: bool = False) -> Path:
    """Write a starter ``tradegate.toml`` policy file."""
    if path.exists() and not force:
        raise FileExistsError(f"{path} already exists (pass --force to overwrite)")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(STARTER_CONFIG_TOML, encoding="utf-8")
    return path


def _has_module(module_name: str) -> bool:
    return importlib.util.find_spec(module_name) is not None


def _discover_default_config() -> Path | None:
    for candidate in (Path("policy.yaml"), Path("policy.yml"), Path("tradegate.toml")):
        if candidate.exists():
            return candidate
    return None


def _sample_market_profile(cfg: RiskConfig) -> dict[str, Any]:
    """Select a deterministic paper-only sample fixture matching the configured market."""
    markets = cfg.markets or {}
    if Market.US in markets or not markets:
        return {
            "market": Market.US,
            "exchange": "NASDAQ",
            "currency": "USD",
            "initial_cash": Decimal("100000"),
            "valid_symbol": "AAPL",
            "valid_qty": 2,
            "oversized_symbol": "MSFT",
            "oversized_qty": 200,
            "prices": {"AAPL": Decimal("200"), "MSFT": Decimal("400")},
            # Tuesday 2026-06-16 10:30:00 EDT (regular NYSE session, non-holiday)
            "clock_utc": datetime(2026, 6, 16, 14, 30, 0, tzinfo=UTC),
        }
    if Market.IN in markets:
        return {
            "market": Market.IN,
            "exchange": "NSE",
            "currency": "INR",
            "initial_cash": Decimal("1000000"),
            "valid_symbol": "INFY",
            "valid_qty": 10,
            "oversized_symbol": "RELIANCE",
            "oversized_qty": 500,
            "prices": {"INFY": Decimal("1500"), "RELIANCE": Decimal("1600")},
            # Tuesday 2026-06-16 11:00:00 IST (regular NSE session, non-holiday)
            "clock_utc": datetime(2026, 6, 16, 5, 30, 0, tzinfo=UTC),
        }
    return {
        "market": Market.CRYPTO,
        "exchange": "HYPERLIQUID",
        "currency": "USD",
        "initial_cash": Decimal("100000"),
        "valid_symbol": "SOL",
        "valid_qty": 2,
        "oversized_symbol": "ETH",
        "oversized_qty": 40,
        "prices": {"SOL": Decimal("100"), "ETH": Decimal("2000")},
        "clock_utc": datetime(2026, 6, 16, 14, 30, 0, tzinfo=UTC),
    }


def run_sample_verification(config: RiskConfig) -> dict[str, Any]:
    """Run a reproducible, isolated local paper-only sample check against ``config``.

    Uses ``LocalPaperBroker`` (SQLite) in a temporary directory — zero credentials,
    zero network calls, and zero live orders. Refuses configs that permit ``LIVE`` mode.
    """
    steps: list[SampleVerificationStep] = []

    if TradingMode.LIVE in config.allowed_modes:
        steps.append(
            SampleVerificationStep(
                "paper_only_mode",
                "FAIL",
                "Policy permits LIVE mode; local onboarding verification is strictly paper/sandbox only.",
                "Set allowed_modes to ['PAPER'] (or ['PAPER', 'SANDBOX']) in your policy file before re-running.",
            )
        )
        return {
            "ok": False,
            "mode": "PAPER_ONLY_LOCAL",
            "market": None,
            "steps": [asdict(s) for s in steps],
        }

    if TradingMode.PAPER not in config.allowed_modes:
        steps.append(
            SampleVerificationStep(
                "paper_only_mode",
                "FAIL",
                f"Policy allowed_modes={[m.value for m in config.allowed_modes]} does not include PAPER.",
                "Add 'PAPER' to allowed_modes in your policy file.",
            )
        )
        return {
            "ok": False,
            "mode": "PAPER_ONLY_LOCAL",
            "market": None,
            "steps": [asdict(s) for s in steps],
        }

    profile = _sample_market_profile(config)
    market: Market = profile["market"]
    clock_utc: datetime = profile["clock_utc"]
    clock = lambda: clock_utc

    with tempfile.TemporaryDirectory(prefix="tradegate-verify-") as tmp:
        root = Path(tmp)
        isolated_cfg = config.model_copy(
            update={
                "paths": PathsConfig(
                    state_path=str(root / "risk_state.json"),
                    audit_log_path=str(root / "audit.jsonl"),
                    kill_switch_state_path=str(root / "kill_switch.json"),
                    kill_switch_flag_path=str(root / "KILL"),
                )
            }
        )
        broker = LocalPaperBroker(
            db_path=root / "paper.sqlite",
            initial_cash=profile["initial_cash"],
            prices=profile["prices"],
            currency=profile["currency"],
            clock=clock,
        )
        with TradeGateway(DefaultRiskEngine(isolated_cfg, clock=clock), broker, clock=clock) as gw:
            # The isolated, empty fixture starts with a known opening balance, not an inferred baseline.
            local = clock_utc.astimezone(ZoneInfo(isolated_cfg.portfolio.timezone))
            opening_day = local.date()
            if local.time() < isolated_cfg.portfolio.day_boundary:
                opening_day -= timedelta(days=1)
            gw.engine.set_start_of_day_equity(broker.account_id, profile["initial_cash"], opening_day)
            # Step 1: Valid paper order fills cleanly
            valid_res = gw.submit_guarded_order(
                client_order_id="verify-valid-001",
                symbol=profile["valid_symbol"],
                side="BUY",
                quantity=profile["valid_qty"],
                market=market,
            )
            if valid_res.get("approved") and valid_res.get("fill") is not None:
                steps.append(
                    SampleVerificationStep(
                        "valid_paper_order",
                        "PASS",
                        f"BUY {profile['valid_qty']} {profile['valid_symbol']} approved & filled in LocalPaperBroker "
                        f"(hash={str(valid_res.get('audit_hash', ''))[:12]})",
                    )
                )
            else:
                reasons = "; ".join(valid_res.get("reasons") or ["unexpected rejection"])
                steps.append(
                    SampleVerificationStep(
                        "valid_paper_order",
                        "FAIL",
                        f"Expected valid paper order BUY {profile['valid_qty']} {profile['valid_symbol']} to pass, "
                        f"got blocked: {reasons}",
                        "Check limits (max_order_pct_equity, soft_notional_limit, restricted.blocked) or regenerate "
                        "with `tradegate init --preset strict-sandbox --force`.",
                    )
                )

            # Step 2: Exact duplicate client_order_id is blocked
            dup_res = gw.submit_guarded_order(
                client_order_id="verify-valid-001",
                symbol=profile["valid_symbol"],
                side="BUY",
                quantity=profile["valid_qty"],
                market=market,
            )
            dup_reasons = "; ".join(dup_res.get("reasons") or [])
            if not dup_res.get("approved") and "duplicate" in dup_reasons.lower():
                steps.append(
                    SampleVerificationStep(
                        "duplicate_retry_guard",
                        "PASS",
                        f"Duplicate retry 'verify-valid-001' blocked fail-closed ({dup_reasons})",
                    )
                )
            else:
                steps.append(
                    SampleVerificationStep(
                        "duplicate_retry_guard",
                        "FAIL",
                        f"Duplicate retry was not blocked as expected (approved={dup_res.get('approved')}, "
                        f"reasons={dup_reasons or 'none'})",
                        "Verify duplicate detection is enabled and valid_paper_order succeeded first.",
                    )
                )

            # Step 3: Oversized order (80% equity) is trimmed, HITL-escalated, or blocked (never filled full size)
            over_qty = profile["oversized_qty"]
            over_sym = profile["oversized_symbol"]
            over_res = gw.submit_guarded_order(
                client_order_id="verify-oversized-002",
                symbol=over_sym,
                side="BUY",
                quantity=over_qty,
                market=market,
            )
            over_approved = bool(over_res.get("approved"))
            adj_qty = over_res.get("adjusted_quantity")
            over_reasons = "; ".join(over_res.get("reasons") or [])
            if not over_approved:
                label = "HITL-escalated" if over_res.get("requires_human_approval") else "blocked"
                steps.append(
                    SampleVerificationStep(
                        "oversized_order_guard",
                        "PASS",
                        f"Oversized BUY {over_qty} {over_sym} (80% equity) {label}: {over_reasons}",
                    )
                )
            elif adj_qty is not None and Decimal(str(adj_qty)) < Decimal(str(over_qty)):
                steps.append(
                    SampleVerificationStep(
                        "oversized_order_guard",
                        "PASS",
                        f"Oversized BUY {over_qty} {over_sym} auto-downsized to {adj_qty} shares per policy cap",
                    )
                )
            else:
                steps.append(
                    SampleVerificationStep(
                        "oversized_order_guard",
                        "FAIL",
                        f"Oversized BUY {over_qty} {over_sym} (80% equity) filled without trimming or blocking.",
                        "Lower limits.max_position_weight and limits.max_order_pct_equity below 0.80 in your policy.",
                    )
                )

        # Step 4: SHA-256 hash chain verification on generated local audit.jsonl
        audit_res = verify_audit_log(root / "audit.jsonl")
        if audit_res.ok and audit_res.records >= 4:
            steps.append(
                SampleVerificationStep(
                    "audit_chain_integrity",
                    "PASS",
                    f"SHA-256 audit chain verified ({audit_res.records} records, tail={audit_res.latest_hash[:12]}...)",
                )
            )
        else:
            steps.append(
                SampleVerificationStep(
                    "audit_chain_integrity",
                    "FAIL",
                    f"Audit chain verification failed ({'; '.join(audit_res.problems) or 'insufficient records'})",
                    "Ensure local disk is writable and re-run `tradegate doctor --verify`.",
                )
            )

    return {
        "ok": all(s.status == "PASS" for s in steps),
        "mode": "PAPER_ONLY_LOCAL",
        "market": market.value,
        "steps": [asdict(s) for s in steps],
    }


def run_doctor(
    *,
    config_path: Path | None = None,
    state_dir: Path | None = None,
    verify_sample: bool = False,
) -> dict[str, Any]:
    """Run environment, policy, audit-chain, kill-switch, integration, and optional paper-sample checks."""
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
                "Install optional extras with: pip install 'tradegate-firewall[all]'",
            )
        )

    # 3. Config file validation (auto-discovers policy.yaml / policy.yml / tradegate.toml)
    resolved_cfg = config_path or _discover_default_config()
    loaded_cfg: RiskConfig | None = None
    if resolved_cfg is None:
        cfg_status = "FAIL" if verify_sample else "WARN"
        checks.append(
            DiagnosticCheck(
                "config",
                cfg_status,
                "No policy.yaml or tradegate.toml found in the current directory.",
                "Run `tradegate init --preset strict-sandbox` (or `tradegate init`), "
                "then re-run `tradegate doctor --verify`.",
            )
        )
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
            checks.append(
                DiagnosticCheck(
                    "config",
                    "FAIL",
                    f"{resolved_cfg} invalid: {exc}",
                    f"Fix the error in {resolved_cfg}, or generate a clean paper policy with: "
                    "tradegate init --preset strict-sandbox --force",
                )
            )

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
        checks.append(
            DiagnosticCheck(
                "audit_chain",
                "WARN",
                "No audit.jsonl found yet (created on first local paper run).",
                "Run `tradegate doctor --verify` or `tradegate demo` to test local hash-chained audit logging.",
            )
        )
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
                    f"Inspect with `tradegate verify {audit_path}`. Never edit audit.jsonl manually; "
                    "archive the damaged file and start with a clean --state-dir.",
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
                        "Inspect the cause in audit.jsonl, reconcile paper state, then call release_kill_switch "
                        "(or reset with a fresh --state-dir for local testing).",
                    )
                )
            else:
                checks.append(DiagnosticCheck("kill_switch", "OK", f"{ks_path}: armed & clear"))
        except Exception as exc:
            checks.append(
                DiagnosticCheck(
                    "kill_switch",
                    "FAIL",
                    f"{ks_path} unreadable (fail-closed): {exc}",
                    f"Archive {ks_path} and restore valid JSON or start with a fresh --state-dir.",
                )
            )

    # 6. Broker & webhook env check
    alpaca_key = bool(os.environ.get("ALPACA_API_KEY") or os.environ.get("APCA_API_KEY_ID"))
    alpaca_sec = bool(os.environ.get("ALPACA_SECRET_KEY") or os.environ.get("APCA_API_SECRET_KEY"))
    webhook = os.environ.get("TRADEGATE_WEBHOOK_URL", "").strip()
    env_notes: list[str] = []
    env_status = "OK"
    env_recovery = ""
    if alpaca_key and alpaca_sec:
        env_notes.append("Alpaca paper credentials set")
    elif alpaca_key or alpaca_sec:
        env_notes.append("Alpaca credentials partially set (need both key & secret)")
        env_status = "WARN"
        env_recovery = (
            "Set both ALPACA_API_KEY and ALPACA_SECRET_KEY for Alpaca paper, or unset both to use LocalPaperBroker."
        )
    else:
        env_notes.append("Alpaca paper env not set (local SQLite paper mode ready - zero credentials needed)")

    if webhook:
        try:
            validate_webhook_url(webhook)
            env_notes.append("TRADEGATE_WEBHOOK_URL valid (HTTPS)")
        except ValueError as exc:
            env_notes.append(f"TRADEGATE_WEBHOOK_URL invalid: {exc}")
            env_status = "FAIL"
            env_recovery = "Set TRADEGATE_WEBHOOK_URL to a public https:// webhook URL, or unset it to disable alerts."
    else:
        env_notes.append("webhook alerts optional (set TRADEGATE_WEBHOOK_URL)")
    checks.append(DiagnosticCheck("environment", env_status, "; ".join(env_notes), env_recovery))

    # 7. Optional reproducible local paper sample verification
    sample_report: dict[str, Any] | None = None
    if verify_sample:
        if loaded_cfg is None:
            checks.append(
                DiagnosticCheck(
                    "paper_sample",
                    "FAIL",
                    "Skipped local paper sample because no valid policy file was loaded.",
                    "Run `tradegate init --preset strict-sandbox` and re-run "
                    "`tradegate doctor --config policy.yaml --verify`.",
                )
            )
        else:
            sample_report = run_sample_verification(loaded_cfg)
            passed = sum(1 for s in sample_report["steps"] if s["status"] == "PASS")
            total = len(sample_report["steps"])
            if sample_report["ok"]:
                checks.append(
                    DiagnosticCheck(
                        "paper_sample",
                        "OK",
                        f"Local paper sample passed ({passed}/{total} steps on LocalPaperBroker SQLite, "
                        f"market={sample_report['market']}).",
                    )
                )
            else:
                failed = [s for s in sample_report["steps"] if s["status"] != "PASS"]
                first = failed[0]
                checks.append(
                    DiagnosticCheck(
                        "paper_sample",
                        "FAIL",
                        f"Local paper sample failed ({passed}/{total} passed): {first['name']} - {first['detail']}",
                        first.get("recovery", ""),
                    )
                )

    overall_ok = all(c.status != "FAIL" for c in checks)
    payload: dict[str, Any] = {
        "ok": overall_ok,
        "mode": "PAPER_ONLY_LOCAL",
        "checks": [asdict(c) for c in checks],
    }
    if sample_report is not None:
        payload["sample_verification"] = sample_report
    return payload
