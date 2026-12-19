"""Provider contracts against local HTTP handlers, with all outbound calls intercepted."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx
import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("authlib")

from sqlalchemy import select

import test_saas
from test_saas import Env, _create_ws, _invite_and_join, _proposal
from test_ui import _serve_ui
from tradegate.saas import db
from tradegate.saas.billing import BillingConfig
from tradegate.saas.email import EmailConfig, Mailer
from tradegate.saas.http import SaasRouter
from tradegate.saas.oidc import http_lib
from tradegate.ui import create_ui_server

saas_env = test_saas.saas_env


@pytest.mark.parametrize("origin", ["PUBLIC_BASE_URL", "SAAS_PUBLIC_ORIGIN", None])
def test_trust_pages_and_https_headers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: str | None) -> None:
    for key in ("PUBLIC_BASE_URL", "SAAS_PUBLIC_ORIGIN", "TRADEGATE_FRAME_ANCESTORS"):
        monkeypatch.delenv(key, raising=False)
    if origin:
        monkeypatch.setenv(origin, "https://tradegate.example")
    monkeypatch.setenv("SAAS_SUPPORT_EMAIL", "support@example.com")
    server = create_ui_server(port=0, state_dir=tmp_path, saas_router=SaasRouter(None))
    with _serve_ui(server) as base, httpx.Client(base_url=base) as client:
        root = client.get("/")
        assert ("strict-transport-security" in root.headers) == bool(origin)
        for path in ("/pricing", "/terms", "/privacy"):
            assert f'href="{path}"' in root.text
            page = client.get(path, headers={"X-Forwarded-Proto": "https"})
            assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
            assert page.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"
            assert page.headers["x-frame-options"] == "DENY"
            assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
            assert client.head(path).headers["content-length"] == str(len(page.content))
            assert "mailto:support@example.com" in page.text
            assert "set-cookie" not in page.headers
        assert "14-day refund" in client.get("/terms").text
        assert "Holdings CSVs" in client.get("/privacy").text
        pricing = client.get("/pricing").text
        assert "₹999" in pricing and "US$12" in pricing and "billing coming soon" in pricing
        assert "pricingActions" not in pricing
        monkeypatch.setenv("SAAS_SUPPORT_EMAIL", 'bad"><script>')
        assert "mailto:harshkedia600@gmail.com" in client.get("/terms").text


PROVIDERS = {
    "stripe": {
        "STRIPE_SECRET_KEY": "sk_test_fixture",
        "STRIPE_WEBHOOK_SECRET": "whsec_fixture",
        "STRIPE_PRICE_ID": "price_fixture",
    },
    "razorpay": {
        "RAZORPAY_KEY_ID": "rzp_test_fixture",
        "RAZORPAY_KEY_SECRET": "fixture",
        "RAZORPAY_WEBHOOK_SECRET": "whsec_fixture",
        "RAZORPAY_PLAN_ID": "plan_fixture",
    },
    "paddle": {
        "PADDLE_API_KEY": "fixture",
        "PADDLE_WEBHOOK_SECRET": "whsec_fixture",
        "PADDLE_PRICE_ID": "pri_fixture",
        "PADDLE_ENV": "sandbox",
    },
}


@pytest.mark.parametrize("provider", list(PROVIDERS))
def test_config_fails_closed(provider: str, caplog: pytest.LogCaptureFixture) -> None:
    env = {"BILLING_PROVIDER": provider, **PROVIDERS[provider]}
    assert not BillingConfig.load(env).requested
    env["BILLING_ENABLED"] = "1"
    for name in PROVIDERS[provider]:
        config = BillingConfig.load({**env, name: "bad value"})
        assert config.requested and not config.provider and name in caplog.text
    assert not BillingConfig.load({**env, "BILLING_PROVIDER": "foreign"}).provider
    assert "fixture" not in caplog.text and "bad value" not in caplog.text


def _event(provider: str, ref: str, price: str, now: int, status: str = "active") -> dict[str, Any]:
    meta = {"tradegate_ref": ref}
    sub = {"id": "sub_123", "status": status}
    if provider == "stripe":
        return {
            "id": "evt_" + status,
            "type": "customer.subscription.updated",
            "created": now,
            "data": {
                "object": {
                    **sub,
                    "metadata": meta,
                    "customer": "cus_1",
                    "items": {"data": [{"price": {"id": price}, "current_period_end": now + 86400}]},
                }
            },
        }
    if provider == "paddle":
        return {
            "event_id": "evt_" + status,
            "event_type": "subscription.updated",
            "occurred_at": datetime.fromtimestamp(now, UTC).isoformat(),
            "data": {
                **sub,
                "custom_data": meta,
                "customer_id": "ctm_1",
                "items": [{"price": {"id": price}}],
                "current_billing_period": {"ends_at": datetime.fromtimestamp(now + 86400, UTC).isoformat()},
            },
        }
    return {
        "event": "subscription.charged",
        "created_at": now,
        "payload": {
            "subscription": {
                "entity": {**sub, "notes": meta, "plan_id": price, "current_end": now + 86400, "customer_id": "cust_1"}
            }
        },
    }


def _signed(provider: str, body: bytes, timestamp: int, event_id: str = "evt_1") -> dict[str, str]:
    signed = {"stripe": f"{timestamp}.".encode(), "paddle": f"{timestamp}:".encode(), "razorpay": b""}
    digest = hmac.new(b"whsec_fixture", signed[provider] + body, hashlib.sha256).hexdigest()
    headers = {"Content-Type": "application/json"}
    if provider == "stripe":
        headers["Stripe-Signature"] = f"t={timestamp},v1=rotating,v1={digest}"
    elif provider == "paddle":
        headers["Paddle-Signature"] = f"ts={timestamp};h1={digest}"
    else:
        headers.update({"X-Razorpay-Signature": digest, "X-Razorpay-Event-Id": event_id})
    return headers


@pytest.mark.parametrize("provider", list(PROVIDERS))
def test_provider_lifecycle_and_signed_events(saas_env: Env, provider: str) -> None:
    billing = saas_env.service.store.billing
    billing.config = BillingConfig.load({"BILLING_ENABLED": "1", "BILLING_PROVIDER": provider, **PROVIDERS[provider]})
    now = int(time.time())
    billing.clock = lambda: now
    calls = []
    checkout = "https://pay.example/checkout"
    portal = "https://pay.example/manage"

    def mock(request: Any) -> Any:
        calls.append(request)
        if request.url.path == "/v1/checkout/sessions":
            return http_lib.Response(200, json={"url": checkout})
        if request.url.path == "/v1/subscriptions":
            return http_lib.Response(200, json={"short_url": checkout, "id": "sub_123"})
        if request.url.path == "/transactions":
            return http_lib.Response(201, json={"data": {"checkout": {"url": checkout}}})
        if request.url.path.endswith("/portal-sessions"):
            return http_lib.Response(201, json={"data": {"urls": {"general": {"overview": portal}}}})
        if request.url.path == "/v1/billing_portal/sessions":
            return http_lib.Response(200, json={"url": portal})
        return http_lib.Response(200, json={"data": {"id": "sub_123"}, "id": "sub_123"})

    billing.transport = http_lib.MockTransport(mock)
    owner = saas_env.browser("subscriber")
    other = saas_env.browser("other")
    assert "pricingActions" in owner.get("/pricing").text
    base = "/api/saas/billing/"
    for action in ("checkout", "portal", "cancel"):
        assert saas_env.browser().post(base + action).status_code == 401
        assert owner.post(base + action, headers={"Origin": "https://unrelated.example"}).status_code == 403
        assert owner.post(base + action, headers={"X-CSRF-Token": "bad"}).status_code == 403
    assert not calls
    for _ in range(2):
        assert owner.post(base + "checkout", {"price": "ignored"}).json() == {"url": checkout}
    assert len(calls) == 1
    request = calls[0]
    assert request.url.scheme == "https"
    if provider == "stripe":
        assert request.url.host == "api.stripe.com"
        form = parse_qs(request.content.decode())
        assert form["line_items[0][price]"] == [billing.config.price]
        ref = form["subscription_data[metadata][tradegate_ref]"][0]
    elif provider == "paddle":
        assert request.url.host == "sandbox-api.paddle.com"
        ref = json.loads(request.content)["custom_data"]["tradegate_ref"]
    else:
        assert request.url.host == "api.razorpay.com"
        assert request.headers["authorization"].startswith("Basic ")
        ref = json.loads(request.content)["notes"]["tradegate_ref"]
    assert owner.get("/api/account").json()["billing"]["plan"] == "free"
    endpoint = f"{saas_env.base}/api/billing/webhook/{provider}"
    event = _event(provider, ref, billing.config.price, now)
    raw = json.dumps(event, indent=2).encode()
    headers = _signed(provider, raw, now)
    with httpx.Client() as client:
        assert client.post(endpoint, content=b"{", headers=headers).status_code == 403
        assert client.post(endpoint, content=raw + b" ", headers=headers).status_code == 403
        assert client.post(endpoint, content=b"{", headers=_signed(provider, b"{", now)).status_code == 400
        if provider != "razorpay":
            for ts in (now - 301, now + 301):
                assert client.post(endpoint, content=raw, headers=_signed(provider, raw, ts)).status_code == 403
        assert client.post(endpoint, content=raw, headers=headers).json() == {"ok": True}
        assert client.post(endpoint, content=raw, headers=headers).json() == {"duplicate": True}
        info = owner.get("/api/account").json()["billing"]
        assert info["current_period_end"] == now + 86400 and info["plan"] == "pro" and info["status"] == "active"
        assert info["provider"] == provider and info["enabled"] and info["limits"]["members"] == 50
        assert owner.get("/api/saas/export").json()["billing"] == info
        assert other.get("/api/account").json()["billing"]["plan"] == "free"
        assert other.post(base + "cancel", {"subscription_id": "sub_123"}).status_code == 409
        assert owner.post(base + "checkout").status_code == 409
        manage = owner.post(base + "portal")
        if provider == "razorpay":
            assert manage.status_code == 409
        else:
            assert manage.json() == {"url": portal}
        assert owner.post(base + "cancel").json()["cancel_at_period_end"]
        assert "/subscriptions/sub_123" in calls[-1].url.path
        if provider == "stripe":
            assert calls[-1].content == b"cancel_at_period_end=true"
        elif provider == "razorpay":
            assert json.loads(calls[-1].content) == {"cancel_at_cycle_end": 1}
        else:
            assert json.loads(calls[-1].content) == {"effective_from": "next_billing_period"}
        assert owner.get("/api/account").json()["billing"]["plan"] == "pro"
        now += 86401
        assert owner.get("/api/account").json()["billing"]["plan"] == "free"
        for status, timestamp, outcome in (("canceled", now, "ok"), ("trialing", now - 1, "ignored")):
            payload = json.dumps(_event(provider, ref, billing.config.price, timestamp, status)).encode()
            result = client.post(endpoint, content=payload, headers=_signed(provider, payload, now, "evt_" + status))
            assert result.json() == {outcome: True}
        assert owner.get("/api/account").json()["billing"]["status"] == "canceled"
    assert owner.post("/api/saas/account/delete", {"confirm": "DELETE"}).status_code == 200
    with billing.engine.connect() as conn:
        assert not conn.execute(select(db.subscriptions)).first()
        assert len(conn.execute(select(db.billing_events)).all()) == 3


def test_checkout_fails_closed_and_ignores_unknown_price(saas_env: Env) -> None:
    owner = saas_env.browser("owner")
    billing = saas_env.service.store.billing
    assert owner.post("/api/saas/billing/checkout").status_code == 404
    billing.config = BillingConfig(True, "stripe", "sk_test", "whsec_fixture", "price_fixture")
    billing.transport = http_lib.MockTransport(lambda _: http_lib.Response(500, text="private response"))
    response = owner.post("/api/saas/billing/checkout")
    assert response.status_code == 502 and "private response" not in response.text
    with billing.engine.connect() as conn:
        ref = conn.execute(select(db.subscriptions.c.checkout_ref)).scalar_one()
    stamp = int(time.time())
    for key, price in ((ref, "price_other"), ("unrelated", "price_fixture")):
        data = _event("stripe", key, price, stamp)
        data["id"] = "evt_" + price
        body = json.dumps(data).encode()
        assert billing.webhook("stripe", _signed("stripe", body, stamp), body) == {"ignored": True}
    assert owner.get("/api/account").json()["billing"]["plan"] == "free"


def test_email_config_and_acs_signature(caplog: pytest.LogCaptureFixture) -> None:
    env = {"EMAIL_PROVIDER": "acs", "EMAIL_FROM": "noreply@example.com"}
    assert EmailConfig.load({}) is None
    assert EmailConfig.load({**env, "ACS_EMAIL_CONNECTION_STRING": "private-invalid"}) is None
    assert "ACS_EMAIL_CONNECTION_STRING" in caplog.text and "private-invalid" not in caplog.text
    key = base64.b64encode(b"fixture").decode()
    host = "tradegate.communication.azure.com"
    cfg = EmailConfig.load({**env, "ACS_EMAIL_CONNECTION_STRING": f"endpoint=https://{host}/;accesskey={key}"})
    assert cfg

    def accept(request: Any) -> Any:
        assert str(request.url) == f"https://{host}/emails:send?api-version=2023-03-31"
        digest = base64.b64encode(hashlib.sha256(request.content).digest()).decode()
        assert request.headers["x-ms-content-sha256"] == digest
        date = request.headers["x-ms-date"]
        data = f"POST\n/emails:send?api-version=2023-03-31\n{date};{host};{digest}".encode()
        signature = base64.b64encode(hmac.new(b"fixture", data, hashlib.sha256).digest()).decode()
        assert request.headers["authorization"] == (
            "HMAC-SHA256 SignedHeaders=x-ms-date;host;x-ms-content-sha256&Signature=" + signature
        )
        assert json.loads(request.content)["recipients"]["to"] == [{"address": "a@example.com"}]
        return http_lib.Response(202)

    mailer = Mailer(cfg, transport=http_lib.MockTransport(accept))
    assert mailer.send("a@example.com", "Test", "Body")
    mailer.close()


def test_smtp_uses_verified_tls_before_auth() -> None:
    env = {
        "EMAIL_PROVIDER": "smtp",
        "EMAIL_FROM": "noreply@example.com",
        "SMTP_HOST": "smtp.example.com",
        "SMTP_USERNAME": "user",
        "SMTP_PASSWORD": "fixture",
    }
    assert EmailConfig.load({**env, "SMTP_PORT": "invalid"}) is None
    assert EmailConfig.load({**env, "SMTP_TLS": "0"}) is None
    cfg = EmailConfig.load(env)
    assert cfg
    with patch("tradegate.saas.email.smtplib.SMTP") as smtp:
        mailer = Mailer(cfg)
        assert mailer.send("a@example.com", "Test", "Body")
        smtp.assert_called_once_with("smtp.example.com", 587, timeout=10)
        conn = smtp.return_value.__enter__.return_value
        assert [call[0] for call in conn.method_calls] == ["starttls", "login", "send_message"]
        assert conn.starttls.call_args.kwargs["context"].check_hostname
        assert conn.send_message.call_args.args[0]["To"] == "a@example.com"
        mailer.close()


def test_transactional_delivery_consent_rate_limit_and_failure(saas_env: Env) -> None:
    store = saas_env.service.store
    owner, reviewer, submitter = [saas_env.browser(name) for name in ("owner", "reviewer", "submitter")]
    test = "/api/saas/email/test"
    assert owner.post(test).status_code == 503
    requests = []

    def accept(request: Any) -> Any:
        requests.append(request)
        return http_lib.Response(503 if b"invitation" in request.content else 202)

    cfg = EmailConfig.load({"EMAIL_PROVIDER": "resend", "EMAIL_FROM": "test@example.com", "RESEND_API_KEY": "re_test"})
    assert cfg
    store.mailer = Mailer(cfg, transport=http_lib.MockTransport(accept))
    url = "/api/saas/preferences"
    assert owner.post(url, {"email_alerts_enabled": True}).status_code == 400
    assert owner.post(url, {"notification_email": "a@example.com\nBcc:b@example.com"}).status_code == 400
    for user, name in ((owner, "owner"), (reviewer, "reviewer"), (submitter, "submitter")):
        response = user.post(url, {"notification_email": f"{name}@example.com", "email_alerts_enabled": True})
        assert response.status_code == 200
    assert owner.post(test, headers={"X-CSRF-Token": "wrong"}).status_code == 403
    assert owner.post(test, headers={"Origin": "https://other.test"}).status_code == 403
    for _ in range(3):
        assert owner.post(test, {"to": "ignored@example.com"}).status_code == 200
    assert owner.post(test).status_code == 429
    assert len(requests) == 3
    assert all(json.loads(r.content)["to"] == ["owner@example.com"] for r in requests)
    assert owner.get("/api/saas/export").json()["account"]["preferences"]["notification_email"] == "owner@example.com"
    ws = _create_ws(owner, "Desk")["workspace"]["id"]
    path = "/api/saas/workspaces/" + ws
    store.billing.config = BillingConfig(requested=True)
    body = {"role": "reviewer", "invitee_email": "reviewer@example.com"}
    assert owner.post(path + "/invites", body).status_code == 403
    store.billing.config = BillingConfig()
    invite = owner.post(path + "/invites", body).json()
    assert invite["email_queued"]
    assert reviewer.post("/api/saas/invites/accept", {"code": invite["code"]}).status_code == 200
    mid = _invite_and_join(owner, submitter, ws, "reviewer")
    profile = owner.post(
        path + "/profiles",
        {"name": "hedge", "allowed_sides": ["BUY"], "budget_notional": "5000", "blocked_symbols": ["GME"]},
    ).json()["profiles"][0]["id"]
    assert owner.post(f"{path}/profiles/{profile}/bind", {"membership_id": mid}).status_code == 200
    proposal = _proposal(profile)
    assert submitter.post(path + "/proposals", proposal).status_code == 201
    assert submitter.post(path + "/proposals", proposal).json()["replayed"]
    assert submitter.post(path + "/proposals", _proposal(profile, symbol="GME")).status_code == 201
    assert reviewer.post(url, {"email_alerts_enabled": False}).status_code == 200
    assert submitter.post(path + "/proposals", _proposal(profile)).status_code == 201
    store.billing.config = BillingConfig(requested=True)
    assert submitter.post(path + "/proposals", _proposal(profile)).status_code == 201
    store.mailer.close()
    assert all(
        str(r.url) == "https://api.resend.com/emails" and r.headers["authorization"] == "Bearer re_test"
        for r in requests
    )
    messages = [json.loads(r.content) for r in requests[3:]]
    invitations = [m for m in messages if "invitation" in m["subject"]]
    assert len(invitations) == 1 and f"{saas_env.base}/?invite={invite['code']}#workspace" in invitations[0]["text"]
    alerts = [m for m in messages if "review" in m["subject"]]
    assert sorted(m["to"][0] for m in alerts) == ["owner@example.com", "owner@example.com", "reviewer@example.com"]
    assert "AAPL" not in json.dumps(alerts) and "200" not in json.dumps([m["subject"] for m in alerts])
    assert "reviewer@example.com" not in owner.get(path).text
    assert reviewer.post("/api/saas/account/delete", {"confirm": "DELETE"}).status_code == 200
    with store.engine.connect() as conn:
        assert "reviewer@example.com" not in conn.execute(select(db.preferences.c.notification_email)).scalars().all()
