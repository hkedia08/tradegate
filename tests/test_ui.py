"""HTTP API and CLI tests for the interactive TradeGate Web UI (`tradegate ui`)."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tradegate.cli import build_parser
from tradegate.ui import create_ui_server


def _http_request(base_url: str, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    url = f"{base_url}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            if "application/json" in ctype:
                return resp.status, json.loads(raw.decode("utf-8"))
            return resp.status, raw.decode("utf-8")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, json.loads(raw.decode("utf-8"))


@pytest.fixture()
def ui_server(tmp_path: Path) -> Iterator[tuple[str, Path]]:
    state_dir = tmp_path / "ui_sandbox"
    server = create_ui_server(host="127.0.0.1", port=0, state_dir=state_dir)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", state_dir
    finally:
        server.shutdown()
        server.server_close()
        server.session.close()
        thread.join(timeout=5)


def test_ui_index_and_initial_state(ui_server: tuple[str, Path]) -> None:
    base_url, _ = ui_server

    status, html = _http_request(base_url, "GET", "/")
    assert status == 200
    assert "TRADEGATE" in html
    assert "EXECUTION FIREWALL" in html
    assert "cdn." not in html.lower()
    assert "fonts.googleapis.com" not in html.lower()

    status, state = _http_request(base_url, "GET", "/api/state")
    assert status == 200
    assert state["account"]["cash"] == "100000.00"
    assert state["account"]["equity"] == "100000.00"
    assert state["account"]["positions"] == []
    assert state["risk"]["kill_switch"]["active"] is False
    assert state["risk"]["position_cap_pct"] == 20.0
    assert state["audit"]["ok"] is True
    assert state["audit"]["records"] >= 2


def test_ui_custom_order_dry_run_and_submit(ui_server: tuple[str, Path]) -> None:
    base_url, _ = ui_server

    # Dry-run check should approve without mutating positions or cash
    status, dry = _http_request(
        base_url,
        "POST",
        "/api/order",
        {
            "action": "check",
            "symbol": "SPY",
            "side": "BUY",
            "quantity": 10,
            "client_order_id": "dry-spy-001",
            "order_type": "MARKET",
        },
    )
    assert status == 200
    assert dry["approved"] is True
    assert dry["verdict"] == "DRY_RUN_APPROVED"
    assert dry["latency_ms"] >= 0
    assert dry["state"]["account"]["positions"] == []
    assert dry["state"]["account"]["cash"] == "100000.00"

    # Real guarded submission executes fill via SQLite LocalPaperBroker
    status, sub = _http_request(
        base_url,
        "POST",
        "/api/order",
        {
            "action": "submit",
            "symbol": "SPY",
            "side": "BUY",
            "quantity": 10,
            "client_order_id": "live-spy-001",
            "order_type": "MARKET",
        },
    )
    assert status == 200
    assert sub["approved"] is True
    assert sub["submitted"] is True
    assert sub["verdict"] == "APPROVED_AND_FILLED"
    assert sub["fill"]["symbol"] == "SPY"
    assert sub["fill"]["quantity"] == 10
    assert len(sub["state"]["account"]["positions"]) == 1
    assert sub["state"]["account"]["positions"][0]["symbol"] == "SPY"
    assert sub["state"]["risk"]["daily_orders"] == 1

    # Invalid quantity returns 400
    status, err = _http_request(
        base_url,
        "POST",
        "/api/order",
        {"action": "submit", "symbol": "AAPL", "side": "BUY", "quantity": -5},
    )
    assert status == 400
    assert "quantity" in err["error"].lower()


def test_ui_all_seven_scenarios_and_kill_switch_and_reset(ui_server: tuple[str, Path]) -> None:
    base_url, state_dir = ui_server

    # 1. Valid buy
    status, r1 = _http_request(base_url, "POST", "/api/scenario/valid_buy", {})
    assert status == 200
    assert r1["verdict"] == "APPROVED_AND_FILLED"
    assert r1["approved"] is True
    assert r1["fill"]["quantity"] == 50
    assert r1["fill"]["symbol"] == "AAPL"

    # 2. Duplicate retry
    status, r2 = _http_request(base_url, "POST", "/api/scenario/duplicate_retry", {})
    assert status == 200
    assert r2["verdict"] == "BLOCKED"
    assert r2["approved"] is False
    assert any("duplicate" in reason.lower() for reason in r2["reasons"])

    # 3. Oversized hallucination -> monotone binary-search downsize to 49 MSFT
    status, r3 = _http_request(base_url, "POST", "/api/scenario/oversized_downsize", {})
    assert status == 200
    assert r3["verdict"] == "DOWNSIZED_AND_FILLED"
    assert r3["approved"] is True
    assert r3["requested_quantity"] == 200
    assert r3["adjusted_quantity"] == 49
    assert r3["fill"]["quantity"] == 49
    assert r3["state"]["risk"]["max_position_weight_pct"] <= 20.0

    # 4. Stale account snapshot (> 300s)
    status, r4 = _http_request(base_url, "POST", "/api/scenario/stale_snapshot", {})
    assert status == 200
    assert r4["verdict"] == "BLOCKED"
    assert r4["approved"] is False
    assert any("account snapshot" in reason.lower() for reason in r4["reasons"])

    # 5. NYSE holiday order (2026-07-03)
    status, r5 = _http_request(base_url, "POST", "/api/scenario/holiday_order", {})
    assert status == 200
    assert r5["verdict"] == "BLOCKED"
    assert r5["approved"] is False
    assert any("2026-07-03" in reason for reason in r5["reasons"])
    # Regular session clock must be restored after holiday scenario
    assert "2026-06-16" in r5["state"]["session"]["clock_ny"]

    # 6. Rogue fill latches kill switch on disk and blocks follow-up order
    status, r6 = _http_request(base_url, "POST", "/api/scenario/rogue_fill_kill_switch", {})
    assert status == 200
    assert r6["verdict"] == "LATCHED_AND_BLOCKED"
    assert r6["kill_switch_latched"] is True
    assert r6["approved"] is False
    assert r6["state"]["risk"]["kill_switch"]["active"] is True
    assert (state_dir / "kill_switch.json").exists()

    # 7. Audit tamper test verifies live chain intact & catches 1-byte edit on temp copy
    status, r7 = _http_request(base_url, "POST", "/api/scenario/tamper_audit", {})
    assert status == 200
    assert r7["verdict"] == "VERIFIED_AND_TAMPER_CAUGHT"
    assert r7["live_verification"]["ok"] is True
    assert r7["tampered_verification"]["ok"] is False
    assert any("hash mismatch" in p.lower() for p in r7["tampered_verification"]["problems"])
    assert not (state_dir / "audit.tampered.jsonl").exists()

    # Audit verify endpoint confirms intact chain
    status, rv = _http_request(base_url, "POST", "/api/audit/verify", {})
    assert status == 200
    assert rv["verification"]["ok"] is True

    # Release kill switch rejects short reason (< 5 chars), succeeds with valid reason
    status, bad_rel = _http_request(
        base_url, "POST", "/api/kill-switch/release", {"reason": "ok", "actor": "operator"}
    )
    assert status == 400
    assert "error" in bad_rel

    status, rel = _http_request(
        base_url,
        "POST",
        "/api/kill-switch/release",
        {"reason": "Broker reconciled after test", "actor": "operator"},
    )
    assert status == 200
    assert rel["kill_switch"]["active"] is False
    assert rel["state"]["risk"]["kill_switch"]["active"] is False

    # Trip kill switch via operator endpoint
    status, trip = _http_request(
        base_url,
        "POST",
        "/api/kill-switch/trip",
        {"reason": "Desk drill halt", "actor": "risk-lead"},
    )
    assert status == 200
    assert trip["kill_switch"]["active"] is True
    assert trip["state"]["risk"]["kill_switch"]["active"] is True

    # Reset restores clean $100k sandbox
    status, reset = _http_request(base_url, "POST", "/api/reset", {})
    assert status == 200
    assert reset["ok"] is True
    assert reset["state"]["account"]["cash"] == "100000.00"
    assert reset["state"]["account"]["positions"] == []
    assert reset["state"]["risk"]["kill_switch"]["active"] is False
    assert reset["state"]["audit"]["ok"] is True

    # Unknown scenario / route returns 404
    status, not_found = _http_request(base_url, "POST", "/api/scenario/does_not_exist", {})
    assert status == 404
    assert "error" in not_found


def test_cli_ui_argument_parsing() -> None:
    parser = build_parser()
    args = parser.parse_args(["ui", "--host", "127.0.0.1", "--port", "9001", "--state-dir", "./tmp_ui", "--no-browser"])
    assert args.command == "ui"
    assert args.host == "127.0.0.1"
    assert args.port == 9001
    assert args.state_dir == "./tmp_ui"
    assert args.no_browser is True
