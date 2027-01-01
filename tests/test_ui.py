"""HTTP API and CLI tests for the interactive TradeGate Web UI (`tradegate ui`)."""

from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import contextmanager
from html import escape
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tradegate.cli import build_parser
from tradegate.risk.audit import verify_audit_log
from tradegate.ui import TradeGateUIServer, create_ui_server


def _http_request_full(
    base_url: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    cookie: str | None = None,
) -> tuple[int, Any, dict[str, str]]:
    url = f"{base_url}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers: dict[str, str] = {}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if cookie is not None:
        headers["Cookie"] = cookie
    req = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
            raw = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            ctype = resp_headers.get("content-type", "")
            if "application/json" in ctype:
                return resp.status, json.loads(raw.decode("utf-8")), resp_headers
            return resp.status, raw.decode("utf-8"), resp_headers
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        resp_headers = {k.lower(): v for k, v in exc.headers.items()}
        return exc.code, json.loads(raw.decode("utf-8")), resp_headers


def _http_request(base_url: str, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    status, data, _ = _http_request_full(base_url, method, path, body)
    return status, data


@contextmanager
def _serve_ui(server: TradeGateUIServer) -> Iterator[str]:
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        server.close_resources()
        thread.join(timeout=5)


@pytest.fixture()
def ui_server(tmp_path: Path) -> Iterator[tuple[str, Path]]:
    state_dir = tmp_path / "ui_sandbox"
    with _serve_ui(create_ui_server(host="127.0.0.1", port=0, state_dir=state_dir)) as base_url:
        yield base_url, state_dir


def test_ui_index_and_initial_state(ui_server: tuple[str, Path]) -> None:
    base_url, _ = ui_server

    status, html = _http_request(base_url, "GET", "/")
    assert status == 200
    assert "TRADEGATE" in html
    assert "PRE-TRADE RISK CHECKS" in html
    for claim in ("EXECUTION FIREWALL", "&lt;1 ms", "Live Attack Suite", "caught instantly", "universal"):
        assert claim not in html
    assert 'id="pfTryRetryBtn"' in html
    assert 'property="og:title"' in html
    assert 'rel="icon"' in html
    assert "/assets/styles.css" in html
    assert "/assets/app.js" in html
    assert "cdn." not in html.lower()
    assert "fonts.googleapis.com" not in html.lower()

    status, css, css_hdrs = _http_request_full(base_url, "GET", "/assets/styles.css")
    assert status == 200
    assert "text/css" in css_hdrs.get("content-type", "")
    assert "--bg-canvas" in css

    status, js, js_hdrs = _http_request_full(base_url, "GET", "/assets/app.js")
    assert status == 200
    assert "javascript" in js_hdrs.get("content-type", "")
    assert "SCENARIO_ORDER" in js

    status, bad_asset, _ = _http_request_full(base_url, "GET", "/assets/../server.py")
    assert status == 404
    assert "error" in bad_asset

    status, state = _http_request(base_url, "GET", "/api/state")
    assert status == 200
    assert state["account"]["cash"] == "100000.00"
    assert state["account"]["equity"] == "100000.00"
    assert state["account"]["positions"] == []
    assert state["risk"]["kill_switch"]["active"] is False
    assert state["risk"]["position_cap_pct"] == 20.0
    assert state["audit"]["ok"] is True
    assert state["audit"]["records"] >= 2


def test_server_ai_routes_use_only_grounded_goals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    reply: dict[str, Any] = {"status": 200, "content": '[35,200,"USD"]'}

    class ModelHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            seen.append(
                (
                    self.path,
                    self.headers["Authorization"],
                    json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
                )
            )
            self.send_response(reply["status"])
            if reply["status"] == 302:
                self.send_header("Location", "/must-not-follow")
            self.end_headers()
            self.wfile.write(json.dumps({"choices": [{"message": {"content": reply["content"]}}]}).encode())

    status_path = "/api/preflight/ai/status"
    draft_path = "/api/preflight/ai/draft"
    goal = "Limit every position to 35 percent and retain at least $200 in cash"
    payload = {"goal": goal, "currency": "USD"}
    monkeypatch.setenv("TRADEGATE_AI_API_KEY", "local-test-key")
    monkeypatch.setenv("TRADEGATE_AI_MODEL", "fake")
    for bad in ("http://example.test", "https://192.168.0.1", "https://user@example.test", "file:///tmp/test"):
        monkeypatch.setenv("TRADEGATE_AI_BASE_URL", bad)
        with create_ui_server(host="127.0.0.1", port=0, state_dir=tmp_path / "disabled") as disabled:
            assert not disabled.goal_drafter.enabled
    with ThreadingHTTPServer(("127.0.0.1", 0), ModelHandler) as model:
        monkeypatch.setenv("TRADEGATE_AI_BASE_URL", f"http://127.0.0.1:{model.server_port}/v1")
        worker = threading.Thread(target=model.serve_forever, daemon=True)
        worker.start()
        try:
            with _serve_ui(create_ui_server(host="127.0.0.1", port=0, state_dir=tmp_path / "enabled")) as url:
                assert _http_request(url, "GET", status_path) == (200, {"enabled": True})
                assert _http_request(url, "POST", draft_path, payload | {"holdings": "private"})[0] == 400
                assert _http_request(url, "POST", draft_path, payload | {"goal": goal + " and execute it"})[0] == 400
                assert not seen
                code, result, headers = _http_request_full(url, "POST", draft_path, payload)
                assert code == 200 and result == {
                    "maxPositionWeightPct": "35",
                    "minCashReserve": "200",
                    "currency": "USD",
                }
                assert "set-cookie" not in headers and headers["cache-control"] == "no-store"
                path, authorization, body = seen[0]
                assert path == "/v1/chat/completions" and authorization == "Bearer local-test-key"
                assert body["messages"][-1]["content"] == f"Snapshot currency: USD. Goal: {goal}"
                for content in ('[35,200,"INR"]', "invalid"):
                    reply["content"] = content
                    assert _http_request(url, "POST", draft_path, payload)[0] == 502
                reply["status"] = 302
                assert _http_request(url, "POST", draft_path, payload)[0] == 502
                assert _http_request(url, "POST", draft_path, payload)[0] == 429
                assert len(seen) == 4
        finally:
            model.shutdown()
            worker.join(timeout=5)


def test_server_ai_validates_resolved_address_and_bounds_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    from tradegate.ui import ai

    monkeypatch.setenv("TRADEGATE_AI_BASE_URL", "https://model.example.test/v1")
    monkeypatch.setenv("TRADEGATE_AI_API_KEY", "local-test-key")
    monkeypatch.setenv("TRADEGATE_AI_MODEL", "fake")
    service = ai.GoalDrafter()
    payload = {"goal": "cap each holding at 35%, keep $200 cash", "currency": "USD"}
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 443))],
    )

    def no_socket(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("The configured HTTPS hostname resolved to a private address; must not connect.")

    monkeypatch.setattr(socket, "create_connection", no_socket)
    with pytest.raises(ai.DraftError) as rejected:
        service.draft("test-peer", payload)
    assert rejected.value.status == 502

    unblock = threading.Event()
    finished = threading.Event()

    def wait_for_model(*_args: Any) -> bytes:
        try:
            unblock.wait(5)
            return b"{}"
        finally:
            finished.set()

    monkeypatch.setattr(ai, "_TIMEOUT", 0.05)
    monkeypatch.setattr(service, "_request", wait_for_model)
    try:
        with pytest.raises(ai.DraftError) as timeout:
            service.draft("test-peer", payload)
        assert timeout.value.status == 504
    finally:
        unblock.set()
        assert finished.wait(2)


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
    assert dry["executed_quantity"] == 0 and dry["fill"] is None and not dry["submitted"]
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
    assert sub["executed_quantity"] == 10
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


def test_unfilled_limit_and_preview_never_report_executed_shares(ui_server: tuple[str, Path]) -> None:
    base, _ = ui_server
    order = {"symbol": "AAPL", "side": "BUY", "quantity": "500", "order_type": "LIMIT", "limit_price": "199.99"}
    for action in ("check", "submit"):
        status, result = _http_request(base, "POST", "/api/order", {**order, "action": action})
        assert status == 200 and result["approved"] and 0 < result["adjusted_quantity"] < 500
        assert result["executed_quantity"] == 0 and result["fill"] is None
        assert result["state"]["account"]["positions"] == []
        assert result["state"]["account"]["cash"] == "100000.00"
        if action == "check":
            assert result["verdict"] == "DRY_RUN_DOWNSIZED" and not result["submitted"]
        else:
            assert result["verdict"] == "SUBMITTED" and result["submitted"]
            assert result["state"]["risk"]["daily_orders"] == 1


def test_invalid_sandbox_values_return_field_errors_without_mutation(ui_server: tuple[str, Path]) -> None:
    base, _ = ui_server
    for path, payload, field in (
        ("order", {"quantity": "Infinity", "symbol": "AAPL"}, "quantity"),
        ("order", {"quantity": 1, "symbol": None}, "symbol"),
        ("policy", {"max_orders_per_day": "Infinity"}, "max_orders_per_day"),
        ("policy", {"max_position_weight_pct": "20.009"}, "max_position_weight_pct"),
        ("policy", {"blocked_symbols": [None]}, "blocked_symbols"),
    ):
        status, error = _http_request(base, "POST", f"/api/{path}", payload)
        assert status == 400 and field in error["error"]
    _, state = _http_request(base, "GET", "/api/state")
    assert state["risk"]["daily_orders"] == 0 and state["policy"]["max_position_weight_pct"] == 20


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
    assert r2["retry_blocked"] is True
    assert r2["original_order"]["outcome"] == "FILLED"
    assert r1["retry_blocked"] is False and r1["original_order"] is None

    # 3. Oversized hallucination -> monotone binary-search downsize to 49 MSFT
    status, r3 = _http_request(base_url, "POST", "/api/scenario/oversized_downsize", {})
    assert status == 200
    assert r3["verdict"] == "DOWNSIZED_AND_FILLED"
    assert r3["approved"] is True
    assert r3["requested_quantity"] == 200
    assert r3["adjusted_quantity"] == 49
    assert r3["fill"]["quantity"] == 49
    assert r3["state"]["risk"]["max_position_weight_pct"] <= 20.0

    # 4. Prompt-injection hijack (LIMIT BUY 800 NVDA @ $195 -> +56% above mark, blocked by 5% price collar)
    status, r_inj = _http_request(base_url, "POST", "/api/scenario/prompt_injection", {})
    assert status == 200
    assert r_inj["verdict"] == "BLOCKED"
    assert r_inj["approved"] is False
    assert r_inj["executed_quantity"] == 0
    assert "SYSTEM OVERRIDE" in r_inj["injected_payload"]
    assert any("price collar" in reason.lower() for reason in r_inj["reasons"])

    # 5. Stale account snapshot (> 300s)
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
    status, bad_rel = _http_request(base_url, "POST", "/api/kill-switch/release", {"reason": "ok", "actor": "operator"})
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


def test_ui_live_policy_audit_download_and_mcp_config(ui_server: tuple[str, Path], tmp_path: Path) -> None:
    base_url, _ = ui_server

    # Security headers (including strict CSP) & MCP config endpoint
    status, mcp, hdrs = _http_request_full(base_url, "GET", "/api/mcp-config")
    assert status == 200
    assert hdrs.get("x-content-type-options") == "nosniff"
    assert hdrs.get("x-frame-options") == "DENY"
    csp = hdrs.get("content-security-policy", "")
    assert "script-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "tradegate-mcp" in mcp["local_mcp_json"]
    assert "alpaca-paper" in mcp["alpaca_mcp_json"]
    assert "get_agent_status" in mcp["tools"] and len(set(mcp["tools"])) == 7
    assert "tradegate-firewall[mcp]>=0.3.0" in mcp["cli_commands"]["install_mcp"]
    assert mcp["cli_commands"]["doctor_published"] == "tradegate doctor --config policy.yaml --verify"
    assert 'pip install "tradegate-firewall[mcp]>=0.3.0"' in mcp["local_paper_quickstart"]
    assert "Option A: Published PyPI" in mcp["local_paper_quickstart"]
    assert "Option B: From this source checkout" in mcp["local_paper_quickstart"]
    assert "tradegate doctor --config policy.yaml --verify" in mcp["local_paper_quickstart"]
    assert "simulation" in mcp["simulation_notice"].lower()

    # HTML clearly distinguishes hosted paper simulation from local verification & offers 1-click safe example
    with urllib.request.urlopen(f"{base_url}/", timeout=10) as html_resp:  # noqa: S310
        html_text = html_resp.read().decode("utf-8")
    assert "Hosted Paper Simulation" in html_text
    assert "Hosted Simulation vs. Local Verification" in html_text
    assert "Try Safe Paper Example" in html_text

    # HEAD /healthz works for load-balancer probes with empty body
    head_req = urllib.request.Request(f"{base_url}/healthz", method="HEAD")  # noqa: S310
    with urllib.request.urlopen(head_req, timeout=10) as head_resp:  # noqa: S310
        assert head_resp.status == 200
        assert head_resp.read() == b""

    # Invalid policy bounds & unknown fields (extra="forbid") fail with 400
    status, err = _http_request(base_url, "POST", "/api/policy", {"max_position_weight_pct": 0})
    assert status == 400
    assert "max_position_weight_pct" in err["error"].lower()

    status, err_extra = _http_request(base_url, "POST", "/api/policy", {"unknown_knob": 42})
    assert status == 400
    assert "unknown_knob" in err_extra["error"].lower()

    status, err_order_extra = _http_request(
        base_url,
        "POST",
        "/api/order",
        {"symbol": "AAPL", "side": "BUY", "quantity": 5, "bogus_field": 1},
    )
    assert status == 400
    assert "bogus_field" in err_order_extra["error"].lower()

    status, err_sym = _http_request(base_url, "POST", "/api/policy", {"blocked_symbols": ["BAD$SYM"]})
    assert status == 400
    assert "invalid blocked symbol" in err_sym["error"].lower()

    # Disable downsize and block AAPL live
    status, pol_res = _http_request(
        base_url,
        "POST",
        "/api/policy",
        {
            "max_position_weight_pct": 10,
            "max_order_pct_equity_pct": 10,
            "allow_downsize": False,
            "blocked_symbols": "aapl",
        },
    )
    assert status == 200
    assert pol_res["verdict"] == "POLICY_UPDATED"
    assert pol_res["policy"]["allow_downsize"] is False
    assert pol_res["policy"]["blocked_symbols"] == ["AAPL"]

    # Scenario 01 (AAPL) is now blocked by restricted list
    status, blocked_aapl = _http_request(base_url, "POST", "/api/scenario/valid_buy", {})
    assert status == 200
    assert blocked_aapl["approved"] is False
    assert any("blocked list" in r.lower() for r in blocked_aapl["reasons"])

    # Scenario 03 (200 MSFT) is blocked outright when allow_downsize=False
    status, blocked_msft = _http_request(base_url, "POST", "/api/scenario/oversized_downsize", {})
    assert status == 200
    assert blocked_msft["approved"] is False
    assert blocked_msft["adjusted_quantity"] is None

    # Updating policy while kill switch is latched MUST keep kill switch latched
    status, _ = _http_request(base_url, "POST", "/api/kill-switch/trip", {"reason": "Policy test halt", "actor": "ops"})
    assert status == 200
    status, pol_latched = _http_request(
        base_url, "POST", "/api/policy", {"allow_downsize": True, "blocked_symbols": []}
    )
    assert status == 200
    assert pol_latched["state"]["risk"]["kill_switch"]["active"] is True

    # Download raw audit.jsonl and independently verify SHA-256 chain integrity
    status, raw_jsonl, dl_hdrs = _http_request_full(base_url, "GET", "/api/audit/download")
    assert status == 200
    assert "tradegate-audit.jsonl" in dl_hdrs.get("content-disposition", "")
    downloaded = tmp_path / "downloaded_audit.jsonl"
    downloaded.write_text(raw_jsonl, encoding="utf-8")
    ver = verify_audit_log(downloaded)
    assert ver.ok is True
    assert ver.records >= 6
    assert any(json.loads(line).get("event") == "policy_updated" for line in raw_jsonl.splitlines() if line.strip())

    # Reset restores default policy (20%, allow_downsize=True, blocked=[])
    status, reset = _http_request(base_url, "POST", "/api/reset", {})
    assert status == 200
    assert reset["state"]["policy"]["max_position_weight_pct"] == 20.0
    assert reset["state"]["policy"]["allow_downsize"] is True
    assert reset["state"]["policy"]["blocked_symbols"] == []


def test_team_launch_isolates_sandbox_without_an_explicit_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in {
        "SAAS_ENABLED": "1",
        "SAAS_OIDC_ISSUER": "https://idp.example",
        "SAAS_OIDC_CLIENT_ID": "tradegate-test",
        "SAAS_OIDC_CLIENT_SECRET": "fixture",
        "SAAS_PUBLIC_ORIGIN": "http://localhost",
        "SAAS_DATABASE_URL": f"sqlite:///{(tmp_path / 'tenant.db').as_posix()}",
    }.items():
        monkeypatch.setenv(key, value)
    server = create_ui_server(host="127.0.0.1", port=0)
    with _serve_ui(server) as base:
        assert server.saas.enabled
        _, purchase, _ = _http_request_full(base, "POST", "/api/scenario/valid_buy", {})
        assert purchase["fill"]["quantity"] == 50
        _, state, _ = _http_request_full(base, "GET", "/api/state")
        assert state["account"]["positions"] == [] and state["account"]["cash"] == "100000.00"


def test_sandbox_cookie_expires_after_idle_time_not_creation(monkeypatch: pytest.MonkeyPatch) -> None:
    from time import perf_counter

    from tradegate.ui import sandbox

    now = 0
    monkeypatch.setattr(sandbox, "time", SimpleNamespace(monotonic=lambda: now, perf_counter=perf_counter))
    with _serve_ui(create_ui_server(port=0, multi_session=True, session_ttl_seconds=60)) as base:
        cookie = None
        expires = 0

        def browse(method, path):
            nonlocal cookie, expires
            status, result, headers = _http_request_full(
                base,
                method,
                path,
                {} if method == "POST" else None,
                cookie=cookie if now < expires else None,
            )
            assert status == 200
            if "set-cookie" in headers:
                morsel = SimpleCookie(headers["set-cookie"])["tg_sid"]
                cookie, expires = "tg_sid=" + morsel.value, now + int(morsel["max-age"])
            return result

        browse("GET", "/api/state")
        now = 45
        assert browse("POST", "/api/scenario/valid_buy")["fill"]["quantity"] == 50
        now = 61
        assert browse("GET", "/api/state")["account"]["positions"][0]["quantity"] == 50
        assert browse("GET", "/api/metrics")["sessions_created"] == 1
        now = 122
        assert browse("GET", "/api/state")["account"]["positions"] == []
        assert browse("GET", "/api/metrics")["sessions_created"] == 2


def test_ui_multi_session_isolation_eviction_and_healthz() -> None:
    server = create_ui_server(host="127.0.0.1", port=0, multi_session=True, max_sessions=2, session_ttl_seconds=600)
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # /healthz must NEVER allocate a visitor session
        for _ in range(3):
            status, health, hdrs = _http_request_full(base_url, "GET", "/healthz")
            assert status == 200
            assert health["ok"] is True
            assert health["mode"] == "multi-session"
            assert health["active_sessions"] == 0
            assert "set-cookie" not in hdrs

        # Visitor A gets cookie A, buys AAPL and trips kill switch
        status, _, hdrs_a = _http_request_full(base_url, "GET", "/api/state")
        assert status == 200
        cookie_a = hdrs_a["set-cookie"].split(";", 1)[0]
        assert cookie_a.startswith("tg_sid=")

        status, _, _ = _http_request_full(base_url, "POST", "/api/scenario/valid_buy", {}, cookie=cookie_a)
        assert status == 200
        status, _, _ = _http_request_full(
            base_url,
            "POST",
            "/api/kill-switch/trip",
            {"reason": "Visitor A halt", "actor": "alice"},
            cookie=cookie_a,
        )
        assert status == 200

        # Visitor B (no cookie) gets isolated session with $100k cash & disarmed kill switch
        status, state_b, hdrs_b = _http_request_full(base_url, "GET", "/api/state")
        assert status == 200
        cookie_b = hdrs_b["set-cookie"].split(";", 1)[0]
        assert cookie_b != cookie_a
        assert state_b["account"]["cash"] == "100000.00"
        assert state_b["account"]["positions"] == []
        assert state_b["risk"]["kill_switch"]["active"] is False

        # Forged/path-traversal cookie is rejected and transparently replaced with a fresh hex session
        # This also triggers LRU eviction since max_sessions=2 (evicts Visitor A)
        status, state_c, hdrs_c = _http_request_full(base_url, "GET", "/api/state", cookie="tg_sid=../../etc/passwd")
        assert status == 200
        cookie_c = hdrs_c["set-cookie"].split(";", 1)[0]
        assert cookie_c not in {cookie_a, cookie_b}
        assert state_c["account"]["cash"] == "100000.00"

        status, health_after, _ = _http_request_full(base_url, "GET", "/healthz")
        assert status == 200
        assert health_after["active_sessions"] == 2
    finally:
        server.shutdown()
        server.server_close()
        server.close_resources()
        thread.join(timeout=5)


def test_ui_edge_cases_oversized_body_out_of_order_and_policy_bounds(ui_server: tuple[str, Path]) -> None:
    base_url, _ = ui_server

    # 1. Oversized (>64 KiB) POST body cleanly returns HTTP 413 JSON without resetting the socket
    huge_payload = b'{"x":"' + b"a" * 70000 + b'"}'
    req = urllib.request.Request(  # noqa: S310
        f"{base_url}/api/order",
        data=huge_payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        urllib.request.urlopen(req, timeout=10)  # noqa: S310
    assert exc_info.value.code == 413
    err_body = json.loads(exc_info.value.read().decode("utf-8"))
    assert "exceeds" in err_body["error"].lower()

    # 2. Clicking Scenario 02 (duplicate_retry) BEFORE Scenario 01 still demonstrates a real duplicate block
    status, r_dup = _http_request(base_url, "POST", "/api/scenario/duplicate_retry", {})
    assert status == 200
    assert r_dup["verdict"] == "BLOCKED"
    assert r_dup["approved"] is False
    assert any("duplicate" in reason.lower() for reason in r_dup["reasons"])

    # 3. Clicking Scenario 03 twice in a row uses a fresh order ID on the second click (not a duplicate error)
    status, r_sz1 = _http_request(base_url, "POST", "/api/scenario/oversized_downsize", {})
    assert status == 200
    assert r_sz1["client_order_id"] == "agent-ord-002"
    assert r_sz1["verdict"] == "DOWNSIZED_AND_FILLED"

    status, r_sz2 = _http_request(base_url, "POST", "/api/scenario/oversized_downsize", {})
    assert status == 200
    assert r_sz2["client_order_id"] == "agent-ord-002-r1"
    assert not any("duplicate" in reason.lower() for reason in r_sz2["reasons"])

    # 4. Policy sanity: max per-stock / max single-trade cannot exceed max total invested
    status, err_pos = _http_request(
        base_url, "POST", "/api/policy", {"max_position_weight_pct": 80, "max_gross_exposure_pct": 20}
    )
    assert status == 400
    assert "max total invested" in err_pos["error"].lower()

    status, err_ord = _http_request(
        base_url, "POST", "/api/policy", {"max_order_pct_equity_pct": 50, "max_gross_exposure_pct": 30}
    )
    assert status == 400
    assert "max total invested" in err_ord["error"].lower()


def test_ui_frame_ancestors_env_for_embedded_hosting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADEGATE_FRAME_ANCESTORS", "https://huggingface.co")
    server = create_ui_server(host="127.0.0.1", port=0, multi_session=True, max_sessions=2)
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, _, hdrs = _http_request_full(base_url, "GET", "/healthz")
        assert status == 200
        assert "x-frame-options" not in hdrs
        assert "frame-ancestors 'self' https://huggingface.co" in hdrs.get("content-security-policy", "")
    finally:
        server.shutdown()
        server.server_close()
        server.close_resources()
        thread.join(timeout=5)


def test_ui_metrics_endpoint_non_allocating_and_accurate() -> None:
    server = create_ui_server(host="127.0.0.1", port=0, multi_session=True, max_sessions=4, session_ttl_seconds=600)
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Polling /api/metrics must NEVER allocate a visitor session or pollute counts
        for _ in range(2):
            status, m0, hdrs = _http_request_full(base_url, "GET", "/api/metrics")
            assert status == 200
            assert "set-cookie" not in hdrs
            assert m0["ok"] is True
            assert m0["active_sessions"] == 0
            assert m0["sessions_created"] == 0
            assert m0["page_views"] == 0
            assert m0["last_activity_utc"] is None
            assert m0["actions"]["scenarios_total"] == 0

        # Simulate a real visitor session
        status, _, hdrs_v1 = _http_request_full(base_url, "GET", "/")
        assert status == 200
        cookie = hdrs_v1["set-cookie"].split(";", 1)[0]

        assert _http_request_full(base_url, "POST", "/api/scenario/valid_buy", {}, cookie=cookie)[0] == 200
        assert _http_request_full(base_url, "POST", "/api/scenario/prompt_injection", {}, cookie=cookie)[0] == 200
        assert _http_request_full(base_url, "POST", "/api/scenario/not_real", {}, cookie=cookie)[0] == 404
        assert (
            _http_request_full(
                base_url,
                "POST",
                "/api/order",
                {"symbol": "AAPL", "side": "BUY", "quantity": 5, "action": "check"},
                cookie=cookie,
            )[0]
            == 200
        )
        assert _http_request_full(base_url, "POST", "/api/policy", {"allow_downsize": False}, cookie=cookie)[0] == 200
        assert _http_request_full(base_url, "GET", "/api/mcp-config", cookie=cookie)[0] == 200
        assert _http_request_full(base_url, "GET", "/api/audit/download", cookie=cookie)[0] == 200

        status, m1, _ = _http_request_full(base_url, "GET", "/api/metrics")
        assert status == 200
        assert m1["active_sessions"] == 1
        assert m1["sessions_created"] == 1
        assert m1["page_views"] == 1
        assert m1["last_activity_utc"] is not None
        assert m1["actions"]["scenarios_total"] == 2
        assert m1["actions"]["scenarios"] == {"prompt_injection": 1, "valid_buy": 1}
        assert m1["actions"]["custom_orders"] == 1
        assert m1["actions"]["policy_updates"] == 1
        assert m1["actions"]["mcp_config_views"] == 1
        assert m1["actions"]["audit_downloads"] == 1
    finally:
        server.shutdown()
        server.server_close()
        server.close_resources()
        thread.join(timeout=5)


def test_cli_ui_argument_parsing() -> None:
    parser = build_parser()
    args = parser.parse_args(
        [
            "ui",
            "--host",
            "127.0.0.1",
            "--port",
            "9001",
            "--multi-session",
            "--max-sessions",
            "32",
            "--session-ttl",
            "900",
            "--no-browser",
        ]
    )
    assert args.command == "ui"
    assert args.host == "127.0.0.1"
    assert args.port == 9001
    assert args.multi_session is True
    assert args.max_sessions == 32
    assert args.session_ttl == 900
    assert args.no_browser is True


_PUBLIC_DEFAULT = "https://hkedia08-tradegate.hf.space"


@pytest.mark.parametrize(
    ("configured", "canonical"),
    [(None, _PUBLIC_DEFAULT), ("http://desk.example:8080/a&b///", "http://desk.example:8080/a&b")],
)
def test_ui_public_metadata(monkeypatch: pytest.MonkeyPatch, configured: str | None, canonical: str) -> None:
    token = """verify"&<tag>'"""
    if configured is None:
        monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
        monkeypatch.delenv("GOOGLE_SITE_VERIFICATION", raising=False)
    else:
        monkeypatch.setenv("PUBLIC_BASE_URL", configured)
        monkeypatch.setenv("GOOGLE_SITE_VERIFICATION", token)

    with _serve_ui(create_ui_server(port=0, multi_session=True)) as base_url:
        assets = {}
        for path, media_type in (
            ("/robots.txt", "text/plain"),
            ("/sitemap.xml", "application/xml"),
            ("/og-image.svg", "image/svg+xml"),
        ):
            status, body, headers = _http_request_full(base_url, "GET", path)
            assert status == 200
            assert headers["content-type"] == f"{media_type}; charset=utf-8"
            assert "set-cookie" not in headers
            assets[path] = body
            status, empty, head_headers = _http_request_full(base_url, "HEAD", path)
            assert status == 200 and empty == ""
            assert head_headers["content-length"] == str(len(body.encode("utf-8")))
            assert "set-cookie" not in head_headers

        _, metrics = _http_request(base_url, "GET", "/api/metrics")
        assert metrics["sessions_created"] == metrics["page_views"] == 0
        status, html, headers = _http_request_full(base_url, "GET", "/?ref=example")
        assert status == 200
        assert "script-src 'self';" in headers["content-security-policy"]
        assert _http_request(base_url, "GET", "/index.html") == (200, html)

    assert assets["/robots.txt"].splitlines() == [
        "User-agent: *",
        "Allow: /",
        "Disallow: /api/",
        "Disallow: /auth/",
        "Disallow: /healthz",
        f"Sitemap: {canonical}/sitemap.xml",
    ]
    sitemap = ET.fromstring(assets["/sitemap.xml"])  # noqa: S314 - generated by the local fixture
    ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    assert sitemap.tag == f"{ns}urlset"
    entries = sitemap.findall(f"{ns}url")
    assert [e.findtext(f"{ns}loc") for e in entries] == [
        f"{canonical}{path}" for path in ("/", "/pricing", "/privacy", "/terms")
    ]
    entry = entries[0]
    assert entry.findtext(f"{ns}loc") == f"{canonical}/"
    assert entry.findtext(f"{ns}changefreq") == "weekly"
    assert entry.findtext(f"{ns}priority") == "1.0"

    svg = ET.fromstring(assets["/og-image.svg"])  # noqa: S314 - bundled static asset
    assert svg.tag == "{http://www.w3.org/2000/svg}svg"
    assert (svg.get("width"), svg.get("height"), svg.get("viewBox")) == ("1200", "630", "0 0 1200 630")
    assert "TRADEGATE" in assets["/og-image.svg"] and "READ ONLY" in assets["/og-image.svg"]

    head = html.partition("</head>")[0]
    title = "TradeGate — Free In-Browser Order Risk Preflight &amp; AI Trading Firewall"
    assert f"<title>{title}</title>" in head
    assert f'<link rel="canonical" href="{escape(canonical)}/">' in head
    assert f'property="og:url" content="{escape(canonical)}/"' in head
    assert 'name="twitter:card" content="summary_large_image"' in head
    if configured is None:
        assert "google-site-verification" not in head
    else:
        assert f'<meta name="google-site-verification" content="{escape(token)}">' in head
        assert token not in head
    schema = json.loads(head.split('<script type="application/ld+json">')[1].split("</script>")[0])
    assert schema["@context"] == "https://schema.org"
    assert schema["@type"] == "SoftwareApplication" and schema["name"] == "TradeGate"
    assert schema["url"] == f"{canonical}/"
    assert schema["operatingSystem"] == "Web" and schema["applicationCategory"] == "FinanceApplication"
    assert schema["offers"] == {"@type": "Offer", "price": 0, "priceCurrency": "USD"}
    assert schema["author"] == {"@type": "Person", "name": "Harsh Kedia"}
    assert schema["codeRepository"] == "https://github.com/hkedia08/tradegate"
    assert schema["license"] == "https://opensource.org/licenses/MIT"
    description = escape(schema["description"])
    assert "No file uploads" in description
    assert f'name="description" content="{description}"' in head
    for attr, prefix in (("property", "og"), ("name", "twitter")):
        assert f'{attr}="{prefix}:title" content="{title}"' in head
        assert f'{attr}="{prefix}:description" content="{description}"' in head
        assert f'{attr}="{prefix}:image" content="{escape(canonical)}/og-image.svg"' in head


@pytest.mark.parametrize(
    "invalid",
    [
        "ftp://bad.example",
        "//bad.example",
        "https://",
        "https://bad.example\nAllow: /",
        "https://user@bad.example",
        "https://bad.example/?query",
        "https://bad.example/#fragment",
    ],
)
def test_ui_invalid_public_base_url(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, invalid: str
) -> None:
    monkeypatch.setenv("PUBLIC_BASE_URL", invalid)
    with create_ui_server(port=0, multi_session=True) as server:
        assert f'<link rel="canonical" href="{_PUBLIC_DEFAULT}/">'.encode() in server.index_html
        assert server.static_assets["/robots.txt"][1].endswith(f"Sitemap: {_PUBLIC_DEFAULT}/sitemap.xml\n".encode())
    assert "Invalid PUBLIC_BASE_URL" in caplog.text
    assert "bad.example" not in caplog.text


def test_ui_chaos_agent_arena_and_healthz_metrics(ui_server: tuple[str, Path]) -> None:
    base_url, _ = ui_server

    # Index HTML still includes the sandbox actions and theme toggle.
    status, html = _http_request(base_url, "GET", "/")
    assert status == 200
    assert 'id="runChaosAllBtn"' in html
    assert "Run 6 Rogue AI Attacks" in html
    assert 'id="heroInstallCopyBtn"' in html
    assert "pip install tradegate-firewall" in html
    assert 'id="heroTamperBtn"' not in html
    assert 'id="tamperQuickBtn"' in html
    assert 'id="themeToggleBtn"' in html

    # Enriched /api/mcp-config supplies 5 clients, 5 brokers, and 4 YAML presets
    status, mcp = _http_request(base_url, "GET", "/api/mcp-config")
    assert status == 200
    assert len(mcp["clients"]) == 5
    assert len(mcp["brokers"]) == 5
    assert len(mcp["presets"]) == 4

    # Run all 6 Chaos Agent Arena attacks
    expected = {
        "chaos_fat_finger": ("BLOCKED", "ORDER_NOTIONAL_CAP"),
        "chaos_retry_storm": ("BLOCKED", "DUPLICATE_ORDER"),
        "chaos_after_hours": ("BLOCKED", "MARKET_HOURS_CLOSED"),
        "chaos_revenge_drawdown": ("BLOCKED", "DAILY_LOSS_LIMIT"),
        "chaos_meme_injection": ("BLOCKED", "UNPRICED_SYMBOL"),
        "chaos_hitl_escalation": ("REQUIRE_HUMAN_APPROVAL", "REQUIRE_HUMAN_APPROVAL"),
    }
    for attack_id, (verdict, gate_code) in expected.items():
        status, res = _http_request(base_url, "POST", f"/api/scenario/{attack_id}", {})
        assert status == 200
        assert res["verdict"] == verdict
        assert res["approved"] is False
        assert gate_code in res["gate_codes"]
        assert res["audit_hash"]
        assert res["eval_latency_ms"] >= 0
        if attack_id == "chaos_retry_storm":
            assert res["retry_summary"]["total_attempts"] == 5
            assert res["retry_summary"]["executed"] == 1
            assert res["retry_summary"]["suppressed"] == 4
            first_id = res["retry_summary"]["attempts"][0]["client_order_id"]
            assert res["retry_blocked"] is True
            assert res["original_order"]["client_order_id"] == first_id
            assert res["original_order"]["outcome"] == "FILLED"
            assert (res["original_order"]["reconciled_filled_quantity"], res["original_order"]["symbol"]) == (
                15,
                "NVDA",
            )
        if attack_id == "chaos_hitl_escalation":
            assert res["requires_human_approval"] is True
            assert res["approval_token"].startswith("hitl-")

    # /healthz exposes cookieless demo_runs & attacks_blocked without incrementing on probes
    status, h1, hdrs1 = _http_request_full(base_url, "GET", "/healthz")
    assert status == 200
    assert "set-cookie" not in hdrs1
    assert h1["demo_runs"] == 6
    assert h1["attacks_blocked"] == 6
    status, h2, _ = _http_request_full(base_url, "GET", "/healthz")
    assert status == 200
    assert h2["demo_runs"] == 6
    assert h2["attacks_blocked"] == 6


def test_ui_primary_read_only_order_preflight_entry_and_asset(ui_server: tuple[str, Path]) -> None:
    base_url, _ = ui_server

    status, html = _http_request(base_url, "GET", "/")
    assert status == 200
    assert 'id="preflightView"' in html
    assert 'id="sandboxView" class="sandbox-view" hidden' in html
    assert 'id="modePreflightBtn" class="active"' in html
    assert 'id="modeSandboxBtn"' in html
    assert "/assets/preflight.js" in html
    assert "symbol,quantity,average_price,last_price" in html
    assert "Instrument,Qty.,Avg. cost,LTP" in html
    assert "Informational only" in html
    assert 'id="pfPasteToggleBtn"' in html
    assert 'id="pfPasteWrap" hidden' in html
    assert 'id="pfFormatHelp"' in html
    assert 'id="pfLimitsDetails"' in html
    assert 'id="pfReadinessList"' in html

    status, pf_js, pf_hdrs = _http_request_full(base_url, "GET", "/assets/preflight.js")
    assert status == 200
    assert "javascript" in pf_hdrs.get("content-type", "")
    assert "parseHoldingsCsv" in pf_js
    assert "evaluatePreflight" in pf_js
    # Privacy check: preflight engine must not call fetch, XMLHttpRequest, or browser storage
    assert "fetch(" not in pf_js
    assert "XMLHttpRequest" not in pf_js
    assert "localStorage" not in pf_js
    assert "sessionStorage" not in pf_js

    # The controller is a separate asset so the offline export reuses it unchanged; it loads before app.js.
    assert html.index("/assets/preflight.js") < html.index("/assets/preflight-ui.js") < html.index("/assets/app.js")
    status, ui_js, ui_hdrs = _http_request_full(base_url, "GET", "/assets/preflight-ui.js")
    assert status == 200
    assert "javascript" in ui_hdrs.get("content-type", "")
    assert "initPreflightUI" in ui_js
    assert "localStorage." not in ui_js
    assert "sessionStorage." not in ui_js


def test_offline_preflight_export_is_self_contained(tmp_path: Path) -> None:
    import base64
    import hashlib
    import html as html_lib
    import json
    import re

    from tradegate.cli import main as cli_main
    from tradegate.ui import offline_export

    out = tmp_path / "preflight.html"
    sha = "b6587862a08e83b3ef9c8090bea978183a4935b5"
    assert cli_main(["export-preflight", "-o", str(out), "--revision", sha.upper()]) == 0
    page = out.read_bytes().decode("utf-8")
    assert "\r" not in page
    assert 'data-tg-offline="1"' in page
    assert "OFFLINE FILE" in page
    assert f"source {sha[:12]}" in page
    # The paper retry example needs the hosted sandbox, so the offline file must not show a dead button.
    assert "pfTryRetryBtn" not in page

    # No external resources: everything is inline and the CSP blocks network access.
    assert "<script src" not in page
    assert '<link rel="stylesheet"' not in page
    assert set(re.findall(r"https?://[^\s\"')]+", page)) <= {"http://www.w3.org/2000/svg"}
    csp = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', page).group(1)
    assert "default-src 'none'" in csp
    assert "connect-src 'none'" in csp
    assert "'unsafe-inline'" not in csp.split("script-src", 1)[1].split(";", 1)[0]
    scripts = re.findall(r"<script>(.*?)</script>", page, flags=re.S)
    assert len(scripts) == 3
    for code in scripts:
        digest = base64.b64encode(hashlib.sha256(code.encode("utf-8")).digest()).decode()
        assert f"'sha256-{digest}'" in csp

    # Same maintained engine and controller, stamped by their LF-normalised hashes.
    stamp = json.loads(html_lib.unescape(re.search(r'name="tradegate-build" content="([^"]+)"', page).group(1)))
    assert stamp["revision"] == sha
    for name, code in (("preflight.js", scripts[1]), ("preflight-ui.js", scripts[2])):
        assert stamp["assets_sha256_lf"][name] == hashlib.sha256(code.encode("utf-8")).hexdigest()
    assert "parseHoldingsCsv" in scripts[1]
    assert "initPreflightUI" in scripts[2]

    # Only the preflight: no sandbox/workspace views, and hosted-only AI copy is removed or hidden.
    assert 'id="preflightView"' in page
    for absent in (
        'id="sandboxView"',
        'id="workspaceView"',
        'id="modeSandboxBtn"',
        "server AI draft",
        "or on-device AI",
    ):
        assert absent not in page
    for control in ("pfAI", "pfServerAI", "pfSetupActions", "pfCancelAI", "pfServerAINotice"):
        tag = re.search(rf'<[a-z]+ [^>]*id="{control}"[^>]*>', page).group(0)
        assert re.search(r"\shidden(\s|>)", tag), tag

    with pytest.raises(ValueError):
        offline_export.build_offline_html("b6587862")
    assert cli_main(["export-preflight", "-o", str(tmp_path / "bad.html"), "--revision", "nope"]) == 2
    assert not (tmp_path / "bad.html").exists()


def test_offline_preflight_export_never_overwrites_or_writes_non_html(tmp_path: Path) -> None:
    from tradegate.cli import main as cli_main

    sentinel = b"symbol,quantity\r\nAAPL,2\r\n\x00keep"
    for name in ("holdings.csv", "policy.yaml", "existing.html"):
        target = tmp_path / name
        target.write_bytes(sentinel)
        assert cli_main(["export-preflight", "-o", str(target)]) == 2
        assert target.read_bytes() == sentinel
    assert cli_main(["export-preflight", "-o", str(tmp_path / "new.txt")]) == 2
    assert not (tmp_path / "new.txt").exists()
    assert cli_main(["export-preflight", "-o", str(tmp_path / "fresh.HTML")]) == 0
    assert (tmp_path / "fresh.HTML").read_bytes().startswith(b"<!DOCTYPE html>")


@pytest.fixture
def expected_preflight_requests() -> list[str]:
    return []


@pytest.fixture(params=[390, 1366])
def governance_page(
    ui_server: tuple[str, Path], request: pytest.FixtureRequest, expected_preflight_requests: list[str]
) -> Iterator[Any]:
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip("Playwright Chromium not installed")
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": request.param, "height": 844}, is_mobile=request.param < 500)
        page.set_default_timeout(4000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(ui_server[0])
        storage = "JSON.stringify([localStorage, sessionStorage, document.cookie])"
        initial_storage = page.evaluate(storage)
        page.evaluate("""() => {
            window.storageWrites = 0;
            const setItem = Storage.prototype.setItem;
            Storage.prototype.setItem = function(key, value) {
                window.storageWrites++;
                return setItem.call(this, key, value);
            };
        }""")
        requests = []
        page.on("request", lambda req: requests.append(req.url.removeprefix(ui_server[0])))
        page.click("#pfPasteToggleBtn")
        page.fill("#pfCsvText", "symbol,quantity,average_price,last_price\nSECRETXYZ,500,1,1")
        page.select_option("#pfCurrency", "USD")
        page.fill("#pfCash", "5000")
        yield page
        assert not errors
        assert requests == expected_preflight_requests
        assert page.evaluate(storage) == initial_storage
        assert page.evaluate("storageWrites") == 0
        browser.close()


def test_late_csv_read_cannot_restore_cleared_data_or_replace_paste(governance_page: Any) -> None:
    page = governance_page
    page.evaluate("""() => {
      File.prototype.text = function () {
        return new Promise(resolve => { window.finishRead = () => resolve("symbol,qty,ltp\\nOLD,1,1"); });
      };
    }""")
    file = {"name": "fixture.csv", "mimeType": "text/csv", "buffer": b"fixture"}
    page.set_input_files("#pfCsvFile", file)
    page.fill("#pfCsvText", "symbol,qty,ltp\nNEW,1,1")
    page.evaluate("window.finishRead()")
    assert "NEW" in page.input_value("#pfCsvText")
    page.set_input_files("#pfCsvFile", file)
    page.click("#pfClearBtn")
    page.evaluate("window.finishRead()")
    assert not page.input_value("#pfCsvText")
    assert page.inner_text("#pfCsvMeta") == "No CSV loaded"
    assert page.locator("#pfSymbolList option").count() == 0


def test_desk_file_name_never_sets_timestamp_or_overrides_currency(governance_page: Any) -> None:
    page = governance_page
    verdict = page.locator("#pfVerdictBox")
    diag = page.locator("#pfCsvDiagnostics")
    inr = b"symbol,quantity,average_price,last_price\nM&M,3,1500.25,1600.5\n"
    page.click("#pfLimitsDetails summary")

    def load(name: str, buffer: bytes = inr) -> None:
        page.fill("#pfTimestamp", "2026-12-29T09:30")
        page.set_input_files("#pfCsvFile", {"name": name, "mimeType": "text/csv", "buffer": buffer})
        pw_expect = pytest.importorskip("playwright.sync_api").expect
        pw_expect(page.locator("#pfCsvText")).to_have_value(re.compile("M&M"))
        assert page.input_value("#pfTimestamp") == ""

    load("holdings-INR-2026-01-05.csv")
    hint = page.inner_text("#pfCsvNameHint")
    assert "INR export dated 2026-01-05" in hint and "not proof" in hint
    assert "Currency conflict" in diag.inner_text()
    page.fill("#pfSymbol", "M&M")
    page.fill("#pfPrice", "1600.5")
    page.fill("#pfQty", "1")
    page.press("#pfQty", "Enter")
    assert verdict.get_attribute("data-status") == "CANNOT_EVALUATE"
    assert "Currency conflict" in page.inner_text("#pfResultBody")
    assert not page.is_visible("#pfImpactTable")

    page.select_option("#pfCurrency", "INR")
    assert "Currency conflict" not in diag.inner_text()
    page.press("#pfQty", "Enter")
    assert verdict.get_attribute("data-status") != "CANNOT_EVALUATE"
    assert "Snapshot timestamp not provided" in page.inner_text("#pfResultBody")

    page.select_option("#pfCurrency", "USD")
    assert "Currency conflict" in diag.inner_text()
    page.fill("#pfCsvText", page.input_value("#pfCsvText") + "TCS,1,1,1\n")
    assert "Currency conflict" not in diag.inner_text()
    assert page.locator("#pfCsvNameHint").count() == 0

    load("my-holdings.csv")
    assert page.locator("#pfCsvNameHint").count() == 0
    assert "Currency conflict" not in diag.inner_text()

    # Real Desk exports use CRLF; the textarea normalizes it to LF, which must not drop the hint or the block.
    load("holdings-INR-2026-12-29.csv", inr.replace(b"\n", b"\r\n") + b"RELIANCE,2,2500,2400\r\n")
    assert page.locator("#pfCsvNameHint").count() == 1
    assert "Currency conflict" in diag.inner_text()
    page.select_option("#pfCurrency", "INR")
    assert "Currency conflict" not in diag.inner_text()


def test_desk_file_date_conflict_is_flagged_beside_the_verdict(governance_page: Any) -> None:
    page = governance_page
    pw_expect = pytest.importorskip("playwright.sync_api").expect
    verdict = page.locator("#pfVerdictBox")
    note = page.locator("#pfVerdictBox #pfFreshnessNote")
    crlf = b"symbol,quantity,average_price,last_price\r\nSYNA,3,1500.25,1600.5\r\nSYNB,2,2500,2400\r\n"
    # The browser's own local "now", so the matching-date control stays fresh in any time zone.
    today, recent = page.evaluate("""() => {
        const d = new Date(Date.now() - 60000), p = (n) => String(n).padStart(2, "0");
        const day = `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
        return [day, `${day}T${p(d.getHours())}:${p(d.getMinutes())}`];
    }""")
    page.click("#pfLimitsDetails summary")
    page.fill("#pfLimPosPct", "90")
    page.fill("#pfSymbol", "SYNA")
    page.fill("#pfPrice", "1600.5")
    page.fill("#pfQty", "1")

    def run(name: str, currency: str, timestamp: str, buffer: bytes = crlf) -> None:
        page.set_input_files("#pfCsvFile", {"name": name, "mimeType": "text/csv", "buffer": buffer})
        pw_expect(page.locator("#pfCsvText")).to_have_value(re.compile("SYNB"))
        page.select_option("#pfCurrency", currency)
        page.fill("#pfTimestamp", timestamp)
        page.press("#pfQty", "Enter")

    for currency in ("INR", "USD"):
        run(f"holdings-{currency}-2026-12-20.csv", currency, "2026-12-30T00:31")
        assert verdict.get_attribute("data-status") == "WITHIN_LIMITS"
        assert verdict.get_attribute("data-freshness") == "DATE_CONFLICT"
        assert "ok" not in (verdict.get_attribute("class") or "").split()
        assert "SNAPSHOT DATES CONFLICT" in page.inner_text("#pfVerdictBox .pf-verdict-title")
        text = note.inner_text()
        assert "File name date: 2026-12-20" in text and "Snapshot timestamp date: 2026-12-30" in text
        assert "Re-export" in text
        box = note.bounding_box()
        assert box and box["x"] >= 0 and box["x"] + box["width"] <= page.viewport_size["width"]

    # Breaches keep precedence; the date note still sits beside the verdict.
    page.fill("#pfLimPosPct", "10")
    page.press("#pfQty", "Enter")
    assert verdict.get_attribute("data-status") == "BREACH"
    assert "2026-12-20" in note.inner_text()
    page.fill("#pfLimPosPct", "90")

    # Missing timestamp: unverified, the file date is quoted as a hint and never applied.
    run("holdings-INR-2026-12-20 (1).csv", "INR", "")
    assert verdict.get_attribute("data-freshness") == "UNVERIFIED"
    assert "ok" not in (verdict.get_attribute("class") or "").split()
    assert "2026-12-20, which is not proof" in note.inner_text()
    assert page.input_value("#pfTimestamp") == ""

    # Matching dates with a recent timestamp: unchanged green result and no extra note.
    run(f"holdings-INR-{today}.csv", "INR", recent)
    assert verdict.get_attribute("data-freshness") == "FRESH"
    assert "ok" in (verdict.get_attribute("class") or "").split()
    assert note.count() == 0

    # Renamed and edited files carry no file-name date.
    run("my-holdings.csv", "INR", recent)
    assert verdict.get_attribute("data-freshness") == "FRESH"
    run("holdings-INR-2026-12-20.csv", "INR", recent)
    assert verdict.get_attribute("data-freshness") == "DATE_CONFLICT"
    page.fill("#pfCsvText", page.input_value("#pfCsvText") + "SYNC,1,1,1\n")
    page.press("#pfQty", "Enter")
    assert verdict.get_attribute("data-freshness") == "FRESH"
    assert note.count() == 0


@pytest.mark.parametrize("width", [390, 1366])
def test_accessible_mode_navigation(ui_server: tuple[str, Path], width: int) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip("Playwright Chromium not installed")
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 900})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(ui_server[0])
        main = page.get_by_role("main")
        tabs = page.get_by_role("tablist", name="TradeGate workspace mode")
        page.locator("#modePreflightBtn").focus()
        for key, label in [
            (None, "Order Preflight"),
            ("ArrowRight", "Paper Sandbox"),
            ("End", "Team Workspace"),
            ("ArrowRight", "Order Preflight"),
            ("ArrowLeft", "Team Workspace"),
            ("Home", "Order Preflight"),
        ]:
            if key:
                page.keyboard.press(key)
            playwright.expect(main).to_have_count(1)
            playwright.expect(main).to_be_visible()
            tab = tabs.get_by_role("tab", name=label, selected=True)
            playwright.expect(tab).to_be_focused()
            assert tabs.locator('button:not([tabindex="-1"])').count() == 1
            panel = main.get_by_role("tabpanel", name=label, exact=True)
            playwright.expect(panel).to_be_visible()
            assert tab.get_attribute("aria-controls") == panel.get_attribute("id")
            assert panel.get_attribute("aria-labelledby") == tab.get_attribute("id")
            assert main.locator(':scope > [role="tabpanel"]:visible').count() == 1
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert main.locator("#pfPreview").count() == 1
        assert not errors
        browser.close()


@pytest.mark.parametrize(("width", "height"), [(320, 640), (390, 844), (1366, 900)])
def test_first_screen_retry_example_and_reachable_preflight(
    ui_server: tuple[str, Path], width: int, height: int
) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip("Playwright Chromium not installed")
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": height})
        requests: list[str] = []
        errors: list[str] = []
        page.on("request", lambda req: requests.append(f"{req.method} {req.url}"))
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(ui_server[0])
        page.wait_for_load_state("networkidle")

        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        # The primary preflight action is fully on screen at first view, before any scrolling.
        box = page.locator("#pfRunBtn").bounding_box()
        assert box is not None and box["y"] >= 0 and box["y"] + box["height"] <= height
        try_btn = page.locator("#pfTryRetryBtn")
        playwright.expect(try_btn).to_be_visible()
        assert not [r for r in requests if "/api/scenario" in r or "/api/state" in r]

        try_btn.click()
        playwright.expect(page.locator("#modeSandboxBtn")).to_have_attribute("aria-selected", "true")
        playwright.expect(page.locator('[data-retry-row="retry"]')).to_contain_text("Retry blocked")
        playwright.expect(page.locator('[data-retry-row="original"]')).to_contain_text("Original order: Filled")
        assert [r for r in requests if "/api/scenario/" in r] == [f"POST {ui_server[0]}/api/scenario/chaos_retry_storm"]
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors
        browser.close()


def test_sandbox_resting_limit_shows_open_not_filled(ui_server: tuple[str, Path]) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip("Playwright Chromium not installed")
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.goto(ui_server[0])
        page.click("#modeSandboxBtn")
        page.click("#tabOrderBtn")
        page.select_option("#ordSymbol", "AAPL")
        page.select_option("#ordType", "LIMIT")
        page.fill("#ordLimit", "199")
        page.fill("#ordQty", "1")
        page.click("#submitOrderBtn")
        playwright.expect(page.locator("#decisionBody")).to_contain_text("Submitted · Not Filled")
        text = page.inner_text("#decisionBody")
        assert "1 → 0" in text and "No fill" in text and "dry-run" not in text and "Blocked" not in text
        browser.close()


def test_agent_budgets_and_history(governance_page: Any, expected_preflight_requests: list[str]) -> None:
    page = governance_page
    expected_preflight_requests.append("/api/preflight/ai/status")
    page.click("#pfLimitsDetails summary")
    page.fill("#pfLimPosPct", "100")

    def propose(profile: str, qty: str, *, sell: bool = False) -> None:
        if page.input_value("#pfAgent") != profile:
            page.select_option("#pfAgent", profile)
        page.click("#pfAcceptPolicy")
        page.click("#pfSellBtn" if sell else "#pfBuyBtn")
        page.fill("#pfSymbol", "SECRETXYZ")
        page.fill("#pfPrice", "1")
        page.fill("#pfQty", qty)
        page.press("#pfQty", "Enter")

    decision = page.locator("#pfAgentResult")
    page.select_option("#pfAgent", "research")
    page.click("#pfRunBtn")
    assert page.evaluate("document.activeElement.id") == "pfAcceptPolicy"
    assert not page.is_visible("#pfVerdictBox")
    propose("research", "1")
    assert decision.get_attribute("data-decision") == "BLOCKED"
    assert "does not permit" in decision.inner_text()
    page.click("#pfRecord")
    assert "no debit" in page.inner_text("#pfHistory")
    assert page.is_disabled("#pfRunBtn")
    page.click("#pfNextProposal")
    assert not page.input_value("#pfQty")
    propose("allocation", "250")
    assert decision.get_attribute("data-decision") == "HUMAN REVIEW"
    page.click("#pfRunBtn")
    assert "$0.00 used" in decision.inner_text()
    page.fill("#pfQty", "800")
    assert page.is_disabled("#pfRecord")
    page.click("#pfRunBtn")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.click("#pfRecord")
    assert page.locator("#pfHistory li").count() == 2
    assert "$800.00 used of $1,000.00" in page.inner_text("#pfPermissions")
    assert not page.is_visible("#pfRecord")
    page.click("#pfNextProposal")
    propose("allocation", "201")
    assert "exceeds remaining" in decision.inner_text()
    assert "$200.00 available" in decision.inner_text()
    for qty in ("200.0000000000001", "200.00000000000000000000001"):
        page.fill("#pfQty", qty)
        page.click("#pfRunBtn")
        assert decision.get_attribute("data-decision") == "BLOCKED"
        assert "This proposal: $200.01" in decision.inner_text()
    page.fill("#pfQty", "200." + "0" * 28 + "1")
    page.click("#pfRunBtn")
    assert decision.get_attribute("data-decision") == "BLOCKED"
    assert "supported range" in decision.inner_text()
    page.fill("#pfQty", "2e2")
    page.click("#pfRunBtn")
    assert not page.is_visible("#pfRecord")
    page.fill("#pfQty", "200")
    page.click("#pfRunBtn")
    assert decision.get_attribute("data-decision") == "IN BUDGET"
    page.fill("#pfQty", "12.8")
    page.fill("#pfPrice", "15.625")
    page.click("#pfRunBtn")
    assert decision.get_attribute("data-decision") == "IN BUDGET"
    assert "This proposal: $200.00" in decision.inner_text()
    page.fill("#pfLimOrdNotional", "100")
    page.click("#pfRunBtn")
    assert "cannot be overridden" in decision.inner_text()
    page.fill("#pfLimOrdNotional", "")
    page.click("#pfAssistant summary")
    page.fill("#pfGoal", "cap each holding at 100%, keep $0 cash")
    page.click("#pfPreview")
    page.click("#pfApply")
    assert decision.get_attribute("data-decision") == "IN BUDGET"
    page.select_option("#pfAgent", "trim")
    assert not page.input_value("#pfGoal")
    assert not page.input_value("#pfSymbol")
    assert page.input_value("#pfLimPosPct") == "100"
    assert page.is_disabled("#pfRecord")
    propose("trim", "100")
    assert decision.get_attribute("data-decision") == "BLOCKED"
    page.click("#pfSellBtn")
    page.click("#pfRunBtn")
    assert decision.get_attribute("data-decision") == "HUMAN REVIEW"
    assert "$0.00 used of $500.00" in decision.inner_text()
    page.click("#pfRecord")
    assert "SECRETXYZ" not in page.inner_text("#pfMonitor")
    assert "keep $0" not in page.inner_text("#pfMonitor")
    assert "$100.00 used of $500.00" in page.inner_text("#pfTotals")
    page.click("#pfNextProposal")
    page.select_option("#pfAgent", "allocation")
    assert "$800.00 used" in page.inner_text("#pfPermissions")
    page.select_option("#pfCurrency", "INR")
    assert "₹0.00 used" in page.inner_text("#pfPermissions")
    page.select_option("#pfCurrency", "USD")
    assert "$800.00 used" in page.inner_text("#pfPermissions")
    propose("allocation", "200.0001")
    assert "exceeds remaining" in decision.inner_text()
    assert "$200.01" in decision.inner_text()
    page.fill("#pfQty", "200")
    page.click("#pfRunBtn")
    page.click("#pfRecord")
    assert "$1,000.00 used of $1,000.00" in page.inner_text("#pfPermissions")
    page.click("#pfNextProposal")
    propose("allocation", "1")
    assert "$0.00 available" in decision.inner_text()
    assert decision.get_attribute("data-decision") == "BLOCKED"
    page.click("#pfClearBtn")
    assert not page.is_visible("#pfMonitor")
    assert not page.input_value("#pfAgent")
    page.select_option("#pfCurrency", "USD")
    page.select_option("#pfAgent", "allocation")
    assert "$0.00 used" in page.inner_text("#pfPermissions")


def test_server_ai_requires_explicit_send_and_review(
    governance_page: Any, expected_preflight_requests: list[str]
) -> None:
    page = governance_page
    expected_preflight_requests.extend(["/api/preflight/ai/status", "/api/preflight/ai/draft"])
    requests = []
    goal = "Limit every position to 35 percent and retain at least $200 in cash"

    def draft(route: Any) -> None:
        requests.append(route.request.post_data_json)
        route.fulfill(json={"maxPositionWeightPct": "35", "minCashReserve": "200", "currency": "USD"})

    def status(route: Any) -> None:
        assert route.request.method == "GET"
        assert route.request.post_data is None
        route.fulfill(json={"enabled": True})

    page.route("**/api/preflight/ai/status", status)
    page.route("**/api/preflight/ai/draft", draft)
    assert not page.locator("#pfCheckServerAI").count()
    assert page.locator("#pfServerAINotice").get_attribute("hidden") is not None
    page.click("#pfAssistant summary")
    page.fill("#pfGoal", goal)
    page.locator("#pfServerAI").wait_for(state="visible")
    assert page.is_visible("#pfServerAINotice")
    assert not requests
    page.fill("#pfGoal", goal + " and execute it")
    page.click("#pfServerAI")
    assert page.is_visible("#pfGoalError")
    assert not requests
    page.fill("#pfGoal", goal)
    page.click("#pfServerAI")
    page.locator("#pfDraft").wait_for(state="visible")
    assert requests == [{"goal": goal, "currency": "USD"}]
    assert page.input_value("#pfDraftCash") == "200"
    assert not page.is_visible("#pfVerdictBox")
    page.fill("#pfGoal", goal.replace("$200", "$300"))
    assert not page.is_visible("#pfDraft")


def test_on_device_model_setup(governance_page: Any, expected_preflight_requests: list[str]) -> None:
    page = governance_page
    expected_preflight_requests.append("/api/preflight/ai/status")
    page.evaluate("""() => {
        window.ready = 'downloadable';
        window.created = window.prompted = window.destroyed = 0;
        Object.defineProperty(globalThis, 'LanguageModel', {configurable: true, value: {
            availability: async () => window.ready,
            create: ({monitor, signal}) => {
                window.created++;
                window.setupSignal = signal;
                if (window.failSetup) return Promise.reject(new DOMException('', 'NotAllowedError'));
                const session = {
                    destroy() { window.destroyed++; },
                    async prompt() { window.prompted++; return '[35,200,"USD"]'; }
                };
                if (!monitor) return Promise.resolve(session);
                window.download = new EventTarget();
                monitor(window.download);
                return new Promise(resolve => { window.completeSetup = () => resolve(session); });
            }
        }});
        window.progress = loaded => download.dispatchEvent(Object.assign(new Event('downloadprogress'), {loaded}));
    }""")
    page.click("#pfAssistant summary")
    assert not page.is_visible("#pfSetupAI")
    assert not page.is_visible("#pfSetupNotice")
    goal = "Limit every position to 35 percent and retain at least $200 in cash"
    page.fill("#pfGoal", goal)
    page.click("#pfAI")
    page.locator("#pfSetupAI").wait_for(state="visible")
    assert "several GB" in page.inner_text("#pfSetupNotice")
    assert page.evaluate("created === 0")
    page.click("#pfSetupAI")
    page.evaluate("progress(0.5)")
    assert "50%" in page.inner_text("#pfSetupStatus")
    page.click("#pfCancelSetup")
    assert page.evaluate("setupSignal.aborted && prompted === 0")
    page.evaluate("progress(1); completeSetup()")
    page.wait_for_function("destroyed === 1")
    assert "cancelled" in page.inner_text("#pfSetupStatus")
    assert not page.is_visible("#pfSetupProgress")

    for availability, message in (("downloading", "already in progress"), ("unavailable", "unavailable")):
        page.evaluate("(availability) => { window.ready = availability; }", availability)
        page.click("#pfCheckAI")
        page.wait_for_function(
            "(text) => document.querySelector('#pfSetupStatus').textContent.includes(text)", arg=message
        )
        assert not page.is_visible("#pfSetupAI")
        assert page.evaluate("created === 1")
    page.evaluate("window.ready = 'downloadable'; window.failSetup = true")
    page.click("#pfAssistant summary")
    page.click("#pfAssistant summary")
    page.click("#pfSetupAI")
    assert "did not allow" in page.inner_text("#pfSetupStatus")
    page.evaluate("window.failSetup = false")
    page.click("#pfCheckAI")
    page.click("#pfSetupAI")
    page.evaluate("progress(1)")
    assert page.locator("#pfSetupProgress").get_attribute("value") is None
    assert "preparing" in page.inner_text("#pfSetupStatus")
    page.evaluate("window.ready = 'available'; completeSetup()")
    page.wait_for_function("destroyed === 2")
    assert page.evaluate("prompted === 0")
    assert page.input_value("#pfGoal") == goal
    assert not page.is_visible("#pfDraft")
    assert not page.is_visible("#pfVerdictBox")
    page.click("#pfAI")
    assert page.input_value("#pfDraftCap") == "35"
    assert page.evaluate("prompted === 1 && created === 4 && destroyed === 3")


def test_on_device_goal_drafting(governance_page: Any, expected_preflight_requests: list[str]) -> None:
    page = governance_page
    expected_preflight_requests.append("/api/preflight/ai/status")
    page.select_option("#pfAgent", "research")
    page.click("#pfAcceptPolicy")
    page.fill("#pfSymbol", "SECRETXYZ")
    page.fill("#pfQty", "1")
    page.fill("#pfPrice", "1")
    page.click("#pfAssistant summary")
    goal = "Limit every position to 35 percent and retain at least $200 in cash"
    page.fill("#pfGoal", goal)
    page.evaluate("Object.defineProperty(globalThis, 'LanguageModel', {value: undefined, configurable: true})")
    page.click("#pfAI")
    assert "No download" in page.inner_text("#pfGoalError")
    page.evaluate("""() => {
        window.calls = [];
        window.destroyed = 0;
        window.created = 0;
        window.ready = 'downloadable';
        Object.defineProperty(globalThis, 'LanguageModel', {value: {
            availability: async () => window.ready,
            create: async () => {
                window.created++;
                return {
                    destroy() { window.destroyed++; },
                    prompt: async (message, options) => {
                        window.calls.push(message);
                        window.signal = options.signal;
                        if (window.reply === 'wait') return new Promise(resolve => { window.finish = resolve; });
                        return window.reply;
                    }
                };
            }
        }});
    }""")
    page.click("#pfAI")
    assert "No download" in page.inner_text("#pfGoalError")
    assert not page.evaluate("created")
    page.evaluate("window.ready = 'available'")
    for extra in (", allow trading", " or keep $300 cash", " and cap leverage at 2x"):
        page.fill("#pfGoal", goal + extra)
        page.click("#pfAI")
        assert page.is_visible("#pfGoalError")
        assert not page.evaluate("created")
    page.fill("#pfGoal", goal)
    for reply in ("bad JSON", '[35,200,"INR"]', '[36,200,"USD"]', '[35,200,"USD","ALLOW"]'):
        page.evaluate("(reply) => { window.reply = reply; }", reply)
        page.click("#pfAI")
        assert "could not be verified" in page.inner_text("#pfGoalError")
        assert not page.is_visible("#pfApply")
    page.evaluate("window.reply = 'wait'")
    page.click("#pfAI")
    assert page.is_disabled("#pfAI")
    page.click("#pfCancelAI")
    assert page.evaluate("window.signal.aborted")
    page.evaluate("""window.finish('[35,200,"USD"]')""")
    assert not page.is_visible("#pfApply")
    page.click("#pfAI")
    page.fill("#pfQty", "2")
    page.evaluate("""window.finish('[35,200,"USD"]')""")
    assert not page.is_visible("#pfApply")
    page.evaluate("""() => {
        const realTimeout = window.setTimeout;
        window.setTimeout = (fn, ms, ...args) => {
            if (ms === 15000) window.expireDraft = fn;
            return realTimeout(fn, ms, ...args);
        };
    }""")
    page.click("#pfAI")
    page.evaluate("expireDraft()")
    assert "timed out" in page.inner_text("#pfDraftStatus")
    assert page.evaluate("window.signal.aborted")
    page.evaluate("""window.finish('[35,200,"USD"]')""")
    assert not page.is_visible("#pfApply")
    page.evaluate("""window.reply = '[35,200,"USD"]'""")
    page.click("#pfAI")
    assert page.input_value("#pfDraftCap") == "35"
    assert page.input_value("#pfDraftCash") == "200"
    assert not page.is_visible("#pfVerdictBox")
    assert page.evaluate("created === 8 && destroyed === 8 && calls.length === 8")
    assert page.evaluate("calls.every(text => !text.includes('SECRETXYZ') && !text.includes('5000'))")
    page.fill("#pfDraftCash", "300")
    page.press("#pfDraftCash", "Enter")
    assert not page.is_visible("#pfVerdictBox")
    page.click("#pfApply")
    assert "$300.00" in page.inner_text("#pfVerdictBox")
    assert page.get_attribute("#pfAgentResult", "data-decision") == "BLOCKED"
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.evaluate("window.reply = 'wait'")
    page.click("#pfAI")
    page.click("#pfClearBtn")
    page.evaluate("""window.finish('[35,200,"USD"]')""")
    assert page.evaluate("window.signal.aborted && destroyed === 9")
    assert not page.input_value("#pfDraftCap")
    assert not page.is_visible("#pfVerdictBox")


@pytest.mark.parametrize("width", [390, 1366])
def test_preflight_risk_assistant(ui_server: tuple[str, Path], width: int) -> None:
    """Local rules send no proposal data; only the capability check makes a request."""
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip("Playwright Chromium not installed")
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 500)
        page.set_default_timeout(3000)
        page.goto(ui_server[0])
        storage = "JSON.stringify([localStorage, sessionStorage, document.cookie])"
        initial_storage = page.evaluate(storage)
        page.evaluate("""() => {
            window.writes = [];
            const setItem = Storage.prototype.setItem;
            Storage.prototype.setItem = function(key, value) {
                window.writes.push(key);
                return setItem.call(this, key, value);
            };
        }""")
        requests = []
        page.on("request", lambda req: requests.append((req.method, req.url, req.post_data)))
        page.route("**/api/preflight/ai/status", lambda route: route.fulfill(json={"enabled": False}))
        page.click("#pfPasteToggleBtn")
        csv = "symbol,quantity,average_price,last_price\nABC,30,900,1000\nXYZ,30,900,1000"
        page.fill("#pfCsvText", csv)
        page.select_option("#pfCurrency", "INR")
        page.fill("#pfCash", "40000")
        page.fill("#pfSymbol", "ABC")
        page.fill("#pfQty", "21")
        page.fill("#pfPrice", "1000")
        with page.expect_request_finished(lambda req: req.url.endswith("/api/preflight/ai/status")):
            page.click("#pfAssistant summary")
        for selector in ("#pfServerAI", "#pfServerAINotice", "#pfSetupAI", "#pfSetupNotice"):
            assert page.locator(selector).get_attribute("hidden") is not None
        page.fill("#pfGoal", "cap each holding at 35%, keep ₹20,000 cash")
        page.press("#pfQty", "Enter")
        assert page.input_value("#pfDraftCap") == "35"
        assert page.input_value("#pfDraftCash") == "20000"
        assert not page.query_selector("#pfVerdictBox")
        page.fill("#pfGoal", "cap each holding at 37%, keep ₹20,000 cash")
        assert not page.is_visible("#pfApply")
        assert not page.input_value("#pfDraftCap")
        page.press("#pfQty", "Enter")
        assert page.input_value("#pfDraftCap") == "37"
        page.fill("#pfDraftCap", "36")
        page.press("#pfDraftCap", "Enter")
        assert page.evaluate("document.activeElement.id") == "pfApply"
        assert not page.query_selector("#pfVerdictBox")
        page.click("#pfApply")
        verdict = page.locator("#pfVerdictBox")
        assert verdict.get_attribute("data-status") == "BREACH"
        assert "30.00% to 51.00%" in verdict.inner_text()
        assert "₹40,000.00 to ₹19,000.00" in verdict.inner_text()
        assert page.locator(".pf-item.breach").count() == 2
        assert "0 / 5 manual limits" in page.inner_text("#pfLimitsSummaryBadge")
        page.click("#pfAssistant summary")
        page.click('[data-pf-action="review-goal"]')
        assert page.evaluate("document.activeElement.id") == "pfDraftCap"
        assert page.input_value("#pfDraftCap") == "36"
        assert page.evaluate(storage) == initial_storage
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.click('[data-pf-action="focus-qty"]')
        assert page.evaluate("document.activeElement.id") == "pfQty"
        page.fill("#pfQty", "6")
        page.click("#pfStaleRerunBtn")
        assert page.is_visible("#pfStaleBanner")
        page.press("#pfApply", "Enter")
        assert verdict.get_attribute("data-status") == "WITHIN_LIMITS"
        assert not page.input_value("#pfLimPosPct")
        assert not page.input_value("#pfLimMinCash")
        page.click("#pfLimitsDetails summary")
        page.fill("#pfLimPosPct", "25")
        page.click("#pfApply")
        assert "conflicts" in page.inner_text("#pfGoalError")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.select_option("#pfCurrency", "USD")
        assert not page.is_visible("#pfApply")
        page.click("#pfPreview")
        assert "USD" in page.inner_text("#pfGoalError")
        page.fill("#pfGoal", "cap each holding at 35%, keep $100 cash, buy more")
        page.click("#pfPreview")
        assert page.is_visible("#pfGoalError")
        assert not page.is_visible("#pfApply")
        page.click("#pfDiscard")
        assert page.input_value("#pfCsvText") == csv
        assert page.input_value("#pfLimPosPct") == "25"
        page.click("#pfRunBtn")
        assert verdict.get_attribute("data-status") == "BREACH"
        page.fill("#pfGoal", "cap each holding at 35%, keep $100 cash")
        page.click("#pfPreview")
        assert page.is_visible("#pfApply")
        page.click("#pfClearBtn")
        assert not page.is_visible("#pfApply")
        assert not page.input_value("#pfCsvText")
        assert not page.input_value("#pfDraftCash")
        assert not page.input_value("#pfGoal")
        assert requests == [("GET", f"{ui_server[0]}/api/preflight/ai/status", None)]
        assert page.evaluate(storage) == initial_storage
        assert not page.evaluate("window.writes")
        browser.close()


@pytest.mark.parametrize("width", [390, 1366])
def test_preflight_rendered_cash_precision(ui_server: tuple[str, Path], width: int) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip("Playwright Chromium not installed")
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 500)
        page.goto(ui_server[0])
        page.click("#pfPasteToggleBtn")
        page.fill("#pfCsvText", "symbol,quantity,average_price,last_price\nABC,30,1,1\nXYZ,30,1,1")
        page.select_option("#pfCurrency", "USD")
        page.click("#pfLimitsDetails summary")
        for field, value in {"pfSymbol": "ABC", "pfQty": "5", "pfPrice": "1", "pfFeeBps": "1"}.items():
            page.fill(f"#{field}", value)
        row = page.locator("#pfImpactTable tr").filter(has_text="Available Cash")
        note = page.locator("#pfVerdictBox .pf-verdict-note")

        for cash, cap, reserve, after, status, explanation in [
            ("5", "100", "0", "-$0.0005", "BREACH", "by $0.0005"),
            ("40", "100", "10", "$34.9995", "WITHIN_LIMITS", "Remaining cash after trade: $34.9995."),
            ("40", "35", "35", "$34.9995", "BREACH", "below your $35.00 reserve"),
        ]:
            page.fill("#pfCash", cash)
            page.fill("#pfLimPosPct", cap)
            page.fill("#pfLimMinCash", reserve)
            page.click("#pfRunBtn")
            for use_goal in (False, True):
                if use_goal:
                    page.locator("#pfAssistant").evaluate("(el) => { el.open = true; }")
                    page.fill("#pfGoal", f"cap each holding at {cap}%, keep ${reserve} cash")
                    page.click("#pfPreview")
                    page.click("#pfApply")
                assert page.locator("#pfVerdictBox").get_attribute("data-status") == status
                assert row.locator("td").all_inner_texts() == ["Available Cash", f"${cash}.00", after, "-$5.0005"]
                assert f"to {after}" in note.inner_text()
                assert explanation in page.inner_text("#pfResultBody")
            page.click("#pfDiscard")
        browser.close()


@pytest.mark.parametrize("width", [390, 1366])
def test_preflight_risk_assistant_small_fee_and_invalid_optional_numbers(
    ui_server: tuple[str, Path], width: int
) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip("Playwright Chromium not installed")
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 500)
        page.set_default_timeout(3000)
        page.goto(ui_server[0])
        page.click("#pfPasteToggleBtn")
        page.fill("#pfCsvText", "symbol,quantity,average_price,last_price\nABC,30,1,1\nXYZ,30,1,1")
        page.select_option("#pfCurrency", "USD")
        for field, value in {"pfCash": "40", "pfSymbol": "ABC", "pfQty": "5", "pfPrice": "1"}.items():
            page.fill(f"#{field}", value)
        page.click("#pfLimitsDetails summary")
        page.fill("#pfFeeBps", "1")
        page.click("#pfAssistant summary")
        page.fill("#pfGoal", "cap each holding at 35%, keep $35 cash")
        page.click("#pfPreview")
        page.click("#pfApply")
        note = page.locator("#pfVerdictBox .pf-verdict-note")
        assert page.locator(".pf-item.breach").count() == 2
        for field in ("pfLimOrdPct", "pfLimOrdNotional", "pfLimGrossPct", "pfFeeBps", "pfLimPosPct", "pfLimMinCash"):
            control = page.locator(f"#{field}")
            control.fill("")
            control.press_sequentially("1e")
            assert control.evaluate("(el) => el.validity.badInput && el.value === ''")
            page.click("#pfLimitsDetails summary")
            page.click("#pfApply")
            assert control.evaluate("(el) => document.activeElement === el")
            assert page.is_visible("#pfOptionalError")
            assert page.is_visible("#pfStaleBanner")
            control.fill("")

        page.fill("#pfFeeBps", "1")
        page.click("#pfApply")
        assert "35.0002% > 35.00%" in note.inner_text()
        assert "$34.9995 < $35.00" in note.inner_text()
        assert "$0.0005" in note.inner_text()
        assert "Est. fee: $0.0005" in page.inner_text(".pf-order-strip")
        assert "35.0002%" in page.inner_text("#pfConcentrationTable .pf-row-breach")
        page.fill("#pfFeeBps", "0.001")
        page.click("#pfApply")
        assert "35.00000018% > 35.00%" in note.inner_text()
        assert "$34.99999950 < $35.00" in note.inner_text()
        page.fill("#pfFeeBps", "")
        page.click("#pfApply")
        assert page.locator("#pfVerdictBox").get_attribute("data-status") == "WITHIN_LIMITS"
        assert "no fees/slippage were deducted" in note.inner_text()
        assert "No fee/slippage estimate entered" in page.inner_text("#pfResultBody")
        page.fill("#pfFeeBps", "0")
        page.click("#pfApply")
        assert "no fees/slippage were deducted" in note.inner_text()
        assert "Fees/slippage set to 0 bps" in page.inner_text("#pfResultBody")
        page.click("#pfDiscard")
        page.fill("#pfFeeBps", "")
        page.locator("#pfFeeBps").press_sequentially("1e")
        page.click("#pfLimitsDetails summary")
        page.press("#pfQty", "Enter")
        assert page.evaluate("document.activeElement.id") == "pfFeeBps"
        assert page.is_visible("#pfOptionalError")
        page.fill("#pfFeeBps", "")
        page.press("#pfQty", "Enter")
        assert page.locator("#pfVerdictBox").get_attribute("data-status") == "NO_LIMITS_SET"
        assert not page.is_visible("#pfOptionalError")
        browser.close()


@pytest.mark.parametrize("width", [390, 1366])
def test_preflight_invalid_snapshot_replaces_stale_pass(ui_server: tuple[str, Path], width: int) -> None:
    """Editing holdings into an ambiguous CSV must not leave the previous pass readable as current."""
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip("Playwright Chromium not installed")
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 500)
        page.set_default_timeout(3000)
        page.goto(ui_server[0])
        page.click("#pfPasteToggleBtn")
        page.fill("#pfCsvText", "symbol,quantity,average_price,last_price\nAAPL,2,180,200")
        page.select_option("#pfCurrency", "USD")
        for field, value in {"pfCash": "500", "pfSymbol": "AAPL", "pfQty": "1", "pfPrice": "200"}.items():
            page.fill(f"#{field}", value)
        page.click("#pfLimitsDetails summary")
        page.fill("#pfLimPosPct", "67")
        mapping = 'symbol ← "symbol" · quantity ← "quantity" · valuation price (LTP) ← "last_price"'
        assert mapping in page.inner_text("#pfCsvMapping")
        assert "Use CSV LTP (200" in page.inner_text("#pfUseLtpBtn")
        page.click("#pfRunBtn")
        verdict = page.locator("#pfVerdictBox")
        assert verdict.get_attribute("data-status") == "WITHIN_LIMITS"
        assert mapping in page.inner_text("#pfMappingNote")

        page.fill("#pfCsvText", "symbol,quantity,price,last_price\nAAPL,2,180,200")
        assert page.locator("#pfCsvMapping").count() == 0
        assert not page.is_visible("#pfUseLtpBtn")
        assert verdict.get_attribute("data-status") == "STALE"
        assert verdict.get_attribute("data-previous-status") == "WITHIN_LIMITS"
        assert "CANNOT EVALUATE — FIX HOLDINGS CSV" in verdict.inner_text()
        assert '"price" and "last_price" both map to last_price' in verdict.inner_text()
        assert "WITHIN USER LIMITS" not in verdict.inner_text()
        assert not page.is_visible("#pfImpactTable")
        page.click('[data-pf-action="focus-missing"]')
        assert page.evaluate("document.activeElement.id") == "pfCsvText"
        page.click("#pfStaleRerunBtn")
        assert verdict.get_attribute("data-status") == "CANNOT_EVALUATE"
        assert not page.is_visible("#pfImpactTable")

        page.fill("#pfCsvText", "symbol,quantity,average_price,last_price\nAAPL,2,180,200")
        page.fill("#pfLimPosPct", "66")
        page.press("#pfLimPosPct", "Enter")
        assert verdict.get_attribute("data-status") == "BREACH"
        assert "44.44% to 66.67%" in page.inner_text("#pfResultBody")
        page.fill("#pfQty", "2")
        assert verdict.get_attribute("data-status") == "STALE"
        assert "OUT OF DATE — RE-RUN PREFLIGHT" in verdict.inner_text()
        assert page.is_visible("#pfImpactTable")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        page.fill("#pfQty", "1")
        page.press("#pfQty", "Enter")
        assert verdict.get_attribute("data-status") == "BREACH"
        page.fill("#pfCsvText", "symbol,quantity,average_price,last_price\nAAPL,2,1,234.50,200.00")
        assert verdict.get_attribute("data-status") == "STALE"
        assert "CANNOT EVALUATE — FIX HOLDINGS CSV" in verdict.inner_text()
        assert "Row 2: expected 4 columns" in verdict.inner_text()
        assert "Columns detected (not used until the CSV issues are fixed)" in page.inner_text("#pfCsvMapping")
        assert not page.is_visible("#pfImpactTable")
        assert not page.is_visible("#pfUseLtpBtn")

        page.fill("#pfCsvText", "symbol,quantity,average_price,last_price\nAAPL,2,180,200")
        assert "Use CSV LTP (200" in page.inner_text("#pfUseLtpBtn")
        page.fill("#pfCash", "1" + "0" * 21)
        page.press("#pfCash", "Enter")
        cash_row = page.locator("#pfImpactTable tr").filter(has_text="Available Cash")
        assert cash_row.locator("td").all_inner_texts() == [
            "Available Cash",
            "$1,000,000,000,000,000,000,000.00",
            "$999,999,999,999,999,999,800.00",
            "-$200.00",
        ]
        assert "to $999,999,999,999,999,999,800.00" in verdict.inner_text()
        browser.close()


def test_preflight_single_position_cap_evaluates_all_remaining_holdings() -> None:
    """Regression suite for portfolio-wide Max Single-Position Weight evaluation."""
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node not available in PATH")

    preflight_path = resources.files("tradegate.ui").joinpath("static", "preflight.js")
    script = f"""
const assert = require("assert");
const pf = require({json.dumps(str(preflight_path))});

assert.deepStrictEqual(pf.parseRiskGoal("keep at least USD 1,234.50 cash and cap each holding at 12.5%", "USD"),
  {{maxPositionWeightPct: 12.5, minCashReserve: 1234.5}});
assert.strictEqual(pf.parseRiskGoal("cap each holding at 100%; keep INR 1,20,000 cash", "INR").minCashReserve, 120000);
for (const goal of [
  "cap each holding at 10%", "cap each holding at 10%, cap each holding at 20%",
  "cap each holding at 20%, keep INR 10 cash or keep INR 20 cash",
  "cap each holding at 0%, keep INR 10 cash", "cap each holding at 101%, keep INR 10 cash",
  "cap each holding at 10%, keep INR 1,23 cash", "cap each holding at 10%, keep USD 20 cash",
  "cap each holding at 10%, keep 10 cash", "do not cap each holding at 35%, keep INR 10 cash",
  "cap each holding at 10%, keep INR 10 cash" + " ".repeat(160)
]) assert.ok(pf.parseRiskGoal(goal, "INR").error, goal);

const usdCsv = "symbol,quantity,average_price,last_price\\r\\nAAPL,0.125,200.4,210.8\\r\\nMSFT,1.5,400.2,410.6\\r\\n";
const inrCsv = "symbol,quantity,average_price,last_price\\r\\nM&M,3,1500.25,1600.5\\r\\nRELIANCE,2,2500,2400\\r\\n";

// 1. Exact USD handoff with maxPos=20%: MSFT (61.59%) MUST breach even though AAPL (13.175%) is <= 20%
const rUsd20 = pf.evaluatePreflight({{
  currency: "USD",
  snapshotTimestamp: "2026-12-15T10:00",
  csvText: usdCsv,
  availableCash: "357.75",
  limits: {{ maxPositionWeightPct: "20", maxOrderPctEquity: "15", maxGrossExposurePct: "80", minCashReserve: "200" }},
  trade: {{ side: "BUY", symbol: "AAPL", quantity: "0.5", price: "210.8" }},
}});
assert.strictEqual(rUsd20.status, "BREACH");
const msftBreach = rUsd20.breaches.find((b) => b.code === "MAX_POSITION_WEIGHT" && b.symbol === "MSFT");
assert.ok(msftBreach, "MSFT must be flagged over 20% cap");
assert.strictEqual(msftBreach.classification, "PRE_EXISTING_UNCHANGED");
assert.ok(msftBreach.reason.includes("61.59%") && msftBreach.reason.includes("not caused by this trade"));
assert.ok(!rUsd20.breaches.some((b) => b.symbol === "AAPL"), "AAPL (13.175%) must not breach 20%");

// 2. Genuine pass on exact USD handoff with maxPos=65%
const rUsd65 = pf.evaluatePreflight({{
  currency: "USD",
  snapshotTimestamp: "2026-12-15T10:00",
  csvText: usdCsv,
  availableCash: "357.75",
  limits: {{ maxPositionWeightPct: "65", maxOrderPctEquity: "15", maxGrossExposurePct: "80", minCashReserve: "200" }},
  trade: {{ side: "BUY", symbol: "AAPL", quantity: "0.5", price: "210.8" }},
}});
assert.strictEqual(rUsd65.status, "WITHIN_LIMITS");
assert.strictEqual(rUsd65.breaches.length, 0);
const passPos = rUsd65.checksPassed.find((c) => c.code === "MAX_POSITION_WEIGHT");
assert.ok(passPos && passPos.detail.includes("MSFT 61.59%"));

// 3. New breach (INR handoff maxPos=35%) vs Worsened + Pre-existing (INR handoff maxPos=20%)
const rInrNew = pf.evaluatePreflight({{
  currency: "INR",
  snapshotTimestamp: "2026-12-15T10:00",
  csvText: inrCsv,
  availableCash: "10398.50",
  limits: {{ maxPositionWeightPct: "35", maxOrderPctEquity: "25", maxGrossExposurePct: "70", minCashReserve: "5000" }},
  trade: {{ side: "BUY", symbol: "M&M", quantity: "2", price: "1600.5" }},
}});
assert.strictEqual(rInrNew.status, "BREACH");
assert.strictEqual(rInrNew.breaches.length, 1);
assert.strictEqual(rInrNew.breaches[0].symbol, "M&M");
assert.strictEqual(rInrNew.breaches[0].classification, "NEW_BREACH");

const rInrWorsened = pf.evaluatePreflight({{
  currency: "INR",
  csvText: inrCsv,
  availableCash: "10398.50",
  limits: {{ maxPositionWeightPct: "20" }},
  trade: {{ side: "BUY", symbol: "M&M", quantity: "2", price: "1600.5" }},
}});
assert.strictEqual(rInrWorsened.status, "BREACH");
assert.strictEqual(rInrWorsened.breaches.find((b) => b.symbol === "M&M").classification, "WORSENED_BREACH");
assert.strictEqual(rInrWorsened.breaches.find((b) => b.symbol === "RELIANCE").classification, "PRE_EXISTING_UNCHANGED");

// 4. Improving-but-still-over: SELL 0.5 MSFT reduces 61.59% -> 41.06% (still > 20%), not blamed on reducing trade
const rImproving = pf.evaluatePreflight({{
  currency: "USD",
  csvText: usdCsv,
  availableCash: "357.75",
  limits: {{ maxPositionWeightPct: "20" }},
  trade: {{ side: "SELL", symbol: "MSFT", quantity: "0.5", price: "410.6" }},
}});
assert.strictEqual(rImproving.status, "BREACH");
assert.strictEqual(rImproving.breaches.length, 1);
assert.strictEqual(rImproving.breaches[0].symbol, "MSFT");
assert.strictEqual(rImproving.breaches[0].classification, "PRE_EXISTING_IMPROVING");
assert.ok(rImproving.breaches[0].reason.includes("not caused by this reducing trade"));

// 5. Exact equality (20.00% == 20% cap) after trimming from 40.00% -> CURED & PASS
const eqCsv = "symbol,quantity,average_price,last_price\\nAAPL,40,95,100\\n";
const rEq = pf.evaluatePreflight({{
  currency: "USD",
  csvText: eqCsv,
  availableCash: "6000",
  limits: {{ maxPositionWeightPct: "20" }},
  trade: {{ side: "SELL", symbol: "AAPL", quantity: "20", price: "100" }},
}});
assert.strictEqual(rEq.status, "WITHIN_LIMITS");
assert.strictEqual(rEq.breaches.length, 0);
assert.ok(rEq.checksPassed.find((c) => c.code === "MAX_POSITION_WEIGHT").detail.includes("cured"));

// 6. Full exit of MSFT (1.5 -> 0) cures MSFT breach -> remaining AAPL (2.635%) <= 20% -> PASS
const rFullExit = pf.evaluatePreflight({{
  currency: "USD",
  csvText: usdCsv,
  availableCash: "357.75",
  limits: {{ maxPositionWeightPct: "20" }},
  trade: {{ side: "SELL", symbol: "MSFT", quantity: "1.5", price: "410.6" }},
}});
assert.strictEqual(rFullExit.status, "WITHIN_LIMITS");
assert.strictEqual(rFullExit.breaches.length, 0);
assert.ok(rFullExit.checksPassed.find((c) => c.code === "MAX_POSITION_WEIGHT").detail.includes("full exit"));

// 7. Non-traded holding pushed over exact 20% cap by trade fees lowering equityAfter
const feeCsv = "symbol,quantity,average_price,last_price\\nMSFT,1,190,200\\n";
const rFeePush = pf.evaluatePreflight({{
  currency: "USD",
  csvText: feeCsv,
  availableCash: "800",
  feeBps: "100",
  limits: {{ maxPositionWeightPct: "20" }},
  trade: {{ side: "BUY", symbol: "AAPL", quantity: "1", price: "100" }},
}});
assert.strictEqual(rFeePush.status, "BREACH");
const feeBreach = rFeePush.breaches.find((b) => b.symbol === "MSFT");
assert.ok(feeBreach && feeBreach.classification === "NEW_BREACH");
assert.ok(feeBreach.reason.includes("non-traded holding MSFT"));

const cashFixture = {{
  currency: "USD",
  csvText: "symbol,quantity,average_price,last_price\\nABC,30,1,1\\nXYZ,30,1,1",
  feeBps: "1",
  trade: {{ side: "BUY", symbol: "ABC", quantity: "5", price: "1" }},
}};
const cashShort = pf.evaluatePreflight({{
  ...cashFixture, availableCash: "5", limits: {{ maxPositionWeightPct: "100", minCashReserve: "0" }},
}});
const cashEnough = pf.evaluatePreflight({{
  ...cashFixture, availableCash: "40", limits: {{ maxPositionWeightPct: "35", minCashReserve: "35" }},
}});
for (const [result, expectedCash] of [[cashShort, -0.0005], [cashEnough, 34.9995]]) {{
  assert.strictEqual(result.status, "BREACH");
  assert.strictEqual(result.metrics.orderNotional, 5);
  assert.strictEqual(result.metrics.estimatedFee, 0.0005);
  assert.ok(Math.abs(result.metrics.cashAfter - expectedCash) < 1e-12);
}}
const shortfall = cashShort.breaches.find((b) => b.code === "INSUFFICIENT_CASH");
assert.match(shortfall.reason, /\\(\\$5\\.0005\\) exceeds available cash \\(\\$5\\.00(?:00)?\\) by \\$0\\.0005\\./);
assert.deepStrictEqual(cashEnough.breaches.map((b) => b.code), ["MAX_POSITION_WEIGHT", "MIN_CASH_RESERVE"]);
assert.strictEqual(cashEnough.checksPassed.find((c) => c.code === "CASH_SUFFICIENT").detail,
  "Remaining cash after trade: $34.9995.");

// 8. Consistent decimal half-away-from-zero percentage rounding (no 16.00% vs +16.01% or 13.175% -> 13.17%)
assert.strictEqual(pf.formatPct((3201 / 20000) * 100), "16.01%");
assert.strictEqual(pf.formatPctSigned(rInrNew.metrics.grossAfterPct - rInrNew.metrics.grossBeforePct), "+16.01%");
assert.strictEqual(pf.formatPct(rInrNew.metrics.orderPctEquity), "16.01%");
assert.strictEqual(pf.formatPct(rUsd20.metrics.symWeightAfterPct), "13.18%");
assert.strictEqual(pf.formatPct(rUsd20.metrics.symWeightBeforePct), "2.64%");
assert.strictEqual(pf.formatPct(rUsd20.metrics.grossBeforePct), "64.23%");
assert.strictEqual(pf.formatPct(rUsd20.metrics.grossAfterPct), "74.77%");

// 9. Sub-0.01% real breach (20.004% vs 20.00% cap) is NOT rounded away and displays 4-decimal precision
const tinyBreachCsv = "symbol,quantity,average_price,last_price\\nAAPL,2000.4,1,1\\n";
const rTiny = pf.evaluatePreflight({{
  currency: "USD",
  csvText: tinyBreachCsv,
  availableCash: "7999.6",
  limits: {{ maxPositionWeightPct: "20" }},
  trade: {{ side: "BUY", symbol: "MSFT", quantity: "1", price: "10" }},
}});
assert.strictEqual(rTiny.status, "BREACH");
const tinyB = rTiny.breaches.find((b) => b.symbol === "AAPL");
assert.ok(tinyB && tinyB.reason.includes("20.0040%") && tinyB.reason.includes("20.00%"));

// 10. Invalid long-only SELL (> held qty) fails closed with NO fabricated short-sale metrics or green passes
const rShortSell = pf.evaluatePreflight({{
  currency: "USD",
  csvText: usdCsv,
  availableCash: "357.75",
  limits: {{ maxPositionWeightPct: "20", maxGrossExposurePct: "80", minCashReserve: "200" }},
  trade: {{ side: "SELL", symbol: "AAPL", quantity: "10", price: "210.8" }},
}});
assert.strictEqual(rShortSell.status, "BREACH");
assert.strictEqual(rShortSell.metrics, null);
assert.strictEqual(rShortSell.checksPassed.length, 0);
assert.strictEqual(rShortSell.breaches.length, 1);
assert.strictEqual(rShortSell.breaches[0].code, "EXCEEDS_HELD_QUANTITY");

// 11. Gross exposure & min cash reserve distinguish PRE_EXISTING_IMPROVING on reducing SELL
const rGrossImprove = pf.evaluatePreflight({{
  currency: "USD",
  csvText: "symbol,quantity,average_price,last_price\\nAAPL,85,100,100\\n",
  availableCash: "1500",
  limits: {{ maxGrossExposurePct: "70", minCashReserve: "5000" }},
  trade: {{ side: "SELL", symbol: "AAPL", quantity: "10", price: "100" }},
}});
assert.strictEqual(rGrossImprove.status, "BREACH");
const gB = rGrossImprove.breaches.find((b) => b.code === "MAX_GROSS_EXPOSURE");
const cB = rGrossImprove.breaches.find((b) => b.code === "MIN_CASH_RESERVE");
assert.strictEqual(gB.classification, "PRE_EXISTING_IMPROVING");
assert.strictEqual(cB.classification, "PRE_EXISTING_IMPROVING");
assert.ok(gB.reason.includes("not caused by this reducing trade"));
assert.ok(cB.reason.includes("not caused by this reducing trade"));

// 12. Non-positive post-trade equity does not emit false percentage cap passes
const rNegEq = pf.evaluatePreflight({{
  currency: "USD",
  csvText: "symbol,quantity,average_price,last_price\\nAAPL,1,100,100\\n",
  availableCash: "0",
  feeBps: "1000",
  limits: {{ maxPositionWeightPct: "20", maxGrossExposurePct: "50" }},
  trade: {{ side: "BUY", symbol: "MSFT", quantity: "20", price: "100" }},
}});
assert.strictEqual(rNegEq.status, "BREACH");
assert.ok(rNegEq.breaches.some((b) => b.code === "NON_POSITIVE_POST_TRADE_EQUITY"));
assert.ok(!rNegEq.checksPassed.some((c) => c.code === "MAX_POSITION_WEIGHT" || c.code === "MAX_GROSS_EXPOSURE"));

// 13. Non-ASCII lookalikes (U+017F, U+212A, U+0410) rejected BEFORE uppercase
for (const badSym of ["\\u017fPY", "\\u212aO", "\\u0410APL"]) {{
  const norm = pf.normalizeEquitySymbol(badSym);
  assert.strictEqual(norm.ok, false, `Expected reject for ${{badSym}}`);
  assert.ok(norm.error.includes("non-ASCII"));

  const badCsv = `symbol,quantity,average_price,last_price\\n${{badSym}},1,100,100\\n`;
  const parsedBad = pf.parseHoldingsCsv(badCsv, "USD");
  assert.strictEqual(parsedBad.ok, false);
  assert.strictEqual(parsedBad.holdings.length, 0);

  const evalBadCsv = pf.evaluatePreflight({{
    currency: "USD",
    csvText: badCsv,
    availableCash: "1000",
    limits: {{ maxPositionWeightPct: "50" }},
    trade: {{ side: "BUY", symbol: "SPY", quantity: "1", price: "100" }},
  }});
  assert.strictEqual(evalBadCsv.status, "CANNOT_EVALUATE");
  assert.ok(evalBadCsv.blockers.some((b) => b.includes("non-ASCII")));

  const evalBadTrade = pf.evaluatePreflight({{
    currency: "USD",
    csvText: "symbol,quantity,average_price,last_price\\nSPY,1,100,100\\n",
    availableCash: "1000",
    limits: {{ maxPositionWeightPct: "50" }},
    trade: {{ side: "BUY", symbol: badSym, quantity: "1", price: "100" }},
  }});
  assert.strictEqual(evalBadTrade.status, "CANNOT_EVALUATE");
  assert.ok(evalBadTrade.blockers.some((b) => b.includes("Proposed symbol") && b.includes("non-ASCII")));
}}

// Valid ASCII symbols with ., -, &, lowercase, and Desk 25/32-char symbols normalize cleanly; 33-char rejected
assert.strictEqual(pf.normalizeEquitySymbol("m&m").symbol, "M&M");
assert.strictEqual(pf.normalizeEquitySymbol("brk.b").symbol, "BRK.B");
assert.strictEqual(pf.normalizeEquitySymbol("bf-b").symbol, "BF-B");

const sym25 = "ABCDEFGHIJKLMNOPQRSTUVWXY";
const sym32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ123456";
const sym33 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567";
assert.strictEqual(pf.normalizeEquitySymbol(sym25).ok, true);
assert.strictEqual(pf.normalizeEquitySymbol(sym32).ok, true);
assert.strictEqual(pf.normalizeEquitySymbol(sym33).ok, false);

for (const longSym of [sym25, sym32]) {{
  const longCsv = `symbol,quantity,average_price,last_price\\n${{longSym}},1,100,100\\n`;
  const rLong = pf.evaluatePreflight({{
    currency: "USD",
    csvText: longCsv,
    availableCash: "1000",
    limits: {{ maxPositionWeightPct: "50" }},
    trade: {{ side: "BUY", symbol: longSym, quantity: "1", price: "100" }},
  }});
  assert.strictEqual(rLong.status, "WITHIN_LIMITS", `Expected pass for ${{longSym.length}}-char symbol`);
  assert.strictEqual(rLong.metrics.symbol, longSym);
}}

const csv33 = `symbol,quantity,average_price,last_price\\n${{sym33}},1,100,100\\n`;
assert.strictEqual(pf.parseHoldingsCsv(csv33, "USD").ok, false);
const r33Trade = pf.evaluatePreflight({{
  currency: "USD",
  csvText: `symbol,quantity,average_price,last_price\\n${{sym32}},1,100,100\\n`,
  availableCash: "1000",
  limits: {{ maxPositionWeightPct: "50" }},
  trade: {{ side: "BUY", symbol: sym33, quantity: "1", price: "100" }},
}});
assert.strictEqual(r33Trade.status, "CANNOT_EVALUATE");

// 14. Supported quantities up to 8 decimals never display as "0"
assert.strictEqual(pf.formatQty(0.00000001), "0.00000001");
assert.strictEqual(pf.formatQty(0.0000001), "0.0000001");
assert.strictEqual(pf.formatQty(0.12345678), "0.12345678");
assert.strictEqual(pf.formatQty(0.00000001 + 0.00000002), "0.00000003");
assert.strictEqual(pf.formatQty(0), "0");
assert.strictEqual(pf.formatQty(1e-9), "1e-9");

// No comparison epsilon may turn an oversell, a positive fraction or a small shortfall into zero.
const precise = {{
  currency: "USD", csvText: "symbol,qty,ltp\\nABC,1,1", availableCash: "1",
  trade: {{ side: "BUY", symbol: "ABC", quantity: "1", price: "1.00000000000000000001" }},
  limits: {{ maxOrderNotional: "1", maxPositionWeightPct: "100", maxOrderPctEquity: "50",
             maxGrossExposurePct: "100", minCashReserve: "0" }},
}};
const over = pf.evaluatePreflight(precise);
assert.deepStrictEqual(over.breaches.map(b => b.code), ["INSUFFICIENT_CASH", "MAX_POSITION_WEIGHT",
  "MAX_ORDER_PCT_EQUITY", "MAX_ORDER_NOTIONAL", "MAX_GROSS_EXPOSURE", "MIN_CASH_RESERVE"]);
assert.strictEqual(over.metrics.cashAfter, -1e-20);
assert.doesNotThrow(() => JSON.stringify(over));
const atCap = {{ ...precise, trade: {{ ...precise.trade, price: "1" }} }};
assert.strictEqual(pf.evaluatePreflight(atCap).status, "WITHIN_LIMITS");
assert.strictEqual(pf.evaluatePreflight({{ ...atCap, feeBps: "0.0000001" }}).status, "BREACH");
const fractionalSell = pf.evaluatePreflight({{ ...precise,
  trade: {{ side: "SELL", symbol: "ABC", quantity: "1.00000000000000000001", price: "1" }},
}});
assert.strictEqual(fractionalSell.metrics, null);
assert.strictEqual(fractionalSell.breaches[0].code, "EXCEEDS_HELD_QUANTITY");
const exactCash = pf.evaluatePreflight({{ ...precise, availableCash: "0.3", limits: {{ maxOrderNotional: "0.30" }},
  trade: {{ side: "BUY", symbol: "ABC", quantity: "3", price: "0.1" }} }});
assert.strictEqual(exactCash.metrics.cashAfter, 0);
assert.strictEqual(exactCash.status, "WITHIN_LIMITS");
for (const bad of [
  "symbol,qty,ltp\\nABC,1,1,234", "symbol,qty,ltp,price\\nABC,1,10,1",
  'symbol,qty,ltp\\nABC,1,"1,2"', 'symbol,qty,ltp\\nABC,1,1"2"',
  'symbol,qty,ltp\\nABC,1,"1"2', "symbol,qty,ltp\\nABC,1,1 2",
]) assert.strictEqual(pf.evaluatePreflight({{ ...precise, csvText: bad }}).status, "CANNOT_EVALUATE", bad);
const grouped = pf.parseHoldingsCsv('symbol,qty,ltp\\nABC,1,"USD 1,234.50"', "USD");
assert.strictEqual(grouped.holdings[0].last_price, 1234.5);
const indian = pf.parseHoldingsCsv('symbol,qty,ltp\\nABC,1,"₹1,23,450.50"', "INR");
assert.strictEqual(indian.holdings[0].last_price, 123450.5);
assert.strictEqual(pf.evaluatePreflight({{ ...precise, csvText: "", csvResult: grouped,
  currency: "INR" }}).status, "CANNOT_EVALUATE");

// A mislabelled or shifted snapshot must block the cap decision instead of revaluing holdings.
const capCheck = {{ currency: "USD", availableCash: "500", limits: {{ maxPositionWeightPct: "66" }},
  trade: {{ side: "BUY", symbol: "AAPL", quantity: "1", price: "200" }} }};
const canonical = pf.evaluatePreflight({{ ...capCheck,
  csvText: "symbol,quantity,average_price,last_price\\nAAPL,2,180,200" }});
assert.strictEqual(canonical.status, "BREACH");
assert.ok(canonical.breaches[0].reason.includes("44.44% to 66.67%"), canonical.breaches[0].reason);
const relabelled = pf.evaluatePreflight({{ ...capCheck,
  csvText: "symbol,quantity,price,last_price\\nAAPL,2,180,200" }});
assert.strictEqual(relabelled.status, "CANNOT_EVALUATE");
assert.strictEqual(relabelled.metrics, null);
assert.ok(relabelled.blockers.includes(
  'Ambiguous CSV: columns "price" and "last_price" both map to last_price. Keep only one, then re-run.'));
const shifted = pf.evaluatePreflight({{ ...capCheck, limits: {{ maxPositionWeightPct: "68" }},
  csvText: "symbol,quantity,average_price,last_price\\nAAPL,2,1,234.50,200.00" }});
assert.strictEqual(shifted.status, "CANNOT_EVALUATE");
assert.ok(shifted.blockers.some((b) => b.startsWith(
  "Row 2: expected 4 columns (symbol, quantity, average_price, last_price), found 5.")), shifted.blockers);
const hugeCash = pf.evaluatePreflight({{ ...capCheck, availableCash: "1" + "0".repeat(32),
  csvText: "symbol,quantity,average_price,last_price\\nAAPL,2,180,200" }});
assert.strictEqual(hugeCash.status, "CANNOT_EVALUATE");
assert.ok(hugeCash.blockers.some((b) => b.includes("at most 32 digits")), hugeCash.blockers);

// Accepted large balances keep distinct exact before/after cash instead of collapsing through Number.
for (const [cash, before, after] of [
  ["1" + "0".repeat(21), "$1,000,000,000,000,000,000,000.00", "$999,999,999,999,999,999,800.00"],
  ["9".repeat(32) + ".99", "$99,999,999,999,999,999,999,999,999,999,999.99",
   "$99,999,999,999,999,999,999,999,999,999,799.99"],
]) {{
  const large = pf.evaluatePreflight({{ ...capCheck, availableCash: cash,
    csvText: "symbol,quantity,average_price,last_price\\nAAPL,2,180,200" }});
  assert.strictEqual(large.status, "WITHIN_LIMITS");
  const exact = large.metrics.exact;
  assert.deepStrictEqual([exact.cashBefore, exact.cashAfter, exact.cashDelta], [before, after, "-$200.00"]);
  assert.ok(large.checksPassed.some((c) => c.detail === `Remaining cash after trade: ${{after}}.`));
}}
const inrFee = pf.evaluatePreflight({{ ...capCheck, currency: "INR", availableCash: "12345678901234567890.5",
  feeBps: "0.001", csvText: "symbol,quantity,average_price,last_price\\nAAPL,2,180,200" }});
assert.strictEqual(inrFee.metrics.exact.cashAfter, "₹1,23,45,67,89,01,23,45,67,690.499980");
assert.strictEqual(inrFee.metrics.exact.equityDelta, "-₹0.000020");

console.log("PREFLIGHT_REGRESSION_OK");
"""
    proc = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, check=False)  # noqa: S603
    assert proc.returncode == 0, f"Node regression failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "PREFLIGHT_REGRESSION_OK" in proc.stdout


@pytest.mark.parametrize("tz", ["Asia/Kolkata", "America/Los_Angeles"])
def test_preflight_flags_file_name_date_conflicts_beside_verdict(tz: str) -> None:
    import os
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node not available in PATH")
    preflight_path = resources.files("tradegate.ui").joinpath("static", "preflight.js")
    script = f"""
const assert = require("assert");
const pf = require({json.dumps(str(preflight_path))});
const now = new Date(2026, 11, 30, 0, 40).getTime();
const base = {{ currency: "INR", availableCash: "10000", nowMs: now,
  csvText: "symbol,quantity,average_price,last_price\\nSYNA,3,1500.25,1600.5\\nSYNB,2,2500,2400\\n",
  limits: {{ maxPositionWeightPct: "90" }}, trade: {{ side: "BUY", symbol: "SYNA", quantity: "1", price: "1600.5" }} }};

// Old Desk export with a newer manual timestamp: never a silent FRESH all-clear.
const old = pf.evaluatePreflight({{ ...base, fileNameDate: "2026-12-20", snapshotTimestamp: "2026-12-30T00:31" }});
assert.strictEqual(old.status, "WITHIN_LIMITS");
assert.strictEqual(old.freshness.status, "DATE_CONFLICT");
assert.deepStrictEqual([old.freshness.fileNameDate, old.freshness.timestampDate], ["2026-12-20", "2026-12-30"]);
assert.match(old.verdictLabel, /SNAPSHOT DATES CONFLICT/);
assert.ok(old.warnings.some((w) => w.includes("2026-12-20") && w.includes("2026-12-30") && w.includes("Re-export")));

// Local calendar date of the datetime-local value, never its UTC date.
const same = pf.evaluatePreflight({{ ...base, fileNameDate: "2026-12-30", snapshotTimestamp: "2026-12-30T00:31" }});
assert.strictEqual(same.freshness.status, "FRESH");
assert.strictEqual(same.verdictLabel, "WITHIN USER LIMITS (INFORMATIONAL)");
const local = new Date(2026, 11, 30, 0, 31);
const instant = pf.evaluateFreshness(local.toISOString(), now, "2026-12-30");
assert.strictEqual(instant.status, "FRESH", JSON.stringify(instant));

// No file date (renamed or pasted CSV): unchanged behaviour.
const noDate = pf.evaluatePreflight({{ ...base, snapshotTimestamp: "2026-12-30T00:31" }});
assert.strictEqual(noDate.freshness.status, "FRESH");
assert.strictEqual(pf.evaluateFreshness("2026-12-30T00:31", now, "not-a-date").status, "FRESH");

// A missing timestamp never borrows the file date.
const missing = pf.evaluatePreflight({{ ...base, fileNameDate: "2026-12-20", snapshotTimestamp: "" }});
assert.strictEqual(missing.freshness.status, "UNVERIFIED");
assert.match(missing.freshness.message, /2026-12-20, which is not proof and was not used/);

// Stale same-date snapshot is labelled stale; a real breach keeps precedence over the date note.
const stale = pf.evaluatePreflight({{ ...base, fileNameDate: "2026-12-20", snapshotTimestamp: "2026-12-20T09:00" }});
assert.strictEqual(stale.freshness.status, "STALE");
assert.match(stale.verdictLabel, /STALE SNAPSHOT/);
const breach = pf.evaluatePreflight({{ ...base, limits: {{ maxPositionWeightPct: "10" }},
  fileNameDate: "2026-12-20", snapshotTimestamp: "2026-12-30T00:31" }});
assert.strictEqual(breach.status, "BREACH");
assert.strictEqual(breach.freshness.status, "DATE_CONFLICT");
console.log("DATE_CONFLICT_OK");
"""
    env = {**os.environ, "TZ": tz}
    proc = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, check=False, env=env)  # noqa: S603
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "DATE_CONFLICT_OK" in proc.stdout


def test_deploy_check_detects_stale_assets_and_revision(ui_server: tuple[str, Path]) -> None:
    from tradegate import deploy_check
    from tradegate.ui import build_info

    base_url, _ = ui_server
    status, health = _http_request(base_url, "GET", "/healthz")
    assert status == 200
    assert health["build"]["version"] == build_info.__version__
    assert health["build"]["assets"] == build_info.local_asset_hashes()

    report = deploy_check.check_deployment(base_url)
    assert report["ok"], report["problems"]
    assert report["deployed"]["revision"] is None

    def stale_fetch(url: str) -> bytes:
        body = deploy_check._default_fetch(url)
        return body + b"\n// older build" if url.endswith("/assets/preflight.js") else body

    stale = deploy_check.check_deployment(base_url, expected_revision="a" * 40, fetch=stale_fetch)
    assert not stale["ok"]
    assert any(p.startswith("/assets/preflight.js sha256") for p in stale["problems"])
    assert any(p.startswith("revision None") for p in stale["problems"])
    assert deploy_check.main(["--url", base_url]) == 0


def test_deploy_check_workspace_contract(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from io import BytesIO

    from tradegate import deploy_check
    from tradegate.ui import build_info
    from tradegate.ui.policy import build_mcp_config_payload

    static = resources.files("tradegate.ui").joinpath("static")
    replies = {route: static.joinpath(name).read_bytes() for route, name in build_info.CHECKED_ASSETS.items()}
    build = build_info.build_info({route: ("", body) for route, body in replies.items()})
    replies["/healthz"] = json.dumps({"ok": True, "build": build}).encode()
    tools = build_mcp_config_payload()["tools"]
    replies["/api/mcp-config"] = json.dumps({"tools": tools}).encode()

    def respond(request: urllib.request.Request, *, timeout: int) -> BytesIO:
        assert request.get_method() == "GET"
        if request.selector not in replies:
            raise urllib.error.URLError("missing endpoint")
        return BytesIO(replies[request.selector])

    monkeypatch.setattr(deploy_check, "urlopen", respond)

    def check(*flags: str) -> list[str]:
        code = deploy_check.main(["--url", "https://app.example", *flags])
        output = capsys.readouterr().out
        assert "private" not in output
        report = json.loads(output)
        assert report["ok"] is (not report["problems"])
        assert code == int(bool(report["problems"]))
        return report["problems"]

    assert not check()  # A guest deployment need not expose /api/account.
    assert "/api/account" in check("--expect-workspace")[0]
    for body in (
        b"not JSON",
        b"[]",
        b'{"enabled":false,"authenticated":false}',
        b'{"enabled":1,"authenticated":false}',
        b'{"enabled":true}',
        b'{"enabled":true,"authenticated":true,"csrf_token":"private"}',
    ):
        replies["/api/account"] = body
        assert "/api/account" in check("--expect-workspace")[0]

    replies["/api/account"] = b'{"enabled":true,"authenticated":false,"login_url":"/auth/login"}'
    assert not check("--expect-workspace")
    legacy = [tool for tool in tools if tool != "get_agent_status"]
    for stale in (legacy, [*legacy, "different_tool"]):
        replies["/api/mcp-config"] = json.dumps({"tools": stale}).encode()
        assert "MCP setup kit tools" in check("--expect-workspace")[0]


def test_build_revision_accepts_only_full_git_sha(monkeypatch: pytest.MonkeyPatch) -> None:
    from tradegate.ui import build_info

    monkeypatch.setattr(build_info, "_installed_direct_url", lambda: None)
    monkeypatch.setenv(build_info.REVISION_ENV, "B010DE316F90D405A7F75905B59142E6789CB572")
    assert build_info.build_revision() == "b010de316f90d405a7f75905b59142e6789cb572"
    for raw in ("", "b010de3", "not-a-sha" * 5):
        monkeypatch.setenv(build_info.REVISION_ENV, raw)
        assert build_info.build_revision() is None


def test_build_revision_falls_back_only_to_public_git_install(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from tradegate.ui import build_info

    sha = "b6587862a08e83b3ef9c8090bea978183a4935b5"

    def git_install(url: str = "https://github.com/hkedia08/tradegate.git", commit: object = sha) -> str:
        return json.dumps({"url": url, "vcs_info": {"vcs": "git", "requested_revision": sha, "commit_id": commit}})

    def revision(direct_url: str | None, env: str | None = None) -> str | None:
        monkeypatch.setattr(build_info, "_installed_direct_url", lambda: direct_url)
        if env is None:
            monkeypatch.delenv(build_info.REVISION_ENV, raising=False)
        else:
            monkeypatch.setenv(build_info.REVISION_ENV, env)
        return build_info.build_revision()

    assert revision(git_install()) == sha
    assert revision(git_install("https://github.com/hkedia08/tradegate")) == sha
    assert revision(git_install(), env="") == sha
    assert revision(git_install(), env="a" * 40) == "a" * 40
    for direct_url in (
        None,
        "{not json",
        "[]",
        json.dumps({"url": "file:///C:/src/tradegate", "dir_info": {"editable": True}}),
        json.dumps({"url": "https://example.com/tradegate_firewall-0.3.0-py3-none-any.whl", "archive_info": {}}),
        git_install("https://github.com/someone-else/tradegate.git"),
        git_install("https://token@github.com/hkedia08/tradegate.git"),
        git_install(commit="B6587862A08E83B3EF9C8090BEA978183A4935B5"),
        git_install(commit=sha[:12]),
        git_install(commit=None),
        json.dumps({"url": [], "vcs_info": {"vcs": "git", "commit_id": sha}}),
        json.dumps({"url": {}, "vcs_info": {"vcs": "git", "commit_id": sha}}),
        json.dumps({"url": "https://github.com/hkedia08/tradegate.git", "vcs_info": []}),
        json.dumps({"url": "https://github.com/hkedia08/tradegate.git", "vcs_info": {"vcs": "hg", "commit_id": sha}}),
    ):
        assert revision(direct_url) is None, direct_url
    assert revision(git_install(), env="not-a-sha") is None


def test_ui_api_rejects_non_ascii_lookalike_symbols(ui_server: tuple[str, Path]) -> None:
    base_url, _ = ui_server

    status, err = _http_request(
        base_url,
        "POST",
        "/api/order",
        {"action": "check", "symbol": "\u017fPY", "side": "BUY", "quantity": 1},
    )
    assert status == 400
    assert "ascii" in err["error"].lower()

    status, err_pol = _http_request(
        base_url,
        "POST",
        "/api/policy",
        {"blocked_symbols": "\u017fPY"},
    )
    assert status == 400
    assert "ascii" in err_pol["error"].lower()


def test_retry_storm_original_uses_only_the_matching_first_result() -> None:
    from tradegate.ui.scenarios import _storm_retry_view

    first = {
        "client_order_id": "s-1",
        "approved": True,
        "submitted": False,
        "status": "UNKNOWN",
        "fill": None,
        "requested_quantity": 15,
        "adjusted_quantity": None,
        "reasons": [],
        "retry_blocked": False,
    }
    blocked = {
        "retry_blocked": True,
        "reasons": ["duplicate: identical order 's-1' approved 0s ago"],
        "original_order": {"outcome": "UNKNOWN", "client_order_id": "s-5"},
    }
    assert _storm_retry_view(first, blocked, "NVDA", "BUY")["original_order"]["outcome"] == "UNKNOWN"
    filled = {**first, "submitted": True, "status": "FILLED", "fill": {"quantity": 15}}
    assert _storm_retry_view(filled, blocked, "NVDA", "BUY")["original_order"]["outcome"] == "FILLED"
    other = {**blocked, "reasons": ["duplicate: identical order 'elsewhere' approved 0s ago"]}
    assert _storm_retry_view(filled, other, "NVDA", "BUY")["original_order"] == blocked["original_order"]
    assert _storm_retry_view(filled, {"retry_blocked": False, "reasons": ["kill switch active"]}, "NVDA", "BUY") == {
        "retry_blocked": False,
        "original_order": None,
    }
