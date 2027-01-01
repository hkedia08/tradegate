"""End-to-end tests for optional sign-in and team workspaces using a local fake OIDC provider + disposable DB."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("authlib")

from fake_oidc import FakeOIDCProvider
from tradegate.saas.config import SaasConfig, WorkspaceConfigError, load_saas_config
from tradegate.saas.errors import OIDCError
from tradegate.saas.http import SESSION_COOKIE, SaasRouter, SaasService
from tradegate.saas.oidc import OIDCClient, http_lib
from tradegate.ui import create_ui_server


class Browser:
    """Minimal cookie-tracking client. Secure cookies are kept manually because tests use loopback HTTP."""

    def __init__(self, base: str) -> None:
        self.base = base
        self.http = httpx.Client(follow_redirects=False, timeout=10)
        self.cookies: dict[str, str] = {}
        self.csrf = ""
        self.set_cookie_headers: list[str] = []

    def _absorb(self, resp: httpx.Response) -> None:
        for header in resp.headers.get_list("set-cookie"):
            self.set_cookie_headers.append(header)
            jar = SimpleCookie()
            jar.load(header)
            for name, morsel in jar.items():
                if morsel["max-age"] == "0":
                    self.cookies.pop(name, None)
                else:
                    self.cookies[name] = morsel.value

    def request(
        self, method: str, url: str, *, body: Any = None, headers: dict[str, str] | None = None
    ) -> httpx.Response:
        full = url if url.startswith("http") else self.base + url
        hdrs = dict(headers or {})
        if full.startswith(self.base) and self.cookies:
            hdrs["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        if method == "POST" and full.startswith(self.base):
            hdrs.setdefault("Origin", self.base)
            if self.csrf:
                hdrs.setdefault("X-CSRF-Token", self.csrf)
        resp = self.http.request(method, full, json=body if method == "POST" else None, headers=hdrs)
        if full.startswith(self.base):
            self._absorb(resp)
        return resp

    def get(self, url: str, **kw: Any) -> httpx.Response:
        return self.request("GET", url, **kw)

    def post(self, url: str, body: Any = None, **kw: Any) -> httpx.Response:
        return self.request("POST", url, body=body if body is not None else {}, **kw)

    def login(self, provider: FakeOIDCProvider, subject: str) -> dict[str, Any]:
        provider.next_subject = subject
        start = self.get("/auth/login")
        assert start.status_code == 303, start.text
        idp = self.http.get(start.headers["location"])
        assert idp.status_code == 302, idp.text
        callback = self.get(idp.headers["location"])
        assert callback.status_code == 303
        assert callback.headers["location"] == "/#workspace"
        account = self.get("/api/account").json()
        assert account["authenticated"] is True
        self.csrf = account["csrf_token"]
        return account


class Env:
    def __init__(self, base: str, provider: FakeOIDCProvider, service: SaasService) -> None:
        self.base = base
        self.provider = provider
        self.service = service

    def browser(self, subject: str | None = None) -> Browser:
        b = Browser(self.base)
        if subject:
            b.login(self.provider, subject)
        return b


@contextmanager
def _app(
    tmp_path: Path,
    provider: FakeOIDCProvider,
    client_id: str = "tradegate-test",
    secret: str = "s3cret-value",  # noqa: S107 - fake provider test credential
) -> Iterator[Env]:
    server = create_ui_server(
        host="127.0.0.1", port=0, state_dir=tmp_path / f"sandbox-{client_id}", saas_router=SaasRouter(None)
    )
    base = f"http://127.0.0.1:{server.server_address[1]}"
    provider.register_client(client_id, secret, f"{base}/auth/callback")
    config = SaasConfig(
        issuer=provider.issuer,
        client_id=client_id,
        client_secret=secret,
        public_origin=base,
        database_url=f"sqlite:///{(tmp_path / f'saas-{client_id}.sqlite3').as_posix()}",
    )
    service = SaasService.create(config, env={})
    server.saas = SaasRouter(service)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield Env(base, provider, service)
    finally:
        server.shutdown()
        server.server_close()
        server.close_resources()
        thread.join(timeout=5)


@pytest.fixture()
def saas_env(tmp_path: Path) -> Iterator[Env]:
    provider = FakeOIDCProvider().start()
    try:
        with _app(tmp_path, provider) as env:
            yield env
    finally:
        provider.stop()


def _create_ws(b: Browser, name: str) -> dict[str, Any]:
    resp = b.post("/api/saas/workspaces", {"name": name, "currency": "USD"})
    assert resp.status_code == 201, resp.text
    return resp.json()


def _invite_and_join(owner: Browser, joiner: Browser, ws_id: str, role: str) -> str:
    inv = owner.post(f"/api/saas/workspaces/{ws_id}/invites", {"role": role})
    assert inv.status_code == 201, inv.text
    joined = joiner.post("/api/saas/invites/accept", {"code": inv.json()["code"]})
    assert joined.status_code == 200, joined.text
    return joined.json()["me"]["membership_id"]


def _proposal(profile_id: str, **over: Any) -> dict[str, Any]:
    body = {
        "profile_id": profile_id,
        "symbol": "AAPL",
        "side": "BUY",
        "quantity": "10",
        "reference_price": "200",
        "rationale": "Rebalance toward target weight.",
        "idempotency_key": uuid.uuid4().hex,
        "paper_only": True,
    }
    body.update(over)
    return body


# ---------------------------------------------------------------------------- configuration and disabled mode


def test_config_requires_explicit_complete_settings() -> None:
    assert load_saas_config({}) == (None, [])
    cfg, problems = load_saas_config({"SAAS_ENABLED": "1", "SAAS_OIDC_ISSUER": "https://idp.example"})
    assert cfg is None
    assert "missing SAAS_OIDC_CLIENT_SECRET" in problems
    full = {
        "SAAS_ENABLED": "1",
        "SAAS_OIDC_ISSUER": "https://idp.example",
        "SAAS_OIDC_CLIENT_ID": "tg",
        "SAAS_OIDC_CLIENT_SECRET": "very-secret",
        "SAAS_PUBLIC_ORIGIN": "https://app.example/",
        "SAAS_DATABASE_URL": "postgresql://u:pw@db/tg",
    }
    cfg, problems = load_saas_config(full)
    assert problems == [] and cfg is not None
    assert cfg.redirect_uri == "https://app.example/auth/callback"
    assert "very-secret" not in repr(cfg) and "pw" not in repr(cfg)
    for origin, expected in [
        ("http://tradegate.localhost:8790", "http://tradegate.localhost:8790"),
        ("http://localhost:8790/", "http://localhost:8790"),
        ("https://TradeGate.Example:443", "https://tradegate.example"),
    ]:
        cfg, problems = load_saas_config({**full, "SAAS_PUBLIC_ORIGIN": origin})
        assert problems == [] and cfg is not None and cfg.public_origin == expected
    for key, bad in [
        ("SAAS_PUBLIC_ORIGIN", "http://app.example"),
        ("SAAS_PUBLIC_ORIGIN", "http://tradegate.localhost.evil.example"),
        ("SAAS_PUBLIC_ORIGIN", "http://localhostevil.example"),
        ("SAAS_PUBLIC_ORIGIN", "https://app.example/path"),
        ("SAAS_DATABASE_URL", "sqlite:///:memory:"),
        ("SAAS_DATABASE_URL", "mysql://x"),
        ("SAAS_OIDC_ISSUER", "http://idp.example"),
    ]:
        cfg, problems = load_saas_config({**full, key: bad})
        assert cfg is None and problems
        assert all(bad not in p for p in problems)


@pytest.fixture()
def pinned_env(tmp_path: Path) -> dict[str, str]:
    return {
        "SAAS_ENABLED": "1",
        "SAAS_OIDC_ISSUER": "https://idp.example/tenant/",
        "SAAS_OIDC_CLIENT_ID": "desk-client",
        "SAAS_OIDC_CLIENT_SECRET": "fixture-secret",
        "SAAS_EXPECTED_OIDC_ISSUER": "https://idp.example/tenant/",
        "SAAS_EXPECTED_OIDC_CLIENT_ID": "desk-client",
        "SAAS_PUBLIC_ORIGIN": "https://app.example",
        "SAAS_DATABASE_URL": f"sqlite:///{(tmp_path / 'workspace.db').as_posix()}",
    }


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("SAAS_EXPECTED_OIDC_ISSUER", None),
        ("SAAS_EXPECTED_OIDC_CLIENT_ID", None),
        ("SAAS_EXPECTED_OIDC_ISSUER", ""),
        ("SAAS_EXPECTED_OIDC_CLIENT_ID", "  "),
        ("SAAS_OIDC_ISSUER", "https://idp.example/tenant"),
        ("SAAS_OIDC_CLIENT_ID", "Desk-client"),
        ("SAAS_OIDC_CLIENT_ID", "desk-client "),
        ("SAAS_ENABLED", "0"),
        ("SAAS_OIDC_CLIENT_SECRET", None),
        ("SAAS_PUBLIC_ORIGIN", "https://app.example:private-port"),
        ("SAAS_DATABASE_URL", "sqlite:///:memory:"),
    ],
)
def test_workspace_pins_fail_before_opening_database(
    pinned_env: dict[str, str],
    key: str,
    value: str | None,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    from tradegate.cli import main

    if value is None:
        del pinned_env[key]
    else:
        pinned_env[key] = value
    with patch.dict("os.environ", pinned_env, clear=True), patch("tradegate.saas.db.create_db_engine") as open_db:
        with pytest.raises(WorkspaceConfigError, match=key) as error:
            SaasService.from_env()
        assert main(["ui", "--no-browser"]) == 2
        assert main(["saas", "migrate"]) == 2
        open_db.assert_not_called()
    output = capsys.readouterr()
    assert not output.out and key in output.err
    diagnostics = f"{error.value}{output.err}{caplog.text}"
    assert "private-port" not in diagnostics
    assert all(v not in diagnostics for v in pinned_env.values() if len(v) > 3)


def test_workspace_pins_prevent_guest_fallback_and_explicit_override(
    pinned_env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    from sqlalchemy.exc import SQLAlchemyError

    from tradegate.cli import main

    assert SaasService.from_env({}) is None
    assert SaasService.from_env({"SAAS_ENABLED": "1"}) is None
    with pytest.raises(WorkspaceConfigError):
        SaasService.from_env({"SAAS_EXPECTED_OIDC_CLIENT_ID": ""})
    config, problems = load_saas_config(pinned_env)
    assert config is not None and not problems
    with patch("tradegate.saas.db.create_db_engine", side_effect=ValueError("private database details")) as open_db:
        with pytest.raises(WorkspaceConfigError):
            SaasService.create(replace(config, client_id="different"), env=pinned_env)
        open_db.assert_not_called()
        with pytest.raises(WorkspaceConfigError) as error:
            SaasService.from_env(pinned_env)
        assert "private database details" not in str(error.value)
    failure = SQLAlchemyError("private database details")
    with patch.dict("os.environ", pinned_env, clear=True), patch("tradegate.saas.db.migrate", side_effect=failure):
        assert main(["saas", "migrate"]) == 2
    message = capsys.readouterr().err
    assert "SQLAlchemyError" in message and "private database details" not in message


def test_workspace_pins_allow_restored_team_and_audit(pinned_env: dict[str, str], tmp_path: Path) -> None:
    from test_saas_concurrency import _join, _profile, _user
    from tradegate.cli import main

    original = {k: v for k, v in pinned_env.items() if not k.startswith("SAAS_EXPECTED_")}
    with patch.dict("os.environ", {"SAAS_DATABASE_URL": original["SAAS_DATABASE_URL"]}, clear=True):
        assert main(["saas", "migrate"]) == 0
    service = SaasService.from_env(original)
    assert service is not None
    with closing(service):
        store = service.store
        owner, reviewer = (_user(store, role, service.config.issuer) for role in ("owner", "reviewer"))
        desk = store.create_workspace(owner, {"name": "Desk", "currency": "USD"})
        wid = desk["workspace"]["id"]
        owner_id = desk["me"]["membership_id"]
        reviewer_id = _join(store, owner, reviewer, wid, "reviewer")
        profile = _profile(store, owner, wid, "allocator")
        store.set_binding(owner, wid, profile, {"membership_id": owner_id}, bind=True)
        pid = store.submit_proposal(owner, wid, _proposal(profile))["proposal_id"]
        store.decide_proposal(reviewer, wid, pid, {"decision": "approve"})
        audit = store.verify_audit(owner, wid)
        assert audit["ok"]

    target = tmp_path / "restored.db"
    with closing(sqlite3.connect(tmp_path / "workspace.db")) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
    pinned_env.update(SAAS_DATABASE_URL=f"sqlite:///{target.as_posix()}", SAAS_PUBLIC_ORIGIN="https://new.example")
    with patch.dict("os.environ", pinned_env, clear=True):
        assert main(["saas", "migrate"]) == 0
    restored = SaasService.from_env(pinned_env)
    assert restored is not None
    with closing(restored):
        for role, previous, mid in (("owner", owner, owner_id), ("reviewer", reviewer, reviewer_id)):
            principal = _user(restored.store, role, restored.config.issuer)
            assert principal.user_id == previous.user_id
            view = restored.store.workspace_detail(principal, wid)
            assert (view["me"]["role"], view["me"]["membership_id"]) == (role, mid)
            assert view["profiles"][0]["bound_membership_ids"] == [owner_id]
            assert view["profiles"][0]["budget_used"] == "2000"
            assert [(p["id"], p["status"]) for p in view["proposals"]] == [(pid, "approved")]
            assert restored.store.verify_audit(principal, wid) == audit


def test_disabled_by_default_keeps_anonymous_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("SAAS_ENABLED", "SAAS_OIDC_ISSUER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SAAS_ENABLED", "1")  # partial config must never simulate sign-in
    server = create_ui_server(host="127.0.0.1", port=0, state_dir=tmp_path / "s")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        acct = httpx.get(f"{base}/api/account")
        assert acct.status_code == 200
        assert acct.json() == {"enabled": False, "authenticated": False}
        assert acct.headers["cache-control"] == "no-store"
        assert httpx.get(f"{base}/auth/login").status_code == 404
        assert httpx.post(f"{base}/api/saas/workspaces", json={}).status_code == 404
        assert httpx.get(f"{base}/api/state").status_code == 200
        index = httpx.get(f"{base}/")
        assert index.status_code == 200 and "workspaceView" in index.text
        assert httpx.get(f"{base}/assets/workspace.js").status_code == 200
    finally:
        server.shutdown()
        server.server_close()
        server.close_resources()


@pytest.mark.parametrize("size", [64, 2 * 1024 * 1024])
def test_rejected_route_consumes_unread_request_body(size: int) -> None:
    # Closing a socket with unread request bytes makes Windows send a TCP RST, so clients see a reset, not the 404.
    import io
    from email.message import Message

    body = b"x" * size
    headers = Message()
    headers["Content-Type"] = "application/json"
    headers["Content-Length"] = str(len(body))
    sent: list[int] = []

    class _Handler:
        path = "/api/saas/workspaces"
        close_connection = False

        def __init__(self) -> None:
            self.headers = headers
            self.rfile = io.BytesIO(body)

        def _send_json(self, status: int, data: object, **_: object) -> None:
            sent.append(status)

    handler = _Handler()
    assert SaasRouter(None).handle(handler, "POST") is True  # type: ignore[arg-type]
    assert sent == [404]
    if size <= 512 * 1024:
        assert handler.rfile.tell() == size and handler.close_connection is False
    else:  # oversized bodies are drained only up to a bound, then the connection is closed
        assert handler.rfile.tell() == 512 * 1024 and handler.close_connection is True


# ---------------------------------------------------------------------------- sign-in protocol


def test_login_sets_host_only_secure_session_and_logout_revokes(saas_env: Env) -> None:
    anon = saas_env.browser()
    guest = anon.get("/api/account").json()
    assert guest.pop("billing")["enabled"] is False
    assert guest == {"enabled": True, "authenticated": False, "login_url": "/auth/login"}
    start = anon.get("/auth/login")
    assert "code_challenge_method=S256" in start.headers["location"]
    assert "nonce=" in start.headers["location"]
    login_cookie = next(h for h in anon.set_cookie_headers if h.startswith("__Host-tg_login="))
    for attr in ("HttpOnly", "Secure", "SameSite=Lax", "Path=/"):
        assert attr in login_cookie
    assert "Domain" not in login_cookie

    b = saas_env.browser("alice")
    session_cookie = next(h for h in b.set_cookie_headers if h.startswith(f"{SESSION_COOKIE}="))
    assert "HttpOnly" in session_cookie and "Secure" in session_cookie and "Domain" not in session_cookie
    acct = b.get("/api/account").json()
    assert set(acct) >= {"enabled", "authenticated", "csrf_token", "preferences"}
    assert "issuer" not in json.dumps(acct) and "client" not in json.dumps(acct)

    token = b.cookies[SESSION_COOKIE]
    out = b.post("/auth/logout")
    assert out.status_code == 200 and out.headers["clear-site-data"] == '"cache"'
    assert SESSION_COOKIE not in b.cookies
    replay = httpx.get(f"{saas_env.base}/api/account", headers={"Cookie": f"{SESSION_COOKIE}={token}"})
    assert replay.json()["authenticated"] is False
    assert b.get("/api/saas/workspaces").status_code == 401


def test_state_is_one_use_and_browser_bound(saas_env: Env) -> None:
    b = saas_env.browser()
    start = b.get("/auth/login")
    idp = b.http.get(start.headers["location"])
    callback_url = idp.headers["location"]
    attacker = saas_env.browser()
    stolen = attacker.get(callback_url)
    assert stolen.headers["location"].startswith("/?auth_error=")
    assert SESSION_COOKIE not in attacker.cookies
    # The legitimate browser's state was not consumed by the attacker (no cookie -> rejected early).
    ok = b.get(callback_url)
    assert ok.headers["location"] == "/#workspace"
    session = b.cookies[SESSION_COOKIE]
    replay = b.get(callback_url)
    assert replay.headers["location"].startswith("/?auth_error=")
    assert b.cookies[SESSION_COOKIE] == session  # no new session minted from a replayed code/state


@pytest.mark.parametrize(
    ("tamper", "foreign"),
    [
        ({"aud": "someone-else"}, False),
        ({"iss": "http://evil.invalid"}, False),
        ({"exp": 1}, False),
        ({"nonce": "wrong"}, False),
        ({}, True),
    ],
)
def test_invalid_id_tokens_are_rejected(saas_env: Env, tamper: dict[str, Any], foreign: bool) -> None:
    saas_env.provider.claim_overrides = tamper
    saas_env.provider.sign_with_foreign_key = foreign
    b = saas_env.browser()
    start = b.get("/auth/login")
    idp = b.http.get(start.headers["location"])
    resp = b.get(idp.headers["location"])
    assert resp.headers["location"] == "/?auth_error=failed#workspace"
    assert SESSION_COOKIE not in b.cookies


def _oidc_client(issuer: str, metadata: dict[str, Any]) -> OIDCClient:
    # Mock objects must come from the same HTTP library Authlib's OAuth2Client uses (httpx or httpx2).
    def handler(request: Any) -> Any:
        if request.url.path.endswith("/.well-known/openid-configuration"):
            return http_lib.Response(200, json=metadata)
        return http_lib.Response(404)

    config = SaasConfig(issuer=issuer, client_id="tg", client_secret="x", public_origin="https://app.example")
    return OIDCClient(config, transport=http_lib.MockTransport(handler))


def test_oidc_http_objects_match_authlib_client_library() -> None:
    from authlib.integrations.httpx_client import OAuth2Client

    assert http_lib.Client in OAuth2Client.__mro__  # httpx2 when Authlib uses it, else httpx
    client = OIDCClient(
        SaasConfig(issuer="https://idp.example", client_id="tg", client_secret="x", public_origin="https://app.example")
    )
    assert isinstance(client._transport, http_lib.BaseTransport)


@pytest.mark.parametrize(
    ("issuer", "endpoint_base", "ok"),
    [
        ("https://idp.example/tenant/v2.0", "https://idp.example/tenant", True),
        ("https://idp.example", "http://idp.example", False),  # downgrade outside loopback
        ("https://idp.example", "http://127.0.0.1:9", False),  # https issuer may not point at loopback http
        ("http://127.0.0.1:9400", "http://localhost:9400", True),
        ("http://idp.localhost:9400", "http://idp.localhost:9400", True),
    ],
)
def test_discovery_endpoints_require_https_outside_loopback(issuer: str, endpoint_base: str, ok: bool) -> None:
    meta = {
        "issuer": issuer,
        "authorization_endpoint": f"{endpoint_base}/authorize",
        "token_endpoint": f"{endpoint_base}/token",
        "jwks_uri": f"{endpoint_base}/keys",
    }
    client = _oidc_client(issuer, meta)
    if ok:
        assert client.metadata()["issuer"] == issuer
    else:
        with pytest.raises(OIDCError):
            client.metadata()


def test_issuer_is_compared_verbatim() -> None:
    meta = {
        "issuer": "https://idp.example/",
        "authorization_endpoint": "https://idp.example/a",
        "token_endpoint": "https://idp.example/t",
        "jwks_uri": "https://idp.example/k",
    }
    with pytest.raises(OIDCError):
        _oidc_client("https://idp.example", meta).metadata()  # trailing slash differs


@pytest.mark.parametrize(
    ("methods", "login_ok"),
    [
        (None, True),  # discovery default is client_secret_basic
        (["client_secret_post"], True),
        (["client_secret_basic", "client_secret_post"], True),
        (["private_key_jwt"], False),
        (["none"], False),
    ],
)
def test_confidential_client_auth_method_negotiation(saas_env: Env, methods: list[str] | None, login_ok: bool) -> None:
    saas_env.provider.token_auth_methods = methods
    b = saas_env.browser()
    if login_ok:
        b.login(saas_env.provider, "alice")
        return
    start = b.get("/auth/login")
    assert start.headers["location"] == "/?auth_error=unavailable#workspace"


def test_provider_key_rotation_is_tolerated_and_retired_keys_rejected(saas_env: Env) -> None:
    saas_env.browser("alice")  # caches the provider's first signing key
    saas_env.provider.rotate_key()
    saas_env.browser("alice")  # unknown kid -> one JWKS refresh -> success
    saas_env.provider.rotate_key(keep_old=True)
    saas_env.browser("bob")  # overlap period: both keys published
    # A token signed with a key the provider no longer publishes is rejected even after refresh.
    saas_env.provider.retired_keys.clear()
    saas_env.provider.sign_with_foreign_key = True
    b = saas_env.browser()
    start = b.get("/auth/login")
    resp = b.get(b.http.get(start.headers["location"]).headers["location"])
    assert resp.headers["location"] == "/?auth_error=failed#workspace"


def test_foreign_client_registration_cannot_reuse_sessions_or_codes(tmp_path: Path) -> None:
    provider = FakeOIDCProvider().start()
    try:
        with (
            _app(tmp_path, provider, "tradegate-a", "secret-a") as app_a,
            _app(tmp_path, provider, "unrelated-client", "secret-b") as app_b,
        ):
            a = app_a.browser("alice")
            b = app_b.browser("alice")  # same identity, but a different relying party on the IdP
            a_ws = _create_ws(a, "A only")["workspace"]["id"]
            assert b.get("/api/saas/workspaces").json() == {"workspaces": []}
            # A TradeGate session cookie is meaningless to any other deployment.
            stolen = httpx.get(
                f"{app_b.base}/api/account", headers={"Cookie": f"{SESSION_COOKIE}={a.cookies[SESSION_COOKIE]}"}
            )
            assert stolen.json()["authenticated"] is False
            assert b.get(f"/api/saas/workspaces/{a_ws}").status_code == 404
            # A code issued to TradeGate's client cannot be redeemed through another client's callback.
            fresh = app_b.browser()
            start_b = fresh.get("/auth/login")
            state_b = httpx.URL(start_b.headers["location"]).params["state"]
            other = app_a.browser()
            code_a = httpx.URL(other.http.get(other.get("/auth/login").headers["location"]).headers["location"]).params[
                "code"
            ]
            cross = fresh.get(f"/auth/callback?code={code_a}&state={state_b}")
            assert cross.headers["location"] == "/?auth_error=failed#workspace"
            assert SESSION_COOKIE not in fresh.cookies
    finally:
        provider.stop()


def test_writes_require_same_origin_and_csrf(saas_env: Env) -> None:
    b = saas_env.browser("alice")
    no_csrf = b.post("/api/saas/workspaces", {"name": "X"}, headers={"X-CSRF-Token": "nope"})
    assert no_csrf.status_code == 403
    cross = b.post("/api/saas/workspaces", {"name": "X"}, headers={"Origin": "https://evil.example"})
    assert cross.status_code == 403
    assert b.get("/api/saas/workspaces").json() == {"workspaces": []}


# ---------------------------------------------------------------------------- governance workflow


def test_full_review_workflow_two_tenants_roles_and_audit(saas_env: Env) -> None:
    alice, bob, carol, dave = (saas_env.browser(s) for s in ("alice", "bob", "carol", "dave"))
    ws = _create_ws(alice, "Alpha Desk")
    ws_id = ws["workspace"]["id"]
    other = _create_ws(dave, "Dave Tenant")
    other_id = other["workspace"]["id"]

    bob_mid = _invite_and_join(alice, bob, ws_id, "member")
    carol_mid = _invite_and_join(alice, carol, ws_id, "reviewer")

    # Tenant isolation: neither tenant can see or touch the other's workspace.
    assert bob.get(f"/api/saas/workspaces/{other_id}").status_code == 404
    assert dave.get(f"/api/saas/workspaces/{ws_id}").status_code == 404
    assert dave.post(f"/api/saas/workspaces/{ws_id}/invites", {"role": "member"}).status_code == 404

    # Only owners manage agent profiles.
    profile_body = {
        "name": "allocator",
        "allowed_sides": ["BUY", "SELL"],
        "allowed_symbols": ["AAPL", "MSFT"],
        "blocked_symbols": ["GME"],
        "max_order_notional": "3000",
        "budget_notional": "5000",
    }
    assert bob.post(f"/api/saas/workspaces/{ws_id}/profiles", profile_body).status_code == 403
    detail = alice.post(f"/api/saas/workspaces/{ws_id}/profiles", profile_body).json()
    profile_id = detail["profiles"][0]["id"]

    # agent identity is never trusted from input: unbound member cannot submit.
    unbound = bob.post(f"/api/saas/workspaces/{ws_id}/proposals", _proposal(profile_id))
    assert unbound.status_code == 403
    assert (
        alice.post(f"/api/saas/workspaces/{ws_id}/profiles/{profile_id}/bind", {"membership_id": bob_mid}).status_code
        == 200
    )

    sub = bob.post(f"/api/saas/workspaces/{ws_id}/proposals", _proposal(profile_id, idempotency_key="retry-key-0001"))
    assert sub.status_code == 201, sub.text
    proposal_id = sub.json()["proposal_id"]
    retry = bob.post(f"/api/saas/workspaces/{ws_id}/proposals", _proposal(profile_id, idempotency_key="retry-key-0001"))
    assert retry.json() == {**retry.json(), "proposal_id": proposal_id, "replayed": True}
    assert len(retry.json()["workspace"]["proposals"]) == 1

    blocked = bob.post(f"/api/saas/workspaces/{ws_id}/proposals", _proposal(profile_id, symbol="GME")).json()
    blocked_prop = next(p for p in blocked["workspace"]["proposals"] if p["symbol"] == "GME")
    assert blocked_prop["status"] == "blocked"

    # In-app notification reaches reviewers (not the submitter).
    notes = carol.get("/api/saas/notifications").json()
    assert notes["unread"] >= 1 and notes["items"][0]["kind"] == "review_requested"
    assert bob.get("/api/saas/notifications").json()["unread"] == 0

    # No self-approval; members cannot review.
    assert (
        bob.post(f"/api/saas/workspaces/{ws_id}/proposals/{proposal_id}/decision", {"decision": "approve"}).status_code
        == 403
    )
    approve = carol.post(f"/api/saas/workspaces/{ws_id}/proposals/{proposal_id}/decision", {"decision": "approve"})
    assert approve.status_code == 200, approve.text
    again = carol.post(f"/api/saas/workspaces/{ws_id}/proposals/{proposal_id}/decision", {"decision": "approve"})
    assert again.status_code == 409
    state = alice.get(f"/api/saas/workspaces/{ws_id}").json()
    prof = state["profiles"][0]
    assert prof["budget_used"] == "2000" and prof["budget_remaining"] == "3000"  # single debit despite retries
    assert bob.get("/api/saas/notifications").json()["items"][0]["kind"] == "proposal_approved"

    # Budget enforced deterministically at approval time.
    p2 = bob.post(f"/api/saas/workspaces/{ws_id}/proposals", _proposal(profile_id, quantity="12")).json()["proposal_id"]
    p3 = bob.post(f"/api/saas/workspaces/{ws_id}/proposals", _proposal(profile_id, quantity="12")).json()["proposal_id"]
    assert (
        carol.post(f"/api/saas/workspaces/{ws_id}/proposals/{p2}/decision", {"decision": "approve"}).status_code == 200
    )
    over = carol.post(f"/api/saas/workspaces/{ws_id}/proposals/{p3}/decision", {"decision": "approve"})
    assert over.status_code == 409 and "budget" in over.json()["error"]
    assert (
        carol.post(
            f"/api/saas/workspaces/{ws_id}/proposals/{p3}/decision", {"decision": "reject", "note": "Over budget"}
        ).status_code
        == 200
    )

    # Revocation is immediate and withdraws pending work.
    p4 = bob.post(f"/api/saas/workspaces/{ws_id}/proposals", _proposal(profile_id, quantity="1")).json()["proposal_id"]
    assert bob.post("/api/saas/preferences", {"default_workspace_id": ws_id}).status_code == 200
    assert alice.post(f"/api/saas/workspaces/{ws_id}/members/{carol_mid}/role", {"role": "member"}).status_code == 200
    assert carol.get("/api/saas/notifications").json()["unread"] == 0
    assert alice.get("/api/saas/notifications").json()["unread"] == 1
    assert alice.post(f"/api/saas/workspaces/{ws_id}/members/{bob_mid}/revoke").status_code == 200
    assert bob.get("/api/account").json()["preferences"]["default_workspace_id"] is None
    assert bob.get(f"/api/saas/workspaces/{ws_id}").status_code == 404
    assert bob.post(f"/api/saas/workspaces/{ws_id}/proposals", _proposal(profile_id)).status_code == 404
    final = alice.get(f"/api/saas/workspaces/{ws_id}").json()
    assert next(p for p in final["proposals"] if p["id"] == p4)["status"] == "withdrawn"
    assert final["profiles"][0]["bound_membership_ids"] == []

    # Last owner protection and role changes.
    alice_mid = final["me"]["membership_id"]
    assert alice.post(f"/api/saas/workspaces/{ws_id}/members/{alice_mid}/role", {"role": "member"}).status_code == 409
    assert alice.post(f"/api/saas/workspaces/{ws_id}/members/{carol_mid}/role", {"role": "viewer"}).status_code == 200
    assert carol.post(f"/api/saas/workspaces/{ws_id}/invites", {"role": "member"}).status_code == 403
    p5 = alice.post(f"/api/saas/workspaces/{ws_id}/profiles/{profile_id}/bind", {"membership_id": carol_mid})
    assert p5.status_code == 409  # viewers cannot be bound to agents

    audit = alice.get(f"/api/saas/workspaces/{ws_id}/audit/verify").json()
    assert audit["ok"] is True and audit["events"] >= 12
    actions = [e["action"] for e in final["audit"]["events"]]
    for expected in ("workspace_created", "member_joined", "agent_bound", "proposal_approved", "member_revoked"):
        assert expected in actions

    # Persist + reload: a fresh service over the same database sees identical state.
    fresh = SaasService.create(saas_env.service.config)
    try:
        from tradegate.saas.errors import Principal

        principal = saas_env.service.store.resolve_session(alice.cookies[SESSION_COOKIE], idle_seconds=3600)
        assert principal is not None
        reloaded = fresh.store.workspace_detail(Principal(principal.user_id, "", ""), ws_id)
        assert [p["status"] for p in reloaded["proposals"]] == [p["status"] for p in final["proposals"]]
    finally:
        fresh.close()


def test_workspace_input_errors_do_not_change_governance_state(saas_env: Env) -> None:
    owner = saas_env.browser("owner")
    ws = _create_ws(owner, "Desk")
    base = "/api/saas/workspaces/" + ws["workspace"]["id"]
    profile = {"name": "allocator", "allowed_sides": ["BUY"], "allowed_symbols": [], "budget_notional": "100"}
    for invalid in ({"status": []}, {"allowed_symbols": ["\u017fPY"]}, {"budget_notional": "1_00"}):
        assert owner.post(base + "/profiles", profile | invalid).status_code == 400
    profile_id = owner.post(base + "/profiles", profile).json()["profiles"][0]["id"]
    bind = f"{base}/profiles/{profile_id}/bind"
    assert owner.post(bind, {"membership_id": ws["me"]["membership_id"]}).status_code == 200
    for invalid in ({"symbol": "\u017fPY"}, {"quantity": "1_0"}, {"reference_price": "0.00001"}):
        assert owner.post(base + "/proposals", _proposal(profile_id, **invalid)).status_code == 400
    assert owner.get(base).json()["proposals"] == []
    proposal = owner.post(base + "/proposals", _proposal(profile_id, reference_price="0.0001")).json()
    record = proposal["workspace"]["proposals"][0]
    assert record["status"] == "blocked" and record["notional"] == "0.0010"
    assert not next(c for c in record["evaluation"]["submission"]["checks"] if c["id"] == "agent_symbols")["passed"]
    assert owner.post(f"{base}/proposals/{record['id']}/decision", {"decision": []}).status_code == 400


def test_tamper_detection_in_workspace_audit(saas_env: Env) -> None:
    alice = saas_env.browser("alice")
    ws_id = _create_ws(alice, "Chain")["workspace"]["id"]
    alice.post(f"/api/saas/workspaces/{ws_id}/settings", {"blocked_symbols": ["GME"]})
    from sqlalchemy import update

    from tradegate.saas import db

    with saas_env.service.store.engine.begin() as conn:
        conn.execute(update(db.audit_events).where(db.audit_events.c.seq == 2).values(details='{"blocked_symbols":[]}'))
    verify = alice.get(f"/api/saas/workspaces/{ws_id}/audit/verify").json()
    assert verify["ok"] is False and verify["broken_at"] == 2


def test_preferences_sync_across_devices_and_validation(saas_env: Env) -> None:
    laptop = saas_env.browser("erin")
    phone = saas_env.browser("erin")
    ws_id = _create_ws(laptop, "Sync")["workspace"]["id"]
    resp = laptop.post(
        "/api/saas/preferences",
        {"display_name": "Erin", "metrics_opt_in": True, "onboarding_done": True, "default_workspace_id": ws_id},
    )
    assert resp.status_code == 200
    acct = phone.get("/api/account").json()
    assert acct["display_name"] == "Erin"
    assert acct["preferences"] == {
        "metrics_opt_in": True,
        "onboarding_done": True,
        "default_workspace_id": ws_id,
        "notification_email": None,
        "email_alerts_enabled": False,
    }
    assert laptop.post("/api/saas/preferences", {"metrics_opt_in": "yes"}).status_code == 400
    assert laptop.post("/api/saas/preferences", {"holdings": []}).status_code == 400
    # Sign out everywhere revokes the other device too.
    assert laptop.post("/api/saas/sessions/revoke-all").status_code == 200
    assert phone.get("/api/account").json()["authenticated"] is False


def test_metrics_are_opt_in_and_feedback(saas_env: Env) -> None:
    store = saas_env.service.store
    quiet = saas_env.browser("quiet")
    _create_ws(quiet, "No metrics")
    assert store.metrics_summary()["active_accounts_window"] == 0
    loud = saas_env.browser("loud")
    loud.post("/api/saas/preferences", {"metrics_opt_in": True})
    _create_ws(loud, "Metrics")
    summary = store.metrics_summary()
    assert summary["active_accounts_1d"] == 1
    assert summary["actions_window"] == {"workspace_created": 1}
    assert "loud" not in json.dumps(summary)
    assert loud.post("/api/saas/feedback", {"category": "idea", "message": "Add CSV export"}).status_code == 201
    assert loud.post("/api/saas/feedback", {"category": "spam", "message": "x"}).status_code == 400
    assert store.list_feedback()[0]["message"] == "Add CSV export"

    # Opting out clears this account's linked active days but keeps unlinked aggregate action totals.
    _create_ws(quiet, "Still no metrics")
    quiet.post("/api/saas/preferences", {"metrics_opt_in": False})
    assert loud.post("/api/saas/preferences", {"metrics_opt_in": False}).status_code == 200
    summary = store.metrics_summary()
    assert summary["active_accounts_1d"] == 0
    assert summary["actions_window"] == {"workspace_created": 1}
    assert loud.get("/api/saas/export").json()["activity_days"] == []
    _create_ws(loud, "After opt-out")
    assert store.metrics_summary()["active_accounts_1d"] == 0


def test_export_and_scoped_deletion(saas_env: Env) -> None:
    alice, bob = saas_env.browser("alice"), saas_env.browser("bob")
    team = _create_ws(alice, "Team")["workspace"]["id"]
    solo = _create_ws(bob, "Solo")["workspace"]["id"]
    _invite_and_join(alice, bob, team, "reviewer")

    export = bob.get("/api/saas/export")
    assert export.status_code == 200 and "attachment" in export.headers["content-disposition"]
    data = export.json()
    assert {w["workspace"]["name"] for w in data["workspaces"]} == {"Team", "Solo"}
    assert data["identity"]["subject"] == "bob"

    # Workspace deletion requires the exact name, and only owners may delete.
    assert bob.post(f"/api/saas/workspaces/{team}/delete", {"confirm_name": "Team"}).status_code == 403
    assert bob.post(f"/api/saas/workspaces/{solo}/delete", {"confirm_name": "solo"}).status_code == 400

    preview = bob.get("/api/saas/account/deletion-preview").json()
    assert preview == {
        "workspaces_deleted": ["Solo"],
        "workspaces_blocking": [],
        "workspaces_left": ["Team"],
        "can_delete": True,
    }
    assert bob.post("/api/saas/account/delete", {"confirm": "nope"}).status_code == 400
    gone = bob.post("/api/saas/account/delete", {"confirm": "DELETE"})
    assert gone.status_code == 200 and SESSION_COOKIE not in bob.cookies
    team_state = alice.get(f"/api/saas/workspaces/{team}").json()
    assert [m["is_me"] for m in team_state["members"]] == [True]
    assert "member_account_deleted" in [e["action"] for e in team_state["audit"]["events"]]
    assert alice.get(f"/api/saas/workspaces/{team}/audit/verify").json()["ok"] is True

    # Sole owner of a shared workspace must transfer first.
    carol = saas_env.browser("carol")
    _invite_and_join(alice, carol, team, "member")
    assert alice.get("/api/saas/account/deletion-preview").json()["workspaces_blocking"] == ["Team"]
    assert alice.post("/api/saas/account/delete", {"confirm": "DELETE"}).status_code == 409
    # Re-login of a deleted identity starts from an empty account.
    bob2 = saas_env.browser("bob")
    assert bob2.get("/api/saas/workspaces").json() == {"workspaces": []}


def test_operator_cli_migrates_and_reports_without_identities(
    saas_env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tradegate.cli import main

    alice = saas_env.browser("alice")
    alice.post("/api/saas/preferences", {"metrics_opt_in": True})
    _create_ws(alice, "Desk")
    alice.post("/api/saas/feedback", {"category": "idea", "message": "Please add CSV import."})

    monkeypatch.setenv("SAAS_DATABASE_URL", saas_env.service.config.database_url)
    assert main(["saas", "migrate"]) == 0
    assert json.loads(capsys.readouterr().out) == {"schema_version": 2}
    assert main(["saas", "metrics", "--days", "7"]) == 0
    metrics_out = capsys.readouterr().out
    assert json.loads(metrics_out)["active_accounts_7d"] == 1
    assert main(["saas", "feedback"]) == 0
    feedback_out = capsys.readouterr().out
    assert json.loads(feedback_out)[0]["message"] == "Please add CSV import."
    for output in (metrics_out, feedback_out):
        assert "alice" not in output and "Desk" not in output

    monkeypatch.setenv("SAAS_DATABASE_URL", "sqlite:///:memory:")
    assert main(["saas", "migrate"]) == 2
    assert "in-memory" in capsys.readouterr().err
