"""Stdlib HTTP server and route handler for the interactive TradeGate Web UI."""

from __future__ import annotations

import json
import os
import signal
import threading
import webbrowser
from collections.abc import Callable
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import ValidationError

from tradegate.risk.kill_switch import KillSwitchError

from .metrics import MetricsCollector
from .policy import build_mcp_config_payload
from .sandbox import (
    DEFAULT_MAX_SESSIONS,
    DEFAULT_SESSION_TTL_SECONDS,
    SESSION_COOKIE_NAME,
    SandboxSession,
    SessionManager,
    SessionProvider,
    SingleSessionProvider,
)

MAX_BODY_BYTES = 64 * 1024

_CSP_BASE = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; connect-src 'self'; base-uri 'self'; form-action 'self'"
)


def _build_frame_headers() -> tuple[str, str | None]:
    """Return ``(csp_header, x_frame_options_or_none)``.

    Defaults to strict ``frame-ancestors 'none'`` + ``X-Frame-Options: DENY``.
    Set ``TRADEGATE_FRAME_ANCESTORS`` (space-separated origins, e.g. ``https://huggingface.co``)
    when embedding inside platforms like Hugging Face Spaces.
    """
    raw = os.environ.get("TRADEGATE_FRAME_ANCESTORS", "").strip()
    if not raw:
        return f"{_CSP_BASE}; frame-ancestors 'none'", "DENY"
    origins = " ".join(tok for tok in raw.split() if tok.startswith(("https://", "http://")))
    if not origins:
        return f"{_CSP_BASE}; frame-ancestors 'none'", "DENY"
    return f"{_CSP_BASE}; frame-ancestors 'self' {origins}", None


_OG_IMAGE_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="630" viewBox="0 0 1200 630">'
    b"<defs>"
    b'<linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">'
    b'<stop offset="0%" stop-color="#07080b"/>'
    b'<stop offset="100%" stop-color="#111622"/>'
    b"</linearGradient>"
    b'<linearGradient id="accent" x1="0" y1="0" x2="1" y2="0">'
    b'<stop offset="0%" stop-color="#30d158"/>'
    b'<stop offset="100%" stop-color="#64d2ff"/>'
    b"</linearGradient>"
    b"</defs>"
    b'<rect width="1200" height="630" fill="url(#bg)"/>'
    b'<rect x="52" y="52" width="1096" height="526" rx="28" fill="#12151d" '
    b'stroke="#ffffff" stroke-opacity="0.12" stroke-width="1.5"/>'
    b'<g transform="translate(104, 112)">'
    b'<rect width="60" height="60" rx="16" fill="#1c212c" stroke="#ffffff" stroke-opacity="0.18"/>'
    b'<path d="M30 13L15 19.5V31C15 40.5 21.1 48 30 50.8C38.9 48 45 40.5 45 31V19.5L30 13Z" '
    b'fill="none" stroke="#f5f5f7" stroke-width="2.6" stroke-linejoin="round"/>'
    b'<path d="M24 31.5L28.2 35.7L36.8 26.8" fill="none" stroke="#30d158" '
    b'stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round"/>'
    b'<text x="80" y="30" fill="#f5f5f7" font-family="-apple-system,Segoe UI,sans-serif" '
    b'font-size="28" font-weight="700" letter-spacing="2">TRADEGATE</text>'
    b'<text x="80" y="54" fill="#8a8f9e" font-family="-apple-system,Segoe UI,sans-serif" '
    b'font-size="16" font-weight="600" letter-spacing="2">'
    b"THE CLOUDFLARE WAF FOR AI TRADING AGENTS</text>"
    b"</g>"
    b'<text x="104" y="270" fill="#f5f5f7" font-family="-apple-system,Segoe UI,sans-serif" '
    b'font-size="56" font-weight="700">1-Line MCP Safety Proxy</text>'
    b'<text x="104" y="335" fill="url(#accent)" font-family="-apple-system,Segoe UI,sans-serif" '
    b'font-size="52" font-weight="700">&amp; Chaos Agent Arena</text>'
    b'<text x="104" y="405" fill="#b4b7c2" font-family="-apple-system,Segoe UI,sans-serif" font-size="24">'
    b"Alpaca  &#183;  Zerodha Kite  &#183;  IBKR  &#183;  Hyperliquid  &#183;  Coinbase</text>"
    b'<g transform="translate(104, 456)" font-family="ui-monospace,Consolas,monospace" font-size="18">'
    b'<rect width="236" height="48" rx="24" fill="#30d158" fill-opacity="0.14" '
    b'stroke="#30d158" stroke-opacity="0.45"/>'
    b'<text x="24" y="30" fill="#30d158" font-weight="700">&lt;1ms Risk Gates</text>'
    b'<rect x="256" width="268" height="48" rx="24" fill="#0a84ff" fill-opacity="0.16" '
    b'stroke="#0a84ff" stroke-opacity="0.45"/>'
    b'<text x="280" y="30" fill="#64d2ff" font-weight="700">SHA-256 Audit Chain</text>'
    b'<rect x="544" width="260" height="48" rx="24" fill="#ff9f0a" fill-opacity="0.15" '
    b'stroke="#ff9f0a" stroke-opacity="0.45"/>'
    b'<text x="568" y="30" fill="#ff9f0a" font-weight="700">HITL Soft-Cap Gate</text>'
    b"</g>"
    b"</svg>"
)

_STATIC_ASSETS: dict[str, tuple[str, str]] = {
    "/assets/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/assets/preflight.js": ("preflight.js", "application/javascript; charset=utf-8"),
    "/assets/app.js": ("app.js", "application/javascript; charset=utf-8"),
}

_POST_SESSION_ROUTES: dict[str, tuple[str, Callable[[SandboxSession, dict[str, Any]], dict[str, Any]]]] = {
    "/api/order": ("custom_orders", lambda sess, payload: sess.handle_order(payload)),
    "/api/policy": ("policy_updates", lambda sess, payload: sess.update_policy(payload)),
    "/api/kill-switch/trip": ("kill_switch_trips", lambda sess, payload: sess.trip_kill_switch(payload)),
    "/api/kill-switch/release": ("kill_switch_releases", lambda sess, payload: sess.release_kill_switch(payload)),
    "/api/audit/verify": ("audit_verifies", lambda sess, _payload: sess.verify_audit()),
    "/api/reset": ("resets", lambda sess, _payload: {"ok": True, "state": sess.reset()}),
}


def _load_static_bytes(filename: str) -> bytes:
    return resources.files("tradegate.ui").joinpath("static", filename).read_bytes()


def _format_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", ()) if p != "__root__")
        msg = str(err.get("msg", "invalid input")).removeprefix("Value error, ")
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts) or str(exc)


class _PayloadTooLargeError(ValueError):
    """Raised when an HTTP request body exceeds :data:`MAX_BODY_BYTES`."""


class TradeGateUIServer(ThreadingHTTPServer):
    """ThreadingHTTPServer delegating sandbox isolation to a :class:`SessionProvider` strategy."""

    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], *, provider: SessionProvider) -> None:
        self.provider = provider
        self.metrics = MetricsCollector()
        self.csp_policy, self.x_frame_options = _build_frame_headers()
        self.index_html = _load_static_bytes("index.html")
        self.static_assets: dict[str, tuple[str, bytes]] = {
            route: (ctype, _load_static_bytes(fname)) for route, (fname, ctype) in _STATIC_ASSETS.items()
        }
        super().__init__(server_address, TradeGateUIHandler)

    def close_resources(self) -> None:
        self.provider.close()

    def __enter__(self) -> TradeGateUIServer:
        return self

    def __exit__(self, *exc: object) -> None:
        self.server_close()
        self.close_resources()


class TradeGateUIHandler(BaseHTTPRequestHandler):
    server: TradeGateUIServer

    def log_message(self, format: str, *args: object) -> None:
        # Suppress noisy per-request stderr logs; CLI prints startup URL cleanly.
        return

    def _extract_cookie_sid(self) -> str | None:
        raw_cookie = self.headers.get("Cookie")
        if not raw_cookie:
            return None
        jar = SimpleCookie()
        try:
            jar.load(raw_cookie)
        except Exception:
            return None
        morsel = jar.get(SESSION_COOKIE_NAME)
        return morsel.value if morsel is not None else None

    def _resolve_session(self) -> tuple[SandboxSession, str | None]:
        sess, cookie = self.server.provider.resolve(self._extract_cookie_sid())
        if cookie is not None:
            self.server.metrics.record_session_created()
        return sess, cookie

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        body: bytes,
        *,
        extra_headers: dict[str, str] | None = None,
        set_cookie: str | None = None,
        send_body: bool = True,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if self.server.x_frame_options:
            self.send_header("X-Frame-Options", self.server.x_frame_options)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", self.server.csp_policy)
        if set_cookie:
            self.send_header("Set-Cookie", set_cookie)
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if send_body:
            self.wfile.write(body)

    def _send_json(
        self,
        status: int,
        data: dict[str, Any],
        *,
        set_cookie: str | None = None,
        extra_headers: dict[str, str] | None = None,
        send_body: bool = True,
    ) -> None:
        raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
        self._send_bytes(
            status,
            "application/json; charset=utf-8",
            raw,
            extra_headers=extra_headers,
            set_cookie=set_cookie,
            send_body=send_body,
        )

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0") or "0"
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("invalid Content-Length header") from exc
        if length <= 0:
            return {}
        if length > MAX_BODY_BYTES:
            # Drain a bounded amount of unread request bytes and close cleanly to avoid TCP RST on Windows.
            remaining = min(length, 512 * 1024)
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 16384))
                if not chunk:
                    break
                remaining -= len(chunk)
            self.close_connection = True
            raise _PayloadTooLargeError(f"request body exceeds {MAX_BODY_BYTES} byte limit")
        raw = self.rfile.read(length)
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object")
        return parsed

    def _health_payload(self) -> dict[str, Any]:
        return {
            **self.server.provider.health_info(),
            **self.server.metrics.health_summary(),
        }

    def do_HEAD(self) -> None:
        path = urlparse(self.path).path
        if path == "/healthz":
            self._send_json(HTTPStatus.OK, self._health_payload(), send_body=False)
            return
        if path == "/og-image.svg":
            self._send_bytes(HTTPStatus.OK, "image/svg+xml; charset=utf-8", _OG_IMAGE_SVG, send_body=False)
            return
        if path == "/api/metrics":
            snap = self.server.metrics.snapshot(health_info=self.server.provider.health_info())
            self._send_json(HTTPStatus.OK, snap, send_body=False)
            return
        if path in {"/", "/index.html"}:
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", self.server.index_html, send_body=False)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"not found: {path}"}, send_body=False)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/healthz":
            self._send_json(HTTPStatus.OK, self._health_payload())
            return

        if path == "/og-image.svg":
            self._send_bytes(HTTPStatus.OK, "image/svg+xml; charset=utf-8", _OG_IMAGE_SVG)
            return

        if path == "/api/metrics":
            snap = self.server.metrics.snapshot(health_info=self.server.provider.health_info())
            self._send_json(HTTPStatus.OK, snap)
            return

        if path in self.server.static_assets:
            ctype, payload = self.server.static_assets[path]
            self._send_bytes(HTTPStatus.OK, ctype, payload)
            return

        if path == "/api/mcp-config":
            self.server.metrics.record_action("mcp_config_views")
            self._send_json(HTTPStatus.OK, build_mcp_config_payload())
            return

        if path in {"/", "/index.html"}:
            _, cookie = self._resolve_session()
            self.server.metrics.record_page_view()
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", self.server.index_html, set_cookie=cookie)
            return

        if path == "/api/state":
            sess, cookie = self._resolve_session()
            self._send_json(HTTPStatus.OK, sess.get_state(), set_cookie=cookie)
            return

        if path == "/api/policy":
            sess, cookie = self._resolve_session()
            self._send_json(HTTPStatus.OK, sess.get_policy(), set_cookie=cookie)
            return

        if path == "/api/audit/download":
            sess, cookie = self._resolve_session()
            raw = sess.export_audit_bytes()
            self.server.metrics.record_action("audit_downloads")
            self._send_bytes(
                HTTPStatus.OK,
                "application/x-ndjson; charset=utf-8",
                raw,
                extra_headers={"Content-Disposition": 'attachment; filename="tradegate-audit.jsonl"'},
                set_cookie=cookie,
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"not found: {path}"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        cookie: str | None = None
        try:
            payload = self._read_json_body()
            sess, cookie = self._resolve_session()
            route = _POST_SESSION_ROUTES.get(path)
            if route is not None:
                metric_name, handler = route
                result = handler(sess, payload)
                is_blocked = metric_name == "custom_orders" and result.get("approved") is False
                self.server.metrics.record_action(metric_name, blocked=is_blocked)
                self._send_json(HTTPStatus.OK, result, set_cookie=cookie)
                return
            if path.startswith("/api/scenario/"):
                scenario_id = path.removeprefix("/api/scenario/").strip("/")
                result = sess.run_scenario(scenario_id)
                is_blocked = result.get("approved") is False
                self.server.metrics.record_scenario(scenario_id, blocked=is_blocked)
                self._send_json(HTTPStatus.OK, result, set_cookie=cookie)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"not found: {path}"}, set_cookie=cookie)
        except _PayloadTooLargeError as exc:
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"error": str(exc)},
                extra_headers={"Connection": "close"},
            )
        except KeyError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc.args[0])}, set_cookie=cookie)
        except ValidationError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": _format_validation_error(exc)}, set_cookie=cookie)
        except (ValueError, KillSwitchError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)}, set_cookie=cookie)
        except Exception as exc:  # pragma: no cover - defensive fail-closed JSON response
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": f"{type(exc).__name__}: {exc}"},
                set_cookie=cookie,
            )


def create_ui_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8790,
    state_dir: Path | None = None,
    multi_session: bool = False,
    max_sessions: int = DEFAULT_MAX_SESSIONS,
    session_ttl_seconds: float = DEFAULT_SESSION_TTL_SECONDS,
) -> TradeGateUIServer:
    """Create a bound :class:`TradeGateUIServer` ready for ``serve_forever()``."""
    provider: SessionProvider
    if multi_session:
        if state_dir is not None:
            raise ValueError("--multi-session cannot be combined with --state-dir")
        provider = SessionManager(max_sessions=max_sessions, idle_ttl_seconds=session_ttl_seconds)
    else:
        provider = SingleSessionProvider(SandboxSession(state_dir=state_dir))

    try:
        return TradeGateUIServer((host, port), provider=provider)
    except Exception:
        provider.close()
        raise


def run_ui_server(
    *,
    host: str = "127.0.0.1",
    port: int | None = None,
    state_dir: Path | None = None,
    open_browser: bool = True,
    multi_session: bool = False,
    max_sessions: int = DEFAULT_MAX_SESSIONS,
    session_ttl_seconds: float = DEFAULT_SESSION_TTL_SECONDS,
) -> int:
    """Start the interactive TradeGate Web UI server and block until interrupted."""
    resolved_port = port if port is not None else int(os.environ.get("PORT", "8790"))
    with create_ui_server(
        host=host,
        port=resolved_port,
        state_dir=state_dir,
        multi_session=multi_session,
        max_sessions=max_sessions,
        session_ttl_seconds=session_ttl_seconds,
    ) as server:
        bound_host, bound_port = server.server_address[:2]
        url = f"http://{bound_host}:{bound_port}"
        print(f"TradeGate Execution Firewall UI -> {url}")
        print(server.provider.describe())
        print("Press Ctrl+C to stop.")

        def _handle_sigterm(_signum: int, _frame: object) -> None:
            threading.Thread(target=server.shutdown, daemon=True).start()

        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_sigterm)

        if open_browser:
            threading.Timer(0.35, lambda: webbrowser.open(url)).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
