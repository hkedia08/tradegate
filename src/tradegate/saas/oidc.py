"""OpenID Connect authorization-code + PKCE client built on Authlib (no homegrown crypto)."""

from __future__ import annotations

import importlib
import threading
import time
from dataclasses import dataclass
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit

import httpx
from authlib.common.security import generate_token
from authlib.integrations.httpx_client import OAuth2Client
from authlib.jose import JsonWebKey, JsonWebToken
from authlib.oidc.core import CodeIDToken

from .config import SaasConfig, is_loopback_host
from .errors import OIDCError


def _client_http_module() -> ModuleType:
    """The HTTP library Authlib's OAuth2Client is built on (``httpx2`` when installed on Authlib >= 1.9).

    Transports, timeouts and errors must come from that same library, or Authlib rejects them.
    """
    for base in OAuth2Client.__mro__:
        root = base.__module__.split(".", 1)[0]
        if base.__name__ == "Client" and root in ("httpx", "httpx2"):
            return importlib.import_module(root)
    return httpx


http_lib = _client_http_module()

_ALLOWED_ALGS = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512"]
_CLIENT_AUTH_METHODS = ("client_secret_basic", "client_secret_post")
_METADATA_TTL_SECONDS = 3600
_HTTP_TIMEOUT = http_lib.Timeout(10.0)


@dataclass(frozen=True, slots=True)
class LoginStart:
    url: str
    state: str
    nonce: str
    code_verifier: str


@dataclass(frozen=True, slots=True)
class VerifiedIdentity:
    issuer: str
    subject: str


class OIDCClient:
    """Discovers provider metadata, builds PKCE authorization URLs and verifies ID tokens."""

    def __init__(self, config: SaasConfig, *, transport: Any | None = None) -> None:
        """``transport`` must be a ``BaseTransport`` from :data:`http_lib`."""
        self._config = config
        # One shared, thread-safe transport avoids rebuilding TLS contexts on every sign-in.
        self._transport = transport if transport is not None else http_lib.HTTPTransport(retries=1)
        self._lock = threading.Lock()
        self._metadata: dict[str, Any] | None = None
        self._metadata_at = 0.0
        self._jwks: Any = None

    def _http(self) -> Any:
        return http_lib.Client(timeout=_HTTP_TIMEOUT, transport=self._transport, follow_redirects=False)

    def _get_json(self, url: str) -> dict[str, Any]:
        try:
            with self._http() as http:
                resp = http.get(url, headers={"Accept": "application/json"})
                resp.raise_for_status()
                data = resp.json()
        except (http_lib.HTTPError, ValueError) as exc:
            raise OIDCError("identity provider is unavailable") from exc
        if not isinstance(data, dict):
            raise OIDCError("identity provider returned invalid metadata")
        return data

    def metadata(self, *, refresh: bool = False) -> dict[str, Any]:
        with self._lock:
            fresh = self._metadata is not None and time.monotonic() - self._metadata_at < _METADATA_TTL_SECONDS
            if fresh and not refresh:
                return self._metadata  # type: ignore[return-value]
        issuer = self._config.issuer
        data = self._get_json(issuer.rstrip("/") + "/.well-known/openid-configuration")
        if data.get("issuer") != issuer:
            raise OIDCError("identity provider issuer mismatch")
        for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            if not self._endpoint_allowed(data.get(key)):
                raise OIDCError("identity provider metadata is incomplete or uses an insecure endpoint")
        with self._lock:
            self._metadata = data
            self._metadata_at = time.monotonic()
            self._jwks = None
        return data

    def _endpoint_allowed(self, value: Any) -> bool:
        """Discovery endpoints must be HTTPS; plain HTTP is accepted only for a loopback dev issuer."""
        if not isinstance(value, str):
            return False
        parts = urlsplit(value)
        if not parts.hostname or parts.username or parts.password or parts.fragment:
            return False
        if parts.scheme == "https":
            return True
        issuer_parts = urlsplit(self._config.issuer)
        return (
            parts.scheme == "http"
            and issuer_parts.scheme == "http"
            and is_loopback_host(issuer_parts.hostname)
            and is_loopback_host(parts.hostname)
        )

    def _token_auth_method(self, meta: dict[str, Any]) -> str:
        # OpenID Connect Discovery: an absent list means client_secret_basic.
        supported = meta.get("token_endpoint_auth_methods_supported")
        if supported is None:
            supported = ["client_secret_basic"]
        if not isinstance(supported, list):
            raise OIDCError("identity provider metadata is invalid")
        for method in _CLIENT_AUTH_METHODS:
            if method in supported:
                return method
        raise OIDCError("identity provider supports no compatible confidential client authentication method")

    def _key_set(self, *, refresh: bool = False) -> Any:
        with self._lock:
            if self._jwks is not None and not refresh:
                return self._jwks
        jwks = self._get_json(self.metadata()["jwks_uri"])
        try:
            key_set = JsonWebKey.import_key_set(jwks)
        except Exception as exc:
            raise OIDCError("identity provider keys are invalid") from exc
        with self._lock:
            self._jwks = key_set
        return key_set

    def _oauth_client(self) -> OAuth2Client:
        meta = self.metadata()
        auth_method = self._token_auth_method(meta)
        return OAuth2Client(
            client_id=self._config.client_id,
            client_secret=self._config.client_secret,
            token_endpoint_auth_method=auth_method,
            scope="openid",
            redirect_uri=self._config.redirect_uri,
            code_challenge_method="S256",
            timeout=_HTTP_TIMEOUT,
            transport=self._transport,
            follow_redirects=False,
        )

    def start_login(self) -> LoginStart:
        meta = self.metadata()
        state = generate_token(43)
        nonce = generate_token(43)
        verifier = generate_token(64)
        with self._oauth_client() as client:
            url, _ = client.create_authorization_url(
                meta["authorization_endpoint"], state=state, code_verifier=verifier, nonce=nonce
            )
        return LoginStart(url=url, state=state, nonce=nonce, code_verifier=verifier)

    def complete_login(self, *, code: str, code_verifier: str, nonce: str) -> VerifiedIdentity:
        meta = self.metadata()
        try:
            with self._oauth_client() as client:
                token = client.fetch_token(meta["token_endpoint"], code=code, code_verifier=code_verifier)
        except Exception as exc:  # Authlib raises several error types; never echo provider payloads.
            raise OIDCError("authorization code exchange failed") from exc
        id_token = token.get("id_token") if isinstance(token, dict) else None
        if not isinstance(id_token, str) or not id_token:
            raise OIDCError("identity provider did not return an ID token")
        claims = self._verify_id_token(id_token, nonce=nonce)
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject or len(subject) > 255:
            raise OIDCError("ID token subject is invalid")
        return VerifiedIdentity(issuer=self._config.issuer, subject=subject)

    def _verify_id_token(self, id_token: str, *, nonce: str) -> dict[str, Any]:
        jwt = JsonWebToken(_ALLOWED_ALGS)
        options = {
            "iss": {"essential": True, "value": self._config.issuer},
            "aud": {"essential": True, "value": self._config.client_id},
            "sub": {"essential": True},
            "exp": {"essential": True},
            "iat": {"essential": True},
            "nonce": {"essential": True},
        }
        params = {"nonce": nonce, "client_id": self._config.client_id}
        last_exc: Exception | None = None
        for refresh in (False, True):
            try:
                claims = jwt.decode(
                    id_token,
                    key=self._key_set(refresh=refresh),
                    claims_cls=CodeIDToken,
                    claims_options=options,
                    claims_params=params,
                )
                claims.validate(leeway=60)
                return dict(claims)
            except Exception as exc:  # error types differ across Authlib/joserfc versions; always fail closed
                last_exc = exc  # retry once with refreshed keys to tolerate provider key rotation
        raise OIDCError("ID token verification failed") from last_exc
