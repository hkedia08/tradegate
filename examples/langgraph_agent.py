"""LangGraph / LangChain guarded trade execution node backed by TradeGate.

The LLM graph proposes an order dict; the deterministic execution node routes it
through TradeGateway so prompt injections or hallucinations cannot bypass risk caps.
"""

from __future__ import annotations

from typing import Any

from tradegate import TradeGateway


def make_guarded_trade_node(gateway: TradeGateway):
    """Return a LangGraph node function: state -> updated state with TradeGate verdict."""

    def execute_trade_node(state: dict[str, Any]) -> dict[str, Any]:
        proposal = state["proposed_order"]
        verdict = gateway.submit_guarded_order(
            client_order_id=proposal["client_order_id"],
            symbol=proposal["symbol"],
            side=proposal["side"],
            quantity=proposal["quantity"],
            order_type=proposal.get("order_type", "MARKET"),
            limit_price=proposal.get("limit_price"),
            strategy_id=state.get("agent_id", "langgraph-trader"),
            agent_id=state.get("agent_id"),
        )
        return {**state, "execution_result": verdict}

    return execute_trade_node
