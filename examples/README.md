# TradeGate Integration Examples

Drop-in examples showing how to put TradeGate's deterministic pre-trade firewall in front of popular AI trading agent frameworks. Every example runs locally in paper mode with zero broker credentials.

| Example | Stack | What it shows |
|---|---|---|
| [`tradingagents_wrapper.py`](tradingagents_wrapper.py) | `TradingAgents` / `ai-hedge-fund` | Wrap raw LLM trade decisions with 17 fail-closed gates, monotone downsizing, and SHA-256 audit proof |
| [`langgraph_agent.py`](langgraph_agent.py) | LangGraph / LangChain | Guarded execution node that enforces hard caps outside the LLM prompt |
| [`openai_agents_sdk.py`](openai_agents_sdk.py) | OpenAI Agents SDK | Safe function tool backed by `TradeGateway` + optional Slack/Discord webhook alerts |
| [`crewai_tool.py`](crewai_tool.py) | CrewAI | Deterministic risk-checked order tool that never exposes raw broker credentials to the agent |

Run any example directly after installing TradeGate:

```bash
python examples/tradingagents_wrapper.py
```
