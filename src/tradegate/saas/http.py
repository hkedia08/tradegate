"""HTTP routes for optional sign-in and team workspaces, mounted into the stdlib TradeGate UI server."""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from .config import SaasConfig, WorkspaceConfigError, load_saas_config, pinned_workspace_config
from .errors import AuthRequiredError, ForbiddenError, OIDCError, Principal, SaasError

if TYPE_CHECKING:
    from tradegate.ui.server import TradeGateUIHandler

    from .oidc import OIDCClient
    from .store import SaasStore

logger = logging.getLogger(__name__)

SESSION_COOKIE = "__Host-tg_account"
LOGIN_COOKIE = "__Host-tg_login"
MAX_SAAS_BODY = 16 * 1024
_SEG = r"([0-9a-f]{32})"

Handler = Callable[["SaasService", Principal, dict[str, Any], tuple[str, ...]], tuple[int, Any]]


def _cookie(name: str, value: str, max_age: int) -> str:
    return f"{name}={value}; Path=/; Max-Age={max_age}; HttpOnly; Secure; SameSite=Lax"


def _clear_cookie(name: str) -> str:
    return f"{name}=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax"


class _RateLimiter:
    def __init__(self, limit: int, window: float) -> None:
        self._limit = limit
        self._window = window
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            if len(self._hits) > 10_000:
                self._hits.clear()
            hits = [t for t in self._hits.get(key, []) if now - t < self._window]
            if len(hits) >= self._limit:
                self._hits[key] = hits
                return False
            hits.append(now)
            self._hits[key] = hits
            return True


_GET_ROUTES: list[tuple[re.Pattern[str], Handler]] = [
    (re.compile(r"^/api/saas/workspaces$"), lambda s, p, _b, _a: (200, {"workspaces": s.store.list_workspaces(p)})),
    (re.compile(rf"^/api/saas/workspaces/{_SEG}$"), lambda s, p, _b, a: (200, s.store.workspace_detail(p, a[0]))),
    (
        re.compile(rf"^/api/saas/workspaces/{_SEG}/audit/verify$"),
        lambda s, p, _b, a: (200, s.store.verify_audit(p, a[0])),
    ),
    (re.compile(r"^/api/saas/notifications$"), lambda s, p, _b, _a: (200, s.store.notifications(p))),
    (re.compile(r"^/api/saas/account/deletion-preview$"), lambda s, p, _b, _a: (200, s.store.deletion_preview(p))),
]

_POST_ROUTES: list[tuple[re.Pattern[str], Handler]] = [
    (
        re.compile(r"^/api/saas/billing/(checkout|portal|cancel)$"),
        lambda s, p, _b, a: (200, s.store.billing.action(p.user_id, a[0])),
    ),
    (re.compile(r"^/api/saas/email/test$"), lambda s, p, _b, _a: s.test_email(p)),
    (re.compile(r"^/api/saas/preferences$"), lambda s, p, b, _a: (200, s.store.update_preferences(p, b))),
    (re.compile(r"^/api/saas/feedback$"), lambda s, p, b, _a: (201, s.store.submit_feedback(p, b))),
    (re.compile(r"^/api/saas/workspaces$"), lambda s, p, b, _a: (201, s.store.create_workspace(p, b))),
    (re.compile(r"^/api/saas/invites/accept$"), lambda s, p, b, _a: (200, s.store.accept_invite(p, b))),
    (re.compile(r"^/api/saas/notifications/read$"), lambda s, p, b, _a: (200, s.store.mark_notifications_read(p, b))),
    (re.compile(r"^/api/saas/sessions/revoke-all$"), lambda s, p, _b, _a: (200, s.revoke_all(p))),
    (re.compile(r"^/api/saas/account/delete$"), lambda s, p, b, _a: (200, s.store.delete_account(p, b))),
    (
        re.compile(rf"^/api/saas/workspaces/{_SEG}/settings$"),
        lambda s, p, b, a: (200, s.store.update_workspace(p, a[0], b)),
    ),
    (
        re.compile(rf"^/api/saas/workspaces/{_SEG}/delete$"),
        lambda s, p, b, a: (200, s.store.delete_workspace(p, a[0], b)),
    ),
    (re.compile(rf"^/api/saas/workspaces/{_SEG}/leave$"), lambda s, p, _b, a: (200, s.store.leave_workspace(p, a[0]))),
    (
        re.compile(rf"^/api/saas/workspaces/{_SEG}/invites$"),
        lambda s, p, b, a: (201, s.store.create_invite(p, a[0], b)),
    ),
    (
        re.compile(rf"^/api/saas/workspaces/{_SEG}/invites/{_SEG}/revoke$"),
        lambda s, p, _b, a: (200, s.store.revoke_invite(p, a[0], a[1])),
    ),
    (
        re.compile(rf"^/api/saas/workspaces/{_SEG}/members/{_SEG}/role$"),
        lambda s, p, b, a: (200, s.store.set_role(p, a[0], a[1], b)),
    ),
    (
        re.compile(rf"^/api/saas/workspaces/{_SEG}/members/{_SEG}/revoke$"),
        lambda s, p, _b, a: (200, s.store.revoke_member(p, a[0], a[1])),
    ),
    (
        re.compile(rf"^/api/saas/workspaces/{_SEG}/profiles$"),
        lambda s, p, b, a: (201, s.store.save_profile(p, a[0], b)),
    ),
    (
        re.compile(rf"^/api/saas/workspaces/{_SEG}/profiles/{_SEG}$"),
        lambda s, p, b, a: (200, s.store.save_profile(p, a[0], b, a[1])),
    ),
    (
        re.compile(rf"^/api/saas/workspaces/{_SEG}/profiles/{_SEG}/budget-reset$"),
        lambda s, p, _b, a: (200, s.store.reset_budget(p, a[0], a[1])),
    ),
    (
        re.compile(rf"^/api/saas/workspaces/{_SEG}/profiles/{_SEG}/bind$"),
        lambda s, p, b, a: (200, s.store.set_binding(p, a[0], a[1], b, bind=True)),
    ),
    (
        re.compile(rf"^/api/saas/workspaces/{_SEG}/profiles/{_SEG}/unbind$"),
        lambda s, p, b, a: (200, s.store.set_binding(p, a[0], a[1], b, bind=False)),
    ),
    (
        re.compile(rf"^/api/saas/workspaces/{_SEG}/proposals$"),
        lambda s, p, b, a: (201, s.store.submit_proposal(p, a[0], b)),
    ),
    (
        re.compile(rf"^/api/saas/workspaces/{_SEG}/proposals/{_SEG}/decision$"),
        lambda s, p, b, a: (200, s.store.decide_proposal(p, a[0], a[1], b)),
    ),
    (
        re.compile(rf"^/api/saas/workspaces/{_SEG}/proposals/{_SEG}/withdraw$"),
        lambda s, p, _b, a: (200, s.store.withdraw_proposal(p, a[0], a[1])),
    ),
]


class SaasService:
    """Owns the configured store and OIDC client. Constructed only from a complete, valid config."""

    def __init__(self, config: SaasConfig, store: SaasStore, oidc: OIDCClient) -> None:
        self.config = config
        self.store = store
        self.oidc = oidc
        self._login_limiter = _RateLimiter(limit=30, window=60.0)
        self._test_limiter = _RateLimiter(limit=3, window=3600.0)

    @classmethod
    def create(
        cls,
        config: SaasConfig,
        *,
        transport: Any | None = None,
        clock: Callable[[], float] = time.time,
        env: Mapping[str, str] | None = None,
    ) -> SaasService:
        source = os.environ if env is None else env
        pinned = pinned_workspace_config(source)
        if pinned is not None and config != pinned:
            raise WorkspaceConfigError("Supplied workspace configuration differs from the pinned environment")

        from .billing import Billing, BillingConfig
        from .db import create_db_engine, migrate
        from .email import EmailConfig, Mailer
        from .oidc import OIDCClient
        from .store import SaasStore

        engine = create_db_engine(config.database_url)
        migrate(engine)
        billing = Billing(engine, BillingConfig.load(source), config.public_origin, clock=clock, transport=transport)
        email = EmailConfig.load(source)
        mailer = Mailer(email, transport=transport, clock=clock) if email else None
        store = SaasStore(
            engine, product=config.product, clock=clock, billing=billing, mailer=mailer, origin=config.public_origin
        )
        return cls(config, store, OIDCClient(config, transport=transport))

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> SaasService | None:
        source = os.environ if env is None else env
        pinned = pinned_workspace_config(source)
        config, problems = (pinned, []) if pinned is not None else load_saas_config(source)
        if problems:
            logger.warning("Sign-in stays disabled; configuration problems: %s", "; ".join(problems))
            return None
        if config is None:
            return None
        try:
            return cls.create(config, env=source)
        except ImportError:
            if pinned is not None:
                raise WorkspaceConfigError("Pinned workspaces require the tradegate-firewall[saas] extra") from None
            logger.warning("Sign-in stays disabled; install the optional extra: pip install 'tradegate-firewall[saas]'")
            return None
        except Exception as exc:
            if pinned is not None:
                raise WorkspaceConfigError(f"Pinned workspace initialisation failed ({type(exc).__name__})") from None
            # Never fall back to an in-memory store; the anonymous app keeps working without sign-in.
            logger.warning("Sign-in stays disabled; database initialisation failed (%s)", type(exc).__name__)
            return None

    def close(self) -> None:
        if self.store.mailer:
            self.store.mailer.close()
        self.store.engine.dispose()

    def test_email(self, principal: Principal) -> tuple[int, dict[str, Any]]:
        if not self.store.mailer:
            return 503, {"error": "Email delivery is disabled."}
        recipient = self.store.account(principal)["preferences"]["notification_email"]
        if not recipient:
            raise SaasError("Save a notification email first.")
        if not self._test_limiter.allow(principal.user_id):
            return 429, {"error": "Email test limit reached. Try again in an hour."}
        if not self.store.mailer.send(
            recipient, "TradeGate delivery test", "This is a delivery test from TradeGate. No action is required."
        ):
            return 502, {"error": "The email provider did not accept the test message."}
        return 200, {"ok": True}

    def revoke_all(self, principal: Principal) -> dict[str, Any]:
        return {"ok": True, "revoked_sessions": self.store.revoke_all_sessions(principal)}


_DRAIN_LIMIT = 512 * 1024


def _drain(handler: TradeGateUIHandler, length: int) -> None:
    remaining = min(length, _DRAIN_LIMIT)
    while remaining > 0:
        chunk = handler.rfile.read(min(remaining, 16384))
        if not chunk:
            break
        remaining -= len(chunk)


def _discard_unread_body(handler: TradeGateUIHandler) -> None:
    """Consume a request body the route never read, so keep-alive stays in sync and Windows sends no TCP RST."""
    if getattr(handler, "_saas_body_read", True):
        return
    try:
        length = int(handler.headers.get("Content-Length", "0") or "0")
    except ValueError:
        handler.close_connection = True
        return
    if length <= 0:
        return
    _drain(handler, length)
    if length > _DRAIN_LIMIT:
        handler.close_connection = True


class SaasRouter:
    """Dispatches ``/auth/*``, ``/api/account`` and ``/api/saas/*``. ``service`` is ``None`` when disabled."""

    def __init__(self, service: SaasService | None) -> None:
        self.service = service

    @property
    def enabled(self) -> bool:
        return self.service is not None

    def close(self) -> None:
        if self.service is not None:
            self.service.close()

    # -------------------------------------------------------------- helpers
    @staticmethod
    def _cookies(handler: TradeGateUIHandler) -> dict[str, str]:
        raw = handler.headers.get("Cookie")
        if not raw:
            return {}
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except CookieError:
            return {}
        return {k: m.value for k, m in jar.items()}

    def _principal(self, handler: TradeGateUIHandler) -> Principal | None:
        if self.service is None:
            raise RuntimeError("sign-in service unavailable")
        token = self._cookies(handler).get(SESSION_COOKIE)
        return self.service.store.resolve_session(token, idle_seconds=self.service.config.session_idle_seconds)

    def _redirect(self, handler: TradeGateUIHandler, location: str, cookies: list[str]) -> None:
        handler.send_response(HTTPStatus.SEE_OTHER)
        handler.send_header("Location", location)
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Referrer-Policy", "no-referrer")
        handler.send_header("Content-Length", "0")
        for cookie in cookies:
            handler.send_header("Set-Cookie", cookie)
        handler.end_headers()

    def _json(
        self,
        handler: TradeGateUIHandler,
        status: int,
        data: Any,
        *,
        cookies: list[str] | None = None,
        extra: dict[str, str] | None = None,
    ) -> None:
        handler._send_json(status, data, set_cookie=cookies, extra_headers=extra)

    def _error(self, handler: TradeGateUIHandler, status: int, code: str, message: str) -> None:
        self._json(handler, status, {"error": message, "code": code})

    def _same_origin(self, handler: TradeGateUIHandler) -> bool:
        if self.service is None:
            raise RuntimeError("sign-in service unavailable")
        origin = handler.headers.get("Origin")
        return origin is not None and hmac.compare_digest(origin, self.service.config.public_origin)

    def _raw_body(self, handler: TradeGateUIHandler, limit: int) -> bytes:
        if handler.headers.get_content_type() != "application/json":
            raise SaasError("expected application/json")
        try:
            length = int(handler.headers.get("Content-Length", "0") or "0")
        except ValueError as exc:
            raise SaasError("invalid Content-Length") from exc
        if length <= 0:
            return b""
        handler._saas_body_read = True  # type: ignore[attr-defined]
        if length > limit:
            _drain(handler, length)
            handler.close_connection = True
            raise SaasError("request body too large")
        return handler.rfile.read(length)

    def _read_body(self, handler: TradeGateUIHandler) -> dict[str, Any]:
        raw = self._raw_body(handler, MAX_SAAS_BODY)
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
            raise SaasError("invalid JSON body") from exc
        if not isinstance(data, dict):
            raise SaasError("JSON body must be an object")
        return data

    # -------------------------------------------------------------- dispatch
    def handle(self, handler: TradeGateUIHandler, method: str) -> bool:
        parts = urlsplit(handler.path)
        path = parts.path
        if path == "/api/account" and method == "GET":
            self._account(handler)
            return True
        if not path.startswith(("/auth/", "/api/saas/", "/api/billing/webhook/")):
            return False
        handler._saas_body_read = False  # type: ignore[attr-defined]
        try:
            self._dispatch(handler, method, parts)
        finally:
            _discard_unread_body(handler)
        return True

    def _dispatch(self, handler: TradeGateUIHandler, method: str, parts: Any) -> None:
        path = parts.path
        if self.service is None:
            self._error(handler, HTTPStatus.NOT_FOUND, "disabled", "sign-in is not enabled on this deployment")
            return
        try:
            if path.startswith("/api/billing/webhook/") and method == "POST":
                provider = path.removeprefix("/api/billing/webhook/")
                body = self._raw_body(handler, _DRAIN_LIMIT)
                result = self.service.store.billing.webhook(provider, handler.headers, body)
                self._json(handler, 200, result)
            elif path == "/auth/login" and method == "GET":
                self._login(handler)
            elif path == "/auth/callback" and method == "GET":
                self._callback(handler, parse_qs(parts.query))
            elif path == "/auth/logout" and method == "POST":
                self._logout(handler)
            elif path == "/api/saas/export" and method == "GET":
                self._export(handler)
            else:
                self._api(handler, method, path)
        except SaasError as exc:
            self._error(handler, exc.status, exc.code, exc.message)
        except Exception as exc:  # fail closed without echoing internals, SQL parameters or tokens
            logger.error("workspace request failed (%s)", type(exc).__name__)
            self._error(handler, HTTPStatus.INTERNAL_SERVER_ERROR, "internal_error", "internal error")

    def _account(self, handler: TradeGateUIHandler) -> None:
        if self.service is None:
            self._json(handler, HTTPStatus.OK, {"enabled": False, "authenticated": False})
            return
        guest = {
            "enabled": True,
            "authenticated": False,
            "login_url": "/auth/login",
            "billing": self.service.store.billing.summary(),
        }
        try:
            principal = self._principal(handler)
            if principal is None:
                cookies = [_clear_cookie(SESSION_COOKIE)] if SESSION_COOKIE in self._cookies(handler) else None
                self._json(
                    handler,
                    HTTPStatus.OK,
                    guest,
                    cookies=cookies,
                )
                return
            account = self.service.store.account(principal)
        except AuthRequiredError:
            self._json(handler, HTTPStatus.OK, guest)
            return
        except Exception as exc:
            logger.error("account lookup failed (%s)", type(exc).__name__)
            self._error(handler, HTTPStatus.SERVICE_UNAVAILABLE, "unavailable", "account service unavailable")
            return
        self._json(
            handler,
            HTTPStatus.OK,
            {
                "enabled": True,
                "authenticated": True,
                "product": self.service.config.product,
                "csrf_token": principal.csrf_token,
                **account,
            },
        )

    def _login(self, handler: TradeGateUIHandler) -> None:
        if self.service is None:
            raise RuntimeError("sign-in service unavailable")
        if not self.service._login_limiter.allow(str(handler.client_address[0])):
            self._redirect(handler, "/?auth_error=rate_limited#workspace", [])
            return
        try:
            start = self.service.oidc.start_login()
        except OIDCError:
            self._redirect(handler, "/?auth_error=unavailable#workspace", [])
            return
        browser_token = secrets.token_urlsafe(32)
        self.service.store.create_auth_request(
            state=start.state,
            browser_token=browser_token,
            nonce=start.nonce,
            verifier=start.code_verifier,
            ttl=self.service.config.login_request_seconds,
        )
        self._redirect(
            handler, start.url, [_cookie(LOGIN_COOKIE, browser_token, self.service.config.login_request_seconds)]
        )

    def _callback(self, handler: TradeGateUIHandler, query: dict[str, list[str]]) -> None:
        if self.service is None:
            raise RuntimeError("sign-in service unavailable")
        clear_login = _clear_cookie(LOGIN_COOKIE)
        state = (query.get("state") or [""])[0]
        code = (query.get("code") or [""])[0]
        browser_token = self._cookies(handler).get(LOGIN_COOKIE, "")
        if query.get("error") or not state or not code or not browser_token or len(state) > 256 or len(code) > 2048:
            if state and browser_token:
                self.service.store.consume_auth_request(state=state, browser_token=browser_token)
            self._redirect(handler, "/?auth_error=cancelled#workspace", [clear_login])
            return
        pending = self.service.store.consume_auth_request(state=state, browser_token=browser_token)
        if pending is None:
            self._redirect(handler, "/?auth_error=expired#workspace", [clear_login])
            return
        nonce, verifier = pending
        try:
            identity = self.service.oidc.complete_login(code=code, code_verifier=verifier, nonce=nonce)
        except OIDCError:
            self._redirect(handler, "/?auth_error=failed#workspace", [clear_login])
            return
        previous = self._principal(handler)
        if previous is not None:
            self.service.store.revoke_session(previous)  # rotate: never reuse a pre-login session
        user_id = self.service.store.upsert_user(issuer=identity.issuer, subject=identity.subject)
        token, _csrf = self.service.store.create_session(
            user_id, absolute_seconds=self.service.config.session_absolute_seconds
        )
        self._redirect(
            handler,
            "/#workspace",
            [clear_login, _cookie(SESSION_COOKIE, token, self.service.config.session_absolute_seconds)],
        )

    def _check_write(self, handler: TradeGateUIHandler, principal: Principal | None) -> None:
        if not self._same_origin(handler):
            raise ForbiddenError("cross-origin request rejected")
        if principal is None:
            raise AuthRequiredError("sign in required")
        token = handler.headers.get("X-CSRF-Token", "")
        if not token or not hmac.compare_digest(token, principal.csrf_token):
            raise ForbiddenError("missing or invalid CSRF token")

    def _logout(self, handler: TradeGateUIHandler) -> None:
        if self.service is None:
            raise RuntimeError("sign-in service unavailable")
        if not self._same_origin(handler):
            self._error(handler, HTTPStatus.FORBIDDEN, "forbidden", "cross-origin request rejected")
            return
        principal = self._principal(handler)
        if principal is not None:
            token = handler.headers.get("X-CSRF-Token", "")
            if not token or not hmac.compare_digest(token, principal.csrf_token):
                self._error(handler, HTTPStatus.FORBIDDEN, "forbidden", "missing or invalid CSRF token")
                return
            self.service.store.revoke_session(principal)
        self._json(
            handler,
            HTTPStatus.OK,
            {"ok": True},
            cookies=[_clear_cookie(SESSION_COOKIE)],
            extra={"Clear-Site-Data": '"cache"'},
        )

    def _export(self, handler: TradeGateUIHandler) -> None:
        if self.service is None:
            raise RuntimeError("sign-in service unavailable")
        principal = self._principal(handler)
        if principal is None:
            self._error(handler, HTTPStatus.UNAUTHORIZED, "auth_required", "sign in required")
            return
        if handler.headers.get("Sec-Fetch-Site") == "cross-site":
            self._error(handler, HTTPStatus.FORBIDDEN, "forbidden", "cross-site export rejected")
            return
        data = self.service.store.export(principal)
        raw = json.dumps(data, indent=2).encode("utf-8")
        handler._send_bytes(
            HTTPStatus.OK,
            "application/json; charset=utf-8",
            raw,
            extra_headers={"Content-Disposition": 'attachment; filename="tradegate-workspace-export.json"'},
        )

    def _api(self, handler: TradeGateUIHandler, method: str, path: str) -> None:
        if self.service is None:
            raise RuntimeError("sign-in service unavailable")
        routes = _GET_ROUTES if method == "GET" else _POST_ROUTES if method == "POST" else []
        match_handler: Handler | None = None
        args: tuple[str, ...] = ()
        for pattern, fn in routes:
            m = pattern.match(path)
            if m:
                match_handler, args = fn, m.groups()
                break
        if match_handler is None:
            self._error(handler, HTTPStatus.NOT_FOUND, "not_found", "not found")
            return
        cookies: list[str] | None = None
        try:
            principal = self._principal(handler)
            body: dict[str, Any] = {}
            if method == "POST":
                self._check_write(handler, principal)
                body = self._read_body(handler)
            elif principal is None:
                raise AuthRequiredError("sign in required")
            if principal is None:
                raise AuthRequiredError("Sign in required.")
            status, data = match_handler(self.service, principal, body, args)
            if path == "/api/saas/account/delete" or path == "/api/saas/sessions/revoke-all":
                cookies = [_clear_cookie(SESSION_COOKIE)]
        except SaasError as exc:
            self._json(handler, exc.status, {"error": exc.message, "code": exc.code})
            return
        self._json(handler, status, data, cookies=cookies)
