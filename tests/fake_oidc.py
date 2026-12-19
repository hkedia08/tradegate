"""Loopback-only fake OpenID Connect provider for local development and automated tests.

NOT FOR PRODUCTION. It auto-approves sign-in for a chosen test subject, but otherwise behaves like a
real provider: discovery, exact redirect URI matching, client authentication, one-use codes, PKCE S256
and RS256-signed ID tokens with ``iss``/``aud``/``exp``/``iat``/``nonce``.

Run standalone::

    python tests/fake_oidc.py --port 9400 --client tradegate:dev-secret:http://localhost:8790/auth/callback
"""

from __future__ import annotations

import argparse
import base64
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

from authlib.jose import JsonWebKey, JsonWebToken
from authlib.oauth2.rfc7636 import create_s256_code_challenge


class FakeOIDCProvider(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int = 0) -> None:
        super().__init__(("127.0.0.1", port), _Handler)
        self.issuer = f"http://127.0.0.1:{self.server_address[1]}"
        self.key = JsonWebKey.generate_key("RSA", 2048, is_private=True, options={"kid": "test-key-1"})
        self.retired_keys: list[Any] = []
        self.key_generation = 1
        self.token_auth_methods: list[str] | None = ["client_secret_basic", "client_secret_post"]
        self.endpoint_base: str | None = None
        self.clients: dict[str, tuple[str, str]] = {}
        self.codes: dict[str, dict[str, Any]] = {}
        self.next_subject = "alice"
        self.claim_overrides: dict[str, Any] = {}
        self.sign_with_foreign_key = False
        self.lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def register_client(self, client_id: str, secret: str, redirect_uri: str) -> None:
        self.clients[client_id] = (secret, redirect_uri)

    def rotate_key(self, *, keep_old: bool = False) -> None:
        """Start signing with a new key id, optionally still publishing the previous key."""
        if keep_old:
            self.retired_keys.append(self.key)
        self.key_generation += 1
        kid = f"test-key-{self.key_generation}"
        self.key = JsonWebKey.generate_key("RSA", 2048, is_private=True, options={"kid": kid})

    def start(self) -> FakeOIDCProvider:
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self.shutdown()
        self.server_close()

    def id_token(self, *, client_id: str, subject: str, nonce: str) -> str:
        now = int(time.time())
        claims = {"iss": self.issuer, "sub": subject, "aud": client_id, "iat": now, "exp": now + 300, "nonce": nonce}
        claims.update(self.claim_overrides)
        key = self.key
        if self.sign_with_foreign_key:
            key = JsonWebKey.generate_key("RSA", 2048, is_private=True, options={"kid": "test-key-1"})
        kid = self.key.as_dict()["kid"]
        token = JsonWebToken(["RS256"]).encode({"alg": "RS256", "kid": kid}, claims, key)
        return token.decode("ascii")


class _Handler(BaseHTTPRequestHandler):
    server: FakeOIDCProvider

    def log_message(self, format: str, *args: object) -> None:
        return

    def _json(self, status: int, data: Any) -> None:
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        srv = self.server
        if parts.path == "/.well-known/openid-configuration":
            base = srv.endpoint_base or srv.issuer
            meta = {
                "issuer": srv.issuer,
                "authorization_endpoint": f"{base}/authorize",
                "token_endpoint": f"{base}/token",
                "jwks_uri": f"{base}/jwks",
                "response_types_supported": ["code"],
                "subject_types_supported": ["public"],
                "id_token_signing_alg_values_supported": ["RS256"],
                "code_challenge_methods_supported": ["S256"],
            }
            if srv.token_auth_methods is not None:
                meta["token_endpoint_auth_methods_supported"] = srv.token_auth_methods
            self._json(200, meta)
            return
        if parts.path == "/subject":
            name = parse_qs(parts.query).get("name", [""])[0]
            if name.isalnum() and len(name) <= 32:
                srv.next_subject = name
            self._json(200, {"next_subject": srv.next_subject})
            return
        if parts.path == "/jwks":
            keys = [srv.key, *srv.retired_keys]
            self._json(200, {"keys": [k.as_dict(is_private=False) for k in keys]})
            return
        if parts.path == "/authorize":
            q = {k: v[0] for k, v in parse_qs(parts.query).items()}
            client = srv.clients.get(q.get("client_id", ""))
            if client is None or q.get("redirect_uri") != client[1]:
                self._json(400, {"error": "invalid_client_or_redirect"})
                return
            if q.get("response_type") != "code" or q.get("code_challenge_method") != "S256":
                self._json(400, {"error": "invalid_request"})
                return
            if "openid" not in q.get("scope", "").split() or not q.get("nonce") or not q.get("code_challenge"):
                self._json(400, {"error": "invalid_request"})
                return
            code = secrets.token_urlsafe(24)
            with srv.lock:
                srv.codes[code] = {
                    "client_id": q["client_id"],
                    "redirect_uri": q["redirect_uri"],
                    "nonce": q["nonce"],
                    "challenge": q["code_challenge"],
                    "subject": q.get("login_hint") or srv.next_subject,
                }
            target = q["redirect_uri"] + "?" + urlencode({"code": code, "state": q.get("state", "")})
            self.send_response(302)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        srv = self.server
        if urlsplit(self.path).path != "/token":
            self._json(404, {"error": "not_found"})
            return
        length = int(self.headers.get("Content-Length", "0"))
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode("utf-8")).items()}
        auth = self.headers.get("Authorization", "")
        methods = srv.token_auth_methods or ["client_secret_basic"]
        if auth.startswith("Basic ") and "client_secret_basic" in methods:
            client_id, _, secret = base64.b64decode(auth[6:]).decode("utf-8").partition(":")
            client_id, secret = unquote(client_id), unquote(secret)
        elif not auth and "client_secret_post" in methods and "client_secret" in form:
            client_id, secret = form.get("client_id", ""), form["client_secret"]
        else:
            self._json(401, {"error": "invalid_client"})
            return
        client = srv.clients.get(client_id)
        if client is None or not secrets.compare_digest(client[0], secret):
            self._json(401, {"error": "invalid_client"})
            return
        with srv.lock:
            grant = srv.codes.pop(form.get("code", ""), None)
        if (
            grant is None
            or form.get("grant_type") != "authorization_code"
            or grant["client_id"] != client_id
            or form.get("redirect_uri") != grant["redirect_uri"]
            or create_s256_code_challenge(form.get("code_verifier", "")) != grant["challenge"]
        ):
            self._json(400, {"error": "invalid_grant"})
            return
        self._json(
            200,
            {
                "access_token": secrets.token_urlsafe(16),
                "token_type": "Bearer",
                "expires_in": 300,
                "id_token": srv.id_token(client_id=client_id, subject=grant["subject"], nonce=grant["nonce"]),
            },
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Loopback-only fake OIDC provider (development/testing only).")
    parser.add_argument("--port", type=int, default=9400)
    parser.add_argument(
        "--client",
        action="append",
        default=[],
        help="client_id:secret:redirect_uri (repeatable; one per client registration)",
    )
    parser.add_argument("--subject", default="alice", help="subject issued when no login_hint is supplied")
    args = parser.parse_args()
    provider = FakeOIDCProvider(args.port)
    provider.next_subject = args.subject
    for spec in args.client or ["tradegate:dev-secret:http://localhost:8790/auth/callback"]:
        client_id, secret, redirect = spec.split(":", 2)
        provider.register_client(client_id, secret, redirect)
    print(f"Fake OIDC issuer (dev only): {provider.issuer}")
    print(f"Switch the next test identity: {provider.issuer}/subject?name=bob")
    provider.serve_forever()


if __name__ == "__main__":
    main()
