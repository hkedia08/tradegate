"""Privacy-first, in-memory, thread-safe telemetry counters for ``tradegate ui``."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from typing import Any


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class MetricsCollector:
    """Tracks aggregate usage counts for a running UI server without storing PII."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started_monotonic = time.monotonic()
        self._started_at_utc = _utc_now_iso()
        self._last_activity_utc: str | None = None
        self._sessions_created = 0
        self._page_views = 0
        self._attacks_blocked = 0
        self._scenarios: dict[str, int] = {}
        self._actions: dict[str, int] = {
            "custom_orders": 0,
            "policy_updates": 0,
            "kill_switch_trips": 0,
            "kill_switch_releases": 0,
            "audit_verifies": 0,
            "audit_downloads": 0,
            "mcp_config_views": 0,
            "resets": 0,
        }

    def record_session_created(self) -> None:
        with self._lock:
            self._sessions_created += 1
            self._last_activity_utc = _utc_now_iso()

    def record_page_view(self) -> None:
        with self._lock:
            self._page_views += 1
            self._last_activity_utc = _utc_now_iso()

    def record_scenario(self, scenario_id: str, *, blocked: bool = False) -> None:
        with self._lock:
            self._scenarios[scenario_id] = self._scenarios.get(scenario_id, 0) + 1
            if blocked:
                self._attacks_blocked += 1
            self._last_activity_utc = _utc_now_iso()

    def record_action(self, action_name: str, *, blocked: bool = False) -> None:
        with self._lock:
            if action_name in self._actions:
                self._actions[action_name] += 1
            if blocked:
                self._attacks_blocked += 1
            self._last_activity_utc = _utc_now_iso()

    def health_summary(self) -> dict[str, Any]:
        """Lightweight cookieless aggregate counters exposed on `/healthz` (never counts probes)."""
        with self._lock:
            return {
                "demo_runs": sum(self._scenarios.values()),
                "attacks_blocked": self._attacks_blocked,
                "uptime_seconds": int(time.monotonic() - self._started_monotonic),
            }

    def snapshot(self, *, health_info: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            scenarios_copy = dict(sorted(self._scenarios.items()))
            actions_payload: dict[str, Any] = {
                "scenarios_total": sum(scenarios_copy.values()),
                "attacks_blocked": self._attacks_blocked,
                "scenarios": scenarios_copy,
                **self._actions,
            }
            return {
                "ok": True,
                "started_at_utc": self._started_at_utc,
                "uptime_seconds": int(time.monotonic() - self._started_monotonic),
                "last_activity_utc": self._last_activity_utc,
                "mode": health_info.get("mode", "unknown"),
                "active_sessions": health_info.get("active_sessions", 0),
                **({"max_sessions": health_info["max_sessions"]} if "max_sessions" in health_info else {}),
                "sessions_created": self._sessions_created,
                "page_views": self._page_views,
                "actions": actions_payload,
            }
