# TradeGate

<!-- mcp-name: io.github.hkedia08/tradegate -->

[![PyPI](https://img.shields.io/pypi/v/tradegate-firewall)](https://pypi.org/project/tradegate-firewall/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**[Open Order Preflight](https://hkedia08-tradegate.hf.space/) to check a proposed trade against your real holdings CSV.** No login required. This read-only check runs in your browser. It does not upload your holdings, place orders or enforce limits at your broker.

Choose a file or [paste the sample CSV](#read-only-cash-equity-order-preflight), select USD or INR, enter cash and a proposed trade, then choose **Run Read-Only Preflight**. Add a limit to see which holdings would breach it.

- **Paper Sandbox** uses a separate simulated account, not your CSV. [Run the paper gateway locally](#local-paper-quickstart) without broker credentials, or add the `mcp` extra for [seven local tools](#mcp-server).
- **[Team Workspaces](#team-workspaces-optional-sign-in)** require sign-in on a separate deployment. Approval requires a different authorized reviewer and records a decision, not an order.

**Beyond native broker controls:** The local gateway can block an agent's `$200` paper buy when only `$100` remains in its [session budget](docs/ARCHITECTURE.md#agent-governance-in-the-python-gateway), even if the account has enough buying power.

[Watch the 54-second launch demo](https://youtu.be/sjqy-Yw7o90) · [Plans](https://hkedia08-tradegate.hf.space/pricing) · [Privacy](https://hkedia08-tradegate.hf.space/privacy) · [Terms](https://hkedia08-tradegate.hf.space/terms)

## Local paper quickstart

For an installed release, use **Python 3.12+** in a fresh virtual environment and an empty directory. These commands use an isolated SQLite paper account and work with 0.3.0 and later.

```bash
python -m pip install --upgrade tradegate-firewall
tradegate init --preset strict-sandbox
tradegate doctor --config policy.yaml --verify
tradegate demo --keep-dir demo
tradegate verify demo/audit.jsonl
```

`doctor --verify` checks a paper fill, duplicate retry, oversized order and audit integrity against an isolated copy of the policy. Follow any `Fix:` guidance it prints, or add `--json` for automation. `demo` runs eight synthetic scenarios under its own fixture policy; `--keep-dir` retains its audit log and state. Verification checks the chain, not whether every trading decision was correct.

To open the local web app, run `tradegate ui` (default: `http://127.0.0.1:8790/`).

### Published package, source and hosted app

- **[PyPI](https://pypi.org/project/tradegate-firewall/) / [GitHub releases](https://github.com/hkedia08/tradegate/releases):** Releases since 0.3.0 include Order Preflight, Paper Sandbox, `doctor --verify`, the stdio proxy and the seven-tool local MCP server (install the `mcp` extra). Run `python -m pip show tradegate-firewall` to see which version you have. 0.3.0 does not include the `saas` extra or `tradegate saas`.
- **Version 0.4.0:** Adds retry results with the original-order outcome, stricter CSV checks, Trading Desk file name currency and date checks, and `tradegate export-preflight`. A version is available only once it appears on PyPI or the [releases page](https://github.com/hkedia08/tradegate/releases). From the repository root, `python -m pip install .` installs the current source. Use `python -m pip install ".[saas]"` for Team Workspaces with your own OIDC provider and database.
- **[Hosted app](https://hkedia08-tradegate.hf.space/):** The Hugging Face Space opens on browser preflight with sign-in off. Its [MCP setup kit](https://hkedia08-tradegate.hf.space/api/mcp-config) generates local configuration, not a remote MCP server. The separate Azure workspace can run a different version. [Check the build](#interactive-web-ui) before relying on a source change on either host.

### Reading a blocked retry (0.4.0 and later)

The separate retry and original-order results require **0.4.0 or later**; 0.3.0 does not show them. Run `tradegate ui`. In a fresh **Paper Sandbox → Suite (8)**, choose **Normal Buy Order**, then **Double-Click / Retry Bug**. The first order fills 50 AAPL shares. **Retry blocked** means this attempt added no fill; it did not cancel the original. On the first screen, **Try a bot retry example** runs a similar paper-only retry storm when you click it; it needs no CSV or sign-in.

When `submit_guarded_order` returns `retry_blocked: true`, check `original_order.outcome` and the accompanying `evidence` and `guidance`:

| Original order | What the evidence shows |
| --- | --- |
| **Filled** (`FILLED`) | Reconciled fills cover the full approved quantity, which may be smaller than requested. |
| **Not filled** (`NOT_FILLED`) | The paper broker explicitly rejected the original and no fill was reconciled. |
| **Unknown** (`UNKNOWN`) | The evidence is incomplete or doesn't match. A partial fill, an open order or a lost acknowledgement can all leave the outcome unknown. |

A timeout can happen **after** a fill. Do not resubmit an unknown order. Check the paper broker's history using the original `client_order_id`; `submitted: false` on the retry says nothing about the first attempt.

## Read-Only Cash-Equity Order Preflight

In [Order Preflight](https://hkedia08-tradegate.hf.space/) or `tradegate ui`, choose **Paste CSV** and try this synthetic snapshot:

```csv
symbol,quantity,average_price,last_price
AAPL,2,180.00,200.00
```

Choose USD, enter `500` cash and check a buy of `1` AAPL at `200`. With fees blank, remaining cash is **$300.00**. With no custom limits, there is no pass verdict. Set **Max Single-Position (%)** to `66` and run again: AAPL would be **66.67%** of the portfolio (`$600` of `$900`), above the cap.

> [!WARNING]
> 0.3.0 and older hosted builds can accept shifted columns, ambiguous price headers or overlong numbers and give misleading results. For those safeguards, use 0.4.0 or later, current source or a [verified deployment](#interactive-web-ui). Quote grouped numbers such as `"1,234.50"`.

For an offline copy, run `tradegate export-preflight -o tradegate-preflight.html` from 0.4.0 or later. Add `--revision $(git rev-parse HEAD)` to record the source commit. The command creates a new file without overwriting one and prints its SHA-256. Open the file directly in a browser: it embeds the preflight engine, controller and styles, blocks network requests and omits AI, accounts and the sandbox. The banner shows the version, revision if recorded, and engine hashes. Use **Clear All** to erase inputs.

![TradeGate — Read-Only In-Browser Order Risk Preflight](docs/assets/tradegate-preflight.png)

<details>
<summary>CSV formats, privacy, risk assistant and simulated agents</summary>

- **Bring your real holdings CSV:** supports Trading Desk canonical headers (`symbol,quantity,average_price,last_price`) and Zerodha Kite exports (`Instrument,Qty.,Avg. cost,LTP`).
- **Trading Desk file names are hints, not proof:** while an unchanged `holdings-INR-YYYY-MM-DD.csv` or `holdings-USD-YYYY-MM-DD.csv` file is loaded, choosing the other currency blocks the check. The file name never fills in the snapshot timestamp; without one, the result says freshness is unverified and is not shown green. If you enter a timestamp on a different local calendar date, the result shows both dates beside the verdict, labels them conflicting and never shows a green all-clear; re-export from the Trading Desk or correct the timestamp. Renamed, edited or pasted CSVs skip these name checks.
- **Private in-browser preflight:** holdings, cash balances, and proposed orders stay in browser memory; preflight does not persist them in Web Storage or cookies. Local rules and on-device drafting keep your goal here, too. Only the separate opt-in server AI drafting action, when operator-configured, sends your entered goal text and snapshot currency to the server and its model provider.
- **Explicit currency & zero invented inputs:** choose `INR` or `USD` per snapshot and supply your own available cash, optional risk limits, and proposed trade price/quantity.
- **Exact limit comparisons:** preflight compares plain decimals (up to 32 digits on each side of the decimal point) before rounding for display. Quote grouped values such as `"1,234.50"` in CSVs. In current source, rows with shifted columns, ambiguous price/quantity headers or malformed quotes block evaluation (see the warning above for older builds).
- **Risk assistant:** enter `cap each holding at 35%, keep ₹20,000 cash` or `cap each holding at 25% and keep $2,000 cash` for the selected currency. Both clauses are required (160 characters total, up to two decimal places). Choose **Preview limits** for deterministic local rules, edit the cap or reserve, then **Apply to this check only & run**. Step 3 still applies: conflicting limits or malformed numbers block the check; truly blank limits are unchecked and blank fees are not deducted. The verdict shows extra precision when rounding would hide a goal breach. Change quantity and explicitly apply again to compare, or **Clear goal** to return to manual checks without losing the CSV. No policy is written.
- **Optional on-device drafting:** try `Limit every position to 35 percent and retain at least $200 in cash` with **Draft with on-device AI**. Requires the browser `LanguageModel` (Prompt API) in a secure context. If the browser offers a model download, **Set up on-device AI** explicitly requests it and shows progress. It may use several GB of data and disk space; cancelling stops the page's setup request, but the browser may continue its download. Setup does not use a goal or run a check. Alternatively, use **Preview limits** with local rules, without downloading anything. Once ready, drafting is a separate click: one cancellable prompt with a 15-second timeout and no cloud fallback. Only the bounded goal text goes to the model. Local rules verify both limits and reject extra instructions, unsupported units or mismatched output. The draft cannot select a profile, grant permissions, record a proposal or decide the verdict.
- **Optional server AI:** a server operator can set `TRADEGATE_AI_BASE_URL` (OpenAI-compatible base, e.g. a loopback `/v1` URL), `TRADEGATE_AI_API_KEY` and `TRADEGATE_AI_MODEL` before starting the UI. Opening the Risk Assistant checks availability without sending a goal. Only when enabled does it show **Send goal and draft with server AI**, which sends the bounded goal and currency to TradeGate and the configured provider. TradeGate does not store or log them; provider retention is governed separately. There is no automatic fallback, and AI returns only a grounded editable draft. Use local rules or on-device AI for goals that must stay on the device.
- **Agent simulation:** select a source and explicitly apply its fixed example profile. Research permits no proposals. Allocation permits buys and sells up to a cumulative $1,000 or ₹1,00,000, with human review from $250 or ₹25,000 per proposal. Trim permits sells only up to $500 or ₹50,000, always with human review. Budgets and review thresholds use the exact decimal quantity × price rounded up to the nearest cent or paise; each input must be a plain decimal of at most 32 characters. Budgets are separate by profile and currency. The agent decision and portfolio verdict are separate; a portfolio breach cannot be overridden. These are simulations, not authenticated approvals, broker limits or execution.
- **Review history:** reruns are free. Only explicitly recording a reviewed proposal counts its gross notional (rounded up to cents/paise, excluding fees); logging a block costs nothing. Use **Start next proposal** to begin another check. Switching away from a profile clears trade and goal fields, not the snapshot or Step 3 limits. The portfolio is not advanced by simulated fills. Only aggregate usage and the latest 20 decision summaries remain in page memory; no raw orders, holdings or goals are logged. Reloading or **Clear All** resets all simulated budgets and history.
- **Bounded & transparent:** long-only cash equities only; evaluates **all remaining post-trade holdings** against single-position caps (distinguishing new, worsened, pre-existing/improving, and cured states without blaming reducing trades), omits fabricated post-trade figures on invalid short sales, uses consistent decimal half-away-from-zero percentage formatting (expanding precision when a real breach would otherwise round to the cap), flags stale results whenever inputs change, and discloses snapshot freshness, fee/slippage assumptions, and unchecked broker risks. Clearly distinguishes an **informational check** from **enforced broker protection**.
- **Separate Paper Sandbox:** The Chaos Agent Arena and paper simulation scenarios are available under the **Paper Sandbox** tab.

</details>

## Optional paper MCP proxy

The proxy wraps a separate stdio MCP server. It checks calls recognized by the chosen broker profile against `policy.yaml` using a shadow portfolio. Unrecognized tools pass through, so review the upstream tool list and verify that the upstream is **paper/sandbox-only** before connecting it. A TradeGate policy cannot change or verify an arbitrary upstream account's mode.

This optional launch example uses `uvx` and the separate [Alpaca MCP server](https://github.com/alpacahq/alpaca-mcp-server). Use another fresh directory and set `ALPACA_PAPER_TRADE=true` with paper-only credentials before launching. Check compatibility with the upstream version and tools you actually expose; for a credential-free path, use the [built-in local MCP server](#mcp-server).

```bash
tradegate init --preset alpaca-pdt-safe
tradegate doctor --config policy.yaml
tradegate proxy --policy policy.yaml --broker-profile alpaca -- uvx alpaca-mcp-server
```

### Drop into Claude Desktop, Cursor, or Windsurf

For clients using `mcpServers`, replace the raw **paper** broker command with `tradegate proxy`. If your desktop client uses a different environment, use absolute paths to the `tradegate` executable and policy file. The sample values are placeholders; keep real credentials outside checked-in config.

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
        "ALPACA_PAPER_TRADE": "true",
        "ALPACA_API_KEY": "PK_YOUR_PAPER_KEY",
        "ALPACA_SECRET_KEY": "YOUR_PAPER_SECRET"
      }
    }
  }
}
```

Other tool-schema profiles are `zerodha`, `ibkr`, `hyperliquid`, `coinbase` and `generic`. They describe how to recognize and normalize calls, not which order types, instruments or venues are supported end to end. Available presets include `sebi-retail-guard`, `crypto-perp-anti-liq` and `strict-sandbox`. Review the preset's market calendar and limits before use; the supplied US and India holiday lists are for 2026.

### Cryptographic Audit Verification

The local risk engine appends startup, check, reservation, reconciliation and kill-switch events to `audit.jsonl` with `seq`, `prev_hash`, and `hash = SHA-256(canonical_json(record_without_hash))`. Verify a nonempty log independently (exit `0` for a consistent chain, `1` for a missing, empty, unreadable or broken log). This is a hash chain, not a digital signature. To detect removal of complete trailing records, compare the result to a trusted saved record count or head hash.

```bash
tradegate verify tradegate_state/audit.jsonl
tradegate verify tradegate_state/audit.jsonl --json
```

### Human-in-the-Loop (HITL) Soft-Cap Approval

Configure `soft_notional_limit` in `policy.yaml` to block forwarding or submission until review when a proposal exceeds the soft cap. Optional `hitl_webhook_url` can send review details to the configured destination. The `hitl-...` request ID is not itself an approval. The Python operator method `approve_hitl` authorizes the matching order in the same engine process; there is no built-in approval command on the proxy or stdio MCP server. A dry run does not consume authorization; a reservation does. All hard limits still apply. Team Workspace approval is a separate record and never authorizes a gateway submission.

For a full walkthrough of the codebase, data flows, Mermaid diagrams, invariants, and extension guide, see **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.

## Architecture

```
Holdings CSV -> browser preflight -> report only
Team proposal -> independent review -> decision record only

Local MCP / Python / Paper Sandbox -> TradeGateway -> risk checks -> paper adapter

Optional stdio proxy -> recognized order calls -> shadow portfolio checks -> paper upstream
                     -> unrecognized calls pass through unchecked
```

### Key controls

- **Fail-closed pre-trade engine (`DefaultRiskEngine`):** 17 gate rules (mode, order sanity, restricted lists, exchange hours & holiday calendar, order/account snapshot staleness, duplicate `client_order_id` & fingerprint window, price collar, daily order count, stale open-order reconciliation, unpriced holdings, start-of-day baseline, durable persistence) and 8 monotone sizing rules (per-order notional, daily turnover, no shorting, per-instrument position weight, drawdown/vol-scaled gross exposure, cash + fee buffer, strategy allocation, sector weight).
- **Monotone binary-search downsize:** `allow_downsize=True` finds the largest tradeable increment that satisfies the sizing caps. Fractional steps finer than nine decimal places are rejected rather than rounded. Market buys reserve the buffered price rounded up to the next tick. Minimum-notional and sell-fee checks still apply after sizing.
- **OS single-writer lock:** Holds a non-blocking OS file lock (`msvcrt` on Windows, `fcntl.flock` on POSIX) on `risk_state.json.engine.lock`; a second process targeting the same state file fails closed and rejects every order.
- **Persistent latching kill switch:** Triggered programmatically, by drawdown/daily-loss breaches, by reconciliation failures (e.g., an unapproved or overfilled broker fill), or by dropping a flag file on disk. Deleting the flag file or state file never re-enables trading; clearing requires an explicit operator reset with a reasoned audit entry.
- **Tamper-evident audit chain:** Startup verifies the persisted chain by default. Broken records fail closed; detecting a removed, otherwise valid suffix requires a trusted prior record count or head hash.

## Installation from source

Requires Python 3.12+.

```bash
# Core risk engine + local SQLite paper broker + CLI
python -m pip install -e .

# With MCP server and Alpaca Paper adapter
python -m pip install -e ".[all]"

# Development & test suite (pytest, hypothesis, ruff)
python -m pip install -e ".[dev]"
```

### Starter TOML policy and Python examples

To use TOML instead of the YAML preset in the [paper quickstart](#local-paper-quickstart):

```bash
tradegate init
tradegate doctor --config tradegate.toml --verify
```

For **TradingAgents**, **LangGraph**, **OpenAI Agents SDK**, and **CrewAI** integration patterns, see [the examples](examples/README.md). Leave `TRADEGATE_WEBHOOK_URL` unset to run the local gateway example without sending webhook alerts.

<details>
<summary>Sample output from the local demo</summary>

One `tradegate demo` run on Windows (Python 3.12.10). Timings are measurements from that run, not latency guarantees:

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

</details>

## Interactive Web UI

The [hosted app](https://hkedia08-tradegate.hf.space/) opens on Preflight; select **Paper Sandbox** for a separate, server-backed simulation. It does not connect to your broker or protect your local agent.

Run the same entry point locally. No extra dependency or external service is needed for Preflight and the paper sandbox:

```bash
tradegate ui
# Persistent local state dir:
tradegate ui --host 127.0.0.1 --port 8790 --state-dir ./var/ui-sandbox --no-browser
```

With `--no-browser`, open `http://127.0.0.1:8790/` yourself. Use the included non-root [Dockerfile](Dockerfile) from the repository root for a containerized, multi-session UI:

```bash
docker build -t tradegate .
docker run --rm -p 127.0.0.1:8790:8790 tradegate
```

To make a deployment verifiable, build with `--build-arg TRADEGATE_BUILD_REVISION=$(git rev-parse HEAD)`; `/healthz` then reports the package version, that revision and SHA-256 hashes of the served browser assets. Without that variable, a package installed with pip directly from `git+https://github.com/hkedia08/tradegate.git@<full commit SHA>` reports the commit pip recorded; other installs (PyPI wheels, local folders, other repositories) and a malformed `TRADEGATE_BUILD_REVISION` report no revision. From a checkout of the same revision, `python -m tradegate.deploy_check --url <deployment URL> --expect-revision <sha>` issues GET requests only and exits non-zero if the assets, MCP setup-kit tool list, version or revision differ. The manual **Deployment check** GitHub workflow runs the same check.

For Team Workspaces, add `--expect-workspace` (workflow input `expect_workspace`). This also requires `/api/account` to report `enabled: true` and `authenticated: false` to a signed-out request. It does not sign in or verify restored data. Leave it off for the public Space.

<details>
<summary>Hosting options and Paper Sandbox features</summary>

For separate visitor sandboxes, run `tradegate ui --host 0.0.0.0 --port 8790 --no-browser --multi-session` behind a trusted TLS reverse proxy. This binds on all interfaces; use the loopback commands above for personal use.

For a hosted UI, set these optional environment variables before starting `tradegate ui`:

- `PUBLIC_BASE_URL` sets the canonical URL, social preview URLs and sitemap location. It defaults to `https://hkedia08-tradegate.hf.space`; set it on any other deployment so its pages don't point search engines to the default app. Use an absolute HTTP(S) URL without credentials, a query or a fragment. Trailing slashes are removed; invalid values log a warning and use the default.
- `GOOGLE_SITE_VERIFICATION` is the **public content value** from the Google Search Console HTML tag, not the entire tag. Leave it unset to omit verification metadata.

`/robots.txt` points to `/sitemap.xml` and asks crawlers to skip `/api/`, `/auth/` and `/healthz`. The sitemap lists the landing, pricing, privacy and terms pages. Both files and the self-hosted `/og-image.svg` preview are served without opening a sandbox session.

The separate **Paper Sandbox** tab provides an isolated `$100,000` paper account (`AAPL`, `MSFT`, `NVDA`, `SPY`, 20% position/order cap, 5% price collar, 300s snapshot staleness cap, NYSE holidays, `allow_downsize=true`) with:

- **Suite (8)** runs paper scenarios including a duplicate retry, downsizing, a price-collar block, stale data, a holiday, a rogue fill and an audit integrity check.
- **Rules** changes the sandbox caps and blocked symbols without clearing positions, the kill switch or the audit chain.
- **Download** saves the sandbox log for `tradegate verify tradegate-audit.jsonl`. **CLI / MCP** shows local client configuration examples.
- **Custom** lets you preview or submit a simulated order and inspect its effect on the paper account.

</details>

## Team Workspaces (Optional Sign-In)

Sign in from the [Team Workspace tab](https://tradegate.whitebeach-f6053e4d.centralindia.azurecontainerapps.io/#workspace) on the separate Azure deployment to review paper proposals; sign-in is off in the Hugging Face app. To self-host this workflow, use **current source** with the `saas` extra; it is **off by default** without operator configuration. Anonymous Preflight, Paper Sandbox and local MCP do not depend on sign-in.

When it is enabled, a signed-in owner can:

- create a private workspace, invite teammates with one-time links, and assign or revoke the **owner**, **reviewer**, **member** or **viewer** roles;
- define agent profiles (allowed sides, allowed or blocked symbols, per-order cap, notional budget) and bind **verified signed-in identities** to them. An `agent_id` alone is never trusted.

Bound members submit explicit **paper-only** proposals. TradeGate evaluates each one deterministically against the workspace and agent policy and the remaining budget. Use ASCII symbols, whole quantities and plain decimal prices with up to four decimal places. Policy checks reuse the existing `AgentRoleConfig` validation and only ever tighten limits. An explicit empty `allowed_symbols` array allows no symbols; `null` means any symbol not blocked.

A **different** reviewer or owner then approves or rejects the proposal:

- Self-approval is refused.
- Approval re-runs the checks.
- The budget is derived from approved proposals in the current budget period; retries and double clicks do not debit it twice.
- Every action is appended to a per-workspace SHA-256 hash-chained audit trail, which you can verify and export.
- Reviewers get in-app notifications. The queue includes all pending work, even if it predates the latest 100 records. The badge counts all unread notifications, not just the 50 shown.

Each account also has onboarding, synced preferences, an export, "sign out everywhere", confirmed workspace deletion and confirmed account deletion. Optional, off-by-default usage counts (account-linked active days plus unlinked action totals) and a feedback form are also available.

**Approving a proposal records a decision. It never places or routes an order, and workspaces are not connected to a broker.** Holdings and preflight results stay in your browser; hosted Paper Sandbox data belongs to a separate server-side simulation. Sign-in and workspace actions persist account, proposal and audit records on the server. Do not enter broker credentials. See the [privacy policy](https://tradegate.whitebeach-f6053e4d.centralindia.azurecontainerapps.io/privacy) for retention and optional provider disclosures.

### Self-host Team Workspaces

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
| `SAAS_EXPECTED_OIDC_ISSUER` / `SAAS_EXPECTED_OIDC_CLIENT_ID` | Optional migration guard. Before moving a workspace database, set both from the original deployment's trusted registration, independently of the new settings. The issuer and client ID must match exactly, including case and trailing slashes. |
| `SAAS_PUBLIC_ORIGIN` | Must use HTTPS except on loopback development hosts (`localhost`, `*.localhost` such as `http://tradegate.localhost:8790`, `127.0.0.1`). Used for the exact redirect URI and the same-origin check on writes. |
| `SAAS_DATABASE_URL` | Use `postgresql://…` in hosted deployments. `sqlite:///path` is fine for a single host. In-memory databases are refused. |

By default, partial or invalid configuration keeps sign-in disabled. TradeGate never falls back to simulated sign-in or in-memory storage. Setting either expected value (even blank) requires both nonblank values and a valid, enabled sign-in configuration. A mismatch stops UI startup and `tradegate saas` commands before they open the database. The guard reports variable names, not values, and never links accounts by email.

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

Operator commands (only `SAAS_DATABASE_URL` is required unless the migration guard is set):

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

Workspace sign-in and billing are separate, opt-in deployment settings. For self-hosting, use a dedicated database, OIDC registration, billing account or project, webhook secrets and mail credentials. The footer and sitemap link to `/pricing`, `/privacy` and `/terms` even without sign-in. Set `SAAS_SUPPORT_EMAIL` (default `harshkedia600@gmail.com`). Review the policy text, monthly list prices **₹999 / US$12** and 14-day refund policy before accepting payments. Configure the matching recurring price and currency at the provider; checkout shows the actual amount and taxes. Support handles refund requests manually.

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

The built-in server is a **local stdio process**, distinct from the optional proxy. The hosted setup kit only generates starter configurations. Start the published server with a local SQLite paper account and no broker credentials:

```bash
python -m pip install "tradegate-firewall[mcp]"
tradegate mcp --state-dir ./var/tradegate --broker local --initial-cash 100000
```

From source, install `".[mcp]"` instead. The default local account has no preloaded marks; to check a synthetic order, use the `TRADEGATE_PRICES` sample below. Without `--config` or `TRADEGATE_CONFIG`, this process uses its default paper policy, not the `policy.yaml` generated by the CLI quickstart.

For the optional Alpaca Paper adapter, install `"tradegate-firewall[all]"` from PyPI or `".[all]"` from source. The adapter only accepts `https://paper-api.alpaca.markets`. Use separate paths from the local sandbox:

```bash
export ALPACA_API_KEY="PK..."
export ALPACA_SECRET_KEY="..."
tradegate mcp --state-dir ./var/alpaca-paper --broker alpaca-paper
```

### Exposed MCP tools

| Tool | Purpose |
| --- | --- |
| `check_order` | Dry-run pre-trade evaluation returning `approved`, `adjusted_quantity`, `reasons`, `warnings`, `audit_hash` without reserving cash or consuming `client_order_id`. |
| `submit_guarded_order` | Checks `client_order_id`, reserves risk-approved budget, then submits to the configured paper adapter and reconciles the response. An open order is not a fill. See [retry reporting in 0.4.0 and later](#reading-a-blocked-retry-040-and-later). |
| `get_agent_status` | Read-only role permissions, persisted session budget usage, and recent audited decisions for a configured agent. |
| `get_portfolio_risk` | Current equity, cash, high-water mark, drawdown, gross exposure, daily return, positions, and kill-switch state. |
| `verify_audit_chain` | Verifies SHA-256 hash chain integrity of `audit.jsonl` from genesis to latest sequence. |
| `trip_kill_switch` | Latches the emergency kill switch active with `reason` and `actor` logged to the hash chain. |
| `release_kill_switch` | Operator control to clear a latch, with an explicit `reason` (at least five characters) and `actor`. Restrict client access to this tool. |

Use `reference_price` only for `check_order` previews. Current-source submissions use adapter marks instead of caller estimates. In current source, explicit `--initial-cash 0` starts a new SQLite account with zero cash; reopening an existing account preserves its balance and currency.

To enforce per-agent governance, merge the [`agents` policy block](docs/agent-policy.example.yaml) into a policy and pass `--config` or `TRADEGATE_CONFIG`. Use a configured `agent_id` in calls, or bind the process to one with `TRADEGATE_AGENT_ID`. An ID is not authentication. An empty `allowed_sides` list prevents order submissions for that profile; it does not restrict server-wide tools. Dry runs and retries blocked before reservation do not debit the agent budget. A broker rejection after reservation does not refund it. See the [architecture notes](docs/ARCHITECTURE.md#agent-governance-in-the-python-gateway).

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

Use absolute executable, config and state paths if the client launches from a different working directory. The example is a fresh SQLite account with two synthetic marks; first call `get_portfolio_risk` or preview with `check_order`, which does not submit a paper order.

## Configuration

Risk configs are validated with Pydantic v2 (`extra="forbid"`, frozen models). The base installation reads TOML, JSON and YAML:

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
- **Upstream proxy scope:** It cannot replace broker-side controls or recognize every trading tool automatically. Use a separately verified paper/sandbox upstream; the included adapters' endpoint restrictions do not apply to it.
- **Long-only cash model:** Short positions and margin borrowing are rejected by design.
- **Single-host locking:** Single-writer exclusion uses OS advisory/byte-range file locks on a local filesystem; multi-host active-active deployments are out of scope.
- **Team workspaces are records, not execution:** Approved workspace proposals are never sent to a broker. See [Team Workspaces](#team-workspaces-optional-sign-in) for hosting limits.
- **Market data:** TradeGate does not ship a live market-data feed. Callers supply reference prices (or configure marks on `LocalPaperBroker`); missing prices for held positions fail closed on buys.

## License

MIT — see [LICENSE](LICENSE).
