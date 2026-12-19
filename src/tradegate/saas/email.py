"""Optional transactional email. Only fixed templates, never proposal details or arbitrary user content."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import smtplib
import ssl
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate
from typing import Any
from urllib.parse import urlsplit

from .errors import SaasError
from .oidc import http_lib

logger = logging.getLogger(__name__)
_ACS_PATH = "/emails:send?api-version=2023-03-31"


def address(value: Any) -> str:
    if (
        not isinstance(value, str)
        or len(value) > 254
        or not re.fullmatch(r"[a-zA-Z0-9_+.'%-]{1,64}@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", value)
        or ".." in value
        or value.startswith(".")
        or ".@" in value
    ):
        raise SaasError("Enter one valid email address.")
    return value


@dataclass(frozen=True, repr=False)
class EmailConfig:
    provider: str
    sender: str
    key: str = ""
    host: str = ""
    username: str = ""
    port: int = 587
    tls: bool = True

    @classmethod
    def load(cls, env: Mapping[str, str]) -> EmailConfig | None:
        provider = env.get("EMAIL_PROVIDER", "").strip()
        if not provider:
            return None
        field = "EMAIL_FROM"
        try:
            sender = address(env.get(field))
            if provider == "acs":
                field = "ACS_EMAIL_CONNECTION_STRING"
                parts = dict(part.split("=", 1) for part in env.get(field, "").strip(";").split(";"))
                url = urlsplit(parts["endpoint"])
                if (
                    url.scheme != "https"
                    or not url.hostname
                    or url.hostname != url.netloc
                    or not url.hostname.endswith((".communication.azure.com", ".communication.azure.us"))
                    or url.path not in ("", "/")
                    or url.query
                    or url.fragment
                    or not base64.b64decode(parts["accesskey"], validate=True)
                ):
                    raise ValueError
                return cls(provider, sender, parts["accesskey"], url.hostname)
            if provider == "resend":
                field = "RESEND_API_KEY"
                key = env.get(field, "")
                if not key or not key.isascii() or not key.isprintable() or " " in key:
                    raise ValueError
                return cls(provider, sender, key)
            if provider == "smtp":
                field = "SMTP_HOST"
                host = env.get(field, "")
                if not re.fullmatch(r"[A-Za-z0-9.-]+", host):
                    raise ValueError
                field = "SMTP_PORT"
                port = int(env.get(field, "587"))
                if not 1 <= port <= 65535:
                    raise ValueError
                field = "SMTP_TLS"
                tls = env.get(field, "1")
                if tls not in {"0", "1"} or (tls == "0" and host not in {"localhost", "127.0.0.1"}):
                    raise ValueError
                for field in ("SMTP_USERNAME", "SMTP_PASSWORD"):
                    if not env.get(field, "").strip():
                        raise ValueError
                return cls(provider, sender, env["SMTP_PASSWORD"], host, env["SMTP_USERNAME"], port, tls == "1")
            field = "EMAIL_PROVIDER"
        except (ValueError, KeyError, SaasError):
            pass
        logger.warning("Email disabled: %s", field)
        return None


class Mailer:
    def __init__(self, config: EmailConfig, *, transport: Any = None, clock: Callable[[], float] = time.time) -> None:
        self.config = config
        self.transport = transport
        self.clock = clock
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="tradegate-mail")
        self._slots = threading.BoundedSemaphore(128)

    def close(self) -> None:
        self._pool.shutdown(wait=True)

    def enqueue(self, recipient: str, subject: str, text: str) -> bool:
        if not self._slots.acquire(blocking=False):
            logger.warning("Email queue full")
            return False
        try:
            task = self._pool.submit(self.send, recipient, subject, text)
        except RuntimeError:
            self._slots.release()
            logger.warning("Email queue unavailable")
            return False
        task.add_done_callback(lambda _: self._slots.release())
        return True

    def send(self, recipient: str, subject: str, text: str) -> bool:
        try:
            address(recipient)
            if self.config.provider == "smtp":
                self._smtp(recipient, subject, text)
            else:
                self._http(recipient, subject, text)
        except (http_lib.HTTPError, OSError, ValueError, SaasError, smtplib.SMTPException) as exc:
            logger.warning("Transactional email failed (%s)", type(exc).__name__)
            return False
        return True

    def _smtp(self, recipient: str, subject: str, text: str) -> None:
        cfg = self.config
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = cfg.sender, recipient, subject
        msg.set_content(text)
        implicit = cfg.tls and cfg.port == 465
        client = (
            smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=10, context=ssl.create_default_context())
            if implicit
            else smtplib.SMTP(cfg.host, cfg.port, timeout=10)
        )
        with client as smtp:
            if cfg.tls and not implicit:
                smtp.starttls(context=ssl.create_default_context())
            smtp.login(cfg.username, cfg.key)
            smtp.send_message(msg)

    def _http(self, recipient: str, subject: str, text: str) -> None:
        cfg = self.config
        with http_lib.Client(timeout=10, transport=self.transport, follow_redirects=False) as client:
            if cfg.provider == "resend":
                response = client.post(
                    "https://api.resend.com/emails",
                    headers={"Authorization": f"Bearer {cfg.key}"},
                    json={"from": cfg.sender, "to": [recipient], "subject": subject, "text": text},
                )
            else:
                body = json.dumps(
                    {
                        "senderAddress": cfg.sender,
                        "recipients": {"to": [{"address": recipient}]},
                        "content": {"subject": subject, "plainText": text},
                    },
                    separators=(",", ":"),
                ).encode()
                date = formatdate(self.clock(), usegmt=True)
                digest = base64.b64encode(hashlib.sha256(body).digest()).decode()
                canonical = f"POST\n{_ACS_PATH}\n{date};{cfg.host};{digest}".encode()
                mac = hmac.digest(base64.b64decode(cfg.key), canonical, "sha256")
                headers = {
                    "Content-Type": "application/json",
                    "host": cfg.host,
                    "x-ms-date": date,
                    "x-ms-content-sha256": digest,
                    "Authorization": "HMAC-SHA256 SignedHeaders=x-ms-date;host;x-ms-content-sha256&Signature="
                    + base64.b64encode(mac).decode(),
                }
                response = client.post(f"https://{cfg.host}{_ACS_PATH}", headers=headers, content=body)
            response.raise_for_status()
