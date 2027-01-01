"""TradeGate command line: proxy, init, verify, doctor, demo, ui, export-preflight, mcp and saas."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path

from tradegate.demo import run_demo
from tradegate.doctor import run_doctor, write_starter_config
from tradegate.mcp_server import run_mcp_stdio
from tradegate.presets import PRESET_NAMES, get_preset, write_preset_policy
from tradegate.proxy import BROKER_PROFILE_NAMES, run_proxy_cli
from tradegate.risk.audit import verify_audit_log
from tradegate.saas.config import WorkspaceConfigError, pinned_workspace_config, validate_database_url
from tradegate.ui import run_ui_server


def _cmd_verify_audit(args: argparse.Namespace) -> int:
    result = verify_audit_log(args.path)
    if args.json:
        print(
            json.dumps(
                {
                    "ok": result.ok,
                    "path": str(Path(args.path)),
                    "records": result.records,
                    "latest_hash": result.latest_hash,
                    "problems": list(result.problems),
                },
                indent=2,
            )
        )
    elif result.ok:
        print(f"OK: {result.records} audit record(s) verified (tail={result.latest_hash[:16]}...)")
    else:
        print(f"FAILED: audit verification failed for {args.path} ({len(result.problems)} problem(s))", file=sys.stderr)
        for problem in result.problems:
            print(f"  - {problem}", file=sys.stderr)
    return 0 if result.ok else 1


def _cmd_demo(args: argparse.Namespace) -> int:
    report = run_demo(keep_dir=Path(args.keep_dir) if args.keep_dir else None)
    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    print("TradeGate Execution Firewall - Reproducible Local Demo")
    print("=" * 68)
    for idx, item in enumerate(report["scenarios"], start=1):
        short_hash = item["audit_hash"][:12] if item["audit_hash"] else "none"
        print(f"[{idx}] {item['name']} -> {item['outcome']} ({item['latency_ms']:.3f} ms, hash={short_hash})")
        print(f"    {item['detail']}")
    lat = report["latency_ms"]
    print("-" * 68)
    print(
        f"Measured wall-clock latency ({lat['count']} scenarios): "
        f"median={lat['median']:.3f} ms | p95={lat['p95']:.3f} ms | max={lat['max']:.3f} ms"
    )
    if report["work_dir"]:
        print(f"Artifacts kept in: {report['work_dir']}")
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    run_mcp_stdio(
        config_path=args.config,
        state_dir=args.state_dir,
        broker_kind=args.broker,
        initial_cash=Decimal(args.initial_cash) if args.initial_cash is not None else None,
    )
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    if args.preset:
        target = Path(args.output if args.output is not None else "policy.yaml")
        try:
            preset = get_preset(args.preset)
            written = write_preset_policy(args.preset, target, force=args.force)
        except (FileExistsError, ValueError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(f"Created TradeGate paper-only policy ({preset.name}): {written}")
        print(f"Verify locally (paper-only, zero credentials): tradegate doctor --config {written} --verify")
        print("Optional local Web UI:                         tradegate ui --no-browser")
        print(
            f"Optional MCP proxy:                            tradegate proxy --policy {written} "
            f"--broker-profile {preset.broker_profile} -- <upstream-mcp>"
        )
        return 0

    target = Path(args.output if args.output is not None else "tradegate.toml")
    try:
        written = write_starter_config(target, force=args.force)
    except FileExistsError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Created starter TradeGate paper-only policy: {written}")
    print(f"Next: run `tradegate doctor --config {written} --verify` to verify your local paper setup.")
    return 0


def _cmd_proxy(args: argparse.Namespace) -> int:
    upstream_cmd = list(args.upstream_cmd or [])
    if upstream_cmd and upstream_cmd[0] == "--":
        upstream_cmd = upstream_cmd[1:]
    if not upstream_cmd:
        print(
            "ERROR: upstream MCP server command is required after `--`, e.g.:\n"
            "  tradegate proxy --policy policy.yaml --broker-profile alpaca -- uvx alpaca-mcp-server",
            file=sys.stderr,
        )
        return 2
    prices: dict[str, Decimal] = {}
    if args.prices:
        raw_prices = json.loads(args.prices, parse_float=Decimal)
        prices = {str(k).upper(): Decimal(str(v)) for k, v in raw_prices.items()}
    return run_proxy_cli(
        policy_path=args.policy,
        broker_profile=args.broker_profile,
        upstream_cmd=upstream_cmd,
        state_dir=args.state_dir,
        initial_cash=Decimal(args.initial_cash) if args.initial_cash is not None else None,
        prices=prices,
    )


def _cmd_doctor(args: argparse.Namespace) -> int:
    report = run_doctor(
        config_path=Path(args.config) if args.config else None,
        state_dir=Path(args.state_dir) if args.state_dir else None,
        verify_sample=bool(args.verify),
    )
    if args.json:
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1
    print("TradeGate Local Diagnostics (Paper-Only - No Live Broker / No Real Orders)")
    print("=" * 74)
    for item in report["checks"]:
        print(f"[{item['status']:4s}] {item['name']:12s} - {item['detail']}")
        if item.get("recovery"):
            print(f"       Fix: {item['recovery']}")
    sample = report.get("sample_verification")
    if sample is not None:
        print("-" * 74)
        print("Local Paper Sample Verification (isolated LocalPaperBroker SQLite, zero credentials)")
        for step in sample["steps"]:
            print(f"  [{step['status']:4s}] {step['name']:22s} - {step['detail']}")
            if step.get("recovery"):
                print(f"         Fix: {step['recovery']}")
    print("-" * 74)
    if report["ok"]:
        print("Status: PASS (Local paper-only setup verified; no live orders or credentials used)")
    else:
        print("Status: FAIL (Action required - follow the Fix steps above and re-run)")
    return 0 if report["ok"] else 1


def _cmd_ui(args: argparse.Namespace) -> int:
    return run_ui_server(
        host=args.host,
        port=args.port,
        state_dir=Path(args.state_dir) if args.state_dir else None,
        open_browser=not args.no_browser,
        multi_session=args.multi_session,
        max_sessions=args.max_sessions,
        session_ttl_seconds=args.session_ttl,
    )


def _cmd_export_preflight(args: argparse.Namespace) -> int:
    from tradegate.ui.offline_export import build_offline_html

    out = Path(args.output)
    if out.suffix.lower() not in {".html", ".htm"}:
        print(f"Refusing to write {out}: the output must be a new .html file.", file=sys.stderr)
        return 2
    revision = args.revision.strip().lower() if args.revision else None
    try:
        page = build_offline_html(revision)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    payload = page.encode("utf-8")
    try:
        # Exclusive create: never truncate an existing file.
        with out.open("xb") as fh:
            fh.write(payload)
    except FileExistsError:
        print(f"Refusing to overwrite existing {out}. Choose a new file name.", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"Could not write {out}: {exc.strerror or type(exc).__name__}", file=sys.stderr)
        return 2
    print(f"Wrote {out} ({len(payload)} bytes)")
    print(f"sha256 {hashlib.sha256(payload).hexdigest()}")
    return 0


def _cmd_saas(args: argparse.Namespace) -> int:
    """All operator commands migrate the database, so check any identity pins before opening it."""
    pinned = pinned_workspace_config(os.environ)
    url = pinned.database_url if pinned is not None else os.environ.get("SAAS_DATABASE_URL", "").strip()
    if not url:
        print("SAAS_DATABASE_URL is not set.", file=sys.stderr)
        return 2
    try:
        from sqlalchemy.exc import SQLAlchemyError

        from tradegate.saas import PRODUCT
        from tradegate.saas.db import create_db_engine, migrate
        from tradegate.saas.store import SaasStore
    except ImportError:
        print("Team workspaces need the optional extra: pip install 'tradegate-firewall[saas]'", file=sys.stderr)
        return 2
    try:
        url = validate_database_url(url)
    except ValueError as exc:  # validation messages never include the URL
        print(str(exc), file=sys.stderr)
        return 2
    try:
        engine = create_db_engine(url)
    except Exception as exc:  # never echo the URL, which may embed credentials
        print(f"Could not open SAAS_DATABASE_URL ({type(exc).__name__}).", file=sys.stderr)
        return 2
    try:
        version = migrate(engine)
        if args.saas_command == "migrate":
            print(json.dumps({"schema_version": version}))
            return 0
        store = SaasStore(engine, product=PRODUCT)
        if args.saas_command == "metrics":
            result: object = store.metrics_summary(days=args.days)
        else:
            result = store.list_feedback(limit=args.limit)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except SQLAlchemyError as exc:
        if pinned is None:
            raise
        raise WorkspaceConfigError(f"Pinned workspace database operation failed ({type(exc).__name__})") from None
    finally:
        engine.dispose()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tradegate",
        description="Deterministic pre-trade execution firewall, hash-chained audit verifier, and MCP server.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_verify = sub.add_parser(
        "verify",
        aliases=["verify-audit"],
        help="Verify SHA-256 hash-chain integrity and detect tampering in an audit.jsonl file.",
    )
    p_verify.add_argument("path", help="Path to audit.jsonl")
    p_verify.add_argument("--json", action="store_true", help="Output verification result as JSON.")
    p_verify.set_defaults(func=_cmd_verify_audit)

    p_proxy = sub.add_parser(
        "proxy",
        help="Run the universal 1-line MCP stdio safety proxy in front of any upstream broker MCP server.",
    )
    p_proxy.add_argument("--policy", help="Path to policy.yaml / tradegate.toml / JSON RiskConfig file.")
    p_proxy.add_argument(
        "--broker-profile",
        choices=BROKER_PROFILE_NAMES,
        default="generic",
        help="Broker MCP tool schema profile (default: generic).",
    )
    p_proxy.add_argument("--state-dir", help="Optional fallback state directory when --policy is omitted.")
    p_proxy.add_argument("--initial-cash", help="Shadow account equity/cash for sizing checks (default: 100000).")
    p_proxy.add_argument("--prices", help='Optional JSON map of reference prices, e.g. \'{"AAPL":"200"}\'.')
    p_proxy.add_argument(
        "upstream_cmd",
        nargs=argparse.REMAINDER,
        help="Upstream broker MCP command preceded by `--`, e.g. `-- uvx alpaca-mcp-server`.",
    )
    p_proxy.set_defaults(func=_cmd_proxy)

    p_demo = sub.add_parser("demo", help="Run a reproducible local end-to-end firewall demonstration.")
    p_demo.add_argument("--keep-dir", help="Optional directory to retain generated SQLite, state, and audit files.")
    p_demo.add_argument("--json", action="store_true", help="Output structured JSON report.")
    p_demo.set_defaults(func=_cmd_demo)

    p_mcp = sub.add_parser("mcp", help="Start the TradeGate MCP server over stdio.")
    p_mcp.add_argument("--config", help="Path to TOML/JSON/YAML RiskConfig file.")
    p_mcp.add_argument("--state-dir", help="Directory for durable risk state, kill switch, audit log, and paper DB.")
    p_mcp.add_argument(
        "--broker",
        choices=("local", "alpaca-paper"),
        help="Paper broker adapter to back the MCP server (default: local).",
    )
    p_mcp.add_argument("--initial-cash", help="Initial cash for the local paper broker (default: 100000).")
    p_mcp.set_defaults(func=_cmd_mcp)

    p_init = sub.add_parser(
        "init",
        help="Create a declarative policy.yaml preset or starter tradegate.toml risk policy.",
    )
    p_init.add_argument(
        "--preset",
        choices=PRESET_NAMES,
        help="Curated YAML policy preset pack (defaults output to policy.yaml).",
    )
    p_init.add_argument(
        "-o",
        "--output",
        default=None,
        help="Destination path (defaults to policy.yaml with --preset, else tradegate.toml).",
    )
    p_init.add_argument("--force", action="store_true", help="Overwrite an existing policy file.")
    p_init.set_defaults(func=_cmd_init)

    p_doctor = sub.add_parser(
        "doctor",
        help="Run local diagnostics and optional reproducible paper-only sample verification.",
    )
    p_doctor.add_argument("--config", help="Path to policy.yaml or tradegate.toml to validate.")
    p_doctor.add_argument("--state-dir", help="State directory containing audit.jsonl and kill_switch.json.")
    p_doctor.add_argument(
        "--verify",
        action="store_true",
        help="Run a reproducible local paper-only sample (LocalPaperBroker SQLite, zero credentials).",
    )
    p_doctor.add_argument("--json", action="store_true", help="Output diagnostics as JSON.")
    p_doctor.set_defaults(func=_cmd_doctor)

    p_ui = sub.add_parser("ui", help="Launch the interactive local Web UI backed by the live paper firewall.")
    p_ui.add_argument("--host", default="127.0.0.1", help="Bind host address (default: 127.0.0.1).")
    p_ui.add_argument("--port", type=int, default=None, help="Bind port (default: $PORT or 8790).")
    p_ui.add_argument(
        "--state-dir",
        help="Optional persistent directory for sandbox state, SQLite broker, kill switch, and audit.jsonl.",
    )
    p_ui.add_argument(
        "--multi-session",
        action="store_true",
        help="Isolate each browser visitor in its own temporary sandbox session (for hosted demos).",
    )
    p_ui.add_argument(
        "--max-sessions",
        type=int,
        default=64,
        help="Maximum concurrent visitor sandboxes in --multi-session mode (default: 64).",
    )
    p_ui.add_argument(
        "--session-ttl",
        type=int,
        default=1800,
        help="Idle TTL in seconds before evicting a visitor sandbox in --multi-session mode (default: 1800).",
    )
    p_ui.add_argument("--no-browser", action="store_true", help="Do not open a browser window automatically.")
    p_ui.set_defaults(func=_cmd_ui)

    p_export = sub.add_parser(
        "export-preflight",
        help="Write the read-only Order Preflight as one offline HTML file (no server or network needed).",
    )
    p_export.add_argument(
        "--output", "-o", required=True, help="Path of a new .html file to write (never overwritten)."
    )
    p_export.add_argument(
        "--revision",
        help="Full git commit SHA of this source to record in the file's stamp (optional).",
    )
    p_export.set_defaults(func=_cmd_export_preflight)

    p_saas = sub.add_parser(
        "saas",
        help="Operator tools for optional signed-in team workspaces (uses SAAS_DATABASE_URL).",
    )
    saas_sub = p_saas.add_subparsers(dest="saas_command", required=True)
    saas_sub.add_parser("migrate", help="Create or upgrade the team-workspace database schema.")
    p_metrics = saas_sub.add_parser(
        "metrics", help="Show opt-in, aggregate distinct active/returning account counts (no PII)."
    )
    p_metrics.add_argument("--days", type=int, default=28, help="Reporting window in days (default: 28).")
    p_feedback = saas_sub.add_parser("feedback", help="List recent in-app feedback (no identities).")
    p_feedback.add_argument("--limit", type=int, default=50, help="Maximum entries (default: 50).")
    p_saas.set_defaults(func=_cmd_saas)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except WorkspaceConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
