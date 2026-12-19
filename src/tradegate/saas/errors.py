"""Dependency-free error and principal types shared by the workspace HTTP layer and store."""

from __future__ import annotations

from dataclasses import dataclass


class SaasError(Exception):
    status = 400
    code = "invalid_request"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class AuthRequiredError(SaasError):
    status = 401
    code = "auth_required"


class ForbiddenError(SaasError):
    status = 403
    code = "forbidden"


class NotFoundError(SaasError):
    status = 404
    code = "not_found"


class ConflictError(SaasError):
    status = 409
    code = "conflict"


class OIDCError(Exception):
    """Sign-in failed. Messages are generic and never include tokens or provider responses."""


@dataclass(frozen=True, slots=True)
class Principal:
    user_id: str
    session_hash: str
    csrf_token: str
