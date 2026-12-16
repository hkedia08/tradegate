"""Best-effort HTTPS webhook alerting for kill-switch latches and blocked orders.

Supports Slack, Discord, Telegram Bot API, and generic JSON webhooks using only
Python's standard library. Alert delivery failures are logged and never weaken
fail-closed risk enforcement.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from tradegate.core.models import HumanReview

log = logging.getLogger(__name__)

_BLOCKED_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1", "169.254.169.254"})  # noqa: S104


def validate_webhook_url(url: str, *, allow_insecure: bool = False) -> str:
    """Validate that a webhook URL uses HTTPS and does not target loopback/metadata hosts."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError(f"Invalid webhook URL: {url!r}")
    if not allow_insecure:
        if parsed.scheme != "https":
            raise ValueError(f"Webhook URL must use https:// (got {parsed.scheme!r})")
        if host in _BLOCKED_HOSTS or host.endswith(".local"):
            raise ValueError(f"Webhook URL refuses loopback/metadata host {host!r}")
    elif parsed.scheme not in ("http", "https"):
        raise ValueError(f"Webhook URL must use http:// or https:// (got {parsed.scheme!r})")
    return cleaned


def _format_payload(url: str, *, event: str, title: str, details: dict[str, Any]) -> dict[str, Any]:
    host = (urlparse(url).hostname or "").lower()
    summary_lines = [f"[TradeGate] {title}"]
    for key, val in details.items():
        if val is not None and val != "":
            summary_lines.append(f"- {key}: {val}")
    text = "\n".join(summary_lines)

    if "discord.com" in host or "discordapp.com" in host:
        return {"content": text}
    if "hooks.slack.com" in host:
        return {"text": text}
    if "api.telegram.org" in host:
        chat_id = os.environ.get("TRADEGATE_TELEGRAM_CHAT_ID", "").strip()
        payload: dict[str, Any] = {"text": text}
        if chat_id:
            payload["chat_id"] = chat_id
        return payload
    return {
        "source": "tradegate",
        "event": event,
        "title": title,
        "timestamp": datetime.now(UTC).isoformat(),
        "details": details,
        "text": text,
    }


def format_hitl_payload(
    url: str,
    *,
    client_order_id: str,
    symbol: str,
    side: str,
    quantity: Any,
    notional: str | None = None,
    soft_limit: str | None = None,
    review: HumanReview | None = None,
    approval_token: str,
    audit_hash: str | None = None,
    broker_profile: str | None = None,
) -> dict[str, Any]:
    """Format a platform-native Slack, Discord, Telegram, or JSON HITL approval request payload."""
    host = (urlparse(url).hostname or "").lower()
    short_hash = (audit_hash or "")[:16]
    profile_line = f" ({broker_profile})" if broker_profile else ""
    agent_line = ""
    if review is None:
        if notional is None or soft_limit is None:
            raise ValueError("HITL requires evaluated review metadata or both legacy notional and soft limit")
        comparison = f"{notional} > soft cap {soft_limit}"
        details = {"notional": notional, "soft_notional_limit": soft_limit}
    else:
        comparison = f"{review.currency} {review.notional} {review.comparator} {review.policy_field} {review.threshold}"
        agent_line = f"\n- agent_id: `{review.agent_id}`" if review.agent_id is not None else ""
        details = {
            "notional": str(review.notional),
            "currency": review.currency,
            "threshold": str(review.threshold),
            "policy_field": review.policy_field,
            "comparator": review.comparator,
            "agent_id": review.agent_id,
        }
        if review.policy_field == "soft_notional_limit":
            details["soft_notional_limit"] = str(review.threshold)
    summary = (
        f"[TradeGate HITL] Approval required{profile_line}: {side} {quantity} {symbol} "
        f"(notional {comparison}){agent_line}\n"
        f"- client_order_id: {client_order_id}\n"
        f"- approval_token: {approval_token}\n"
        f"- audit_hash: {short_hash or 'pending'}"
    )

    if "hooks.slack.com" in host:
        return {
            "text": summary,
            "blocks": [
                {
                    "type": "header",
                    "text": {"type": "plain_text", "text": "TradeGate — Human Approval Required"},
                },
                {
                    "type": "section",
                    "fields": [
                        {"type": "mrkdwn", "text": f"*Order:*\n`{side} {quantity} {symbol}`"},
                        {"type": "mrkdwn", "text": f"*Review trigger:*\n`{comparison}`"},
                        {"type": "mrkdwn", "text": f"*Approval Token:*\n`{approval_token}`"},
                        {"type": "mrkdwn", "text": f"*Audit Hash:*\n`{short_hash or 'pending'}`"},
                    ],
                },
                {
                    "type": "context",
                    "elements": [
                        {
                            "type": "mrkdwn",
                            "text": f"Order `{client_order_id}` requires human review{profile_line}. "
                            f"Approve token `{approval_token}` to release.{agent_line}",
                        }
                    ],
                },
            ],
        }

    if "discord.com" in host or "discordapp.com" in host:
        return {
            "content": summary,
            "embeds": [
                {
                    "title": f"TradeGate HITL Approval Required{profile_line}",
                    "description": f"Order `{client_order_id}` requires review: `{comparison}`.{agent_line}",
                    "color": 16750848,
                    "fields": [
                        {"name": "Order", "value": f"`{side} {quantity} {symbol}`", "inline": True},
                        {"name": "Review trigger", "value": f"`{comparison}`", "inline": True},
                        {"name": "Approval Token", "value": f"`{approval_token}`", "inline": False},
                        {"name": "Audit Hash", "value": f"`{short_hash or 'pending'}`", "inline": True},
                    ],
                }
            ],
        }

    if "api.telegram.org" in host:
        chat_id = os.environ.get("TRADEGATE_TELEGRAM_CHAT_ID", "").strip()
        tg_text = (
            f"*TradeGate HITL Approval Required*{profile_line}\n"
            f"Order: `{side} {quantity} {symbol}`\n"
            f"Review trigger: `{comparison}`{agent_line}\n"
            f"Order ID: `{client_order_id}`\n"
            f"Token: `{approval_token}`\n"
            f"Audit: `{short_hash or 'pending'}`"
        )
        payload: dict[str, Any] = {"text": tg_text, "parse_mode": "Markdown"}
        if chat_id:
            payload["chat_id"] = chat_id
        return payload

    return {
        "source": "tradegate",
        "event": "hitl_approval_required",
        "title": f"Human Approval Required: {side} {quantity} {symbol}",
        "timestamp": datetime.now(UTC).isoformat(),
        "approval_token": approval_token,
        "details": {
            "client_order_id": client_order_id,
            "symbol": symbol,
            "side": side,
            "quantity": quantity,
            **details,
            "broker_profile": broker_profile,
            "audit_hash": short_hash,
        },
        "text": summary,
    }


@dataclass(frozen=True)
class AlertDelivery:
    """Outcome of a single webhook alert dispatch attempt."""

    sent: bool
    status_code: int | None = None
    error: str | None = None


class WebhookAlertNotifier:
    """Zero-dependency HTTPS webhook notifier for critical firewall events."""

    def __init__(
        self,
        webhook_url: str,
        *,
        timeout: float = 3.0,
        notify_on_blocked: bool = True,
        allow_insecure: bool = False,
        opener: Any | None = None,
    ) -> None:
        self.webhook_url = validate_webhook_url(webhook_url, allow_insecure=allow_insecure)
        self.timeout = float(timeout)
        self.notify_on_blocked = notify_on_blocked
        self._opener = opener

    @classmethod
    def from_env(cls) -> WebhookAlertNotifier | None:
        """Build a notifier from ``TRADEGATE_WEBHOOK_URL`` if configured."""
        url = os.environ.get("TRADEGATE_WEBHOOK_URL", "").strip()
        if not url:
            return None
        return cls(url)

    def _post_payload(self, *, event: str, payload: dict[str, Any]) -> AlertDelivery:
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(  # noqa: S310 - scheme validated in validate_webhook_url
            self.webhook_url,
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": "TradeGate-Firewall/0.2"},
            method="POST",
        )
        try:
            open_fn = self._opener if self._opener is not None else urllib.request.urlopen
            with open_fn(req, timeout=self.timeout) as resp:
                status = getattr(resp, "status", 200)
                return AlertDelivery(sent=200 <= int(status) < 300, status_code=int(status))
        except urllib.error.HTTPError as exc:
            log.warning("TradeGate webhook HTTP error %s for %s", exc.code, event)
            return AlertDelivery(sent=False, status_code=int(exc.code), error=f"HTTP {exc.code}")
        except Exception as exc:
            log.warning("TradeGate webhook failed for %s: %s", event, exc)
            return AlertDelivery(sent=False, error=f"{type(exc).__name__}: {exc}")

    def send(self, *, event: str, title: str, details: dict[str, Any]) -> AlertDelivery:
        """Send a JSON webhook payload; catches transport errors so risk execution never breaks."""
        payload = _format_payload(self.webhook_url, event=event, title=title, details=details)
        return self._post_payload(event=event, payload=payload)

    def notify_kill_switch(self, *, reason: str, actor: str, audit_hash: str | None = None) -> AlertDelivery:
        return self.send(
            event="kill_switch_latched",
            title="KILL SWITCH LATCHED — All Trading Halted",
            details={"reason": reason, "actor": actor, "audit_hash": (audit_hash or "")[:16]},
        )

    def notify_blocked_order(
        self,
        *,
        client_order_id: str,
        symbol: str,
        side: str,
        quantity: Any,
        reasons: list[str],
        audit_hash: str | None = None,
    ) -> AlertDelivery | None:
        if not self.notify_on_blocked:
            return None
        return self.send(
            event="order_blocked",
            title=f"Order Blocked: {side} {quantity} {symbol}",
            details={
                "client_order_id": client_order_id,
                "reasons": "; ".join(reasons),
                "audit_hash": (audit_hash or "")[:16],
            },
        )

    def notify_hitl_approval(
        self,
        *,
        client_order_id: str,
        symbol: str,
        side: str,
        quantity: Any,
        notional: str | None = None,
        soft_limit: str | None = None,
        review: HumanReview | None = None,
        approval_token: str,
        audit_hash: str | None = None,
        broker_profile: str | None = None,
    ) -> AlertDelivery:
        """Dispatch a Slack/Discord/Telegram/JSON human-in-the-loop approval request."""
        payload = format_hitl_payload(
            self.webhook_url,
            client_order_id=client_order_id,
            symbol=symbol,
            side=side,
            quantity=quantity,
            notional=notional,
            soft_limit=soft_limit,
            review=review,
            approval_token=approval_token,
            audit_hash=audit_hash,
            broker_profile=broker_profile,
        )
        return self._post_payload(event="hitl_approval_required", payload=payload)
