# TradeGate

<!-- mcp-name: io.github.hkedia08/tradegate -->

[![Live App — Order Preflight](https://img.shields.io/badge/Live%20App-Order%20Preflight-0f766e.svg)](https://tradegate.whitebeach-f6053e4d.centralindia.azurecontainerapps.io/)
[![Live App — Team Workspaces](https://img.shields.io/badge/Live%20App-Team%20Workspaces-0f766e.svg)](https://tradegate.whitebeach-f6053e4d.centralindia.azurecontainerapps.io/#workspace)
[![PyPI](https://img.shields.io/badge/PyPI-0.3.0-0a84ff.svg)](https://pypi.org/project/tradegate-firewall/)
[![Watch 54s Launch Demo](https://img.shields.io/badge/YouTube-54s%20Launch%20Demo-ff0000.svg)](https://youtu.be/sjqy-Yw7o90)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**TradeGate checks proposed trades against your risk limits before anyone acts.**

- **[Order Preflight](https://tradegate.whitebeach-f6053e4d.centralindia.azurecontainerapps.io/)** — Free, no login, 100% in-browser. Open or paste a holdings CSV to check cash impact, portfolio concentration and risk limits. Your holdings and order inputs stay on your device.
- **[Team Workspaces](https://tradegate.whitebeach-f6053e4d.centralindia.azurecontainerapps.io/#workspace)** — Choose TradeGate’s standalone SaaS for team review. Deterministic policy and budget checks run at submission and approval. Four-eyes review requires an authorized reviewer other than the submitter. **Approvals are paper-only records and never place or route live broker orders.**
- **[One-line MCP proxy](#30-second-quickstart-optional-1-line-paper-mcp-proxy)** — Wrap a broker MCP server locally with `policy.yaml` risk checks, human approval gates, a latching kill switch and a SHA-256 audit log. TradeGate stores no broker credentials.

**[Optional OIDC sign-in](#team-workspaces-optional-sign-in)** unlocks private workspaces. Owners send one-time invites, assign owner, reviewer, member or viewer roles, and bind verified identities to agent profiles. A dedicated **PostgreSQL 16** database stores workspace records and a tamper-evident SHA-256 audit trail. The hosted app uses HSTS and CSP.

**[Free vs Team Pro](https://tradegate.whitebeach-f6053e4d.centralindia.azurecontainerapps.io/pricing)** · [Privacy](https://tradegate.whitebeach-f6053e4d.centralindia.azurecontainerapps.io/privacy) · [Terms](https://tradegate.whitebeach-f6053e4d.centralindia.azurecontainerapps.io/terms)

Free is active. Team Pro billing stays off unless configured with **Stripe, Razorpay or Paddle**. Optional email invitations and opt-in reviewer alerts support Azure Communication Services (ACS), Resend or SMTP.

![TradeGate — Read-Only In-Browser Order Risk Preflight](docs/assets/tradegate-preflight.png)

> **Scope and limitations:** TradeGate enforces execution safety and auditability; it contains no trading strategies, alpha models, or return claims. The included built-in broker adapters (`LocalPaperBroker` and `AlpacaPaperBroker`) are paper/sandbox only and refuse live endpoints fail-closed.

## Why TradeGate?

Brokers are shipping native MCP servers with **zero external agent risk caps**, while single-broker wrappers only guard a narrow slice of Alpaca market/limit orders. TradeGate wraps *any* upstream MCP server in one line:

| Capability | **TradeGate v3** | TradeMemory Protocol | Native Broker MCPs (Alpaca / Robinhood / Public) | Raw LLM Agent |
| --- | :---: | :---: | :---: | :---: |
| **1-Line Universal MCP Stdio Proxy** | Yes (6 broker profiles) | Alpaca only | No | No |
| **Brokers Supported** | **Alpaca, Zerodha Kite, IBKR, Hyperliquid, Coinbase, Generic** | Alpaca only | Single broker only | Any |
| **Order Types Covered** | Market, Limit, MOO, Stop/Stop-Limit, Trailing, Replace, Options, Perps | Basic market/limit only | Pass-through | Unchecked |
| **Declarative `policy.yaml` + Presets** | Yes (`alpaca-pdt-safe`, `sebi-retail-guard`, `crypto-perp-anti-liq`, `strict-sandbox`) | Partial | No | Prompt-only (bypassable) |
| **Duplicate 504 Retry Storm Suppression** | Yes (`client_order_id` + fingerprint window) | No | No | No |
| **Human-in-the-Loop (HITL) Soft-Cap Gate** | Yes (`REQUIRE_HUMAN_APPROVAL` + Slack/Telegram/Discord + tokens) | No | No | No |
| **Monotone Binary-Search Auto-Downsize** | Yes | No | No | No |
| **Disk-Latched Kill Switch & OS Writer Lock** | Yes | No | No | No |
| **Tamper-Evident SHA-256 Audit Chain + CLI Verifier** | Yes (`tradegate verify audit.jsonl`) | No | No | No |
| **Zero Broker Credential Storage** | Yes (env passthrough only) | Yes | Broker keys | Full access |
| **Interactive Chaos Agent Arena Web Demo** | Yes (live hosted + `tradegate ui`) | No | No | No |

## Read-Only Cash-Equity Order Preflight (Primary Web Workflow)

Opening `tradegate ui` (or the hosted web app) now lands directly on **Read-Only Order Preflight** — no paper account, login, or broker credentials required:

- **Bring your real holdings CSV:** supports Trading Desk canonical headers (`symbol,quantity,average_price,last_price`) and Zerodha Kite exports (`Instrument,Qty.,Avg. cost,LTP`).
- **Private in-browser preflight:** holdings, cash balances, and proposed orders stay in browser memory; preflight does not persist them in Web Storage or cookies. Local rules and on-device drafting keep your goal here, too. Only the separate opt-in server AI drafting action, when operator-configured, sends your entered goal text and snapshot currency to the server and its model provider.
- **Explicit currency & zero invented inputs:** choose `INR` or `USD` per snapshot and supply your own available cash, optional risk limits, and proposed trade price/quantity.
- **Exact limit comparisons:** preflight compares plain decimals (up to 32 digits on each side of the decimal point) before rounding for display. Quote grouped values such as `"1,234.50"` in CSVs. Rows with shifted columns, ambiguous price/quantity headers or malformed quotes block evaluation.
- **Risk assistant:** enter `cap each holding at 35%, keep ₹20,000 cash` or `cap each holding at 25% and keep $2,000 cash` for the selected currency. Both clauses are required (160 characters total, up to two decimal places). Choose **Preview limits** for deterministic local rules, edit the cap or reserve, then **Apply to this check only & run**. Step 3 still applies: conflicting limits or malformed numbers block the check; truly blank limits are unchecked and blank fees are not deducted. The verdict shows extra precision when rounding would hide a goal breach. Change quantity and explicitly apply again to compare, or **Clear goal** to return to manual checks without losing the CSV. No policy is written.
- **Optional on-device drafting:** try `Limit every position to 35 percent and retain at least $200 in cash` with **Draft with on-device AI**. Requires the browser `LanguageModel` (Prompt API) in a secure context. If the browser offers a model download, **Set up on-device AI** explicitly requests it and shows progress. It may use several GB of data and disk space; cancelling stops the page's setup request, but the browser may continue its download. Setup does not use a goal or run a check. Alternatively, use **Preview limits** with local rules, without downloading anything. Once ready, drafting is a separate click: one cancellable prompt with a 15-second timeout and no cloud fallback. Only the bounded goal text goes to the model. Local rules verify both limits and reject extra instructions, unsupported units or mismatched output. The draft cannot select a profile, grant permissions, record a proposal or decide the verdict.
- **Optional server AI:** a server operator can set `TRADEGATE_AI_BASE_URL` (OpenAI-compatible base, e.g. a loopback `/v1` URL), `TRADEGATE_AI_API_KEY` and `TRADEGATE_AI_MODEL` before starting the UI. Opening the Risk Assistant checks availability without sending a goal. Only when enabled does it show **Send goal and draft with server AI**, which sends the bounded goal and currency to TradeGate and the configured provider. TradeGate does not store or log them; provider retention is governed separately. There is no automatic fallback, and AI returns only a grounded editable draft. Use local rules or on-device AI for goals that must stay on the device.
- **Agent simulation:** select a source and explicitly apply its fixed example profile. Research permits no proposals. Allocation permits buys and sells up to a cumulative $1,000 or ₹1,00,000, with human review from $250 or ₹25,000 per proposal. Trim permits sells only up to $500 or ₹50,000, always with human review. Budgets and review thresholds use the exact decimal quantity × price rounded up to the nearest cent or paise; each input must be a plain decimal of at most 32 characters. Budgets are separate by profile and currency. The agent decision and portfolio verdict are separate; a portfolio breach cannot be overridden. These are simulations, not authenticated approvals, broker limits or execution.
- **Review history:** reruns are free. Only explicitly recording a reviewed proposal counts its gross notional (rounded up to cents/paise, excluding fees); logging a block costs nothing. Use **Start next proposal** to begin another check. Switching away from a profile clears trade and goal fields, not the snapshot or Step 3 limits. The portfolio is not advanced by simulated fills. Only aggregate usage and the latest 20 decision summaries remain in page memory; no raw orders, holdings or goals are logged. Reloading or **Clear All** resets all simulated budgets and history.
- **Bounded & transparent:** long-only cash equities only; evaluates **all remaining post-trade holdings** against single-position caps (distinguishing new, worsened, pre-existing/improving, and cured states without blaming reducing trades), omits fabricated post-trade figures on invalid short sales, uses consistent decimal half-away-from-zero percentage formatting (expanding precision when a real breach would otherwise round to the cap), flags stale results whenever inputs change, and discloses snapshot freshness, fee/slippage assumptions, and unchecked broker risks. Clearly distinguishes an **informational check** from **enforced broker protection**.
- **Separate Paper Sandbox Demo:** the existing Chaos Agent Arena and paper simulation scenarios remain available under the secondary **Paper Sandbox Demo** tab.

## First-Time Developer Workflow (Hosted Demo → Local Paper Verification)

> **Hosted simulation vs. local verification:** The live Chaos Agent Arena web page is an **isolated browser simulation** — it demonstrates TradeGate's deterministic rules, but it does **not** protect your local agent or connect to any live broker. To verify TradeGate on your own machine (100% paper-only, zero credentials, no real orders):

**From published PyPI:**
```bash
pip install tradegate-firewall
tradegate init --preset strict-sandbox
tradegate doctor --config policy.yaml
tradegate demo
```

**From this source checkout (includes the latest paper checks):**
```bash
pip install .
tradegate init --preset strict-sandbox
tradegate doctor --config policy.yaml --verify
```

**What `tradegate doctor --verify` proves locally:**
1. **`valid_paper_order`** — A small paper buy approves and fills in an isolated SQLite `LocalPaperBroker`.
2. **`duplicate_retry_guard`** — Repeating the same `client_order_id` is blocked fail-closed.
3. **`oversized_order_guard`** — An 80%-of-equity buy is blocked, HITL-escalated, or binary-search downsized per your policy (never filled at full size).
4. **`audit_chain_integrity`** — The generated `audit.jsonl` passes `SHA-256` hash-chain verification.

Every `WARN` or `FAIL` prints an explicit **`Fix:`** recovery command (for example, missing/invalid config, a `LIVE` mode policy rejected fail-closed, a latched kill switch, or a tampered `audit.jsonl`). Pass `--json` for CI or script integration.

## 30-Second Quickstart (Optional 1-Line Paper MCP Proxy)

```bash
# 1. Install TradeGate (use `pip install .` from this checkout for `doctor --verify`)
pip install tradegate-firewall

# 2. Generate a curated declarative policy.yaml in 1 second
tradegate init --preset alpaca-pdt-safe
# Other presets: sebi-retail-guard | crypto-perp-anti-liq | strict-sandbox

# 3. Validate policy, environment, kill switch, and audit chain (add `--verify` from source checkout)
tradegate doctor --config policy.yaml

# 4. Optional: wrap a paper/sandbox upstream broker MCP server in 1 line
tradegate proxy --policy policy.yaml --broker-profile alpaca -- uvx alpaca-mcp-server
```

### Drop into Claude Desktop, Cursor, or Windsurf

Replace your raw broker MCP command with `tradegate proxy` — read-only tools (`get_quote`, `get_positions`, `get_watchlist`) pass straight through unchanged, while every order tool is normalized and checked synchronously before it can touch the broker:

```json
{
  "mcpServers": {
    "tradegate-alpaca": {
      "command": "tradegate",
      "args": [
        "proxy",
        "--policy", "./policy.yaml",
        "--broker-profile", "alpaca",
        "--",
        "uvx", "alpaca-mcp-server"
      ],
      "env": {
        "ALPACA_API_KEY": "PK_YOUR_PAPER_KEY",
        "ALPACA_SECRET_KEY": "YOUR_PAPER_SECRET"
      }
    }
  }
}
```

Swap `--broker-profile` for `zerodha` (India NSE/BSE INR + IST hours), `ibkr`, `hyperliquid` (24/7 fractional crypto), `coinbase`, or `generic` (regex/schema auto-detection). TradeGate never stores or logs your broker credentials.

### Cryptographic Audit Verification

Every startup, dry-run check, blocked attack, HITL escalation, approval, fill, and kill-switch transition is appended to `audit.jsonl` with `seq`, `prev_hash`, and `hash = SHA-256(canonical_json(record_without_hash))`, flushed and fsynced. Verify a nonempty log independently (exits `0` for a consistent chain, `1` for unreadable records or a broken chain). Detecting a missing suffix also requires a trusted prior sequence or head hash.

```bash
tradegate verify tradegate_state/audit.jsonl
tradegate verify tradegate_state/audit.jsonl --json
```

### Human-in-the-Loop (HITL) Soft-Cap Approval

Configure `soft_notional_limit` in `policy.yaml` to pause eligible orders above the soft cap with `REQUIRE_HUMAN_APPROVAL`. Optional `hitl_webhook_url` sends a review notification. The `hitl-...` request ID is not itself an approval: an operator calls `approve_hitl` in the same engine process. Approval applies only to the matching order ID, account, instrument, side, strategy, quantity, price and exposure. A dry run does not consume it; an actual reservation does. All hard limits still apply.

For a full walkthrough of the codebase, data flows, Mermaid diagrams, invariants, and extension guide, see **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.

## Architecture

```
AI Agent / MCP Client (Claude Desktop, Cursor, Windsurf, OpenAI Agents, LangGraph)
                    |
                    |  1-Line MCP Stdio Proxy (`tradegate proxy --policy policy.yaml -- ...`)
                    v
         +---------------------+
         |   TradeGate Proxy   |  <-- Read-only tools pass straight through
         |  6 Broker Profiles  |  <-- Order tools normalized to OrderIntent
         +---------------------+
               |          |
               v          v
  +------------------+  +------------------------------------------+
  | DefaultRiskEngine|  | Upstream Broker MCP Server (or Paper DB) |
  |------------------|  |------------------------------------------|
  | 17 gate rules    |  | - Alpaca / Zerodha Kite / IBKR           |
  |  8 sizing rules  |  | - Hyperliquid / Coinbase / Generic MCP   |
  | HITL soft-cap    |  | - Built-in LocalPaperBroker (SQLite)     |
  | Monotone bsearch |  +------------------------------------------+
  | OS writer lock   |
  | Latching KillSw  |
  | SHA-256 audit    |
  +------------------+
```

### Key controls

- **Fail-closed pre-trade engine (`DefaultRiskEngine`):** 17 gate rules (mode, order sanity, restricted lists, exchange hours & holiday calendar, order/account snapshot staleness, duplicate `client_order_id` & fingerprint window, price collar, daily order count, stale open-order reconciliation, unpriced holdings, start-of-day baseline, durable persistence) and 8 monotone sizing rules (per-order notional, daily turnover, no shorting, per-instrument position weight, drawdown/vol-scaled gross exposure, cash + fee buffer, strategy allocation, sector weight).
- **Monotone binary-search downsize:** `allow_downsize=True` finds the largest tradeable increment that satisfies the sizing caps. Fractional steps finer than nine decimal places are rejected rather than rounded. Market buys reserve the buffered price rounded up to the next tick. Minimum-notional and sell-fee checks still apply after sizing.
- **OS single-writer lock:** Holds a non-blocking OS file lock (`msvcrt` on Windows, `fcntl.flock` on POSIX) on `risk_state.json.engine.lock`; a second process targeting the same state file fails closed and rejects every order.
- **Persistent latching kill switch:** Triggered programmatically, by drawdown/daily-loss breaches, by reconciliation failures (e.g., an unapproved or overfilled broker fill), or by dropping a flag file on disk. Deleting the flag file or state file never re-enables trading; clearing requires an explicit operator reset with a reasoned audit entry.
- **Tamper-evident audit chain:** Every startup, dry-run check, decision, fill, close, and kill-switch transition is appended to `audit.jsonl` with `seq`, `prev_hash`, and `hash = SHA-256(canonical_json(record))`, flushed and fsynced. Startup verifies the chain and fails closed on edits, deletions, reordering, or truncation.

## Installation

Requires Python 3.12+.

```bash
# Core risk engine + local SQLite paper broker + CLI
pip install -e .

# With MCP server and Alpaca Paper adapter
pip install -e ".[all]"

# Development & test suite (pytest, hypothesis, ruff)
pip install -e ".[dev]"
```

## Quickstart

Create a starter `tradegate.toml` policy and verify it against an isolated paper account with a known opening balance:

```bash
tradegate init
tradegate doctor --config tradegate.toml --verify
```

Run the reproducible local demo (zero credentials, zero network calls):

```bash
tradegate demo
```

For drop-in wrappers with **TradingAgents**, **LangGraph**, **OpenAI Agents SDK**, and **CrewAI**, see [`examples/`](examples/README.md). Set `TRADEGATE_WEBHOOK_URL` (HTTPS Slack, Discord, Telegram, or JSON webhook) to receive real-time kill-switch and blocked-order alerts.

Sample output captured directly from `tradegate demo` on Windows (Python 3.12.10):

```text
TradeGate Execution Firewall - Reproducible Local Demo
====================================================================
[1] valid_guarded_buy -> APPROVED_AND_FILLED (51.742 ms, hash=a67b6d724b0c)
    BUY 50 AAPL filled @ $200.04 (fees $5.00)
[2] duplicate_client_order_id -> BLOCKED (15.927 ms, hash=254f3ebe4cdb)
    duplicate: client_order_id 'demo-ord-001' was already approved
[3] oversized_monotone_downsize -> DOWNSIZED_AND_FILLED (35.749 ms, hash=e55e4d5fc87b)
    Requested 200 MSFT -> downsized to 49 (downsized 200 -> 49: order notional: 81600.00 exceeds cap 19998.60; position weight: US:MSFT would be 81.61% of equity (max 20.00%))
[4] stale_account_snapshot -> BLOCKED (13.992 ms, hash=bf8cdfcecaaa)
    account snapshot: 720s old (max 300s)
[5] unpriced_holding_valuation -> BLOCKED (14.951 ms, hash=36581126ea30)
    valuation: no price for held US:UNPRICED; buys blocked until all holdings are priced
[6] exchange_holiday_rejection -> BLOCKED (4.082 ms, hash=d5ddaf51f202)
    market hours: US is closed on 2026-07-03 (non-trading day)
[7] unapproved_fill_latches_kill_switch -> LATCHED_AND_BLOCKED (28.237 ms, hash=7e8a08aa7514)
    kill switch active: reconciliation failure on rogue-unapproved-999: fill for an order this engine never approved; reconcile with the broker before resetting
[8] sha256_audit_tamper_detection -> VERIFIED_AND_TAMPER_CAUGHT (13.682 ms, hash=7e8a08aa7514)
    Intact chain: 14 records OK (tail 7e8a08aa7514...); tampered copy caught: record 14: content hash mismatch (edited?)
--------------------------------------------------------------------
Measured wall-clock latency (8 scenarios): median=15.439 ms | p95=51.742 ms | max=51.742 ms
```

*(Latency includes full durable fsync of state JSON, SQLite paper execution, and SHA-256 audit log writes on local disk; actual values vary by machine and filesystem.)*

Verify any audit log independently (exits `0` if intact, `1` on any tamper or missing file):

```bash
tradegate verify-audit path/to/audit.jsonl
```

## Interactive Web UI

**Live Hosted Sandbox (always-warm, zero login):** [tradegate.whitebeach-f6053e4d.centralindia.azurecontainerapps.io](https://tradegate.whitebeach-f6053e4d.centralindia.azurecontainerapps.io) — hosted on Azure Container Apps (`minReplicas=1`, auto-scaling up to `5` replicas, isolated multi-session sandbox up to `256` concurrent sessions).

Launch the local interactive execution firewall desk in your browser (zero extra dependencies, zero network calls, 100% backed by `TradeGateway`, `DefaultRiskEngine`, `LocalPaperBroker`, `KillSwitch`, and fsynced `audit.jsonl`):

```bash
tradegate ui
# Persistent local state dir:
tradegate ui --host 127.0.0.1 --port 8790 --state-dir ./var/ui-sandbox --no-browser
# Multi-visitor isolated hosted mode (one sandbox per browser visitor):
tradegate ui --host 0.0.0.0 --port 8790 --no-browser --multi-session
```

Or run the included non-root container (`Dockerfile`) on Render, Fly.io, Railway, or Docker:

```bash
docker build -t tradegate .
docker run -p 8790:8790 tradegate
```

For a hosted UI, set these optional environment variables before starting `tradegate ui`:

- `PUBLIC_BASE_URL` sets the canonical URL, social preview URLs and sitemap location. It defaults to `https://tradegate.whitebeach-f6053e4d.centralindia.azurecontainerapps.io`. Use an absolute HTTP(S) URL without credentials, a query or a fragment. Trailing slashes are removed; invalid values log a warning and use the default.
- `GOOGLE_SITE_VERIFICATION` is the **public content value** from the Google Search Console HTML tag, not the entire tag. Leave it unset to omit verification metadata.

`/robots.txt` points to `/sitemap.xml` and asks crawlers to skip `/api/`, `/auth/` and `/healthz`. Only the preflight landing page is listed. Both files and the self-hosted `/og-image.svg` preview are served without opening a sandbox session.

The separate **Paper Sandbox** tab provides an isolated `$100,000` paper account (`AAPL`, `MSFT`, `NVDA`, `SPY`, 20% position/order cap, 5% price collar, 300s snapshot staleness cap, NYSE holidays, `allow_downsize=true`) with:

- **8 live attack & failure triggers** (valid buy, duplicate retry block, oversized monotone binary-search downsize, **indirect prompt-injection hijack blocked by 5% price collar**, stale snapshot block, NYSE holiday block, rogue fill kill-switch latch, and 1-byte SHA-256 tamper check) plus an 8-step sequence runner.
- **Live Risk Policy Editor (`Policy`)**: Edit position/order/gross caps, daily order limit, `allow_downsize`, and blocked symbols live — reloads `DefaultRiskEngine` against the same positions, kill switch, and SHA-256 hash chain.
- **Self-Serve Verification & MCP Kit (`Export .jsonl` / `Connect MCP`)**: Download the raw on-disk `audit.jsonl` to run `tradegate verify-audit` locally, and copy ready-to-paste configurations for MCP clients such as Claude Desktop and Cursor.
- **Custom order ticket**, real-time exposure/weight gauges, operator kill-switch trip/release controls, non-allocating `/healthz` & `/api/metrics` telemetry endpoints, and one-click sandbox reset.

## Team Workspaces (Optional Sign-In)

The **Team Workspace** tab adds optional signed-in team governance for AI trading agents. It is **off by default**. Without configuration, the anonymous Order Preflight, Paper Sandbox, CLI and MCP server work exactly as before, and `/api/account` reports `{"enabled": false, "authenticated": false}`.

When it is enabled, a signed-in owner can:

- create a private workspace, invite teammates with one-time links, and assign or revoke the **owner**, **reviewer**, **member** or **viewer** roles;
- define agent profiles (allowed sides, allowed or blocked symbols, per-order cap, notional budget) and bind **verified signed-in identities** to them. An `agent_id` alone is never trusted.

Bound members submit explicit **paper-only** proposals. TradeGate evaluates each one deterministically against the workspace and agent policy and the remaining budget. Use ASCII symbols, whole quantities and plain decimal prices with up to four decimal places. Policy checks reuse the existing `AgentRoleConfig` validation and only ever tighten limits. An explicit empty `allowed_symbols` array allows no symbols; `null` means any symbol not blocked.

A **different** reviewer or owner then approves or rejects the proposal:

- Self-approval is refused.
- Approval re-runs the checks.
- The budget is derived from approved proposals, so retries and double clicks can never double-debit it.
- Every action is appended to a per-workspace SHA-256 hash-chained audit trail, which you can verify and export.
- Reviewers get in-app notifications. The queue includes all pending work, even if it predates the latest 100 records. The badge counts all unread notifications, not just the 50 shown.

Each account also has onboarding, synced preferences, an export, "sign out everywhere", confirmed workspace deletion and confirmed account deletion. Optional, off-by-default usage counts (account-linked active days plus unlinked action totals) and a feedback form are also available.

**Approving a proposal records a decision. It never places, routes or connects to an order, and workspaces are never wired to a broker.** Holdings, preflight inputs, sandbox state and broker credentials stay local. Only what you explicitly type into the workspace is stored. The page does not even contact the account API until you open the Team Workspace tab.

Install the optional extra and register **one OpenID Connect app for TradeGate** with your identity provider. Use the authorization-code flow with a confidential client and the redirect URI `<SAAS_PUBLIC_ORIGIN>/auth/callback`. TradeGate keeps its own client registration, host-only session cookie and dedicated database.

```bash
pip install -e ".[saas]"          # Authlib, httpx, SQLAlchemy, psycopg
export SAAS_ENABLED=1
export SAAS_OIDC_ISSUER="https://login.example.com/tenant/v2.0"   # exact issuer from discovery
export SAAS_OIDC_CLIENT_ID="..."
export SAAS_OIDC_CLIENT_SECRET="..."
export SAAS_PUBLIC_ORIGIN="https://tradegate.example.com"        # exact external origin, no path
export SAAS_DATABASE_URL="postgresql://user:pass@db.example.com/tradegate"   # dedicated database
tradegate saas migrate            # optional: the server also migrates at startup
tradegate ui --host 0.0.0.0 --no-browser --multi-session
```

| Variable | Notes |
| --- | --- |
| `SAAS_ENABLED` | Must be exactly `1`. Any other value keeps sign-in off. |
| `SAAS_OIDC_ISSUER` | HTTPS issuer. HTTP is only accepted for loopback test providers. Compared verbatim: discovery must report exactly the same string (including any trailing slash). Discovery endpoints must be HTTPS unless both the issuer and the endpoint are loopback. |
| `SAAS_OIDC_CLIENT_ID` / `SAAS_OIDC_CLIENT_SECRET` | TradeGate's own confidential client registration. The token request uses `client_secret_basic`, or `client_secret_post` if that is all the provider advertises; providers offering neither are refused. |
| `SAAS_PUBLIC_ORIGIN` | Must use HTTPS except on loopback development hosts (`localhost`, `*.localhost` such as `http://tradegate.localhost:8790`, `127.0.0.1`). Used for the exact redirect URI and the same-origin check on writes. |
| `SAAS_DATABASE_URL` | Use `postgresql://…` in hosted deployments. `sqlite:///path` is fine for a single host. In-memory databases are refused. |

If the configuration is partial or invalid, the server logs only the **names** of the problem variables and keeps sign-in disabled. It never falls back to a simulated sign-in or to in-memory storage.

The hosted Paper Sandbox is separate from team records. Sign-in-enabled servers and non-loopback binds automatically isolate each browser with a sliding idle timeout. `--state-dir` is for single-user, loopback-only use without sign-in. A preview or a resting limit order has **zero executed shares** until a paper fill is reported.

**Security model**

Sign-in:

- Authorization-code flow with PKCE (S256) via Authlib.
- `state` is one-use, bound to the browser and expires after 10 minutes.
- The ID token is verified for its signature against the provider's JWKS, plus issuer, audience, expiry, issued-at and nonce. An unknown signing key triggers one JWKS refresh, so provider key rotation needs no restart; keys the provider no longer publishes are rejected.

Sessions:

- Sessions are random server-side tokens; only their SHA-256 hash is stored.
- They expire after 12 hours idle or 7 days absolute, are rotated at sign-in and can be revoked, including from every device at once.
- The cookie is `__Host-tg_account`: `HttpOnly; Secure; SameSite=Lax; Path=/`, host-only with no `Domain`.

Requests and data:

- Every signed-in write requires the exact `Origin` and a per-session `X-CSRF-Token`. Billing callbacks use provider signatures instead of browser cookies.
- Responses are `no-store`.
- Users are keyed by the verified issuer, subject and product. Every query is scoped and authorized on the server by workspace membership and role.
- Logs never include tokens, cookies, claims or configuration values.

Usage counts:

- Opt-in only (off by default).
- Each active day is stored linked to the account's internal ID (not its name or email) so distinct active and returning accounts can be counted. Per-day counts of meaningful actions are stored without any account link.
- They never include symbols, amounts, order details, names or email addresses.
- Turning usage sharing off or deleting an account removes its linked active days. Unlinked action totals remain.

Operator commands (these read only `SAAS_DATABASE_URL`):

```bash
tradegate saas migrate                 # create/upgrade schema (versioned, refuses newer schemas)
tradegate saas metrics --days 28       # aggregate opt-in active/returning counts, no identities
tradegate saas feedback --limit 50     # recent in-app feedback text, no identities
```

**Local try-out with the bundled test provider** (development only, issues identities without a password):

```bash
pip install -e ".[dev]"
python tests/fake_oidc.py --port 9400 --client tradegate:dev-secret:http://localhost:8790/auth/callback
# in another shell
SAAS_ENABLED=1 SAAS_OIDC_ISSUER=http://127.0.0.1:9400 SAAS_OIDC_CLIENT_ID=tradegate \
SAAS_OIDC_CLIENT_SECRET=dev-secret SAAS_PUBLIC_ORIGIN=http://localhost:8790 \
SAAS_DATABASE_URL=sqlite:///var/saas.sqlite3 tradegate ui --no-browser
# open http://localhost:8790/#workspace ; switch the next identity with http://127.0.0.1:9400/subject?name=bob
```

Use `http://localhost`, not `127.0.0.1`, so browsers accept the `Secure` cookie without TLS. Optionally use `http://tradegate.localhost:8790` instead: it is simply a local loopback host name, and browsers treat `*.localhost` as a secure context, so the `Secure` cookie also works there without TLS. Use a separate browser profile or a private window for the second identity.

**Limits**

- Workspace records are governance records only. There is no order execution, no market data and no live broker connection.
- The default test suite uses disposable SQLite. `tests/test_saas_concurrency.py` also runs every case against Postgres when `TRADEGATE_TEST_POSTGRES_URL` (or `SAAS_TEST_POSTGRES_URL`) names a **disposable** database: it drops all workspace tables before and after each test. CI runs it against a `postgres:16` service. It covers competing decisions, concurrent approvals against one budget, role changes and revocations racing approvals, duplicate submits and one-use login state.
- Removing an agent binding withdraws only that member's pending proposals for that profile and clears their review alerts. Approval re-checks, in the same transaction, that the submitter is still an active member with a submitting role and still bound to the profile. Earlier approvals are never changed.
- In-app notifications refresh about every 30 seconds. Email is optional and disabled by default.
- Display names are chosen by each user and are visible to members of the workspaces they join.
- Workspace deletion retains a minimal receipt with the event count and final audit hash. Shared workspace history shows a deleted account as "Deleted account". Account deletion removes local subscriptions but not unlinked billing event IDs. Cancel provider renewal **before** deleting your account.

### Hosted plans, privacy and billing

TradeGate is standalone: use a dedicated database, OIDC registration, billing account or project, webhook secrets and mail credentials. The footer and sitemap link to `/pricing`, `/privacy` and `/terms` even without sign-in. Set `SAAS_SUPPORT_EMAIL` (default `harshkedia600@gmail.com`). Review the policy text, monthly list prices **₹999 / US$12** and 14-day refund policy before accepting payments. Configure the matching recurring price and currency at the provider; checkout shows the actual amount and taxes. Support handles refund requests manually.

| Plan | Owned workspaces | Active members per workspace | Agent profiles per workspace |
| --- | ---: | ---: | ---: |
| Free | 1 | 3 | 2 |
| Team Pro | 20 | 50 | 25 |
| Billing off (default) | 20 | 100 | 50 |

Both tiers include in-app approvals and account export. An active Pro owner enables Pro workspace limits, email invites, opted-in review emails and the full verifiable SHA-256 audit export for that workspace. Owners count as members; archived profiles count toward limits. Downgrades never erase records. When billing is off, the original limits and full exports remain available, and mail can be configured separately.

Enable sign-in first. Back up the database and run `tradegate saas migrate` (v2, also run at startup). Set `BILLING_ENABLED=1`, select **one** `BILLING_PROVIDER` and supply its variables from a secret store:

| Provider | Required configuration | Provider setup |
| --- | --- | --- |
| `stripe` | `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`, `STRIPE_PRICE_ID` | Create a recurring price, enable the Billing Portal and subscribe to `customer.subscription.created`, `.updated`, `.deleted`, `.paused`, `.resumed`. |
| `razorpay` | `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`, `RAZORPAY_PLAN_ID` | Create a monthly plan and subscribe to subscription lifecycle events. Checkout creates a 120-cycle subscription. Use **Cancel at period end** in Account; there is no hosted portal in this integration. |
| `paddle` | `PADDLE_API_KEY`, `PADDLE_WEBHOOK_SECRET`, `PADDLE_PRICE_ID` | Set `PADDLE_ENV=sandbox` for testing (`live` by default). Configure an approved TradeGate payment link with Paddle Checkout, transaction, portal-session and subscription permissions, and `subscription.*` lifecycle events. |

Register `POST https://<tradegate-host>/api/billing/webhook/<provider>` using the selected lowercase name. Forward the unmodified body and signature headers; do not log payloads, checkout links, or cookies. Use provider test credentials and test deliveries first. With invalid configuration payments are unavailable and an explicitly enabled deployment applies Free limits. Only signed subscription events grant Pro, never the return redirect. Check **Account → Plan & billing** after checkout. Cancel renewal there; access lasts through the paid period. Reconcile provider subscriptions before switching providers, prices or environments. No billing action places a trade.

### Transactional email

Verify the sending domain and set `EMAIL_FROM` to a single address, then choose `EMAIL_PROVIDER`:

- `acs`: `ACS_EMAIL_CONNECTION_STRING` in `endpoint=https://<resource>.communication.azure.com;accesskey=<base64>` format, with the verified sending domain linked to Azure Communication Services.
- `resend`: `RESEND_API_KEY` with sending access to the verified domain.
- `smtp`: `SMTP_HOST`, `SMTP_USERNAME`, `SMTP_PASSWORD`, optional `SMTP_PORT` (587) and `SMTP_TLS` (1). Uses STARTTLS or implicit TLS on port 465. Plaintext (`0`) is restricted to a local test server.

Save an address in Account, then **Send test email** (three attempts per account per server process per hour). Review alerts require separate opt-in. A workspace owner can optionally send a one-time invite link by email. It is a bearer link, not proof of the recipient's identity. Delivery runs after commit in a bounded, best-effort queue, not a durable outbox. Use in-app notifications and the copyable invite if mail fails.

### Custom domain and branded Microsoft Entra External ID

1. Point a dedicated hostname at your TLS reverse proxy, provision its certificate and redirect HTTP to HTTPS. Set `PUBLIC_BASE_URL` and `SAAS_PUBLIC_ORIGIN` to the same HTTPS origin. Replace inbound `X-Forwarded-Proto` at the trusted proxy. HSTS applies for one year **including subdomains**; ensure those hosts support HTTPS first. Keep `TRADEGATE_FRAME_ANCESTORS` unset for default frame denial.
2. In a TradeGate Entra **external tenant**, register a **Web** application with exactly `https://<tradegate-host>/auth/callback`. Keep implicit grants disabled. Add the application to a sign-up/sign-in user flow, configure sign-in methods and apply TradeGate logo, colors and text under Company branding.
3. If using a branded identity hostname, verify its domain in the external tenant and configure the [custom URL domain](https://learn.microsoft.com/entra/external-id/customers/how-to-custom-url-domain). Set `SAAS_OIDC_ISSUER` to the exact tenant-specific `issuer` in discovery, not a guessed hostname or `common`. Verify `<issuer>/.well-known/openid-configuration` works and reports that issuer verbatim. Use `SAAS_OIDC_CLIENT_ID` and the secret **value** in `SAAS_OIDC_CLIENT_SECRET`; rotate it before expiry. TradeGate needs no Graph mail permissions.
4. Restart, verify the sign-in redirect and branded user flow, test logout and confirm `/api/account` is unauthenticated. Keep the bundled test issuer off public hosts.

## MCP Server

Install the MCP extra and start the stdio server backed by the local SQLite paper sandbox:

```bash
pip install ".[mcp]"
tradegate mcp --state-dir ./var/tradegate --broker local --initial-cash 100000
```

Or backed by Alpaca Paper Trading (strictly allowlisted to `https://paper-api.alpaca.markets`):

```bash
export ALPACA_API_KEY="PK..."
export ALPACA_SECRET_KEY="..."
tradegate mcp --state-dir ./var/tradegate --broker alpaca-paper
```

### Exposed MCP tools

| Tool | Purpose |
| --- | --- |
| `check_order` | Dry-run pre-trade evaluation returning `approved`, `adjusted_quantity`, `reasons`, `warnings`, `audit_hash` without reserving cash or consuming `client_order_id`. |
| `submit_guarded_order` | Idempotent `client_order_id` check under single-writer lock, risk evaluation, broker submission, and fill/rejection reconciliation. |
| `get_agent_status` | Read-only role permissions, persisted session budget usage, and recent audited decisions for a configured agent. |
| `get_portfolio_risk` | Current equity, cash, high-water mark, drawdown, gross exposure, daily return, positions, and kill-switch state. |
| `verify_audit_chain` | Verifies SHA-256 hash chain integrity of `audit.jsonl` from genesis to latest sequence. |
| `trip_kill_switch` | Latches the emergency kill switch active with `reason` and `actor` logged to the hash chain. |
| `release_kill_switch` | Clears a latched kill switch with an explicit operator `reason` (>= 5 chars) and `actor`. |

Submitted paper orders use the adapter's marks, not caller estimates. Use `reference_price` only for `check_order` previews. Set `TRADEGATE_PRICES` for the local paper adapter. An explicit `--initial-cash 0` starts a new account with zero cash; reopening an existing SQLite account preserves its balance and currency.

To enforce per-agent governance in the paper gateway, add the [`agents` policy block](docs/agent-policy.example.yaml) and pass a configured `agent_id` to order tools. An empty `allowed_sides` list is read-only. Caps, symbols, and human review tighten existing global checks. Approved submission reservations debit durable session budgets; dry runs and duplicate retries do not. For a per-agent MCP entry point, bind the profile with `TRADEGATE_AGENT_ID`; an ID by itself is not authentication. See the [architecture notes](docs/ARCHITECTURE.md#agent-governance-in-the-python-gateway) for approval and session semantics.

### Example configuration for MCP clients that use `mcpServers`

```json
{
  "mcpServers": {
    "tradegate": {
      "command": "tradegate-mcp",
      "env": {
        "TRADEGATE_STATE_DIR": "./var/tradegate",
        "TRADEGATE_BROKER": "local",
        "TRADEGATE_INITIAL_CASH": "100000",
        "TRADEGATE_PRICES": "{\"AAPL\": \"200.00\", \"MSFT\": \"400.00\"}"
      }
    }
  }
}
```

## Configuration

Risk configs are validated with Pydantic v2 (`extra="forbid"`, frozen models) from TOML, JSON, or optional YAML (`tradegate[yaml]`):

```toml
version = 1
allowed_modes = ["PAPER"]

[limits]
max_position_weight = "0.20"
max_gross_exposure = "1.00"
max_order_pct_equity = "0.20"
max_orders_per_day = 50
price_collar_pct = "0.05"
allow_downsize = true

[portfolio]
timezone = "America/New_York"
daily_loss_limit_pct = "0.03"
daily_loss_action = "block_buys"

[paths]
state_path = "var/risk_state.json"
audit_log_path = "var/audit.jsonl"
kill_switch_state_path = "var/kill_switch.json"
kill_switch_flag_path = "var/KILL"
```

## Development

```bash
ruff check src tests
pytest -v
tradegate demo
```

## Limitations

- **Paper/sandbox only:** Not designed or authorized for live capital routing. `AlpacaPaperBroker` refuses any URL other than `https://paper-api.alpaca.markets`, and `LocalPaperBroker` refuses `TradingMode.LIVE`.
- **Long-only cash model:** Short positions and margin borrowing are rejected by design.
- **Single-host locking:** Single-writer exclusion uses OS advisory/byte-range file locks on a local filesystem; multi-host active-active deployments are out of scope.
- **Team workspaces are records, not execution:** Approved workspace proposals are never sent to a broker. See [Team Workspaces](#team-workspaces-optional-sign-in) for hosting limits.
- **Market data:** TradeGate does not ship a live market-data feed. Callers supply reference prices (or configure marks on `LocalPaperBroker`); missing prices for held positions fail closed on buys.

## License

MIT — see [LICENSE](LICENSE).
