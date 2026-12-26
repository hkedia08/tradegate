"""Server-side persistence and authorization for signed-in TradeGate team workspaces.

Every read and write is scoped by verified issuer+subject (via ``tg_users``), product, and an
active workspace membership. Authorization is enforced here, never in the browser.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Connection, Engine, and_, delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from . import db
from .billing import Billing, BillingConfig
from .email import Mailer, address
from .errors import AuthRequiredError, ConflictError, ForbiddenError, NotFoundError, Principal, SaasError
from .evaluation import (
    MAX_NOTIONAL,
    MAX_PRICE,
    MAX_QUANTITY,
    ProfilePolicy,
    WorkspacePolicy,
    evaluate,
    fmt,
    parse_decimal,
    parse_sides,
    parse_symbol,
    parse_symbols,
)

ROLES = ("owner", "reviewer", "member", "viewer")
INVITABLE_ROLES = ("reviewer", "member", "viewer")
REVIEW_ROLES = frozenset({"owner", "reviewer"})
SUBMIT_ROLES = frozenset({"owner", "reviewer", "member"})
FEEDBACK_CATEGORIES = ("idea", "problem", "praise", "other")
METRIC_ACTIONS = frozenset(
    {"workspace_created", "invite_accepted", "proposal_submitted", "proposal_reviewed", "profile_saved"}
)
CURRENCIES = ("USD", "EUR", "GBP", "INR", "JPY", "CAD", "AUD", "SGD", "CHF", "HKD")
GENESIS_HASH = "0" * 64
INVITE_TTL_SECONDS = 7 * 24 * 3600
MAX_ACTIVE_INVITES = 25
LIST_LIMIT = 100
_IDEM_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_ID_RE = re.compile(r"^[0-9a-f]{32}$")


@dataclass(frozen=True, slots=True)
class _Member:
    membership_id: str
    workspace_id: str
    role: str


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _new_id() -> str:
    return uuid.uuid4().hex


def _dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _check_id(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise NotFoundError(f"{what} not found")
    return value


def _clean_text(value: Any, *, field: str, max_len: int, required: bool = True) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise SaasError(f"{field} must be text")
    cleaned = " ".join(value.split()) if max_len <= 120 else value.strip()
    if any(ord(ch) < 32 and ch not in "\n\t" for ch in cleaned):
        raise SaasError(f"{field} contains control characters")
    if required and not cleaned:
        raise SaasError(f"{field} is required")
    if len(cleaned) > max_len:
        raise SaasError(f"{field} must be at most {max_len} characters")
    return cleaned


def _audit_digest(prev_hash: str, record: dict[str, Any]) -> str:
    return hashlib.sha256((prev_hash + _dumps(record)).encode("utf-8")).hexdigest()


class SaasStore:
    """Transactional domain service. ``clock`` returns epoch seconds and is injectable for tests."""

    def __init__(
        self,
        engine: Engine,
        *,
        product: str,
        clock: Callable[[], float] = time.time,
        billing: Billing | None = None,
        mailer: Mailer | None = None,
        origin: str = "",
    ) -> None:
        self.engine = engine
        self.product = product
        self._clock = clock
        self.billing = billing or Billing(engine, BillingConfig(), origin, clock=clock)
        self.mailer = mailer
        self.origin = origin

    def now(self) -> int:
        return int(self._clock())

    def _today(self) -> str:
        return datetime.fromtimestamp(self.now(), tz=UTC).date().isoformat()

    def _upsert(self, conn: Connection, table: Any, values: dict[str, Any], keys: list[str], **update_set: Any) -> None:
        maker = pg_insert if conn.dialect.name == "postgresql" else sqlite_insert
        stmt = maker(table).values(**values)
        stmt = (
            stmt.on_conflict_do_update(index_elements=keys, set_=update_set)
            if update_set
            else stmt.on_conflict_do_nothing(index_elements=keys)
        )
        conn.execute(stmt)

    # ------------------------------------------------------------------ login transactions
    def create_auth_request(self, *, state: str, browser_token: str, nonce: str, verifier: str, ttl: int) -> None:
        now = self.now()
        with self.engine.begin() as conn:
            conn.execute(delete(db.auth_requests).where(db.auth_requests.c.expires_at < now))
            conn.execute(
                insert(db.auth_requests).values(
                    state_hash=_sha256(state),
                    browser_hash=_sha256(browser_token),
                    nonce=nonce,
                    code_verifier=verifier,
                    created_at=now,
                    expires_at=now + ttl,
                )
            )

    def consume_auth_request(self, *, state: str, browser_token: str) -> tuple[str, str] | None:
        """Delete and return ``(nonce, verifier)`` for a one-use state bound to this browser.

        Only the flow matching both the state and this browser's binding cookie is invalidated, and the
        delete's row count guarantees that exactly one concurrent caller can succeed.
        """
        now = self.now()
        cond = and_(
            db.auth_requests.c.state_hash == _sha256(state),
            db.auth_requests.c.browser_hash == _sha256(browser_token),
        )
        with self.engine.begin() as conn:
            row = conn.execute(select(db.auth_requests).where(cond)).first()
            if row is None:
                return None
            if not conn.execute(delete(db.auth_requests).where(cond)).rowcount:
                return None  # another request consumed this flow first
        if row.expires_at < now:
            return None
        return row.nonce, row.code_verifier

    # ------------------------------------------------------------------ users and sessions
    def upsert_user(self, *, issuer: str, subject: str) -> str:
        now = self.now()
        cond = and_(db.users.c.product == self.product, db.users.c.issuer == issuer, db.users.c.subject == subject)
        for _ in range(2):
            try:
                with self.engine.begin() as conn:
                    user_id = conn.execute(select(db.users.c.id).where(cond)).scalar()
                    if user_id is not None:
                        conn.execute(update(db.users).where(db.users.c.id == user_id).values(last_login_at=now))
                        return str(user_id)
                    user_id = _new_id()
                    conn.execute(
                        insert(db.users).values(
                            id=user_id,
                            product=self.product,
                            issuer=issuer,
                            subject=subject,
                            created_at=now,
                            last_login_at=now,
                        )
                    )
                    conn.execute(
                        insert(db.preferences).values(
                            user_id=user_id, metrics_opt_in=False, onboarding_done=False, updated_at=now
                        )
                    )
                    return user_id
            except IntegrityError:
                continue  # concurrent first login for the same identity; re-read
        raise ConflictError("could not create account")

    def create_session(self, user_id: str, *, absolute_seconds: int) -> tuple[str, str]:
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        now = self.now()
        with self.engine.begin() as conn:
            conn.execute(
                insert(db.auth_sessions).values(
                    id_hash=_sha256(token),
                    user_id=user_id,
                    csrf_token=csrf,
                    created_at=now,
                    last_seen_at=now,
                    expires_at=now + absolute_seconds,
                )
            )
        return token, csrf

    def resolve_session(self, token: str | None, *, idle_seconds: int) -> Principal | None:
        if not token or len(token) > 128:
            return None
        id_hash = _sha256(token)
        now = self.now()
        with self.engine.begin() as conn:
            row = conn.execute(
                select(db.auth_sessions, db.users.c.product)
                .join(db.users, db.users.c.id == db.auth_sessions.c.user_id)
                .where(db.auth_sessions.c.id_hash == id_hash)
            ).first()
            if row is None or row.product != self.product:
                return None
            if row.expires_at <= now or now - row.last_seen_at >= idle_seconds:
                conn.execute(delete(db.auth_sessions).where(db.auth_sessions.c.id_hash == id_hash))
                return None
            if now - row.last_seen_at >= 60:
                conn.execute(
                    update(db.auth_sessions).where(db.auth_sessions.c.id_hash == id_hash).values(last_seen_at=now)
                )
        return Principal(user_id=row.user_id, session_hash=id_hash, csrf_token=row.csrf_token)

    def revoke_session(self, principal: Principal) -> None:
        with self.engine.begin() as conn:
            conn.execute(delete(db.auth_sessions).where(db.auth_sessions.c.id_hash == principal.session_hash))

    def revoke_all_sessions(self, principal: Principal) -> int:
        with self.engine.begin() as conn:
            result = conn.execute(delete(db.auth_sessions).where(db.auth_sessions.c.user_id == principal.user_id))
        return int(result.rowcount or 0)

    # ------------------------------------------------------------------ account and preferences
    def _names(self, conn: Connection, user_ids: Iterable[str | None]) -> dict[str, str | None]:
        ids = {uid for uid in user_ids if uid}
        if not ids:
            return {}
        rows = conn.execute(select(db.users.c.id, db.users.c.display_name).where(db.users.c.id.in_(ids)))
        return {r.id: (r.display_name or f"Member {r.id[:6]}") for r in rows}

    def account(self, principal: Principal) -> dict[str, Any]:
        with self.engine.connect() as conn:
            user = conn.execute(select(db.users).where(db.users.c.id == principal.user_id)).first()
            return self._account(conn, user)

    def _account(self, conn: Connection, user: Any) -> dict[str, Any]:
        if user is None:
            raise AuthRequiredError("sign in required")
        prefs = conn.execute(select(db.preferences).where(db.preferences.c.user_id == user.id)).first()
        billing = self.billing.summary(conn, user.id)
        unread = self._unread_count(conn, user.id)
        return {
            "display_name": user.display_name,
            "fallback_name": f"Member {user.id[:6]}",
            "member_since": user.created_at,
            "billing": billing,
            "email_enabled": self.mailer is not None,
            "preferences": {
                "notification_email": prefs.notification_email if prefs else None,
                "email_alerts_enabled": bool(prefs and prefs.email_alerts_enabled),
                "metrics_opt_in": bool(prefs.metrics_opt_in) if prefs else False,
                "onboarding_done": bool(prefs.onboarding_done) if prefs else False,
                "default_workspace_id": prefs.default_workspace_id if prefs else None,
            },
            "unread_notifications": int(unread or 0),
        }

    def update_preferences(self, principal: Principal, payload: dict[str, Any]) -> dict[str, Any]:
        allowed = {
            "display_name",
            "metrics_opt_in",
            "onboarding_done",
            "default_workspace_id",
            "notification_email",
            "email_alerts_enabled",
        }
        unknown = set(payload) - allowed
        if unknown:
            raise SaasError(f"unknown preference: {sorted(unknown)[0]}")
        prefs: dict[str, Any] = {}
        if "notification_email" in payload:
            value = payload["notification_email"]
            prefs["notification_email"] = None if value in ("", None) else address(value)
        for key in ("metrics_opt_in", "onboarding_done", "email_alerts_enabled"):
            if key in payload:
                if not isinstance(payload[key], bool):
                    raise SaasError(f"{key} must be true or false")
                prefs[key] = payload[key]
        with self.engine.begin() as conn:
            # Lock the consent row first (before any other row) so an in-flight record_activity holding a
            # shared lock on it commits before we read/clear, and none can start until we commit.
            current = conn.execute(
                select(db.preferences).where(db.preferences.c.user_id == principal.user_id).with_for_update()
            ).one()
            if prefs.get("email_alerts_enabled", current.email_alerts_enabled) and not prefs.get(
                "notification_email", current.notification_email
            ):
                raise SaasError("Save a notification email to enable review alerts.")
            if "display_name" in payload:
                name = _clean_text(payload["display_name"], field="display_name", max_len=60, required=False)
                conn.execute(
                    update(db.users).where(db.users.c.id == principal.user_id).values(display_name=name or None)
                )
            if "default_workspace_id" in payload:
                ws_id = payload["default_workspace_id"]
                if ws_id is not None:
                    self._member(conn, principal, _check_id(ws_id, "workspace"))
                prefs["default_workspace_id"] = ws_id
            if prefs:
                prefs["updated_at"] = self.now()
                conn.execute(
                    update(db.preferences).where(db.preferences.c.user_id == principal.user_id).values(**prefs)
                )
            if prefs.get("metrics_opt_in") is False:
                # Opting out removes this account's linked active days; unlinked per-day action totals remain.
                conn.execute(
                    delete(db.activity_days).where(
                        db.activity_days.c.user_id == principal.user_id,
                        db.activity_days.c.product == self.product,
                    )
                )
        return self.account(principal)

    def record_activity(self, conn: Connection, user_id: str, action: str) -> None:
        """Opt-in retention signal: an account-linked (user, day) row plus an unlinked per-day action count."""
        if action not in METRIC_ACTIONS:
            return
        # Shared lock on the consent row: concurrent activity proceeds together, but serializes with an opt-out.
        # Callers reach this last, after any workspace/profile/invite locks; update_preferences takes no such locks.
        opted = conn.execute(
            select(db.preferences.c.metrics_opt_in)
            .where(db.preferences.c.user_id == user_id)
            .with_for_update(read=True)
        ).scalar()
        if not opted:
            return
        day = self._today()
        self._upsert(
            conn,
            db.activity_days,
            {"user_id": user_id, "product": self.product, "day": day},
            ["user_id", "product", "day"],
        )
        self._upsert(
            conn,
            db.action_counts,
            {"product": self.product, "day": day, "action": action, "count": 1},
            ["product", "day", "action"],
            count=db.action_counts.c.count + 1,
        )

    def submit_feedback(self, principal: Principal, payload: dict[str, Any]) -> dict[str, Any]:
        category = payload.get("category", "other")
        if category not in FEEDBACK_CATEGORIES:
            raise SaasError("category must be one of: " + ", ".join(FEEDBACK_CATEGORIES))
        message = _clean_text(payload.get("message"), field="message", max_len=2000)
        with self.engine.begin() as conn:
            conn.execute(
                insert(db.feedback).values(
                    id=_new_id(),
                    product=self.product,
                    user_id=principal.user_id,
                    category=category,
                    message=message,
                    created_at=self.now(),
                )
            )
        return {"ok": True}

    # ------------------------------------------------------------------ membership helpers
    def _member(self, conn: Connection, principal: Principal, workspace_id: str, *, lock: bool = False) -> _Member:
        ws_query = select(db.workspaces.c.id).where(
            db.workspaces.c.id == workspace_id, db.workspaces.c.product == self.product
        )
        if lock:
            ws_query = ws_query.with_for_update()
        if conn.execute(ws_query).first() is None:
            raise NotFoundError("workspace not found")
        row = conn.execute(
            select(db.memberships.c.id, db.memberships.c.role).where(
                db.memberships.c.workspace_id == workspace_id,
                db.memberships.c.user_id == principal.user_id,
                db.memberships.c.status == "active",
            )
        ).first()
        if row is None:
            raise NotFoundError("workspace not found")
        return _Member(membership_id=row.id, workspace_id=workspace_id, role=row.role)

    def _require(self, member: _Member, allowed: Iterable[str], action: str) -> None:
        if member.role not in allowed:
            raise ForbiddenError(f"your role ({member.role}) cannot {action}")

    def _audit(
        self, conn: Connection, workspace_id: str, actor_id: str | None, action: str, details: dict[str, Any]
    ) -> None:
        last = conn.execute(
            select(db.audit_events.c.seq, db.audit_events.c.hash)
            .where(db.audit_events.c.workspace_id == workspace_id)
            .order_by(db.audit_events.c.seq.desc())
            .limit(1)
        ).first()
        seq = (last.seq + 1) if last else 1
        prev = last.hash if last else GENESIS_HASH
        created = self.now()
        record = {
            "workspace_id": workspace_id,
            "seq": seq,
            "actor_id": actor_id,
            "action": action,
            "details": details,
            "created_at": created,
        }
        conn.execute(
            insert(db.audit_events).values(
                workspace_id=workspace_id,
                seq=seq,
                actor_id=actor_id,
                action=action,
                details=_dumps(details),
                created_at=created,
                prev_hash=prev,
                hash=_audit_digest(prev, record),
            )
        )
        conn.execute(update(db.workspaces).where(db.workspaces.c.id == workspace_id).values(updated_at=created))

    def _verify_chain(self, conn: Connection, workspace_id: str) -> dict[str, Any]:
        prev = GENESIS_HASH
        count = 0
        rows = conn.execute(
            select(db.audit_events)
            .where(db.audit_events.c.workspace_id == workspace_id)
            .order_by(db.audit_events.c.seq)
        )
        for row in rows:
            count += 1
            record = {
                "workspace_id": workspace_id,
                "seq": row.seq,
                "actor_id": row.actor_id,
                "action": row.action,
                "details": json.loads(row.details),
                "created_at": row.created_at,
            }
            if row.seq != count or row.prev_hash != prev or _audit_digest(prev, record) != row.hash:
                return {"ok": False, "events": count, "broken_at": row.seq, "head": row.hash}
            prev = row.hash
        return {"ok": True, "events": count, "broken_at": None, "head": prev}

    def _notify(
        self, conn: Connection, workspace_id: str, user_ids: Iterable[str], kind: str, proposal_id: str
    ) -> None:
        now = self.now()
        for uid in set(user_ids):
            conn.execute(
                insert(db.notifications).values(
                    id=_new_id(),
                    workspace_id=workspace_id,
                    user_id=uid,
                    proposal_id=proposal_id,
                    kind=kind,
                    created_at=now,
                )
            )

    def _active_owner_count(self, conn: Connection, workspace_id: str) -> int:
        return int(
            conn.execute(
                select(func.count())
                .select_from(db.memberships)
                .where(
                    db.memberships.c.workspace_id == workspace_id,
                    db.memberships.c.role == "owner",
                    db.memberships.c.status == "active",
                )
            ).scalar()
            or 0
        )

    # ------------------------------------------------------------------ workspaces
    def list_workspaces(self, principal: Principal) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(db.workspaces, db.memberships.c.role)
                .join(db.memberships, db.memberships.c.workspace_id == db.workspaces.c.id)
                .where(
                    db.memberships.c.user_id == principal.user_id,
                    db.memberships.c.status == "active",
                    db.workspaces.c.product == self.product,
                )
                .order_by(db.workspaces.c.created_at)
            ).all()
            out = []
            for row in rows:
                pending = conn.execute(
                    select(func.count())
                    .select_from(db.proposals)
                    .where(db.proposals.c.workspace_id == row.id, db.proposals.c.status == "pending")
                ).scalar()
                out.append(
                    {
                        "id": row.id,
                        "name": row.name,
                        "role": row.role,
                        "currency": row.currency,
                        "pending_proposals": int(pending or 0),
                        "updated_at": row.updated_at,
                    }
                )
        return out

    def _check_ownership_limit(self, conn: Connection, user_id: str) -> None:
        # Lock a stable per-account row: two creates (or promotions in different workspaces) must not race.
        conn.execute(
            select(db.preferences.c.user_id).where(db.preferences.c.user_id == user_id).with_for_update()
        ).one()
        limit = self.billing.limits(self.billing.pro(conn, [user_id]))["workspaces"]
        owned = conn.execute(
            select(func.count())
            .select_from(db.memberships)
            .where(
                db.memberships.c.user_id == user_id,
                db.memberships.c.role == "owner",
                db.memberships.c.status == "active",
            )
        ).scalar_one()
        if owned >= limit:
            raise ConflictError(f"This account can own at most {limit} workspace(s).")

    def _premium_workspace(self, conn: Connection, workspace_id: str) -> bool:
        if not self.billing.config.requested:
            return True
        owners = conn.execute(
            select(db.memberships.c.user_id).where(
                db.memberships.c.workspace_id == workspace_id,
                db.memberships.c.role == "owner",
                db.memberships.c.status == "active",
            )
        ).scalars()
        return self.billing.pro(conn, list(owners))

    def create_workspace(self, principal: Principal, payload: dict[str, Any]) -> dict[str, Any]:
        name = _clean_text(payload.get("name"), field="name", max_len=80)
        currency = str(payload.get("currency") or "USD").upper()
        if currency not in CURRENCIES:
            raise SaasError("currency is not supported")
        now = self.now()
        ws_id = _new_id()
        with self.engine.begin() as conn:
            self._check_ownership_limit(conn, principal.user_id)
            conn.execute(
                insert(db.workspaces).values(
                    id=ws_id,
                    product=self.product,
                    name=name,
                    currency=currency,
                    blocked_symbols="[]",
                    max_order_notional=None,
                    created_at=now,
                    updated_at=now,
                )
            )
            conn.execute(
                insert(db.memberships).values(
                    id=_new_id(),
                    workspace_id=ws_id,
                    user_id=principal.user_id,
                    role="owner",
                    status="active",
                    created_at=now,
                    updated_at=now,
                )
            )
            self._audit(conn, ws_id, principal.user_id, "workspace_created", {"name": name, "currency": currency})
            prefs = conn.execute(
                select(db.preferences.c.default_workspace_id).where(db.preferences.c.user_id == principal.user_id)
            ).scalar()
            if prefs is None:
                conn.execute(
                    update(db.preferences)
                    .where(db.preferences.c.user_id == principal.user_id)
                    .values(default_workspace_id=ws_id, updated_at=now)
                )
            self.record_activity(conn, principal.user_id, "workspace_created")
        return self.workspace_detail(principal, ws_id)

    def _workspace_policy(self, row: Any) -> WorkspacePolicy:
        return WorkspacePolicy(
            currency=row.currency,
            blocked_symbols=tuple(json.loads(row.blocked_symbols)),
            max_order_notional=Decimal(row.max_order_notional) if row.max_order_notional else None,
        )

    @staticmethod
    def _profile_policy(row: Any) -> ProfilePolicy:
        allowed = json.loads(row.allowed_symbols) if row.allowed_symbols is not None else None
        return ProfilePolicy(
            name=row.name,
            allowed_sides=tuple(json.loads(row.allowed_sides)),
            allowed_symbols=None if allowed is None else tuple(allowed),
            blocked_symbols=tuple(json.loads(row.blocked_symbols)),
            max_order_notional=Decimal(row.max_order_notional) if row.max_order_notional else None,
            budget_notional=Decimal(row.budget_notional),
        )

    def _budget_used(self, conn: Connection, profile_id: str, epoch: int) -> Decimal:
        values = conn.execute(
            select(db.proposals.c.notional).where(
                db.proposals.c.profile_id == profile_id,
                db.proposals.c.status == "approved",
                db.proposals.c.budget_epoch == epoch,
            )
        ).scalars()
        return sum((Decimal(v) for v in values), Decimal(0))

    def _serialize_proposal(
        self, row: Any, names: dict[str, str | None], profiles: dict[str, str], me: _Member, user_id: str
    ) -> dict[str, Any]:
        mine = row.submitted_by == user_id
        pending = row.status == "pending"
        return {
            "id": row.id,
            "profile_id": row.profile_id,
            "profile_name": profiles.get(row.profile_id, "removed profile"),
            "symbol": row.symbol,
            "side": row.side,
            "quantity": row.quantity,
            "reference_price": row.reference_price,
            "notional": row.notional,
            "rationale": row.rationale,
            "status": row.status,
            "evaluation": json.loads(row.evaluation),
            "submitted_by_name": (names.get(row.submitted_by) or "Deleted account") if row.submitted_by else None,
            "is_mine": mine,
            "created_at": row.created_at,
            "decided_at": row.decided_at,
            "decided_by_name": (names.get(row.decided_by) or "Deleted account") if row.decided_by else None,
            "decision_note": row.decision_note,
            "can_review": pending and not mine and me.role in REVIEW_ROLES,
            "can_withdraw": pending and mine,
            "paper_only": True,
        }

    def workspace_detail(self, principal: Principal, workspace_id: str, *, full: bool = False) -> dict[str, Any]:
        workspace_id = _check_id(workspace_id, "workspace")
        with self.engine.connect() as conn:
            me = self._member(conn, principal, workspace_id)
            return self._detail(conn, principal, me, full=full)

    def _detail(self, conn: Connection, principal: Principal, me: _Member, *, full: bool) -> dict[str, Any]:
        ws_id = me.workspace_id
        ws = conn.execute(select(db.workspaces).where(db.workspaces.c.id == ws_id)).first()
        is_owner = me.role == "owner"
        member_rows = conn.execute(
            select(db.memberships).where(db.memberships.c.workspace_id == ws_id).order_by(db.memberships.c.created_at)
        ).all()
        if not is_owner:
            member_rows = [m for m in member_rows if m.status == "active"]
        bindings = conn.execute(
            select(db.agent_bindings.c.profile_id, db.agent_bindings.c.membership_id)
            .join(db.agent_profiles, db.agent_profiles.c.id == db.agent_bindings.c.profile_id)
            .where(db.agent_profiles.c.workspace_id == ws_id)
        ).all()
        profile_rows = conn.execute(
            select(db.agent_profiles)
            .where(db.agent_profiles.c.workspace_id == ws_id)
            .order_by(db.agent_profiles.c.name)
        ).all()
        limit = None if full else LIST_LIMIT
        proposal_q = (
            select(db.proposals)
            .where(db.proposals.c.workspace_id == ws_id)
            .order_by(db.proposals.c.created_at.desc(), db.proposals.c.id)
        )
        if not full:
            # A busy workspace must not lose its review queue behind newer completed records.
            recent = proposal_q.with_only_columns(db.proposals.c.id).limit(LIST_LIMIT)
            proposal_q = proposal_q.where((db.proposals.c.status == "pending") | db.proposals.c.id.in_(recent))
        proposal_rows = conn.execute(proposal_q).all()
        audit_q = (
            select(db.audit_events)
            .where(db.audit_events.c.workspace_id == ws_id)
            .order_by(db.audit_events.c.seq.desc())
        )
        audit_rows = conn.execute(audit_q.limit(limit) if limit else audit_q).all()
        names = self._names(
            conn,
            [m.user_id for m in member_rows]
            + [p.submitted_by for p in proposal_rows]
            + [p.decided_by for p in proposal_rows]
            + [a.actor_id for a in audit_rows],
        )
        names[principal.user_id] = names.get(principal.user_id) or f"Member {principal.user_id[:6]}"
        profiles_by_id = {p.id: p.name for p in profile_rows}
        profiles_out = []
        for p in profile_rows:
            used = self._budget_used(conn, p.id, p.budget_epoch)
            budget = Decimal(p.budget_notional)
            bound = sorted(b.membership_id for b in bindings if b.profile_id == p.id)
            profiles_out.append(
                {
                    "id": p.id,
                    "name": p.name,
                    "status": p.status,
                    "allowed_sides": json.loads(p.allowed_sides),
                    "allowed_symbols": json.loads(p.allowed_symbols) if p.allowed_symbols is not None else None,
                    "blocked_symbols": json.loads(p.blocked_symbols),
                    "max_order_notional": p.max_order_notional,
                    "budget_notional": p.budget_notional,
                    "budget_used": fmt(used),
                    "budget_remaining": fmt(max(budget - used, Decimal(0))),
                    "bound_membership_ids": bound,
                    "bound_to_me": me.membership_id in bound,
                }
            )
        members_out = [
            {
                "membership_id": m.id,
                "display_name": names.get(m.user_id) or "Deleted account",
                "role": m.role,
                "status": m.status,
                "is_me": m.user_id == principal.user_id,
                "joined_at": m.created_at,
            }
            for m in member_rows
        ]
        invites_out: list[dict[str, Any]] = []
        if is_owner:
            now = self.now()
            for inv in conn.execute(
                select(db.invites).where(db.invites.c.workspace_id == ws_id).order_by(db.invites.c.created_at.desc())
            ).all():
                if inv.revoked_at:
                    status = "revoked"
                elif inv.used_at:
                    status = "used"
                elif inv.expires_at <= now:
                    status = "expired"
                else:
                    status = "active"
                invites_out.append(
                    {
                        "id": inv.id,
                        "role": inv.role,
                        "status": status,
                        "created_at": inv.created_at,
                        "expires_at": inv.expires_at,
                    }
                )
        chain = self._verify_chain(conn, ws_id)
        premium = self._premium_workspace(conn, ws_id)
        return {
            "workspace": {
                "id": ws.id,
                "name": ws.name,
                "currency": ws.currency,
                "blocked_symbols": json.loads(ws.blocked_symbols),
                "max_order_notional": ws.max_order_notional,
                "created_at": ws.created_at,
            },
            "me": {
                "membership_id": me.membership_id,
                "role": me.role,
                "can_manage": is_owner,
                "can_review": me.role in REVIEW_ROLES,
                "can_submit": me.role in SUBMIT_ROLES,
                "can_email_invites": is_owner and premium and self.mailer is not None,
                "full_audit_export": premium,
            },
            "members": members_out,
            "profiles": profiles_out,
            "proposals": [
                self._serialize_proposal(p, names, profiles_by_id, me, principal.user_id) for p in proposal_rows
            ],
            "invites": invites_out,
            "audit": {
                "verified": chain,
                "events": [
                    {
                        "seq": a.seq,
                        "action": a.action,
                        "actor_name": (names.get(a.actor_id) or "Deleted account") if a.actor_id else "System",
                        "details": json.loads(a.details),
                        "created_at": a.created_at,
                        "hash": a.hash,
                        **(
                            {"actor_id": a.actor_id, "prev_hash": a.prev_hash, "workspace_id": ws_id}
                            if full and premium
                            else {}
                        ),
                    }
                    for a in audit_rows
                ],
            },
            "paper_only": True,
        }

    def update_workspace(self, principal: Principal, workspace_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        workspace_id = _check_id(workspace_id, "workspace")
        unknown = set(payload) - {"name", "blocked_symbols", "max_order_notional"}
        if unknown:
            raise SaasError(f"unknown field: {sorted(unknown)[0]}")
        values: dict[str, Any] = {}
        changes: dict[str, Any] = {}
        if "name" in payload:
            values["name"] = changes["name"] = _clean_text(payload["name"], field="name", max_len=80)
        try:
            if "blocked_symbols" in payload:
                blocked = parse_symbols(payload["blocked_symbols"], field="blocked_symbols")
                values["blocked_symbols"] = json.dumps(list(blocked))
                changes["blocked_symbols"] = list(blocked)
            if "max_order_notional" in payload:
                cap = parse_decimal(
                    payload["max_order_notional"],
                    field="max_order_notional",
                    places=2,
                    maximum=MAX_NOTIONAL,
                    allow_none=True,
                )
                values["max_order_notional"] = changes["max_order_notional"] = fmt(cap)
        except ValueError as exc:
            raise SaasError(str(exc)) from exc
        with self.engine.begin() as conn:
            me = self._member(conn, principal, workspace_id, lock=True)
            self._require(me, {"owner"}, "change workspace settings")
            if values:
                conn.execute(update(db.workspaces).where(db.workspaces.c.id == workspace_id).values(**values))
                self._audit(conn, workspace_id, principal.user_id, "workspace_settings_updated", changes)
            return self._detail(conn, principal, me, full=False)

    # ------------------------------------------------------------------ invites and roles
    def create_invite(self, principal: Principal, workspace_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        workspace_id = _check_id(workspace_id, "workspace")
        role = payload.get("role")
        if role not in INVITABLE_ROLES:
            raise SaasError("role must be one of: " + ", ".join(INVITABLE_ROLES))
        code = secrets.token_urlsafe(24)
        recipient = payload.get("invitee_email")
        if recipient not in ("", None):
            recipient = address(recipient)
        now = self.now()
        invite_id = _new_id()
        with self.engine.begin() as conn:
            me = self._member(conn, principal, workspace_id, lock=True)
            self._require(me, {"owner"}, "invite people")
            if recipient and not self._premium_workspace(conn, workspace_id):
                raise ForbiddenError("Email invitations require a Team Pro workspace.")
            active = conn.execute(
                select(func.count())
                .select_from(db.invites)
                .where(
                    db.invites.c.workspace_id == workspace_id,
                    db.invites.c.used_at.is_(None),
                    db.invites.c.revoked_at.is_(None),
                    db.invites.c.expires_at > now,
                )
            ).scalar()
            if int(active or 0) >= MAX_ACTIVE_INVITES:
                raise ConflictError("too many active invites; revoke unused ones first")
            conn.execute(
                insert(db.invites).values(
                    id=invite_id,
                    workspace_id=workspace_id,
                    token_hash=_sha256(code),
                    role=role,
                    created_by=principal.user_id,
                    created_at=now,
                    expires_at=now + INVITE_TTL_SECONDS,
                )
            )
            self._audit(conn, workspace_id, principal.user_id, "invite_created", {"invite_id": invite_id, "role": role})
        queued = False
        if recipient and self.mailer:
            queued = self.mailer.enqueue(
                recipient,
                "TradeGate workspace invitation",
                f"You were invited to a paper-only workspace as a {role}. This private link works once for 7 days:"
                f"\n\n{self.origin}/?invite={code}#workspace\n\nIf unexpected, ignore this invitation.",
            )
        return {
            "invite_id": invite_id,
            "code": code,
            "role": role,
            "expires_at": now + INVITE_TTL_SECONDS,
            "email_queued": queued,
        }

    def revoke_invite(self, principal: Principal, workspace_id: str, invite_id: str) -> dict[str, Any]:
        workspace_id = _check_id(workspace_id, "workspace")
        invite_id = _check_id(invite_id, "invite")
        with self.engine.begin() as conn:
            me = self._member(conn, principal, workspace_id, lock=True)
            self._require(me, {"owner"}, "revoke invites")
            result = conn.execute(
                update(db.invites)
                .where(
                    db.invites.c.id == invite_id,
                    db.invites.c.workspace_id == workspace_id,
                    db.invites.c.used_at.is_(None),
                    db.invites.c.revoked_at.is_(None),
                )
                .values(revoked_at=self.now())
            )
            if not result.rowcount:
                raise NotFoundError("active invite not found")
            self._audit(conn, workspace_id, principal.user_id, "invite_revoked", {"invite_id": invite_id})
            return self._detail(conn, principal, me, full=False)

    def accept_invite(self, principal: Principal, payload: dict[str, Any]) -> dict[str, Any]:
        code = payload.get("code")
        if not isinstance(code, str) or not 16 <= len(code.strip()) <= 64:
            raise NotFoundError("invite is invalid or expired")
        token_hash = _sha256(code.strip())
        with self.engine.begin() as conn:
            # Match revocation and deletion: lock the workspace first, then re-read the invite.
            workspace_id = conn.execute(
                select(db.workspaces.c.id)
                .join(db.invites, db.invites.c.workspace_id == db.workspaces.c.id)
                .where(db.invites.c.token_hash == token_hash, db.workspaces.c.product == self.product)
                .with_for_update(of=db.workspaces)
            ).scalar_one_or_none()
            if workspace_id is None:
                raise NotFoundError("invite is invalid or expired")
            inv = conn.execute(
                select(db.invites)
                .where(db.invites.c.token_hash == token_hash, db.invites.c.workspace_id == workspace_id)
                .with_for_update()
            ).first()
            now = self.now()
            if inv is None or inv.used_at or inv.revoked_at or inv.expires_at <= now:
                raise NotFoundError("invite is invalid or expired")
            existing = conn.execute(
                select(db.memberships).where(
                    db.memberships.c.workspace_id == inv.workspace_id, db.memberships.c.user_id == principal.user_id
                )
            ).first()
            if existing is not None and existing.status == "active":
                raise ConflictError("you are already a member of this workspace")
            members = conn.execute(
                select(func.count())
                .select_from(db.memberships)
                .where(db.memberships.c.workspace_id == inv.workspace_id, db.memberships.c.status == "active")
            ).scalar()
            if int(members or 0) >= self.billing.limits(self._premium_workspace(conn, inv.workspace_id))["members"]:
                raise ConflictError("workspace member limit reached")
            claimed = conn.execute(
                update(db.invites).where(db.invites.c.id == inv.id, db.invites.c.used_at.is_(None)).values(used_at=now)
            )
            if not claimed.rowcount:
                raise NotFoundError("invite is invalid or expired")
            if existing is None:
                membership_id = _new_id()
                conn.execute(
                    insert(db.memberships).values(
                        id=membership_id,
                        workspace_id=inv.workspace_id,
                        user_id=principal.user_id,
                        role=inv.role,
                        status="active",
                        created_at=now,
                        updated_at=now,
                    )
                )
            else:
                membership_id = existing.id
                conn.execute(
                    update(db.memberships)
                    .where(db.memberships.c.id == membership_id)
                    .values(role=inv.role, status="active", updated_at=now)
                )
            self._audit(
                conn,
                inv.workspace_id,
                principal.user_id,
                "member_joined",
                {"membership_id": membership_id, "role": inv.role, "invite_id": inv.id},
            )
            self.record_activity(conn, principal.user_id, "invite_accepted")
            me = _Member(membership_id=membership_id, workspace_id=inv.workspace_id, role=inv.role)
            return self._detail(conn, principal, me, full=False)

    def _target_member(self, conn: Connection, workspace_id: str, membership_id: str) -> Any:
        row = conn.execute(
            select(db.memberships).where(
                db.memberships.c.id == _check_id(membership_id, "member"),
                db.memberships.c.workspace_id == workspace_id,
            )
        ).first()
        if row is None:
            raise NotFoundError("member not found")
        return row

    def set_role(self, principal: Principal, workspace_id: str, membership_id: str, payload: dict[str, Any]) -> dict:
        workspace_id = _check_id(workspace_id, "workspace")
        role = payload.get("role")
        if role not in ROLES:
            raise SaasError("role must be one of: " + ", ".join(ROLES))
        with self.engine.begin() as conn:
            me = self._member(conn, principal, workspace_id, lock=True)
            self._require(me, {"owner"}, "change roles")
            target = self._target_member(conn, workspace_id, membership_id)
            if target.status != "active":
                raise ConflictError("member access is revoked; send a new invite instead")
            if target.role == role:
                return self._detail(conn, principal, me, full=False)
            if role == "owner":
                self._check_ownership_limit(conn, target.user_id)
            if target.role == "owner" and self._active_owner_count(conn, workspace_id) <= 1:
                raise ConflictError("a workspace must keep at least one owner")
            conn.execute(
                update(db.memberships).where(db.memberships.c.id == target.id).values(role=role, updated_at=self.now())
            )
            if role == "viewer":
                conn.execute(delete(db.agent_bindings).where(db.agent_bindings.c.membership_id == target.id))
                self._withdraw_pending(conn, workspace_id, target.user_id, principal.user_id, "submitter became viewer")
            if target.role in REVIEW_ROLES and role not in REVIEW_ROLES:
                conn.execute(
                    delete(db.notifications).where(
                        db.notifications.c.workspace_id == workspace_id,
                        db.notifications.c.user_id == target.user_id,
                        db.notifications.c.kind == "review_requested",
                    )
                )
            self._audit(
                conn,
                workspace_id,
                principal.user_id,
                "member_role_changed",
                {"membership_id": target.id, "from": target.role, "to": role},
            )
            if target.user_id == principal.user_id:
                me = _Member(me.membership_id, workspace_id, role)
            return self._detail(conn, principal, me, full=False)

    def _withdraw_pending(
        self,
        conn: Connection,
        workspace_id: str,
        user_id: str,
        actor_id: str | None,
        reason: str,
        *,
        profile_id: str | None = None,
    ) -> None:
        cond = and_(
            db.proposals.c.workspace_id == workspace_id,
            db.proposals.c.submitted_by == user_id,
            db.proposals.c.status == "pending",
        )
        if profile_id is not None:
            cond = and_(cond, db.proposals.c.profile_id == profile_id)
        pending = conn.execute(select(db.proposals.c.id).where(cond).order_by(db.proposals.c.id)).scalars().all()
        for pid in pending:
            conn.execute(
                update(db.proposals)
                .where(db.proposals.c.id == pid, db.proposals.c.status == "pending")
                .values(status="withdrawn", decided_at=self.now(), decision_note=reason)
            )
            conn.execute(delete(db.notifications).where(db.notifications.c.proposal_id == pid))
            self._audit(conn, workspace_id, actor_id, "proposal_withdrawn", {"proposal_id": pid, "reason": reason})

    def _deactivate(self, conn: Connection, workspace_id: str, target: Any, actor_id: str | None, action: str) -> None:
        conn.execute(
            update(db.memberships)
            .where(db.memberships.c.id == target.id)
            .values(status="revoked", updated_at=self.now())
        )
        conn.execute(delete(db.agent_bindings).where(db.agent_bindings.c.membership_id == target.id))
        conn.execute(
            delete(db.notifications).where(
                db.notifications.c.workspace_id == workspace_id, db.notifications.c.user_id == target.user_id
            )
        )
        self._withdraw_pending(conn, workspace_id, target.user_id, actor_id, "submitter no longer has access")
        self._clear_default(conn, target.user_id, workspace_id)
        self._audit(conn, workspace_id, actor_id, action, {"membership_id": target.id, "role": target.role})

    def revoke_member(self, principal: Principal, workspace_id: str, membership_id: str) -> dict[str, Any]:
        workspace_id = _check_id(workspace_id, "workspace")
        with self.engine.begin() as conn:
            me = self._member(conn, principal, workspace_id, lock=True)
            self._require(me, {"owner"}, "revoke access")
            target = self._target_member(conn, workspace_id, membership_id)
            if target.user_id == principal.user_id:
                raise ConflictError("use Leave workspace to remove yourself")
            if target.status != "active":
                raise ConflictError("member access is already revoked")
            if target.role == "owner" and self._active_owner_count(conn, workspace_id) <= 1:
                raise ConflictError("a workspace must keep at least one owner")
            self._deactivate(conn, workspace_id, target, principal.user_id, "member_revoked")
            return self._detail(conn, principal, me, full=False)

    def leave_workspace(self, principal: Principal, workspace_id: str) -> dict[str, Any]:
        workspace_id = _check_id(workspace_id, "workspace")
        with self.engine.begin() as conn:
            me = self._member(conn, principal, workspace_id, lock=True)
            if me.role == "owner" and self._active_owner_count(conn, workspace_id) <= 1:
                raise ConflictError("you are the only owner; promote another owner or delete the workspace")
            target = self._target_member(conn, workspace_id, me.membership_id)
            self._deactivate(conn, workspace_id, target, principal.user_id, "member_left")
        return {"ok": True}

    def _clear_default(self, conn: Connection, user_id: str | None, workspace_id: str) -> None:
        cond = db.preferences.c.default_workspace_id == workspace_id
        if user_id is not None:
            cond = and_(cond, db.preferences.c.user_id == user_id)
        conn.execute(update(db.preferences).where(cond).values(default_workspace_id=None))

    # ------------------------------------------------------------------ agent profiles and bindings
    def _parse_profile(self, payload: dict[str, Any], *, existing: Any | None) -> ProfilePolicy:
        known = {"name", "allowed_sides", "allowed_symbols", "blocked_symbols", "max_order_notional", "budget_notional"}
        unknown = set(payload) - known - {"status"}
        if unknown:
            raise SaasError(f"unknown field: {sorted(unknown)[0]}")
        base = self._profile_policy(existing) if existing is not None else None
        try:
            name = payload.get("name", base.name if base else "")
            name = name.strip() if isinstance(name, str) else ""
            sides = (
                parse_sides(payload["allowed_sides"])
                if "allowed_sides" in payload
                else (base.allowed_sides if base else ())
            )
            if "allowed_symbols" in payload:
                raw_allowed = payload["allowed_symbols"]
                allowed = (
                    None
                    if raw_allowed is None or raw_allowed == ""
                    else parse_symbols(raw_allowed, field="allowed_symbols")
                )
            else:
                allowed = base.allowed_symbols if base else None
            blocked = (
                parse_symbols(payload["blocked_symbols"], field="blocked_symbols")
                if "blocked_symbols" in payload
                else (base.blocked_symbols if base else ())
            )
            order_cap = (
                parse_decimal(
                    payload["max_order_notional"],
                    field="max_order_notional",
                    places=2,
                    maximum=MAX_NOTIONAL,
                    allow_none=True,
                )
                if "max_order_notional" in payload
                else (base.max_order_notional if base else None)
            )
            if "budget_notional" in payload:
                budget = parse_decimal(
                    payload["budget_notional"], field="budget_notional", places=2, maximum=MAX_NOTIONAL
                )
            elif base is not None:
                budget = base.budget_notional
            else:
                raise ValueError("budget_notional is required")
            if budget is None:
                raise SaasError("Budget is required.")
            return ProfilePolicy(
                name=name,
                allowed_sides=sides,
                allowed_symbols=allowed,
                blocked_symbols=blocked,
                max_order_notional=order_cap,
                budget_notional=budget,
            )
        except (ValueError, TypeError) as exc:
            msg = str(exc).splitlines()[0] if str(exc) else "invalid agent profile"
            raise SaasError(msg) from exc

    @staticmethod
    def _profile_values(policy: ProfilePolicy) -> dict[str, Any]:
        return {
            "name": policy.name,
            "allowed_sides": json.dumps(list(policy.allowed_sides)),
            "allowed_symbols": None if policy.allowed_symbols is None else json.dumps(list(policy.allowed_symbols)),
            "blocked_symbols": json.dumps(list(policy.blocked_symbols)),
            "max_order_notional": fmt(policy.max_order_notional),
            "budget_notional": fmt(policy.budget_notional),
        }

    def save_profile(
        self, principal: Principal, workspace_id: str, payload: dict[str, Any], profile_id: str | None = None
    ) -> dict[str, Any]:
        workspace_id = _check_id(workspace_id, "workspace")
        now = self.now()
        with self.engine.begin() as conn:
            me = self._member(conn, principal, workspace_id, lock=True)
            self._require(me, {"owner"}, "manage agent profiles")
            existing = None
            if profile_id is not None:
                existing = conn.execute(
                    select(db.agent_profiles).where(
                        db.agent_profiles.c.id == _check_id(profile_id, "agent profile"),
                        db.agent_profiles.c.workspace_id == workspace_id,
                    )
                ).first()
                if existing is None:
                    raise NotFoundError("agent profile not found")
            status = payload.get("status", existing.status if existing is not None else "active")
            if status not in ("active", "archived"):
                raise SaasError("status must be active or archived")
            policy = self._parse_profile(payload, existing=existing)
            values = self._profile_values(policy)
            clash = conn.execute(
                select(db.agent_profiles.c.id).where(
                    db.agent_profiles.c.workspace_id == workspace_id, db.agent_profiles.c.name == policy.name
                )
            ).scalar()
            if clash is not None and clash != profile_id:
                raise ConflictError("an agent profile with this name already exists")
            if existing is None:
                count = conn.execute(
                    select(func.count())
                    .select_from(db.agent_profiles)
                    .where(db.agent_profiles.c.workspace_id == workspace_id)
                ).scalar()
                limit = self.billing.limits(self._premium_workspace(conn, workspace_id))["profiles"]
                if int(count or 0) >= limit:
                    raise ConflictError(f"a workspace can have at most {limit} agent profiles")
                profile_id = _new_id()
                conn.execute(
                    insert(db.agent_profiles).values(
                        id=profile_id,
                        workspace_id=workspace_id,
                        budget_epoch=1,
                        status=status,
                        created_at=now,
                        updated_at=now,
                        **values,
                    )
                )
                action = "agent_profile_created"
            else:
                conn.execute(
                    update(db.agent_profiles)
                    .where(db.agent_profiles.c.id == existing.id)
                    .values(status=status, updated_at=now, **values)
                )
                action = "agent_profile_updated"
            details = {k: (json.loads(v) if k.endswith(("sides", "symbols")) and v else v) for k, v in values.items()}
            self._audit(
                conn, workspace_id, principal.user_id, action, {"profile_id": profile_id, "status": status, **details}
            )
            self.record_activity(conn, principal.user_id, "profile_saved")
            return self._detail(conn, principal, me, full=False)

    def reset_budget(self, principal: Principal, workspace_id: str, profile_id: str) -> dict[str, Any]:
        workspace_id = _check_id(workspace_id, "workspace")
        with self.engine.begin() as conn:
            me = self._member(conn, principal, workspace_id, lock=True)
            self._require(me, {"owner"}, "reset budgets")
            row = conn.execute(
                select(db.agent_profiles)
                .where(
                    db.agent_profiles.c.id == _check_id(profile_id, "agent profile"),
                    db.agent_profiles.c.workspace_id == workspace_id,
                )
                .with_for_update()
            ).first()
            if row is None:
                raise NotFoundError("agent profile not found")
            used = self._budget_used(conn, row.id, row.budget_epoch)
            conn.execute(
                update(db.agent_profiles)
                .where(db.agent_profiles.c.id == row.id)
                .values(budget_epoch=row.budget_epoch + 1, updated_at=self.now())
            )
            self._audit(
                conn,
                workspace_id,
                principal.user_id,
                "agent_budget_reset",
                {"profile_id": row.id, "previous_used": fmt(used), "epoch": row.budget_epoch + 1},
            )
            return self._detail(conn, principal, me, full=False)

    def set_binding(
        self, principal: Principal, workspace_id: str, profile_id: str, payload: dict[str, Any], *, bind: bool
    ) -> dict[str, Any]:
        workspace_id = _check_id(workspace_id, "workspace")
        profile_id = _check_id(profile_id, "agent profile")
        with self.engine.begin() as conn:
            me = self._member(conn, principal, workspace_id, lock=True)
            self._require(me, {"owner"}, "bind identities to agents")
            profile = conn.execute(
                select(db.agent_profiles.c.id).where(
                    db.agent_profiles.c.id == profile_id, db.agent_profiles.c.workspace_id == workspace_id
                )
            ).first()
            if profile is None:
                raise NotFoundError("agent profile not found")
            target = self._target_member(conn, workspace_id, str(payload.get("membership_id", "")))
            cond = and_(db.agent_bindings.c.profile_id == profile_id, db.agent_bindings.c.membership_id == target.id)
            exists = conn.execute(select(db.agent_bindings.c.profile_id).where(cond)).first() is not None
            if bind:
                if target.status != "active" or target.role not in SUBMIT_ROLES:
                    raise ConflictError("only active owners, reviewers or members can be bound to an agent")
                if exists:
                    return self._detail(conn, principal, me, full=False)
                conn.execute(
                    insert(db.agent_bindings).values(
                        profile_id=profile_id, membership_id=target.id, created_at=self.now()
                    )
                )
                action = "agent_bound"
            else:
                if not exists:
                    raise NotFoundError("binding not found")
                conn.execute(delete(db.agent_bindings).where(cond))
                action = "agent_unbound"
            self._audit(
                conn, workspace_id, principal.user_id, action, {"profile_id": profile_id, "membership_id": target.id}
            )
            if not bind:
                self._withdraw_pending(
                    conn,
                    workspace_id,
                    target.user_id,
                    principal.user_id,
                    "agent binding removed",
                    profile_id=profile_id,
                )
            return self._detail(conn, principal, me, full=False)

    # ------------------------------------------------------------------ proposals and reviews
    def submit_proposal(self, principal: Principal, workspace_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        workspace_id = _check_id(workspace_id, "workspace")
        known = {
            "profile_id",
            "symbol",
            "side",
            "quantity",
            "reference_price",
            "rationale",
            "idempotency_key",
            "paper_only",
        }
        unknown = set(payload) - known
        if unknown:
            raise SaasError(f"unknown field: {sorted(unknown)[0]}")
        if payload.get("paper_only") is not True:
            raise SaasError("confirm this is a paper-only proposal (paper_only must be true)")
        idem = payload.get("idempotency_key")
        if not isinstance(idem, str) or not _IDEM_RE.match(idem):
            raise SaasError("idempotency_key must be 8-64 letters, digits, '-' or '_'")
        try:
            symbol = parse_symbol(payload.get("symbol"))
            side = str(payload.get("side", "")).strip().upper()
            if side not in {"BUY", "SELL"}:
                raise ValueError("side must be BUY or SELL")
            quantity = parse_decimal(payload.get("quantity"), field="quantity", places=0, maximum=MAX_QUANTITY)
            price = parse_decimal(payload.get("reference_price"), field="reference_price", places=4, maximum=MAX_PRICE)
        except ValueError as exc:
            raise SaasError(str(exc)) from exc
        if quantity is None or price is None:
            raise SaasError("Quantity and price are required.")
        rationale = _clean_text(payload.get("rationale"), field="rationale", max_len=500, required=False)
        profile_id = _check_id(payload.get("profile_id"), "agent profile")
        fields = {
            "profile_id": profile_id,
            "symbol": symbol,
            "side": side,
            "quantity": fmt(quantity),
            "reference_price": fmt(price),
            "rationale": rationale,
        }
        with self.engine.begin() as conn:
            me = self._member(conn, principal, workspace_id, lock=True)
            prior = conn.execute(
                select(db.proposals).where(
                    db.proposals.c.workspace_id == workspace_id, db.proposals.c.idempotency_key == idem
                )
            ).first()
            if prior is not None:
                same = prior.submitted_by == principal.user_id and all(
                    getattr(prior, key) == value for key, value in fields.items()
                )
                if not same:
                    raise ConflictError("idempotency_key was already used for a different proposal")
                detail = self._detail(conn, principal, me, full=False)
                return {"proposal_id": prior.id, "replayed": True, "workspace": detail}
            self._require(me, SUBMIT_ROLES, "submit proposals")
            profile = conn.execute(
                select(db.agent_profiles)
                .where(db.agent_profiles.c.id == profile_id, db.agent_profiles.c.workspace_id == workspace_id)
                .with_for_update()
            ).first()
            if profile is None:
                raise NotFoundError("agent profile not found")
            bound = conn.execute(
                select(db.agent_bindings.c.profile_id).where(
                    db.agent_bindings.c.profile_id == profile_id,
                    db.agent_bindings.c.membership_id == me.membership_id,
                )
            ).first()
            if bound is None:
                raise ForbiddenError("your signed-in identity is not bound to this agent profile")
            if profile.status != "active":
                raise ConflictError("this agent profile is archived")
            ws = conn.execute(select(db.workspaces).where(db.workspaces.c.id == workspace_id)).first()
            used = self._budget_used(conn, profile_id, profile.budget_epoch)
            evaluation = evaluate(
                workspace=self._workspace_policy(ws),
                profile=self._profile_policy(profile),
                symbol=symbol,
                side=side,
                quantity=quantity,
                reference_price=price,
                budget_used=used,
            )
            status = "pending" if evaluation["passed"] else "blocked"
            proposal_id = _new_id()
            conn.execute(
                insert(db.proposals).values(
                    id=proposal_id,
                    workspace_id=workspace_id,
                    submitted_by=principal.user_id,
                    idempotency_key=idem,
                    notional=evaluation["notional"],
                    status=status,
                    evaluation=_dumps({"submission": evaluation}),
                    budget_epoch=profile.budget_epoch,
                    created_at=self.now(),
                    **fields,
                )
            )
            self._audit(
                conn,
                workspace_id,
                principal.user_id,
                "proposal_submitted",
                {
                    "proposal_id": proposal_id,
                    "profile": profile.name,
                    "symbol": symbol,
                    "side": side,
                    "quantity": fields["quantity"],
                    "reference_price": fields["reference_price"],
                    "notional": evaluation["notional"],
                    "status": status,
                    "failed_checks": [c["id"] for c in evaluation["checks"] if not c["passed"]],
                    "policy_fingerprint": evaluation["policy_fingerprint"],
                },
            )
            recipients: list[str] = []
            if status == "pending":
                reviewers = (
                    conn.execute(
                        select(db.memberships.c.user_id).where(
                            db.memberships.c.workspace_id == workspace_id,
                            db.memberships.c.status == "active",
                            db.memberships.c.role.in_(REVIEW_ROLES),
                            db.memberships.c.user_id != principal.user_id,
                        )
                    )
                    .scalars()
                    .all()
                )
                self._notify(conn, workspace_id, reviewers, "review_requested", proposal_id)
                if self.mailer and reviewers and self._premium_workspace(conn, workspace_id):
                    recipients = list(
                        conn.execute(
                            select(db.preferences.c.notification_email)
                            .where(
                                db.preferences.c.user_id.in_(reviewers),
                                db.preferences.c.email_alerts_enabled.is_(True),
                                db.preferences.c.notification_email.is_not(None),
                            )
                            .distinct()
                        ).scalars()
                    )
            self.record_activity(conn, principal.user_id, "proposal_submitted")
            detail = self._detail(conn, principal, me, full=False)
        if self.mailer:
            for recipient in recipients:
                self.mailer.enqueue(
                    recipient,
                    "TradeGate review requested",
                    f"A paper proposal needs review. Open your notifications at {self.origin}/#workspace"
                    "\n\nTurn off review emails in Account settings.",
                )
        return {"proposal_id": proposal_id, "replayed": False, "workspace": detail}

    def decide_proposal(
        self, principal: Principal, workspace_id: str, proposal_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        workspace_id = _check_id(workspace_id, "workspace")
        proposal_id = _check_id(proposal_id, "proposal")
        decision = payload.get("decision")
        if decision not in ("approve", "reject"):
            raise SaasError("decision must be approve or reject")
        note = _clean_text(payload.get("note"), field="note", max_len=500, required=decision == "reject")
        with self.engine.begin() as conn:
            me = self._member(conn, principal, workspace_id, lock=True)
            self._require(me, REVIEW_ROLES, "review proposals")
            prop = conn.execute(
                select(db.proposals)
                .where(db.proposals.c.id == proposal_id, db.proposals.c.workspace_id == workspace_id)
                .with_for_update()
            ).first()
            if prop is None:
                raise NotFoundError("proposal not found")
            if prop.submitted_by == principal.user_id:
                raise ForbiddenError("you cannot review your own proposal; a different reviewer must decide")
            if prop.status != "pending":
                raise ConflictError(f"proposal is already {prop.status}")
            evaluation = json.loads(prop.evaluation)
            values: dict[str, Any] = {
                "decided_at": self.now(),
                "decided_by": principal.user_id,
                "decision_note": note or None,
            }
            if decision == "approve":
                submitter = conn.execute(
                    select(db.memberships.c.id, db.memberships.c.role).where(
                        db.memberships.c.workspace_id == workspace_id,
                        db.memberships.c.user_id == prop.submitted_by,
                        db.memberships.c.status == "active",
                    )
                ).first()
                if submitter is None or submitter.role not in SUBMIT_ROLES:
                    raise ConflictError("the submitter no longer has submit access; reject this proposal instead")
                still_bound = conn.execute(
                    select(db.agent_bindings.c.profile_id).where(
                        db.agent_bindings.c.profile_id == prop.profile_id,
                        db.agent_bindings.c.membership_id == submitter.id,
                    )
                ).first()
                if still_bound is None:
                    raise ConflictError("the submitter is no longer bound to this agent; reject this proposal instead")
                profile = conn.execute(
                    select(db.agent_profiles).where(db.agent_profiles.c.id == prop.profile_id).with_for_update()
                ).first()
                if profile is None or profile.status != "active":
                    raise ConflictError("the agent profile is archived; reject this proposal instead")
                ws = conn.execute(select(db.workspaces).where(db.workspaces.c.id == workspace_id)).first()
                recheck = evaluate(
                    workspace=self._workspace_policy(ws),
                    profile=self._profile_policy(profile),
                    symbol=prop.symbol,
                    side=prop.side,
                    quantity=Decimal(prop.quantity),
                    reference_price=Decimal(prop.reference_price),
                    budget_used=self._budget_used(conn, profile.id, profile.budget_epoch),
                )
                if not recheck["passed"]:
                    failed = "; ".join(f"{c['label']}: {c['detail']}" for c in recheck["checks"] if not c["passed"])
                    raise ConflictError(f"current policy no longer allows approval: {failed}")
                evaluation["approval"] = recheck
                values.update(status="approved", budget_epoch=profile.budget_epoch, evaluation=_dumps(evaluation))
            else:
                values["status"] = "rejected"
            result = conn.execute(
                update(db.proposals)
                .where(db.proposals.c.id == proposal_id, db.proposals.c.status == "pending")
                .values(**values)
            )
            if not result.rowcount:
                raise ConflictError("proposal was already decided")
            self._audit(
                conn,
                workspace_id,
                principal.user_id,
                f"proposal_{values['status']}",
                {
                    "proposal_id": proposal_id,
                    "note": note or None,
                    "notional": prop.notional,
                    **(
                        {"policy_fingerprint": evaluation["approval"]["policy_fingerprint"]}
                        if decision == "approve"
                        else {}
                    ),
                },
            )
            conn.execute(
                update(db.notifications)
                .where(db.notifications.c.proposal_id == proposal_id, db.notifications.c.read_at.is_(None))
                .values(read_at=self.now())
            )
            if prop.submitted_by:
                active = conn.execute(
                    select(db.memberships.c.id).where(
                        db.memberships.c.workspace_id == workspace_id,
                        db.memberships.c.user_id == prop.submitted_by,
                        db.memberships.c.status == "active",
                    )
                ).first()
                if active is not None:
                    self._notify(conn, workspace_id, [prop.submitted_by], f"proposal_{values['status']}", proposal_id)
            self.record_activity(conn, principal.user_id, "proposal_reviewed")
            return self._detail(conn, principal, me, full=False)

    def withdraw_proposal(self, principal: Principal, workspace_id: str, proposal_id: str) -> dict[str, Any]:
        workspace_id = _check_id(workspace_id, "workspace")
        proposal_id = _check_id(proposal_id, "proposal")
        with self.engine.begin() as conn:
            me = self._member(conn, principal, workspace_id, lock=True)
            result = conn.execute(
                update(db.proposals)
                .where(
                    db.proposals.c.id == proposal_id,
                    db.proposals.c.workspace_id == workspace_id,
                    db.proposals.c.submitted_by == principal.user_id,
                    db.proposals.c.status == "pending",
                )
                .values(status="withdrawn", decided_at=self.now(), decision_note="withdrawn by submitter")
            )
            if not result.rowcount:
                raise ConflictError("only your own pending proposals can be withdrawn")
            conn.execute(delete(db.notifications).where(db.notifications.c.proposal_id == proposal_id))
            self._audit(conn, workspace_id, principal.user_id, "proposal_withdrawn", {"proposal_id": proposal_id})
            return self._detail(conn, principal, me, full=False)

    def verify_audit(self, principal: Principal, workspace_id: str) -> dict[str, Any]:
        workspace_id = _check_id(workspace_id, "workspace")
        with self.engine.connect() as conn:
            self._member(conn, principal, workspace_id)
            return self._verify_chain(conn, workspace_id)

    # ------------------------------------------------------------------ notifications
    @staticmethod
    def _unread_count(conn: Connection, user_id: str) -> int:
        return conn.execute(
            select(func.count())
            .select_from(db.notifications)
            .join(
                db.memberships,
                and_(
                    db.memberships.c.workspace_id == db.notifications.c.workspace_id,
                    db.memberships.c.user_id == db.notifications.c.user_id,
                    db.memberships.c.status == "active",
                ),
            )
            .where(db.notifications.c.user_id == user_id, db.notifications.c.read_at.is_(None))
        ).scalar_one()

    def notifications(self, principal: Principal) -> dict[str, Any]:
        with self.engine.connect() as conn:
            unread = self._unread_count(conn, principal.user_id)
            rows = conn.execute(
                select(
                    db.notifications,
                    db.workspaces.c.name.label("workspace_name"),
                    db.proposals.c.symbol,
                    db.proposals.c.side,
                    db.proposals.c.quantity,
                    db.proposals.c.status.label("proposal_status"),
                )
                .join(db.workspaces, db.workspaces.c.id == db.notifications.c.workspace_id)
                .join(
                    db.memberships,
                    and_(
                        db.memberships.c.workspace_id == db.notifications.c.workspace_id,
                        db.memberships.c.user_id == db.notifications.c.user_id,
                        db.memberships.c.status == "active",
                    ),
                )
                .outerjoin(db.proposals, db.proposals.c.id == db.notifications.c.proposal_id)
                .where(db.notifications.c.user_id == principal.user_id)
                .order_by(
                    db.notifications.c.read_at.is_not(None), db.notifications.c.created_at.desc(), db.notifications.c.id
                )
                .limit(50)
            ).all()
        items = [
            {
                "id": r.id,
                "kind": r.kind,
                "workspace_id": r.workspace_id,
                "workspace_name": r.workspace_name,
                "proposal_id": r.proposal_id,
                "summary": f"{r.side} {r.quantity} {r.symbol}" if r.symbol else None,
                "proposal_status": r.proposal_status,
                "created_at": r.created_at,
                "read": r.read_at is not None,
            }
            for r in rows
        ]
        return {"items": items, "unread": unread}

    def mark_notifications_read(self, principal: Principal, payload: dict[str, Any]) -> dict[str, Any]:
        ids = payload.get("ids")
        cond = and_(db.notifications.c.user_id == principal.user_id, db.notifications.c.read_at.is_(None))
        if ids is not None:
            if not isinstance(ids, list) or len(ids) > 100:
                raise SaasError("ids must be a list of at most 100 notification ids")
            cond = and_(cond, db.notifications.c.id.in_([_check_id(i, "notification") for i in ids]))
        with self.engine.begin() as conn:
            conn.execute(update(db.notifications).where(cond).values(read_at=self.now()))
        return self.notifications(principal)

    # ------------------------------------------------------------------ export and removal
    def export(self, principal: Principal) -> dict[str, Any]:
        with self.engine.begin() as conn:
            if conn.dialect.name == "postgresql":
                conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            elif conn.dialect.name == "sqlite" and not conn.connection.driver_connection.in_transaction:
                # Legacy sqlite3 does not begin a transaction for SELECTs unless the engine already did.
                conn.exec_driver_sql("BEGIN")
            user = conn.execute(select(db.users).where(db.users.c.id == principal.user_id)).first()
            account = self._account(conn, user)
            memberships = (
                conn.execute(
                    select(db.memberships.c.workspace_id).where(
                        db.memberships.c.user_id == principal.user_id, db.memberships.c.status == "active"
                    )
                )
                .scalars()
                .all()
            )
            workspaces_out = [
                self._detail(conn, principal, self._member(conn, principal, ws_id), full=True) for ws_id in memberships
            ]
            fb = conn.execute(
                select(db.feedback.c.category, db.feedback.c.message, db.feedback.c.created_at).where(
                    db.feedback.c.user_id == principal.user_id
                )
            ).all()
            days = (
                conn.execute(select(db.activity_days.c.day).where(db.activity_days.c.user_id == principal.user_id))
                .scalars()
                .all()
            )
            sessions = conn.execute(
                select(
                    db.auth_sessions.c.created_at, db.auth_sessions.c.last_seen_at, db.auth_sessions.c.expires_at
                ).where(db.auth_sessions.c.user_id == principal.user_id)
            ).all()
        return {
            "format": "tradegate-workspace-export/v1",
            "product": self.product,
            "exported_at": self.now(),
            "identity": {"issuer": user.issuer, "subject": user.subject},
            "account": account,
            "billing": account["billing"],
            "sessions": [dict(s._mapping) for s in sessions],
            "workspaces": workspaces_out,
            "feedback": [dict(f._mapping) for f in fb],
            "activity_days": sorted(days),
            "notes": "Holdings, preflight inputs, sandbox state and broker credentials are never stored server-side.",
        }

    def _sole_owner_workspaces(
        self, conn: Connection, user_id: str, *, lock: bool = False
    ) -> tuple[list[Any], list[Any], list[Any]]:
        memberships = (
            select(db.memberships, db.workspaces.c.name)
            .join(db.workspaces, db.workspaces.c.id == db.memberships.c.workspace_id)
            .where(
                db.memberships.c.user_id == user_id,
                db.memberships.c.status == "active",
                db.workspaces.c.product == self.product,
            )
        )
        if lock:
            # Take overlapping workspace locks in a stable order. Read roles and counts in fresh
            # statements after any wait so a just-committed join or role change is visible.
            conn.execute(
                memberships.with_only_columns(db.memberships.c.workspace_id)
                .order_by(db.memberships.c.workspace_id)
                .with_for_update(of=db.workspaces)
            ).all()
        rows = conn.execute(memberships).all()
        delete_ws, blocking, leave = [], [], []
        for row in rows:
            if row.role == "owner" and self._active_owner_count(conn, row.workspace_id) <= 1:
                others = conn.execute(
                    select(func.count())
                    .select_from(db.memberships)
                    .where(
                        db.memberships.c.workspace_id == row.workspace_id,
                        db.memberships.c.status == "active",
                        db.memberships.c.user_id != user_id,
                    )
                ).scalar()
                (blocking if int(others or 0) else delete_ws).append(row)
            else:
                leave.append(row)
        return delete_ws, blocking, leave

    def deletion_preview(self, principal: Principal) -> dict[str, Any]:
        with self.engine.connect() as conn:
            delete_ws, blocking, leave = self._sole_owner_workspaces(conn, principal.user_id)
        return {
            "workspaces_deleted": [r.name for r in delete_ws],
            "workspaces_blocking": [r.name for r in blocking],
            "workspaces_left": [r.name for r in leave],
            "can_delete": not blocking,
        }

    def _delete_workspace(self, conn: Connection, workspace_id: str, actor_id: str | None) -> None:
        chain = self._verify_chain(conn, workspace_id)
        conn.execute(
            insert(db.deletion_receipts).values(
                id=_new_id(),
                product=self.product,
                workspace_id=workspace_id,
                deleted_by=actor_id,
                deleted_at=self.now(),
                audit_events=chain["events"],
                final_audit_hash=chain["head"],
            )
        )
        self._clear_default(conn, None, workspace_id)
        # Explicit child deletes keep removal correct even if a backend ignores ON DELETE CASCADE.
        profile_ids = select(db.agent_profiles.c.id).where(db.agent_profiles.c.workspace_id == workspace_id)
        conn.execute(delete(db.agent_bindings).where(db.agent_bindings.c.profile_id.in_(profile_ids)))
        for table in (db.notifications, db.proposals, db.agent_profiles, db.invites, db.audit_events, db.memberships):
            conn.execute(delete(table).where(table.c.workspace_id == workspace_id))
        conn.execute(delete(db.workspaces).where(db.workspaces.c.id == workspace_id))

    def delete_workspace(self, principal: Principal, workspace_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        workspace_id = _check_id(workspace_id, "workspace")
        with self.engine.begin() as conn:
            me = self._member(conn, principal, workspace_id, lock=True)
            self._require(me, {"owner"}, "delete the workspace")
            name = conn.execute(select(db.workspaces.c.name).where(db.workspaces.c.id == workspace_id)).scalar()
            if payload.get("confirm_name") != name:
                raise SaasError("type the exact workspace name to confirm deletion")
            self._delete_workspace(conn, workspace_id, principal.user_id)
        return {"ok": True, "deleted": workspace_id}

    def delete_account(self, principal: Principal, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("confirm") != "DELETE":
            raise SaasError("type DELETE to confirm account removal")
        with self.engine.begin() as conn:
            delete_ws, blocking, leave = self._sole_owner_workspaces(conn, principal.user_id, lock=True)
            if blocking:
                names = ", ".join(r.name for r in blocking)
                raise ConflictError(f"promote another owner or delete these workspaces first: {names}")
            for row in delete_ws:
                self._delete_workspace(conn, row.workspace_id, None)
            for row in leave:
                target = self._target_member(conn, row.workspace_id, row.id)
                self._deactivate(conn, row.workspace_id, target, None, "member_account_deleted")
            conn.execute(
                update(db.deletion_receipts)
                .where(db.deletion_receipts.c.deleted_by == principal.user_id)
                .values(deleted_by=None)
            )
            for table in (
                db.auth_sessions,
                db.notifications,
                db.activity_days,
                db.feedback,
                db.preferences,
                db.subscriptions,
            ):
                conn.execute(delete(table).where(table.c.user_id == principal.user_id))
            conn.execute(delete(db.memberships).where(db.memberships.c.user_id == principal.user_id))
            conn.execute(delete(db.users).where(db.users.c.id == principal.user_id))
        return {"ok": True, "workspaces_deleted": len(delete_ws), "workspaces_left": len(leave)}

    # ------------------------------------------------------------------ operator reporting
    def metrics_summary(self, *, days: int = 28) -> dict[str, Any]:
        today = datetime.fromtimestamp(self.now(), tz=UTC).date()

        def since(n: int) -> str:
            return (today - timedelta(days=n - 1)).isoformat()

        with self.engine.connect() as conn:
            base = select(db.activity_days.c.user_id).where(db.activity_days.c.product == self.product)

            def distinct_since(start: str) -> int:
                sub = base.where(db.activity_days.c.day >= start).distinct().subquery()
                return int(conn.execute(select(func.count()).select_from(sub)).scalar() or 0)

            returning_sub = (
                select(db.activity_days.c.user_id)
                .where(db.activity_days.c.product == self.product, db.activity_days.c.day >= since(days))
                .group_by(db.activity_days.c.user_id)
                .having(func.count() >= 2)
                .subquery()
            )
            returning = int(conn.execute(select(func.count()).select_from(returning_sub)).scalar() or 0)
            actions = conn.execute(
                select(db.action_counts.c.action, func.sum(db.action_counts.c.count))
                .where(db.action_counts.c.product == self.product, db.action_counts.c.day >= since(days))
                .group_by(db.action_counts.c.action)
            ).all()
            feedback_count = int(
                conn.execute(
                    select(func.count()).select_from(db.feedback).where(db.feedback.c.product == self.product)
                ).scalar()
                or 0
            )
            return {
                "product": self.product,
                "window_days": days,
                "active_accounts_1d": distinct_since(since(1)),
                "active_accounts_7d": distinct_since(since(7)),
                "active_accounts_window": distinct_since(since(days)),
                "returning_accounts_window": returning,
                "actions_window": {a: int(c) for a, c in actions},
                "feedback_total": feedback_count,
                "note": "Opt-in accounts only; counts of pseudonymous internal ids, no identities or financial inputs.",
            }

    def list_feedback(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(db.feedback.c.category, db.feedback.c.message, db.feedback.c.created_at)
                .where(db.feedback.c.product == self.product)
                .order_by(db.feedback.c.created_at.desc())
                .limit(limit)
            ).all()
        return [dict(r._mapping) for r in rows]
