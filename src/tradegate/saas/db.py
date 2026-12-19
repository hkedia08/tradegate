"""Versioned relational schema for signed-in TradeGate workspaces (PostgreSQL in hosted use, SQLite locally)."""

from __future__ import annotations

import time
from collections.abc import Callable

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Connection,
    Engine,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    inspect,
    select,
    text,
)
from sqlalchemy.engine import make_url

metadata = MetaData()

schema_migrations = Table(
    "tg_schema_migrations",
    metadata,
    Column("version", Integer, primary_key=True),
    Column("applied_at", BigInteger, nullable=False),
)

users = Table(
    "tg_users",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("product", String(32), nullable=False),
    Column("issuer", String(512), nullable=False),
    Column("subject", String(255), nullable=False),
    Column("display_name", String(80), nullable=True),
    Column("created_at", BigInteger, nullable=False),
    Column("last_login_at", BigInteger, nullable=False),
    UniqueConstraint("product", "issuer", "subject", name="uq_tg_users_identity"),
)

preferences = Table(
    "tg_preferences",
    metadata,
    Column("user_id", String(32), ForeignKey("tg_users.id", ondelete="CASCADE"), primary_key=True),
    Column("metrics_opt_in", Boolean, nullable=False, default=False),
    Column("onboarding_done", Boolean, nullable=False, default=False),
    Column("default_workspace_id", String(32), nullable=True),
    Column("notification_email", String(254)),
    Column("email_alerts_enabled", Boolean, nullable=False, server_default=text("false")),
    Column("updated_at", BigInteger, nullable=False),
)

auth_sessions = Table(
    "tg_auth_sessions",
    metadata,
    Column("id_hash", String(64), primary_key=True),
    Column("user_id", String(32), ForeignKey("tg_users.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("csrf_token", String(64), nullable=False),
    Column("created_at", BigInteger, nullable=False),
    Column("last_seen_at", BigInteger, nullable=False),
    Column("expires_at", BigInteger, nullable=False),
)

auth_requests = Table(
    "tg_auth_requests",
    metadata,
    Column("state_hash", String(64), primary_key=True),
    Column("browser_hash", String(64), nullable=False),
    Column("nonce", String(128), nullable=False),
    Column("code_verifier", String(128), nullable=False),
    Column("created_at", BigInteger, nullable=False),
    Column("expires_at", BigInteger, nullable=False, index=True),
)

workspaces = Table(
    "tg_workspaces",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("product", String(32), nullable=False, index=True),
    Column("name", String(80), nullable=False),
    Column("currency", String(3), nullable=False),
    Column("blocked_symbols", Text, nullable=False),
    Column("max_order_notional", String(32), nullable=True),
    Column("created_at", BigInteger, nullable=False),
    Column("updated_at", BigInteger, nullable=False),
)

memberships = Table(
    "tg_memberships",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("workspace_id", String(32), ForeignKey("tg_workspaces.id", ondelete="CASCADE"), nullable=False),
    Column("user_id", String(32), ForeignKey("tg_users.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("role", String(16), nullable=False),
    Column("status", String(16), nullable=False),
    Column("created_at", BigInteger, nullable=False),
    Column("updated_at", BigInteger, nullable=False),
    UniqueConstraint("workspace_id", "user_id", name="uq_tg_memberships_ws_user"),
)

invites = Table(
    "tg_invites",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("workspace_id", String(32), ForeignKey("tg_workspaces.id", ondelete="CASCADE"), nullable=False),
    Column("token_hash", String(64), nullable=False, unique=True),
    Column("role", String(16), nullable=False),
    Column("created_by", String(32), nullable=True),
    Column("created_at", BigInteger, nullable=False),
    Column("expires_at", BigInteger, nullable=False),
    Column("used_at", BigInteger, nullable=True),
    Column("revoked_at", BigInteger, nullable=True),
)

agent_profiles = Table(
    "tg_agent_profiles",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("workspace_id", String(32), ForeignKey("tg_workspaces.id", ondelete="CASCADE"), nullable=False),
    Column("name", String(64), nullable=False),
    Column("allowed_sides", Text, nullable=False),
    Column("allowed_symbols", Text, nullable=True),
    Column("blocked_symbols", Text, nullable=False),
    Column("max_order_notional", String(32), nullable=True),
    Column("budget_notional", String(32), nullable=False),
    Column("budget_epoch", Integer, nullable=False),
    Column("status", String(16), nullable=False),
    Column("created_at", BigInteger, nullable=False),
    Column("updated_at", BigInteger, nullable=False),
    UniqueConstraint("workspace_id", "name", name="uq_tg_profiles_ws_name"),
)

agent_bindings = Table(
    "tg_agent_bindings",
    metadata,
    Column("profile_id", String(32), ForeignKey("tg_agent_profiles.id", ondelete="CASCADE"), primary_key=True),
    Column("membership_id", String(32), ForeignKey("tg_memberships.id", ondelete="CASCADE"), primary_key=True),
    Column("created_at", BigInteger, nullable=False),
)

proposals = Table(
    "tg_proposals",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("workspace_id", String(32), ForeignKey("tg_workspaces.id", ondelete="CASCADE"), nullable=False),
    Column("profile_id", String(32), ForeignKey("tg_agent_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("submitted_by", String(32), nullable=True),
    Column("idempotency_key", String(64), nullable=False),
    Column("symbol", String(16), nullable=False),
    Column("side", String(4), nullable=False),
    Column("quantity", String(32), nullable=False),
    Column("reference_price", String(32), nullable=False),
    Column("notional", String(32), nullable=False),
    Column("rationale", Text, nullable=False),
    Column("status", String(16), nullable=False),
    Column("evaluation", Text, nullable=False),
    Column("budget_epoch", Integer, nullable=False),
    Column("created_at", BigInteger, nullable=False),
    Column("decided_at", BigInteger, nullable=True),
    Column("decided_by", String(32), nullable=True),
    Column("decision_note", Text, nullable=True),
    UniqueConstraint("workspace_id", "idempotency_key", name="uq_tg_proposals_idem"),
    Index("ix_tg_proposals_ws_created", "workspace_id", "created_at"),
)

notifications = Table(
    "tg_notifications",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("workspace_id", String(32), ForeignKey("tg_workspaces.id", ondelete="CASCADE"), nullable=False),
    Column("user_id", String(32), ForeignKey("tg_users.id", ondelete="CASCADE"), nullable=False),
    Column("proposal_id", String(32), ForeignKey("tg_proposals.id", ondelete="CASCADE"), nullable=True),
    Column("kind", String(32), nullable=False),
    Column("created_at", BigInteger, nullable=False),
    Column("read_at", BigInteger, nullable=True),
    Index("ix_tg_notifications_user", "user_id", "created_at"),
)

audit_events = Table(
    "tg_audit_events",
    metadata,
    Column("id", BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True),
    Column("workspace_id", String(32), ForeignKey("tg_workspaces.id", ondelete="CASCADE"), nullable=False),
    Column("seq", Integer, nullable=False),
    Column("actor_id", String(32), nullable=True),
    Column("action", String(48), nullable=False),
    Column("details", Text, nullable=False),
    Column("created_at", BigInteger, nullable=False),
    Column("prev_hash", String(64), nullable=False),
    Column("hash", String(64), nullable=False),
    UniqueConstraint("workspace_id", "seq", name="uq_tg_audit_ws_seq"),
)

deletion_receipts = Table(
    "tg_deletion_receipts",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("product", String(32), nullable=False),
    Column("workspace_id", String(32), nullable=False),
    Column("deleted_by", String(32), ForeignKey("tg_users.id", ondelete="SET NULL"), nullable=True),
    Column("deleted_at", BigInteger, nullable=False),
    Column("audit_events", Integer, nullable=False),
    Column("final_audit_hash", String(64), nullable=False),
)

activity_days = Table(
    "tg_activity_days",
    metadata,
    Column("user_id", String(32), ForeignKey("tg_users.id", ondelete="CASCADE"), primary_key=True),
    Column("product", String(32), primary_key=True),
    Column("day", String(10), primary_key=True),
)

action_counts = Table(
    "tg_action_counts",
    metadata,
    Column("product", String(32), primary_key=True),
    Column("day", String(10), primary_key=True),
    Column("action", String(32), primary_key=True),
    Column("count", Integer, nullable=False),
)

feedback = Table(
    "tg_feedback",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("product", String(32), nullable=False),
    Column("user_id", String(32), ForeignKey("tg_users.id", ondelete="CASCADE"), nullable=False),
    Column("category", String(16), nullable=False),
    Column("message", Text, nullable=False),
    Column("created_at", BigInteger, nullable=False),
)

_V1_TABLES = [t for t in metadata.sorted_tables if t is not schema_migrations]

subscriptions = Table(
    "tg_subscriptions",
    metadata,
    Column("user_id", String(32), ForeignKey("tg_users.id", ondelete="CASCADE"), primary_key=True),
    Column("provider", String(16), primary_key=True),
    Column("checkout_ref", String(32), unique=True, nullable=False),
    Column("checkout_url", Text),
    Column("customer_id", String(128)),
    Column("subscription_id", String(128)),
    Column("price_id", String(128), nullable=False),
    Column("status", String(32), nullable=False),
    Column("current_period_end", BigInteger),
    Column("cancel_at_period_end", Boolean, nullable=False, default=False),
    Column("event_at", BigInteger, nullable=False, default=0),
    Column("checkout_at", BigInteger, nullable=False),
    UniqueConstraint("provider", "subscription_id", name="uq_tg_provider_subscription"),
)

billing_events = Table(
    "tg_billing_events",
    metadata,
    Column("provider", String(16), primary_key=True),
    Column("event_id", String(255), primary_key=True),
    Column("received_at", BigInteger, nullable=False),
)


def _migration_v1(conn: Connection) -> None:
    metadata.create_all(conn, tables=_V1_TABLES)


def _migration_v2(conn: Connection) -> None:
    # Fresh installs already have the latest preference columns; upgrade existing v1 rows in place.
    columns = {column["name"] for column in inspect(conn).get_columns(preferences.name)}
    if "notification_email" not in columns:
        conn.exec_driver_sql("ALTER TABLE tg_preferences ADD COLUMN notification_email VARCHAR(254)")
    if "email_alerts_enabled" not in columns:
        conn.exec_driver_sql(
            "ALTER TABLE tg_preferences ADD COLUMN email_alerts_enabled BOOLEAN NOT NULL DEFAULT false"
        )
    metadata.create_all(conn, tables=[subscriptions, billing_events])


MIGRATIONS: tuple[tuple[int, Callable[[Connection], None]], ...] = ((1, _migration_v1), (2, _migration_v2))
SCHEMA_VERSION = MIGRATIONS[-1][0]


def normalize_database_url(raw: str) -> str:
    url = raw.strip()
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url.removeprefix(prefix)
    return url


def create_db_engine(database_url: str) -> Engine:
    url = make_url(normalize_database_url(database_url))
    if url.get_backend_name() == "sqlite":
        engine = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})

        @event.listens_for(engine, "connect")
        def _sqlite_connect(dbapi_conn: object, _record: object) -> None:
            dbapi_conn.isolation_level = None  # type: ignore[attr-defined]  # let SQLAlchemy emit BEGIN
            cur = dbapi_conn.cursor()  # type: ignore[attr-defined]
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.close()

        @event.listens_for(engine, "begin")
        def _sqlite_begin(conn: Connection) -> None:
            # Serialize writers so read-check-write sequences (approvals, budgets) are atomic.
            conn.exec_driver_sql("BEGIN IMMEDIATE")

        return engine
    if url.get_backend_name() != "postgresql":
        raise ValueError("unsupported database backend")
    return create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=5)


def migrate(engine: Engine) -> int:
    """Apply pending migrations in order and return the resulting schema version."""
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(text("SELECT pg_advisory_xact_lock(7426128)"))
        schema_migrations.create(conn, checkfirst=True)
        applied = set(conn.execute(select(schema_migrations.c.version)).scalars())
        if applied and max(applied) > SCHEMA_VERSION:
            raise RuntimeError("database schema is newer than this TradeGate build")
        for version, step in MIGRATIONS:
            if version in applied:
                continue
            step(conn)
            conn.execute(schema_migrations.insert().values(version=version, applied_at=int(time.time())))
    return SCHEMA_VERSION
