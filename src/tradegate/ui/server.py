"""Stdlib HTTP server and route handler for the interactive TradeGate Web UI."""

from __future__ import annotations

import json
import logging
import os
import signal
import threading
import webbrowser
from collections.abc import Callable
from html import escape
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import AnyHttpUrl, TypeAdapter, ValidationError

from tradegate.risk.kill_switch import KillSwitchError
from tradegate.saas.config import is_loopback_host
from tradegate.saas.http import SaasRouter, SaasService

from .ai import DraftError, GoalDrafter
from .build_info import build_info
from .metrics import MetricsCollector
from .pages import PAGES, render_page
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
_DEFAULT_PUBLIC_BASE_URL = "https://tradegate.whitebeach-f6053e4d.centralindia.azurecontainerapps.io"
_PAGE_TITLE = "TradeGate — Free In-Browser Order Risk Preflight & AI Trading Firewall"
_PAGE_DESCRIPTION = (
    "Check a proposed stock trade against your holdings CSV, cash and risk limits in your browser. "
    "No file uploads, broker login or order execution."
)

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
    "/og-image.svg": ("og-image.svg", "image/svg+xml; charset=utf-8"),
    "/assets/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/assets/preflight.js": ("preflight.js", "application/javascript; charset=utf-8"),
    "/assets/preflight-ui.js": ("preflight-ui.js", "application/javascript; charset=utf-8"),
    "/assets/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/assets/workspace.js": ("workspace.js", "application/javascript; charset=utf-8"),
    "/assets/workspace.css": ("workspace.css", "text/css; charset=utf-8"),
    "/assets/public.css": ("public.css", "text/css; charset=utf-8"),
    "/assets/billing.js": ("billing.js", "application/javascript; charset=utf-8"),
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


def _public_base_url() -> str:
    raw = os.environ.get("PUBLIC_BASE_URL", "").strip()
    if not raw:
        return _DEFAULT_PUBLIC_BASE_URL
    try:
        url = TypeAdapter(AnyHttpUrl).validate_python(raw, strict=True)
    except ValidationError:
        url = None
    if (
        url is None
        or not url.host
        or '"' in url.host
        or url.username is not None
        or url.password is not None
        or url.query is not None
        or url.fragment is not None
    ):
        logging.getLogger(__name__).warning("Invalid PUBLIC_BASE_URL; using the default TradeGate URL")
        return _DEFAULT_PUBLIC_BASE_URL
    return str(url).rstrip("/")


def _render_index(base_url: str) -> bytes:
    verification = os.environ.get("GOOGLE_SITE_VERIFICATION", "").strip()
    schema = {
        "@context": "https://schema.org",
        "@type": "SoftwareApplication",
        "name": "TradeGate",
        "url": f"{base_url}/",
        "description": _PAGE_DESCRIPTION,
        "applicationCategory": "FinanceApplication",
        "operatingSystem": "Web",
        "offers": {"@type": "Offer", "price": 0, "priceCurrency": "USD"},
        "author": {"@type": "Person", "name": "Harsh Kedia"},
        "codeRepository": "https://github.com/hkedia08/tradegate",
        "license": "https://opensource.org/licenses/MIT",
    }
    head, end, body = _load_static_bytes("index.html").decode("utf-8").partition("</head>")
    head = head.format(
        title=escape(_PAGE_TITLE),
        description=escape(_PAGE_DESCRIPTION),
        base_url=escape(base_url),
        verification=f'<meta name="google-site-verification" content="{escape(verification)}">' if verification else "",
        # Script data is raw text, not an HTML attribute. Never allow a literal closing tag.
        json_ld=json.dumps(schema, separators=(",", ":")).replace("<", r"\u003c"),
    )
    return (head + end + body).encode("utf-8")


def _crawler_assets(base_url: str) -> dict[str, tuple[str, bytes]]:
    robots = (
        "User-agent: *\nAllow: /\nDisallow: /api/\nDisallow: /auth/\nDisallow: /healthz\n"
        f"Sitemap: {base_url}/sitemap.xml\n"
    )
    sitemap = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"  <url><loc>{escape(base_url)}/</loc><changefreq>weekly</changefreq><priority>1.0</priority></url>\n"
        + "".join(f"  <url><loc>{escape(base_url)}{path}</loc></url>\n" for path in PAGES)
        + "</urlset>\n"
    )
    return {
        "/robots.txt": ("text/plain; charset=utf-8", robots.encode("utf-8")),
        "/sitemap.xml": ("application/xml; charset=utf-8", sitemap.encode("utf-8")),
    }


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

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        provider: SessionProvider,
        saas_router: SaasRouter | None = None,
    ) -> None:
        self.provider = provider
        self.saas = saas_router if saas_router is not None else SaasRouter(SaasService.from_env())
        self.metrics = MetricsCollector()
        self.goal_drafter = GoalDrafter()
        self.csp_policy, self.x_frame_options = _build_frame_headers()
        self.https_origin = any(
            os.getenv(key, "").strip().lower().startswith("https://")
            for key in ("SAAS_PUBLIC_ORIGIN", "PUBLIC_BASE_URL")
        )
        base_url = _public_base_url()
        self.index_html = _render_index(base_url)
        self.static_assets: dict[str, tuple[str, bytes]] = {
            route: (ctype, _load_static_bytes(fname)) for route, (fname, ctype) in _STATIC_ASSETS.items()
        }
        self.static_assets.update(_crawler_assets(base_url))
        self.build_info = build_info(self.static_assets)
        super().__init__(server_address, TradeGateUIHandler)

    def close_resources(self) -> None:
        self.provider.close()
        self.saas.close()

    def __enter__(self) -> TradeGateUIServer:
        return self

    def __exit__(self, *exc: object) -> None:
        self.server_close()
        self.close_resources()


class TradeGateUIHandler(BaseHTTPRequestHandler):
    server: TradeGateUIServer

    def end_headers(self) -> None:
        service = self.server.saas.service
        if (
            self.server.https_origin
            or (service and service.config.public_origin.startswith("https://"))
            or getattr(self, "headers", {}).get("X-Forwarded-Proto", "").strip().lower() == "https"
        ):
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if self.server.x_frame_options:
            self.send_header("X-Frame-Options", self.server.x_frame_options)
        self.send_header("Content-Security-Policy", self.server.csp_policy)
        super().end_headers()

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
        previous = self._extract_cookie_sid()
        sess, cookie = self.server.provider.resolve(previous)
        if cookie and cookie.partition(";")[0] != f"{SESSION_COOKIE_NAME}={previous}":
            self.server.metrics.record_session_created()
        return sess, cookie

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        body: bytes,
        *,
        extra_headers: dict[str, str] | None = None,
        set_cookie: str | list[str] | None = None,
        send_body: bool = True,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for cookie in [set_cookie] if isinstance(set_cookie, str) else set_cookie or []:
            self.send_header("Set-Cookie", cookie)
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
        set_cookie: str | list[str] | None = None,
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
            "build": self.server.build_info,
        }

    def do_HEAD(self) -> None:
        path = urlparse(self.path).path
        if path in PAGES:
            self._public_page(path, send_body=False)
            return
        if path == "/healthz":
            self._send_json(HTTPStatus.OK, self._health_payload(), send_body=False)
            return
        if path in self.server.static_assets:
            ctype, payload = self.server.static_assets[path]
            self._send_bytes(HTTPStatus.OK, ctype, payload, send_body=False)
            return
        if path == "/api/metrics":
            snap = self.server.metrics.snapshot(health_info=self.server.provider.health_info())
            self._send_json(HTTPStatus.OK, snap, send_body=False)
            return
        if path in {"/", "/index.html"}:
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", self.server.index_html, send_body=False)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"not found: {path}"}, send_body=False)

    def _public_page(self, path: str, *, send_body: bool) -> None:
        service = self.server.saas.service
        billing = bool(service and service.store.billing.config.provider)
        self._send_bytes(200, "text/html; charset=utf-8", render_page(path, billing), send_body=send_body)

    def do_GET(self) -> None:
        if self.server.saas.handle(self, "GET"):
            return
        path = urlparse(self.path).path
        if path in PAGES:
            self._public_page(path, send_body=True)
            return
        if path == "/api/preflight/ai/status":
            self._send_json(HTTPStatus.OK, {"enabled": self.server.goal_drafter.enabled})
            return
        if path == "/healthz":
            self._send_json(HTTPStatus.OK, self._health_payload())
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
        if self.server.saas.handle(self, "POST"):
            return
        path = urlparse(self.path).path
        if path == "/api/preflight/ai/draft":
            self._draft_goal()
            return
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

    def _draft_goal(self) -> None:
        self.close_connection = True
        try:
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                raise DraftError(HTTPStatus.FORBIDDEN, "Cross-site drafting is not allowed.")
            if self.headers.get_content_type() != "application/json":
                raise DraftError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Expected application/json.")
            if not 0 < int(self.headers.get("Content-Length", "0")) <= 2048:
                raise DraftError(HTTPStatus.BAD_REQUEST, "Invalid drafting request size.")
            self.connection.settimeout(5)
            result = self.server.goal_drafter.draft(str(self.client_address[0]), self._read_json_body())
        except DraftError as exc:
            self._send_json(exc.status, {"error": str(exc)})
        except (ValueError, RecursionError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid drafting request."})
        except TimeoutError:
            self._send_json(HTTPStatus.REQUEST_TIMEOUT, {"error": "Drafting request body timed out."})
        else:
            self._send_json(HTTPStatus.OK, result)


def create_ui_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8790,
    state_dir: Path | None = None,
    multi_session: bool = False,
    max_sessions: int = DEFAULT_MAX_SESSIONS,
    session_ttl_seconds: float = DEFAULT_SESSION_TTL_SECONDS,
    saas_router: SaasRouter | None = None,
) -> TradeGateUIServer:
    """Create a bound :class:`TradeGateUIServer` ready for ``serve_forever()``.

    Sign-in is read from ``SAAS_*`` environment variables unless ``saas_router`` is supplied.
    """
    router = saas_router if saas_router is not None else SaasRouter(SaasService.from_env())
    provider: SessionProvider | None = None
    try:
        if multi_session or router.enabled or not is_loopback_host(host):
            if state_dir is not None:
                raise ValueError("--state-dir is only for single-user loopback mode without sign-in or --multi-session")
            provider = SessionManager(max_sessions=max_sessions, idle_ttl_seconds=session_ttl_seconds)
        else:
            provider = SingleSessionProvider(SandboxSession(state_dir=state_dir))
        return TradeGateUIServer((host, port), provider=provider, saas_router=router)
    except Exception:
        if provider is not None:
            provider.close()
        router.close()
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
        print("Team workspace sign-in: " + ("enabled" if server.saas.enabled else "disabled (anonymous mode)"))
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
