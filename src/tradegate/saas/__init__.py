"""Optional signed-in team workspaces for TradeGate (disabled unless ``SAAS_ENABLED=1`` is fully configured).

Only stdlib-backed modules are imported eagerly so the anonymous preflight, sandbox, CLI and MCP keep
working without the optional ``[saas]`` dependencies installed.
"""

from __future__ import annotations

from .config import PRODUCT, SaasConfig, load_saas_config

__all__ = ["PRODUCT", "SaasConfig", "load_saas_config"]
