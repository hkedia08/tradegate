"""OpenAI Agents SDK tool wrapper for deterministic pre-trade risk enforcement.

Register `guarded_paper_order` as a function tool on your Agent so every model tool
call passes through TradeGate's 17 fail-closed gates and SHA-256 audit log.
"""

from __future__ import annotations

from typing import Any

from tradegate import TradeGateway


def build_openai_trade_tool(gateway: TradeGateway):
    """Create a callable compatible with OpenAI Agents SDK `@function_tool`."""

    def guarded_paper_order(
        client_order_id: str,
        symbol: str,
        side: str,
        quantity: int,
        order_type: str = "MARKET",
        limit_price: float | None = None,
    ) -> dict[str, Any]:
        """Submit a paper order through TradeGate's deterministic execution firewall."""
        return gateway.submit_guarded_order(
            client_order_id=client_order_id,
            symbol=symbol,
            side=side,
            quantity=quantity,
            order_type=order_type,
            limit_price=limit_price,
            strategy_id="openai-agents-sdk",
        )

    return guarded_paper_order
