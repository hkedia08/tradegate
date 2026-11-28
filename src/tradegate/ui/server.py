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


_STATIC_ASSETS: dict[str, tuple[str, str]] = {
    "/assets/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/assets/app.js": ("app.js", "application/javascript; charset=utf-8"),
}

_POST_SESSION_ROUTES: dict[str, Callable[[SandboxSession, dict[str, Any]], dict[str, Any]]] = {
    "/api/order": lambda sess, payload: sess.handle_order(payload),
    "/api/policy": lambda sess, payload: sess.update_policy(payload),
    "/api/kill-switch/trip": lambda sess, payload: sess.trip_kill_switch(payload),
    "/api/kill-switch/release": lambda sess, payload: sess.release_kill_switch(payload),
    "/api/audit/verify": lambda sess, _payload: sess.verify_audit(),
    "/api/reset": lambda sess, _payload: {"ok": True, "state": sess.reset()},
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
        return self.server.provider.resolve(self._extract_cookie_sid())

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

    def do_HEAD(self) -> None:
        path = urlparse(self.path).path
        if path == "/healthz":
            self._send_json(HTTPStatus.OK, self.server.provider.health_info(), send_body=False)
            return
        if path in {"/", "/index.html"}:
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", self.server.index_html, send_body=False)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"not found: {path}"}, send_body=False)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/healthz":
            self._send_json(HTTPStatus.OK, self.server.provider.health_info())
            return

        if path in self.server.static_assets:
            ctype, payload = self.server.static_assets[path]
            self._send_bytes(HTTPStatus.OK, ctype, payload)
            return

        if path == "/api/mcp-config":
            self._send_json(HTTPStatus.OK, build_mcp_config_payload())
            return

        if path in {"/", "/index.html"}:
            _, cookie = self._resolve_session()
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
            handler = _POST_SESSION_ROUTES.get(path)
            if handler is not None:
                self._send_json(HTTPStatus.OK, handler(sess, payload), set_cookie=cookie)
                return
            if path.startswith("/api/scenario/"):
                scenario_id = path.removeprefix("/api/scenario/").strip("/")
                self._send_json(HTTPStatus.OK, sess.run_scenario(scenario_id), set_cookie=cookie)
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
