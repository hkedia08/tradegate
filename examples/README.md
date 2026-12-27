# TradeGate Integration Examples

These are local paper-trading integration patterns. They use `TradeGateway`, not the browser preflight, Team Workspace approvals, or the upstream MCP proxy. They do not require live broker credentials.

## Run the standalone example

From the repository root, using Python 3.12+:

```bash
python -m pip install .
python examples/tradingagents_wrapper.py
```

The script uses a synthetic signal, fixed paper prices and temporary state; it does not call a model or a broker API. Leave `TRADEGATE_WEBHOOK_URL` unset to run without sending alerts.

## Adapt an integration

| Example | Stack | What it shows |
|---|---|---|
| [`tradingagents_wrapper.py`](tradingagents_wrapper.py) | `TradingAgents` / `ai-hedge-fund` | Check a simulated trade decision with deterministic gates, downsizing and a verifiable audit chain |
| [`langgraph_agent.py`](langgraph_agent.py) | LangGraph / LangChain | Guarded execution node that enforces hard caps outside the LLM prompt |
| [`openai_agents_sdk.py`](openai_agents_sdk.py) | OpenAI Agents SDK | Safe function tool backed by `TradeGateway` + optional Slack/Discord webhook alerts |
| [`crewai_tool.py`](crewai_tool.py) | CrewAI | Deterministic risk-checked order tool that never exposes raw broker credentials to the agent |

The LangGraph, OpenAI Agents SDK and CrewAI files are integration helpers, not standalone applications. Install the relevant framework in your project and wire the helper to your paper gateway. See the [root README](../README.md#local-paper-quickstart) for a no-credentials CLI walkthrough.
