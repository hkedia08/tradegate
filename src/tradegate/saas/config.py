"""Environment configuration for the optional signed-in TradeGate workspace (disabled by default)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

PRODUCT = "tradegate"
REQUIRED_VARS = (
    "SAAS_OIDC_ISSUER",
    "SAAS_OIDC_CLIENT_ID",
    "SAAS_OIDC_CLIENT_SECRET",
    "SAAS_PUBLIC_ORIGIN",
    "SAAS_DATABASE_URL",
)
_IDENTITY_PINS = {
    "SAAS_EXPECTED_OIDC_ISSUER": "SAAS_OIDC_ISSUER",
    "SAAS_EXPECTED_OIDC_CLIENT_ID": "SAAS_OIDC_CLIENT_ID",
}
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


class WorkspaceConfigError(ValueError):
    """A pinned workspace must not start as a guest deployment."""


@dataclass(frozen=True, slots=True)
class SaasConfig:
    issuer: str
    client_id: str
    client_secret: str = ""
    public_origin: str = ""
    database_url: str = ""
    product: str = PRODUCT
    session_idle_seconds: int = 12 * 3600
    session_absolute_seconds: int = 7 * 24 * 3600
    login_request_seconds: int = 600

    @property
    def redirect_uri(self) -> str:
        return f"{self.public_origin}/auth/callback"

    def __repr__(self) -> str:  # never render the client secret or database credentials
        return f"SaasConfig(issuer={self.issuer!r}, public_origin={self.public_origin!r})"


def is_loopback_host(host: str | None) -> bool:
    """True for loopback literals, ``localhost`` and RFC 6761 ``*.localhost`` names (e.g. ``tradegate.localhost``)."""
    name = (host or "").lower().rstrip(".")
    return name in _LOOPBACK_HOSTS or name.endswith(".localhost")


def normalize_origin(raw: str) -> str:
    """Return a canonical ``scheme://host[:port]`` origin or raise ``ValueError``."""
    parts = urlsplit(raw.strip())
    if parts.scheme not in {"https", "http"} or not parts.hostname:
        raise ValueError("SAAS_PUBLIC_ORIGIN must be an absolute https origin")
    if parts.scheme == "http" and not is_loopback_host(parts.hostname):
        raise ValueError("SAAS_PUBLIC_ORIGIN must use https outside loopback development")
    if parts.username or parts.password or parts.query or parts.fragment or parts.path not in {"", "/"}:
        raise ValueError("SAAS_PUBLIC_ORIGIN must be a bare origin without path, query or credentials")
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    default_port = 443 if parts.scheme == "https" else 80
    port = f":{parts.port}" if parts.port and parts.port != default_port else ""
    return f"{parts.scheme}://{host}{port}"


def _validate_issuer(raw: str) -> str:
    parts = urlsplit(raw.strip())
    if not parts.hostname or parts.query or parts.fragment or parts.username or parts.password:
        raise ValueError("SAAS_OIDC_ISSUER must be an absolute issuer URL")
    if parts.scheme != "https" and not (parts.scheme == "http" and is_loopback_host(parts.hostname)):
        raise ValueError("SAAS_OIDC_ISSUER must use https outside loopback development")
    return raw.strip()


def validate_database_url(raw: str) -> str:
    url = raw.strip()
    scheme = url.split(":", 1)[0].lower()
    if scheme.startswith(("postgres", "postgresql")):
        return url
    if scheme.startswith("sqlite"):
        path = url.split(":///", 1)[1] if ":///" in url else ""
        if not path or path.startswith(":memory:") or "mode=memory" in url:
            raise ValueError("SAAS_DATABASE_URL must be a durable database (in-memory SQLite is not allowed)")
        return url
    raise ValueError("SAAS_DATABASE_URL must be a postgresql:// or sqlite:/// URL")


def load_saas_config(env: Mapping[str, str] | None = None) -> tuple[SaasConfig | None, list[str]]:
    """Return ``(config, problems)``. ``config`` is ``None`` unless sign-in is enabled AND fully valid.

    Problems only ever name variables, never their values, so they are safe to log.
    """
    source = os.environ if env is None else env
    pinned = any(key in source for key in _IDENTITY_PINS)
    if source.get("SAAS_ENABLED", "").strip() != "1":
        if pinned:
            return None, ["SAAS_ENABLED must be 1 when OIDC identity is pinned"]
        return None, []
    values = {name: source.get(name, "").strip() for name in REQUIRED_VARS}
    problems = [f"missing {name}" for name, value in values.items() if not value]
    if pinned:
        for expected, actual in _IDENTITY_PINS.items():
            pin = source.get(expected, "")
            if not pin.strip():
                problems.append(f"missing {expected}")
            # Check the original and effective values: trimming must not hide identity drift.
            elif pin != source.get(actual) or pin != values[actual]:
                problems.append(f"{actual} must match {expected} exactly")
    if problems:
        return None, problems
    issuer = origin = database_url = ""
    try:
        issuer = _validate_issuer(values["SAAS_OIDC_ISSUER"])
    except ValueError as exc:
        problems.append("invalid SAAS_OIDC_ISSUER" if pinned else str(exc))
    try:
        origin = normalize_origin(values["SAAS_PUBLIC_ORIGIN"])
    except ValueError as exc:
        problems.append("invalid SAAS_PUBLIC_ORIGIN" if pinned else str(exc))
    try:
        database_url = validate_database_url(values["SAAS_DATABASE_URL"])
    except ValueError as exc:
        problems.append(str(exc))
    if problems:
        return None, problems
    return (
        SaasConfig(
            issuer=issuer,
            client_id=values["SAAS_OIDC_CLIENT_ID"],
            client_secret=values["SAAS_OIDC_CLIENT_SECRET"],
            public_origin=origin,
            database_url=database_url,
        ),
        [],
    )


def pinned_workspace_config(source: Mapping[str, str]) -> SaasConfig | None:
    """Validate the full account configuration before opening a pinned workspace database."""
    if not any(key in source for key in _IDENTITY_PINS):
        return None
    config, problems = load_saas_config(source)
    if config is None:
        raise WorkspaceConfigError("Workspace identity check failed: " + "; ".join(problems))
    return config
