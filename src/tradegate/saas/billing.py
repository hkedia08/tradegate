"""TradeGate subscriptions. Checkout redirects never grant access; only signed lifecycle events do."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import Connection, Engine, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from . import db
from .errors import ConflictError, ForbiddenError, NotFoundError, SaasError
from .oidc import http_lib

logger = logging.getLogger(__name__)
FREE = {"workspaces": 1, "members": 3, "profiles": 2}
PRO = {"workspaces": 20, "members": 50, "profiles": 25}
UNMETERED = {"workspaces": 20, "members": 100, "profiles": 50}
_PROVIDERS = {
    "stripe": ("STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET", "STRIPE_PRICE_ID"),
    "razorpay": ("RAZORPAY_KEY_SECRET", "RAZORPAY_WEBHOOK_SECRET", "RAZORPAY_PLAN_ID", "RAZORPAY_KEY_ID"),
    "paddle": ("PADDLE_API_KEY", "PADDLE_WEBHOOK_SECRET", "PADDLE_PRICE_ID"),
}
_ACTIVE = ("active", "trialing")
_TERMINAL = ("canceled", "cancelled", "completed", "expired", "incomplete_expired")
_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_PREFIX = {
    "STRIPE_SECRET_KEY": ("sk_", "rk_"),
    "STRIPE_WEBHOOK_SECRET": ("whsec_",),
    "STRIPE_PRICE_ID": ("price_",),
    "RAZORPAY_KEY_ID": ("rzp_",),
    "RAZORPAY_PLAN_ID": ("plan_",),
    "PADDLE_PRICE_ID": ("pri_",),
}


class ProviderError(SaasError):
    code = "billing_unavailable"
    status = 502


@dataclass(frozen=True, repr=False)
class BillingConfig:
    requested: bool = False
    provider: str = ""
    key: str = ""
    secret: str = ""
    price: str = ""
    key_id: str = ""
    sandbox: bool = False

    @classmethod
    def load(cls, env: Mapping[str, str]) -> BillingConfig:
        if env.get("BILLING_ENABLED", "0").strip() != "1":
            return cls()
        provider = env.get("BILLING_PROVIDER", "").strip()
        names = _PROVIDERS.get(provider, ())
        invalid = [] if names else ["BILLING_PROVIDER"]
        for name in names:
            value = env.get(name, "")
            if (
                not value
                or not value.isascii()
                or not value.isprintable()
                or " " in value
                or (name in _PREFIX and (not value.startswith(_PREFIX[name]) or value in _PREFIX[name]))
                or (name.endswith(("_PRICE_ID", "_PLAN_ID", "_KEY_ID")) and not _ID.fullmatch(value))
            ):
                invalid.append(name)
        if provider == "paddle" and env.get("PADDLE_ENV", "live") not in ("live", "sandbox"):
            invalid.append("PADDLE_ENV")
        if invalid:
            logger.warning("Billing unavailable: %s", ", ".join(invalid))
            return cls(requested=True)
        return cls(
            requested=True,
            provider=provider,
            key=env[names[0]],
            secret=env[names[1]],
            price=env[names[2]],
            key_id=env.get("RAZORPAY_KEY_ID", "") if provider == "razorpay" else "",
            sandbox=provider == "paddle" and env.get("PADDLE_ENV") == "sandbox",
        )


def _seconds(value: Any) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 253402300800:
        return value
    if isinstance(value, str):
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None:
            return int(stamp.timestamp())
    raise ValueError("invalid timestamp")


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("invalid provider identifier")
    return value


def _verify(config: BillingConfig, headers: Mapping[str, str], body: bytes, now: int) -> None:
    provider = config.provider
    if provider == "razorpay":
        signed = body
        candidates = [headers.get("X-Razorpay-Signature", "")]
    else:
        stripe = provider == "stripe"
        signature = headers.get("Stripe-Signature" if stripe else "Paddle-Signature", "")
        fields = [item.strip().partition("=") for item in signature.split("," if stripe else ";")]
        stamps = [v for k, _, v in fields if k == ("t" if stripe else "ts")]
        if len(stamps) != 1 or not re.fullmatch("[0-9]{1,12}", stamps[0]) or abs(now - int(stamps[0])) > 300:
            raise ForbiddenError("invalid or expired webhook")
        signed = stamps[0].encode() + (b"." if stripe else b":") + body
        candidates = [v for k, _, v in fields if k == ("v1" if stripe else "h1")]
    digest = hmac.digest(config.secret.encode(), signed, "sha256").hex()
    if not any(sig.isascii() and hmac.compare_digest(digest, sig) for sig in candidates):
        raise ForbiddenError("invalid or expired webhook")


@dataclass(frozen=True)
class _Change:
    event_id: str
    occurred: int
    reference: str
    subscription: str
    customer: str | None
    price: str | None
    status: str
    end: int | None
    cancel: bool


def _change(provider: str, event: dict[str, Any], headers: Mapping[str, str], body: bytes) -> _Change | None:
    if provider == "stripe":
        if event["type"] not in {
            "customer.subscription.created",
            "customer.subscription.updated",
            "customer.subscription.deleted",
            "customer.subscription.paused",
            "customer.subscription.resumed",
        }:
            return None
        data = event["data"]["object"]
        event_id, occurred = event["id"], event["created"]
        item = (data.get("items", {}).get("data") or [{}])[0]
        price = item.get("price", {}).get("id")
        end = data.get("current_period_end") or item.get("current_period_end")
        customer, meta = data.get("customer"), data.get("metadata")
        status = "canceled" if event["type"].endswith(".deleted") else data["status"]
        cancel = data.get("cancel_at_period_end") is True
    elif provider == "paddle":
        if not event["event_type"].startswith("subscription."):
            return None
        data = event["data"]
        event_id, occurred = event["event_id"], event["occurred_at"]
        price = (data.get("items") or [{}])[0].get("price", {}).get("id")
        end = (data.get("current_billing_period") or {}).get("ends_at")
        customer, meta = data.get("customer_id"), data.get("custom_data")
        status = data["status"]
        cancel = (data.get("scheduled_change") or {}).get("action") == "cancel"
    else:
        if not event["event"].startswith("subscription."):
            return None
        data = event["payload"]["subscription"]["entity"]
        event_id = headers.get("X-Razorpay-Event-Id") or hashlib.sha256(body).hexdigest()
        occurred, price, end = event["created_at"], data["plan_id"], data.get("current_end")
        customer, meta = data.get("customer_id"), data.get("notes")
        status, cancel = data["status"], data.get("change_scheduled_at") == "cycle_end"
    if not isinstance(status, str) or not re.fullmatch("[a-z_]{1,32}", status):
        raise ValueError("invalid status")
    return _Change(
        _identifier(event_id),
        _seconds(occurred),
        (meta or {}).get("tradegate_ref", ""),
        _identifier(data["id"]),
        _identifier(customer) if customer else None,
        _identifier(price) if price else None,
        status,
        _seconds(end) if end else None,
        cancel,
    )


class Billing:
    def __init__(
        self,
        engine: Engine,
        config: BillingConfig,
        origin: str,
        *,
        clock: Callable[[], float] = time.time,
        transport: Any = None,
    ) -> None:
        self.engine = engine
        self.config = config
        self.origin = origin
        self.clock = clock
        self.transport = transport

    def _active(self, row: Any) -> bool:
        return bool(
            row
            and row.status in _ACTIVE
            and row.price_id == self.config.price
            and row.current_period_end
            and row.current_period_end > int(self.clock())
        )

    def pro(self, conn: Connection, users: list[str]) -> bool:
        if not self.config.provider:
            return False
        sub = db.subscriptions.c
        rows = conn.execute(
            select(sub.status, sub.price_id, sub.current_period_end).where(
                sub.user_id.in_(users), sub.provider == self.config.provider
            )
        )
        return any(self._active(row) for row in rows)

    def limits(self, pro: bool) -> dict[str, int]:
        return (PRO if pro else FREE) if self.config.requested else UNMETERED

    def summary(self, conn: Connection | None = None, user_id: str | None = None) -> dict[str, Any]:
        row = None
        if conn is not None and user_id and self.config.provider:
            sub = db.subscriptions.c
            row = conn.execute(
                select(
                    sub.status, sub.price_id, sub.current_period_end, sub.cancel_at_period_end, sub.subscription_id
                ).where(sub.user_id == user_id, sub.provider == self.config.provider)
            ).first()
        pro = self._active(row)
        return {
            "enabled": bool(self.config.provider),
            "provider": self.config.provider or None,
            "plan": "pro" if pro else "free",
            "status": row.status if row else "none",
            "current_period_end": row.current_period_end if row else None,
            "limits": self.limits(pro),
            "cancel_at_period_end": bool(row and row.cancel_at_period_end),
            "can_manage": bool(row and row.subscription_id and row.status not in _TERMINAL),
        }

    def _post(self, path: str, data: dict[str, Any], *, key: str = "") -> dict[str, Any]:
        config = self.config
        host = {
            "stripe": "api.stripe.com/v1",
            "razorpay": "api.razorpay.com/v1",
            "paddle": "sandbox-api.paddle.com" if config.sandbox else "api.paddle.com",
        }[config.provider]
        headers = {}
        auth = None
        if config.provider == "razorpay":
            auth = (config.key_id, config.key)
        else:
            headers["Authorization"] = f"Bearer {config.key}"
        if key and config.provider == "stripe":
            headers["Idempotency-Key"] = key
        try:
            with http_lib.Client(timeout=10, transport=self.transport, follow_redirects=False) as client:
                kwargs = {"data" if config.provider == "stripe" else "json": data}
                response = client.post(f"https://{host}{path}", headers=headers, auth=auth, **kwargs)
                response.raise_for_status()
                result = response.json()
                if config.provider == "paddle":
                    result = result["data"]
                if not isinstance(result, dict):
                    raise ValueError
                return result
        except (http_lib.HTTPError, KeyError, TypeError, ValueError) as exc:
            raise ProviderError("Billing provider unavailable. Check your account before retrying.") from exc

    def _checkout(self, ref: str) -> dict[str, Any]:
        meta = {"tradegate_ref": ref}
        if self.config.provider == "stripe":
            return self._post(
                "/checkout/sessions",
                {
                    "mode": "subscription",
                    "expires_at": int(self.clock()) + 3600,
                    "line_items[0][price]": self.config.price,
                    "line_items[0][quantity]": 1,
                    "subscription_data[metadata][tradegate_ref]": ref,
                    "success_url": f"{self.origin}/#workspace",
                    "cancel_url": f"{self.origin}/pricing",
                },
                key=ref,
            )
        if self.config.provider == "razorpay":
            return self._post(
                "/subscriptions",
                {
                    "plan_id": self.config.price,
                    "total_count": 120,
                    "quantity": 1,
                    "notes": meta,
                    "expire_by": int(self.clock()) + 3600,
                },
            )
        return self._post(
            "/transactions",
            {
                "items": [{"price_id": self.config.price, "quantity": 1}],
                "custom_data": meta,
                "collection_mode": "automatic",
            },
        )

    @staticmethod
    def _url(url: Any, *keys: str) -> dict[str, str]:
        try:
            for key in keys:
                url = url[key]
            if not isinstance(url, str) or not url.startswith("https://"):
                raise ValueError
            parts = urlsplit(url)
            if not parts.hostname or parts.username or parts.password:
                raise ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise ProviderError("Billing provider returned no secure link.") from exc
        return {"url": url}

    def action(self, user_id: str, action: str) -> dict[str, Any]:
        provider = self.config.provider
        if not provider:
            raise NotFoundError("Billing is not enabled.")
        with self.engine.begin() as conn:
            conn.execute(select(db.users.c.id).where(db.users.c.id == user_id).with_for_update()).one()
            sub = db.subscriptions.c
            mine = (sub.user_id == user_id, sub.provider == provider)
            row = conn.execute(select(db.subscriptions).where(*mine).with_for_update()).first()
            if action == "checkout":
                if row and row.subscription_id and row.status not in _TERMINAL:
                    raise ConflictError("Manage your existing subscription instead.")
                now = int(self.clock())
                if row and row.status == "pending" and row.price_id == self.config.price:
                    if row.checkout_url and now - row.checkout_at < 3600:
                        return self._url(row.checkout_url)
                    if now - row.checkout_at < 60:
                        raise ConflictError("Checkout already started. Wait a minute before trying again.")
                ref = uuid.uuid4().hex
                values = {
                    "checkout_ref": ref,
                    "checkout_url": None,
                    "price_id": self.config.price,
                    "status": "pending",
                    "checkout_at": now,
                    "customer_id": None,
                    "subscription_id": None,
                    "event_at": 0,
                    "current_period_end": None,
                    "cancel_at_period_end": False,
                }
                if row:
                    conn.execute(update(db.subscriptions).where(*mine).values(**values))
                else:
                    conn.execute(insert(db.subscriptions).values(user_id=user_id, provider=provider, **values))
            elif not row or not row.subscription_id or row.status in _TERMINAL:
                raise ConflictError("No current subscription to manage.")
        if action == "checkout":
            result = self._checkout(ref)
            if provider == "paddle":
                link = self._url(result, "checkout", "url")
            else:
                link = self._url(result, "short_url" if provider == "razorpay" else "url")
            with self.engine.begin() as conn:
                conn.execute(
                    update(db.subscriptions)
                    .where(sub.checkout_ref == ref, sub.status == "pending")
                    .values(checkout_url=link["url"])
                )
            return link
        if action == "portal":
            if provider == "razorpay":
                raise ConflictError("Use Cancel at period end in Account. Razorpay has no billing portal.")
            if not row.customer_id:
                raise ConflictError("Customer details are not yet available.")
            if provider == "stripe":
                result = self._post(
                    "/billing_portal/sessions",
                    {
                        "customer": row.customer_id,
                        "return_url": f"{self.origin}/#workspace",
                    },
                )
                return self._url(result, "url")
            result = self._post(
                f"/customers/{row.customer_id}/portal-sessions", {"subscription_ids": [row.subscription_id]}
            )
            return self._url(result, "urls", "general", "overview")
        if action != "cancel":
            raise NotFoundError("Unknown billing action.")
        if not row.cancel_at_period_end:
            path = f"/subscriptions/{row.subscription_id}"
            if provider == "stripe":
                self._post(path, {"cancel_at_period_end": "true"})
            elif provider == "razorpay":
                self._post(path + "/cancel", {"cancel_at_cycle_end": 1})
            else:
                self._post(path + "/cancel", {"effective_from": "next_billing_period"})
            with self.engine.begin() as conn:
                conn.execute(
                    update(db.subscriptions)
                    .where(*mine, sub.subscription_id == row.subscription_id)
                    .values(cancel_at_period_end=True)
                )
        return {"cancel_at_period_end": True}

    def webhook(self, provider: str, headers: Mapping[str, str], body: bytes) -> dict[str, bool]:
        if not self.config.provider or provider != self.config.provider:
            raise NotFoundError("Billing provider unavailable.")
        now = int(self.clock())
        _verify(self.config, headers, body, now)
        try:
            change = _change(provider, json.loads(body), headers, body)
            if change and (change.occurred > now + 300 or not isinstance(change.reference, str)):
                raise ValueError
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError, OverflowError) as exc:
            raise SaasError("Invalid webhook data.") from exc
        if change is None:
            return {"ignored": True}
        with self.engine.begin() as conn:
            maker = pg_insert if conn.dialect.name == "postgresql" else sqlite_insert
            receipt = maker(db.billing_events).values(provider=provider, event_id=change.event_id, received_at=now)
            if not conn.execute(receipt.on_conflict_do_nothing().returning(db.billing_events.c.event_id)).first():
                return {"duplicate": True}
            sub = db.subscriptions.c
            match = sub.subscription_id == change.subscription
            if change.reference:
                match = match | ((sub.checkout_ref == change.reference) & sub.subscription_id.is_(None))
            row = conn.execute(
                select(db.subscriptions).where(sub.provider == provider, match).with_for_update()
            ).first()
            if not row or row.status in _TERMINAL or change.occurred < row.event_at:
                return {"ignored": True}
            if row.customer_id and change.customer and row.customer_id != change.customer:
                return {"ignored": True}
            if not row.subscription_id and change.price != self.config.price:
                return {"ignored": True}
            status = change.status
            if status in _ACTIVE and (change.price != self.config.price or not change.end):
                status = "inactive"
            if change.occurred == row.event_at and status in _ACTIVE and row.status in ("past_due", "paused", "unpaid"):
                return {"ignored": True}
            conn.execute(
                update(db.subscriptions)
                .where(sub.checkout_ref == row.checkout_ref)
                .values(
                    checkout_url=None,
                    subscription_id=change.subscription,
                    customer_id=change.customer or row.customer_id,
                    current_period_end=change.end,
                    status=status,
                    event_at=change.occurred,
                    cancel_at_period_end=change.cancel or (provider == "razorpay" and row.cancel_at_period_end),
                )
            )
        return {"ok": True}
