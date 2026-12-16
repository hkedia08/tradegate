"""Opt-in server goal drafting; the model cannot authorize a policy or order."""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import socket
import threading
import time
from concurrent.futures import Future
from contextlib import suppress
from decimal import Decimal
from http import HTTPStatus
from urllib.parse import urlsplit

_CAP = re.compile(
    r"(?:cap each holding at|limit (?:each|every) (?:holding|position) to|no (?:position|holding) (?:above|over))"
    r" ([0-9]{1,3}(?:\.[0-9]{1,2})?) *(?:%|percent)",
    re.I | re.ASCII,
)
_CASH = re.compile(
    r"(?:keep|retain|reserve|maintain) (?:at least )?(₹|\$|INR|USD) *([0-9,]+(?:\.[0-9]{1,2})?) (?:in )?cash",
    re.I | re.ASCII,
)
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}
_MAX_RESPONSE = 8192
_TIMEOUT = 15


class DraftError(Exception):
    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status


def ground_goal(goal: object, currency: object) -> tuple[Decimal, Decimal]:
    invalid = DraftError(
        HTTPStatus.BAD_REQUEST, "Use one explicit holding cap and cash minimum in the snapshot currency."
    )
    if (
        not isinstance(goal, str)
        or len(goal.encode("utf-16-le", errors="surrogatepass")) > 320
        or currency not in ("USD", "INR")
    ):
        raise invalid
    clauses = re.split(r",(?![0-9])|;| and ", " ".join(goal.split()).removesuffix("."), flags=re.I | re.ASCII)
    if len(clauses) != 2:
        raise invalid
    cap = next((match for clause in clauses if (match := _CAP.fullmatch(clause.strip()))), None)
    cash = next((match for clause in clauses if (match := _CASH.fullmatch(clause.strip()))), None)
    if not cap or not cash or (cash[1].upper() in ("₹", "INR")) != (currency == "INR"):
        raise invalid
    grouping = r"[0-9]{1,2}(?:,[0-9]{2})*,[0-9]{3}" if currency == "INR" else r"[0-9]{1,3}(?:,[0-9]{3})+"
    if not re.fullmatch(rf"(?:[0-9]+|{grouping})", cash[2].split(".")[0]):
        raise invalid
    pct, amount = Decimal(cap[1]), Decimal(cash[2].replace(",", ""))
    if not 0 < pct <= 100 or amount >= Decimal("1e13"):
        raise invalid
    return pct, amount


class GoalDrafter:
    def __init__(self) -> None:
        base, key, model = (os.environ.get(f"TRADEGATE_AI_{name}", "") for name in ("BASE_URL", "API_KEY", "MODEL"))
        self.enabled = False
        self._lock = threading.Lock()
        self._clients: dict[str, tuple[float, int]] = {}
        self._slots = threading.BoundedSemaphore(4)
        if not (0 < len(base) <= 2048 and 0 < len(key) <= 4096 and 0 < len(model) <= 256):
            return
        try:
            target = urlsplit(base)
            host = target.hostname
            port = target.port or (443 if target.scheme == "https" else 80)
            if not host or target.username is not None or target.query or target.fragment or "\\" in base:
                return
            if any(not c.isascii() or c.isspace() or ord(c) < 32 for c in base + key):
                return
            if target.scheme != "https" and not (target.scheme == "http" and host in _LOOPBACK):
                return
            try:
                address = ipaddress.ip_address(host)
            except ValueError:
                address = None
            if address is not None and not (address.is_global or host in _LOOPBACK):
                return
        except ValueError:
            return
        self._host, self._port, self._tls = host, port, target.scheme == "https"
        self._path = target.path.rstrip("/") + "/chat/completions"
        self._key, self._model = key, model
        self.enabled = True

    def _limit(self, ip: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._clients = {key: value for key, value in self._clients.items() if value[0] > now}
            expiry, used = self._clients.get(ip, (now + 60, 0))
            if used >= 6 or (ip not in self._clients and len(self._clients) >= 1024):
                raise DraftError(HTTPStatus.TOO_MANY_REQUESTS, "Too many drafts. Try later or use local rules.")
            self._clients[ip] = (expiry, used + 1)

    def _request(self, goal: str, currency: str, deadline: float) -> bytes:
        addresses = socket.getaddrinfo(self._host, self._port, type=socket.SOCK_STREAM)
        ips = {ipaddress.ip_address(record[4][0]) for record in addresses}
        if not ips or any(not (ip.is_loopback if self._host in _LOOPBACK else ip.is_global) for ip in ips):
            raise OSError("configured model host resolved outside its allowed address scope")
        connection: http.client.HTTPConnection
        connection = (
            http.client.HTTPSConnection(self._host, self._port)
            if self._tls
            else http.client.HTTPConnection(self._host, self._port)
        )
        address = str(next(iter(ips)))
        # Pin the validated IP while retaining the configured TLS hostname; never follow redirects.
        watchdog: threading.Timer | None = None

        def connect(_address: object, timeout: object, source: tuple[str, int] | None) -> socket.socket:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            return socket.create_connection((address, self._port), remaining, source)

        connection._create_connection = connect
        data = json.dumps(
            {
                "model": self._model,
                "messages": [
                    {
                        "role": "system",
                        "content": "Return JSON array [holding cap percent, minimum cash, ISO currency].",
                    },
                    {"role": "user", "content": f"Snapshot currency: {currency}. Goal: {goal}"},
                ],
                "max_tokens": 80,
                "stream": False,
            }
        ).encode("utf-8")
        try:
            connection.connect()
            sock = connection.sock
            if sock is None:
                raise OSError("model socket was not connected")

            def terminate() -> None:
                with suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)

            watchdog = threading.Timer(max(0, deadline - time.monotonic()), terminate)
            watchdog.daemon = True
            watchdog.start()
            connection.request(
                "POST",
                self._path,
                body=data,
                headers={
                    "Authorization": f"Bearer {self._key}",
                    "Content-Type": "application/json",
                },
            )
            response = connection.getresponse()
            with response:
                if response.status != 200:
                    raise ValueError("model returned a non-success status")
                return response.read(_MAX_RESPONSE + 1)
        finally:
            if watchdog is not None:
                watchdog.cancel()
            connection.close()

    def _timed_request(self, goal: str, currency: str) -> bytes:
        if not self._slots.acquire(blocking=False):
            raise DraftError(HTTPStatus.TOO_MANY_REQUESTS, "Drafting is busy. Try again or use local rules.")
        outcome: Future[bytes] = Future()
        deadline = time.monotonic() + _TIMEOUT

        def work() -> None:
            try:
                outcome.set_result(self._request(goal, currency, deadline))
            except Exception as exc:
                outcome.set_exception(exc)
            finally:
                self._slots.release()

        try:
            threading.Thread(target=work, daemon=True).start()
        except RuntimeError as exc:
            self._slots.release()
            raise OSError("could not start draft request") from exc
        return outcome.result(timeout=max(0, deadline - time.monotonic()))

    def draft(self, ip: str, payload: dict[str, object]) -> dict[str, str]:
        if not self.enabled:
            raise DraftError(HTTPStatus.SERVICE_UNAVAILABLE, "Server AI drafting is not configured.")
        self._limit(ip)
        if set(payload) != {"goal", "currency"}:
            raise DraftError(HTTPStatus.BAD_REQUEST, "Send only a goal and snapshot currency.")
        goal, currency = payload["goal"], payload["currency"]
        if not isinstance(goal, str) or not isinstance(currency, str):
            raise DraftError(HTTPStatus.BAD_REQUEST, "Expected goal and currency text.")
        cap, cash = ground_goal(goal, currency)
        try:
            raw = self._timed_request(goal, currency)
            if len(raw) > _MAX_RESPONSE:
                raise ValueError("model response exceeded limit")
            content = json.loads(raw)["choices"][0]["message"]["content"]
            if not isinstance(content, str) or len(content) > 160:
                raise ValueError("invalid model content")
            values = json.loads(content, parse_float=Decimal, parse_int=Decimal)
            if (
                not isinstance(values, list)
                or len(values) != 3
                or values[2] != currency
                or not all(isinstance(value, Decimal) for value in values[:2])
                or values[:2] != [cap, cash]
            ):
                raise ValueError("model response does not match the grounded goal")
        except TimeoutError:
            raise DraftError(HTTPStatus.GATEWAY_TIMEOUT, "Server AI timed out. Use local rules or retry.") from None
        except (
            ValueError,
            KeyError,
            TypeError,
            IndexError,
            OSError,
            http.client.HTTPException,
            RecursionError,
            ArithmeticError,
        ):
            raise DraftError(HTTPStatus.BAD_GATEWAY, "Server AI did not return a verified draft.") from None
        return {"maxPositionWeightPct": str(cap), "minCashReserve": str(cash), "currency": currency}
