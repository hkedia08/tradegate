"""Interactive Web UI (`tradegate ui`) backed 100% by the real TradeGate engine and SQLite paper broker."""

from .policy import (
    ACCOUNT_ID,
    BASE_SESSION_UTC,
    DEFAULT_PRICES,
    HOLIDAY_SESSION_UTC,
    INITIAL_CASH,
    NYSE_TZ,
    PolicySettings,
    build_mcp_config_payload,
    build_sandbox_config,
)
from .sandbox import DEFAULT_MAX_SESSIONS, DEFAULT_SESSION_TTL_SECONDS, SandboxSession, SessionManager
from .scenarios import SCENARIO_HANDLERS, classify_order_verdict
from .server import (
    MAX_BODY_BYTES,
    SESSION_COOKIE_NAME,
    TradeGateUIHandler,
    TradeGateUIServer,
    create_ui_server,
    run_ui_server,
)

__all__ = [
    "ACCOUNT_ID",
    "BASE_SESSION_UTC",
    "DEFAULT_MAX_SESSIONS",
    "DEFAULT_PRICES",
    "DEFAULT_SESSION_TTL_SECONDS",
    "HOLIDAY_SESSION_UTC",
    "INITIAL_CASH",
    "MAX_BODY_BYTES",
    "NYSE_TZ",
    "PolicySettings",
    "SCENARIO_HANDLERS",
    "SESSION_COOKIE_NAME",
    "SandboxSession",
    "SessionManager",
    "TradeGateUIHandler",
    "TradeGateUIServer",
    "build_mcp_config_payload",
    "build_sandbox_config",
    "classify_order_verdict",
    "create_ui_server",
    "run_ui_server",
]
