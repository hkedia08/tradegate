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

    def send(self, *, event: str, title: str, details: dict[str, Any]) -> AlertDelivery:
        """Send a JSON webhook payload; catches transport errors so risk execution never breaks."""
        body = json.dumps(_format_payload(self.webhook_url, event=event, title=title, details=details)).encode("utf-8")
        req = urllib.request.Request(  # noqa: S310 - scheme validated in validate_webhook_url
            self.webhook_url,
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": "TradeGate-Firewall/0.1"},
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
