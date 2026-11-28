"""Interactive Web UI (`tradegate ui`) backed 100% by the real TradeGate engine and SQLite paper broker."""

from .metrics import MetricsCollector
from .policy import (
    ACCOUNT_ID,
    BASE_SESSION_UTC,
    DEFAULT_PRICES,
    HOLIDAY_SESSION_UTC,
    INITIAL_CASH,
    NYSE_TZ,
    KillSwitchRequest,
    OrderRequest,
    PolicySettings,
    build_mcp_config_payload,
    build_sandbox_config,
)
from .sandbox import (
    DEFAULT_MAX_SESSIONS,
    DEFAULT_SESSION_TTL_SECONDS,
    SESSION_COOKIE_NAME,
    SandboxSession,
    SessionManager,
    SessionProvider,
    SingleSessionProvider,
)
from .scenarios import SCENARIO_HANDLERS, classify_order_verdict, register_scenario
from .server import (
    MAX_BODY_BYTES,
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
    "KillSwitchRequest",
    "MAX_BODY_BYTES",
    "MetricsCollector",
    "NYSE_TZ",
    "OrderRequest",
    "PolicySettings",
    "SCENARIO_HANDLERS",
    "SESSION_COOKIE_NAME",
    "SandboxSession",
    "SessionManager",
    "SessionProvider",
    "SingleSessionProvider",
    "TradeGateUIHandler",
    "TradeGateUIServer",
    "build_mcp_config_payload",
    "build_sandbox_config",
    "classify_order_verdict",
    "create_ui_server",
    "register_scenario",
    "run_ui_server",
]
