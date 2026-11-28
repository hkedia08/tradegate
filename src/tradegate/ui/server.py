"""Stdlib HTTP server and route handler for the interactive TradeGate Web UI."""

from __future__ import annotations

import json
import os
import signal
import threading
import webbrowser
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from tradegate.risk.kill_switch import KillSwitchError

from .policy import build_mcp_config_payload
from .sandbox import DEFAULT_MAX_SESSIONS, DEFAULT_SESSION_TTL_SECONDS, SandboxSession, SessionManager

SESSION_COOKIE_NAME = "tg_sid"
MAX_BODY_BYTES = 64 * 1024

_STATIC_ASSETS: dict[str, tuple[str, str]] = {
    "/assets/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/assets/app.js": ("app.js", "application/javascript; charset=utf-8"),
}


def _load_static_bytes(filename: str) -> bytes:
    return resources.files("tradegate.ui").joinpath("static", filename).read_bytes()


class _PayloadTooLargeError(ValueError):
    """Raised when an HTTP request body exceeds :data:`MAX_BODY_BYTES`."""


class TradeGateUIServer(ThreadingHTTPServer):
    """ThreadingHTTPServer serving either a single persistent SandboxSession or a multi-visitor pool."""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        session: SandboxSession | None = None,
        session_manager: SessionManager | None = None,
    ) -> None:
        if (session is None) == (session_manager is None):
            raise ValueError("Provide exactly one of session or session_manager")
        self.session = session
        self.session_manager = session_manager
        self.index_html = _load_static_bytes("index.html")
        self.static_assets: dict[str, tuple[str, bytes]] = {
            route: (ctype, _load_static_bytes(fname)) for route, (fname, ctype) in _STATIC_ASSETS.items()
        }
        super().__init__(server_address, TradeGateUIHandler)

    def close_resources(self) -> None:
        if self.session is not None:
            self.session.close()
        if self.session_manager is not None:
            self.session_manager.close_all()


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
        if self.server.session is not None:
            return self.server.session, None
        assert self.server.session_manager is not None  # noqa: S101
        sid, sess, is_new = self.server.session_manager.get_or_create(self._extract_cookie_sid())
        if not is_new:
            return sess, None
        ttl = int(self.server.session_manager.idle_ttl_seconds)
        cookie_hdr = f"{SESSION_COOKIE_NAME}={sid}; Path=/; HttpOnly; SameSite=Lax; Max-Age={ttl}"
        return sess, cookie_hdr

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        body: bytes,
        *,
        extra_headers: dict[str, str] | None = None,
        set_cookie: str | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if set_cookie:
            self.send_header("Set-Cookie", set_cookie)
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(
        self,
        status: int,
        data: dict[str, Any],
        *,
        set_cookie: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
        self._send_bytes(
            status,
            "application/json; charset=utf-8",
            raw,
            extra_headers=extra_headers,
            set_cookie=set_cookie,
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

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/healthz":
            if self.server.session_manager is not None:
                body = {
                    "ok": True,
                    "mode": "multi-session",
                    "active_sessions": self.server.session_manager.active_count(),
                    "max_sessions": self.server.session_manager.max_sessions,
                }
            else:
                body = {"ok": True, "mode": "single-session", "active_sessions": 1}
            self._send_json(HTTPStatus.OK, body)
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
            if path == "/api/order":
                self._send_json(HTTPStatus.OK, sess.handle_order(payload), set_cookie=cookie)
                return
            if path == "/api/policy":
                self._send_json(HTTPStatus.OK, sess.update_policy(payload), set_cookie=cookie)
                return
            if path.startswith("/api/scenario/"):
                scenario_id = path.removeprefix("/api/scenario/").strip("/")
                self._send_json(HTTPStatus.OK, sess.run_scenario(scenario_id), set_cookie=cookie)
                return
            if path == "/api/kill-switch/trip":
                self._send_json(HTTPStatus.OK, sess.trip_kill_switch(payload), set_cookie=cookie)
                return
            if path == "/api/kill-switch/release":
                self._send_json(HTTPStatus.OK, sess.release_kill_switch(payload), set_cookie=cookie)
                return
            if path == "/api/audit/verify":
                self._send_json(HTTPStatus.OK, sess.verify_audit(), set_cookie=cookie)
                return
            if path == "/api/reset":
                self._send_json(HTTPStatus.OK, {"ok": True, "state": sess.reset()}, set_cookie=cookie)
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
    if multi_session:
        if state_dir is not None:
            raise ValueError("--multi-session cannot be combined with --state-dir")
        manager = SessionManager(max_sessions=max_sessions, idle_ttl_seconds=session_ttl_seconds)
        try:
            return TradeGateUIServer((host, port), session_manager=manager)
        except Exception:
            manager.close_all()
            raise

    session = SandboxSession(state_dir=state_dir)
    try:
        return TradeGateUIServer((host, port), session=session)
    except Exception:
        session.close()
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
    server = create_ui_server(
        host=host,
        port=resolved_port,
        state_dir=state_dir,
        multi_session=multi_session,
        max_sessions=max_sessions,
        session_ttl_seconds=session_ttl_seconds,
    )
    bound_host, bound_port = server.server_address[:2]
    url = f"http://{bound_host}:{bound_port}"
    print(f"TradeGate Execution Firewall UI -> {url}")
    if multi_session:
        print(
            f"Sandbox Mode                    -> multi-session "
            f"(max={max_sessions}, ttl={int(session_ttl_seconds)}s)"
        )
    elif server.session is not None:
        print(f"Paper Sandbox State Dir         -> {server.session.work_dir}")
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
    finally:
        server.server_close()
        server.close_resources()
    return 0
