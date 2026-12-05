"""CrewAI-compatible deterministic trading tool backed by TradeGate.

Keep broker credentials out of the agent's context — expose only the guarded tool
wrapper or connect CrewAI directly to `tradegate mcp` over stdio.
"""

from __future__ import annotations

from typing import Any

from tradegate import TradeGateway


class TradeGateCrewTool:
    """Minimal CrewAI-style tool wrapper for deterministic paper order execution."""

    name: str = "tradegate_submit_order"
    description: str = (
        "Submit a paper trade through TradeGate's deterministic risk firewall. "
        "Enforces position caps, market hours, price collars, and a latching kill switch."
    )

    def __init__(self, gateway: TradeGateway) -> None:
        self._gateway = gateway

    def run(
        self,
        *,
        client_order_id: str,
        symbol: str,
        side: str,
        quantity: int,
        order_type: str = "MARKET",
        limit_price: float | None = None,
    ) -> dict[str, Any]:
        return self._gateway.submit_guarded_order(
            client_order_id=client_order_id,
            symbol=symbol,
            side=side,
            quantity=quantity,
            order_type=order_type,
            limit_price=limit_price,
            strategy_id="crewai-agent",
        )
