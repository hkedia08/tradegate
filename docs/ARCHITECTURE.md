# TradeGate — Product & Architecture Design Document

> **Purpose of this document:** A clean, permanent engineering reference for how TradeGate works, why every component is structured the way it is, what invariants must never be broken, and how to extend it later without losing safety guarantees.

---

## 1. What TradeGate Is (and Why It Exists)

AI trading agents are built on probabilistic models, while financial order execution has to be deterministic. Prompt-level instructions ("never spend more than 20%", "don't buy twice") fail under hallucination, context drift, network retry loops, or indirect prompt injection from external market text.

The primary hosted workflow, **Order Preflight**, checks a real holdings CSV and a proposed trade in the browser. It neither submits orders nor enforces broker limits. Team Workspace approvals are records only. The diagram below covers the separate paper execution path used by the Python gateway, built-in stdio MCP server and Paper Sandbox. See the [README](../README.md#published-package-source-and-hosted-app) for release and hosting differences.

### Hard Boundaries & Non-Goals
- **Paper & Sandbox Only:** Both included broker adapters reject `TradingMode.LIVE`. `LocalPaperBroker` uses SQLite and `AlpacaPaperBroker` accepts only the Alpaca Paper endpoint. TradeGate does not route live capital.
- **Separate Stdio Proxy:** The optional `tradegate proxy` checks recognized upstream order calls against a shadow portfolio. Unrecognized tools pass through; a broker profile does not enforce the upstream account mode. Use it only with an independently verified paper/sandbox server.
- **Execution Safety, Not Alpha:** There are no trading strategies, signals, or return models inside TradeGate.
- **Single-Host Durability:** Single-writer exclusion uses OS advisory/byte-range locks on local disk; distributed multi-host consensus is intentionally out of scope for V1.

---

## 2. High-Level Architecture

```mermaid
flowchart LR
    subgraph Clients["1. Entry Surfaces"]
        MCP["AI Agent / MCP Client<br/>(e.g., Claude Desktop or Cursor)<br/>mcp_server.py"]
        WEB["Paper Sandbox<br/>ui/static/{index.html,styles.css,app.js}"]
        CLI["CLI & Local Demo<br/>cli.py / demo.py"]
    end

    subgraph Control["2. HTTP / Coordination Layer"]
        UISRV["TradeGateUIServer<br/>ui/server.py<br/>(CSP, 64KB cap, HEAD/GET/POST)"]
        PROV["SessionProvider Strategy<br/>SingleSessionProvider | SessionManager"]
        SESS["SandboxSession + Scenarios<br/>ui/sandbox.py · ui/scenarios.py · ui/policy.py"]
        GW["TradeGateway<br/>gateway.py<br/>(RLock + reservations)"]
    end

    subgraph Core["3. Deterministic Risk Core"]
        ENG["DefaultRiskEngine<br/>risk/engine.py"]
        GATES["17 Gate Rules +<br/>8 Monotone Sizing Rules<br/>risk/rules.py"]
        KS["Latching KillSwitch<br/>risk/kill_switch.py"]
        AUD["SHA-256 RiskAuditLog<br/>risk/audit.py"]
    end

    subgraph Storage["4. Durable Local State"]
        LOCK[("risk_state.json.engine.lock<br/>OS ProcessLock")]
        STATE[("risk_state.json<br/>atomic temp+fsync+replace")]
        KFILE[("kill_switch.json + KILL")]
        ALOG[("audit.jsonl<br/>append+fsync SHA-256 chain")]
    end

    subgraph Brokers["5. Paper-Only Broker Adapters"]
        LOCAL["LocalPaperBroker<br/>brokers/local_paper.py<br/>(SQLite)"]
        ALPACA["AlpacaPaperBroker<br/>brokers/alpaca_paper.py<br/>(HTTPS paper allowlist)"]
    end

    MCP --> GW
    CLI --> GW
    WEB --> UISRV --> PROV --> SESS --> GW

    GW --> ENG
    GW --> LOCAL
    GW --> ALPACA

    ENG --> GATES
    ENG --> KS
    ENG --> AUD

    ENG --> LOCK
    ENG --> STATE
    KS --> KFILE
    AUD --> ALOG
```

---

## 3. Codebase Map

Every package has one clear responsibility and strict downward dependencies (`ui` / `mcp_server` / `cli` → `gateway` → `risk` + `brokers` → `core`):

```text
src/tradegate/
├── core/                    # Zero business logic: immutable models & interfaces
│   ├── models.py            # Frozen dataclasses: Order, Fill, Position, AccountSnapshot, RiskDecision
│   ├── protocols.py         # RiskEngine & BrokerAdapter structural protocols (DIP)
│   ├── quantity.py          # Exact int/Decimal share quantities & step validation
│   ├── clock.py             # Injectable UTC clock
│   └── fsutil.py            # Atomic writes & fsync helpers
│
├── risk/                    # Fail-closed deterministic firewall core
│   ├── config.py            # Frozen Pydantic v2 RiskConfig (extra="forbid") + TOML/JSON/YAML loader
│   ├── rules.py             # 17 pure gate rules + 8 pure monotone sizing rules
│   ├── portfolio.py         # Drawdown tiers, daily loss breach, vol targeting, gross caps
│   ├── market_hours.py      # Timezone-aware NYSE/NSE session hours, holidays & fee estimation
│   ├── state.py             # AccountState, OrderRecord, durable RiskStateStore
│   ├── kill_switch.py       # Persistent latching KillSwitch (JSON state + flag file)
│   ├── audit.py             # SHA-256 hash-chained audit.jsonl + chain verifier
│   ├── _io.py               # Cross-platform OS ProcessLock (msvcrt / fcntl) + canonical JSON
│   └── engine.py            # DefaultRiskEngine: transactions, binary-search downsize, reconciliation
│
├── brokers/                 # Paper/sandbox execution adapters (refuse LIVE unconditionally)
│   ├── errors.py            # BrokerError, OrderRejectedError, LiveEndpointRefusedError, ...
│   ├── local_paper.py       # Zero-credential deterministic SQLite paper broker
│   └── alpaca_paper.py      # Strict HTTPS allowlist (`https://paper-api.alpaca.markets` only)
│
├── gateway.py               # TradeGateway: coordinates RiskEngine + BrokerAdapter under RLock
├── mcp_server.py            # 7-tool local stdio MCP server (MCPServer / FastMCP)
├── proxy.py                 # Separate stdio proxy for recognized upstream order calls
├── demo.py                  # Reproducible 8-scenario local CLI benchmark with real latency stats
├── cli.py                   # `tradegate` CLI (`verify-audit`, `demo`, `mcp`, `ui`, `saas`)
├── py.typed                 # PEP 561 typed package marker
│
├── saas/                    # Optional signed-in team workspaces (disabled unless SAAS_ENABLED=1)
│   ├── config.py            # Strict env loading; reports variable names only, never values
│   ├── oidc.py              # Authlib authorization code + PKCE, discovery, JWKS ID-token verification
│   ├── db.py                # SQLAlchemy Core schema (tg_* tables) + versioned migrations
│   ├── evaluation.py        # Deterministic paper-proposal policy/budget evaluation (reuses AgentRoleConfig)
│   ├── store.py             # Authorization-enforcing domain store: sessions, workspaces, roles, audit chain
│   └── http.py              # /auth/* and /api/saas/* routes, cookies, Origin + CSRF checks
│
└── ui/                      # Browser preflight and separate paper simulation (`tradegate ui`)
    ├── policy.py            # Frozen Pydantic HTTP schemas: PolicySettings, OrderRequest, KillSwitchRequest
    ├── scenarios.py         # Paper Sandbox scenarios (8 standard, 6 Chaos)
    ├── sandbox.py           # SandboxSession + SessionProvider strategy (SingleSessionProvider, SessionManager)
    ├── metrics.py           # Zero-PII, thread-safe in-memory usage counters (GET/HEAD /api/metrics)
    ├── server.py            # ThreadingHTTPServer, declarative routes, CSP, HEAD /healthz & /api/metrics, SIGTERM cleanup
    ├── build_info.py        # /healthz build metadata: version, git revision, served asset hashes
    ├── offline_export.py    # `tradegate export-preflight`: single-file offline Order Preflight from the same assets
    └── static/              # Vanilla frontend assets (zero CDN/build step)
        ├── index.html       # Semantic markup (Apple-inspired plain-English desk)
        ├── styles.css       # Dark glass bento layout, WCAG AA+ contrast, 1280x720 fit
        ├── preflight.js     # Order Preflight engine: CSV parsing, exact decimal math, limit decisions
        ├── preflight-ui.js  # Order Preflight controller, shared by the hosted page and the offline export
        ├── app.js           # Mode switcher, Paper Sandbox state, 4-step pipeline visualizer, sheets & audit filters
        ├── workspace.js     # Team Workspace UI (only talks to /auth/* and /api/saas/*)
        └── workspace.css    # Teal, responsive, accessible workspace styles
```

---

## 4. Order Execution & Reconciliation Flow

`submit_guarded_order` reserves the approved quantity before calling the paper adapter. A reservation is not a fill. If the acknowledgement is lost, the order may or may not have reached the adapter; reconcile it against the paper order history before acting.

```mermaid
sequenceDiagram
    autonumber
    participant Agent as AI Agent / UI
    participant GW as TradeGateway
    participant Eng as DefaultRiskEngine
    participant Disk as risk_state.json + audit.jsonl
    participant Broker as Paper Broker

    Agent->>GW: submit_guarded_order(client_order_id, symbol, side, qty)
    GW->>Broker: get_account() + get_prices()
    GW->>Eng: check(order, account, prices)

    Eng->>Eng: Verify health, OS lock, KillSwitch
    Eng->>Eng: Run 17 Gate Rules (fail-closed)
    opt Gates pass
        Eng->>Eng: Check sizing, downsize if allowed, then check agent and review limits
    end
    alt Submission blocked
        Eng->>Disk: Append SHA-256 decision(approved=false) + fsync
        Eng-->>GW: RiskDecision(approved=False, reasons)
        GW-->>Agent: This attempt blocked before submission
    else Submission approved
        Eng->>Disk: Commit reservation + SHA-256 decision(approved=true) + fsync
        Eng-->>GW: RiskDecision(approved=True, adjusted_qty)
        GW->>Broker: submit(exec_order)
        alt Broker Fills
            Broker-->>GW: BrokerOrderResult(FILLED, fill)
            GW->>Eng: on_fill(fill)
            Eng->>Disk: Reconcile qty/side/symbol + append fill to audit.jsonl
            GW-->>Agent: FILLED with reconciled quantity
        else Accepted without a fill
            Broker-->>GW: SUBMITTED, no fill yet
            GW-->>Agent: Order remains open
        else Broker Rejects
            Broker-->>GW: OrderRejectedError
            GW->>Eng: on_order_closed(REJECTED)
            GW-->>Agent: REJECTED (reservation released)
        else Ambiguous Network Exception
            GW->>Eng: Revoke pending sell credit if applicable, audit ambiguity
            Note over GW,Eng: Reservation stays OPEN until reconciled
            GW-->>Agent: UNKNOWN (outcome not confirmed)
        end
    end
```

### Retry evidence (0.4.0 and later)

`DefaultRiskEngine.retry_assessment` separates a duplicate block from the [original outcome](../README.md#reading-a-blocked-retry-040-and-later). A retained record must match the account, `client_order_id`, market, symbol and side. A fingerprint match under a different ID, a broker duplicate error or an upstream tool error alone cannot establish a fill or rejection. The sandbox retry-storm scenario can use attempt 1's own result only when the block identifies that attempt.

---

## 5. Inside the Risk Engine (`risk/`)

### 5.1 Gate Rules vs. Monotone Sizing Rules (`risk/rules.py`)

Rules are intentionally split into two mathematical classes:

1. **17 Gate Rules (`GATE_RULES`)** — independent of share quantity. If any fails, no quantity is safe and the order is immediately rejected:
   - `rule_mode` (paper/sandbox allowlist & account/order mode match)
   - `rule_order_sanity` (non-empty IDs, positive lot/step quantity, limit tick size, market configured)
   - `rule_restricted` (blocked & allowed symbol lists; reducing sells permitted by default)
   - `rule_market_hours` (exchange timezone, session open/close, holiday calendar coverage)
   - `rule_order_age` (order freshness & account snapshot freshness, default `300s`)
   - `rule_duplicate` (retained order IDs, agent ledger IDs and a configurable fingerprint window)
   - `rule_price` (positive ref price, FX rate, limit price collar e.g. `±5%`)
   - `rule_account` (positive equity, no negative cash / margin)
   - `rule_order_count` (daily order cap per market)
   - `rule_strategy_known` (known strategy check when allocations are configured)
   - `rule_portfolio_blocks` (daily loss breach buy-block)
   - `rule_max_positions` (maximum distinct holdings cap)
   - `rule_reconciliation` (blocks new orders if open orders go stale beyond `stale_order_hours`)
   - `rule_valuation` (blocks buys if any held position lacks a valid price)
   - `rule_attribution` (blocks buys if strategy holdings are unattributed when allocations are active)
   - `rule_start_of_day` (requires pinned start-of-day equity unless inference is explicitly allowed)
   - `rule_durable` (requires durable state, audit, and kill-switch paths in paper/sandbox/live modes)

2. **8 Monotone Sizing Rules (`SIZING_RULES`)** — strictly monotone in `qty` (if `qty` fails, every `qty' > qty` also fails):
   - `size_order_notional` (max single-order % of equity & per-market notional cap)
   - `size_turnover` (daily turnover cap)
   - `size_no_short` (long-only; sells cannot exceed held minus pending sells)
   - `size_position_weight` (per-instrument max portfolio weight, e.g. `20%`)
   - `size_gross_exposure` (drawdown-tiered & vol-targeted gross exposure cap)
   - `size_cash` (available cash minus reserved buys, fees, and cash buffer)
   - `size_strategy_allocation` (per-strategy capital cap)
   - `size_sector` (per-sector and unclassified weight caps)

Because all 8 sizing rules are provably monotone, when `allow_downsize=True` and an order exceeds a sizing cap (e.g., an agent asks for `200 MSFT` = 80% equity under a 20% cap), `DefaultRiskEngine` runs an exact **binary search** over tradeable increments (`lot_size` or `qty_step`) to find the largest quantity (`49 MSFT`) that satisfies all 8 rules simultaneously. This monotonicity invariant is verified by Hypothesis property-based tests in `tests/test_risk_engine.py`.

### 5.2 Persistent Latching Kill Switch (`risk/kill_switch.py`)

```mermaid
stateDiagram-v2
    [*] --> Disarmed: First init writes kill_switch.json (active=false)
    Disarmed --> Latched: Programmatic trip / Operator UI / MCP
    Disarmed --> Latched: Unapproved, late, or overfilled broker fill
    Disarmed --> Latched: Drawdown kill-switch tier or daily loss breach
    Disarmed --> Latched: Flag file (KILL) appears on disk
    Disarmed --> Latched: kill_switch.json missing or corrupted (fail-closed)

    Latched --> Latched: Process restart (persisted on disk)
    Latched --> Latched: Deleting KILL flag file (stays latched!)
    Latched --> Latched: Sandbox policy edit
    Latched --> Disarmed: Explicit operator reset(reason >= 5 chars, actor) -> audited in audit.jsonl
```

### 5.3 Tamper-Evident Audit Chain (`risk/audit.py`)

Every decision, dry-run check, fill, policy update, and kill-switch transition appends one canonical JSON line to `audit.jsonl`:

```json
{
  "seq": 4,
  "ts": "2026-06-16T14:30:02+00:00",
  "event": "decision",
  "prev_hash": "53f119df0885...",
  "approved": false,
  "reasons": ["duplicate: client_order_id 'agent-ord-001' was already approved"],
  "hash": "SHA-256(canonical_json(record_without_hash))"
}
```

- Lines are written under an OS lock, flushed, and `os.fsync()`'d before returning to the caller.
- By default, startup verifies the chain from genesis (`"0" * 64`) and blocks orders on verification failure. Hashes make edits detectable, not impossible. A valid prefix can still verify after truncation; keep a trusted count or head hash separately.
- Anyone can independently verify a downloaded log using `tradegate verify-audit tradegate-audit.jsonl`.

---

## 6. Web UI & Multi-Session Architecture (`ui/`)

### Agent governance in the Python gateway

Merge [this agent profile example](agent-policy.example.yaml) into an operator-owned `policy.yaml` and load it with the existing risk config option. With no profiles, existing calls work unchanged. With profiles, pass a configured `agent_id` to `TradeGateway` or MCP; an omitted or unknown ID fails closed. Profiles restrict sides and unqualified or `MARKET:SYMBOL` names (a block wins), and apply order and cumulative caps to the risk-approved quantity and its conservative notional in account currency. Global limits still run; neither an agent role nor a human approval can override them.

The session lasts as long as the engine state ledger. A restart or new calendar day does not reset usage. After the first debit, changing account currency is blocked. Reservations count against the agent budget; dry runs and duplicates blocked before reservation do not. Closed, rejected and unconfirmed submissions keep the debit, including duplicates rejected by the broker. Only a proven internal pre-send withdrawal refunds it. Agent order IDs outlive general order-record pruning.

Named-agent submissions use broker marks, not caller-provided price overrides. The operator-side `approve_hitl` method authorizes only the matching proposal and exposure; authorization is not durable across restart and is not exposed as an MCP tool. `get_agent_status` is read-only and shows remaining budget, role permissions, and recent decision summaries.

Agent IDs are role selectors, not authenticated user identities. Bind an agent-specific MCP process to its profile with `TRADEGATE_AGENT_ID` and restrict access to the underlying paper broker, policy/state files, and server-wide controls such as `release_kill_switch`. Binding an agent does not remove those controls from the MCP tool list. Independent processes cannot share a state directory as simultaneous writers. Browser profile simulations do not change this policy or populate the Python ledger.

### Optional team workspaces (`saas/`)

`ui/server.py` delegates signed-in routes to `SaasRouter`. Without sign-in, `GET /api/account` returns `{"enabled": false, "authenticated": false}` and `/auth/*`, `/api/saas/*` and `/api/billing/webhook/*` return 404. Anonymous preflight, sandbox, CLI and MCP do not require the SaaS extras.

When it is enabled:

- **Identity.** `oidc.py` runs the authorization-code flow with PKCE through Authlib, as a confidential client (`client_secret_basic` or `client_secret_post`). It compares the issuer verbatim, requires HTTPS discovery endpoints outside loopback, and refreshes the JWKS once on an unknown key to follow provider key rotation. TradeGate uses its own OIDC client registration, dedicated database and host-only cookie. One-use login state is consumed by a status-checked delete that only the matching browser flow can trigger. The verified issuer and subject map to a product-scoped internal user. Display names come only from the user's own preferences, never from token claims.
- **Sessions.** Sessions live server-side and are stored as SHA-256 hashes with idle and absolute expiry. The `__Host-` cookie is host-only. Browser writes require exact `Origin` and per-session CSRF validation. Provider callbacks use signed raw bodies instead.
- **Authorization.** Every store method checks workspace membership and role on the server before reading or writing.
  - Agent bindings link a membership to a profile, which is how a submitter is authorized. A free-form `agent_id` is never used for this.
  - Revoking a member removes their bindings, withdraws their pending proposals and clears their notifications.
  - Removing one binding withdraws only that member's pending proposals for that profile and clears their review alerts.
  - Approval re-checks inside the same transaction that the submitter is still an active member with a submitting role and still bound to the profile.
- **Evaluation.** `evaluation.evaluate()` is pure and deterministic:
  - It runs the checks in order: paper-only, side, workspace blocklist, agent symbols, workspace cap, agent cap and agent budget.
  - It stores a policy fingerprint with each result.
  - Approval re-evaluates the proposal against the current budget inside the same database transaction, guarded by a workspace row lock and a status-checked update.
  - `tests/test_saas_concurrency.py` runs these races on SQLite and, when a disposable Postgres URL is supplied, on Postgres (CI uses a `postgres:16` service).
- **Idempotency.** Submissions are idempotent per workspace through a client idempotency key. Used budget is computed as the sum of approved notional in the current budget epoch, so there is no counter to double-debit. Exports read one consistent snapshot, including the account, proposals, budgets and audit head.
- **Audit.** Each workspace has its own `prev_hash` → `hash` SHA-256 chain over canonical JSON. All members can verify it in-app. When eligible, account export includes the workspace ID, actor ID and previous hash needed to recompute each event in ascending `seq` order. This is separate from the paper engine's `audit.jsonl` and CLI verifier.
- **Deletion.** Deletion locks workspaces in stable order before classifying ownership. Invitation acceptance locks the workspace before the invitation and rechecks validity. A solo workspace is deleted along with the account. The account cannot be deleted while it is the sole owner of a shared workspace. Shared histories keep the actor slot and show "Deleted account".
- **Not connected to execution.** Approved records are never connected to `TradeGateway` or any broker adapter.

#### Standalone commercial deployment

`ui/pages.py` renders `/pricing`, `/privacy` and `/terms` without allocating sandbox sessions. Public pages use same-origin assets and an escaped `SAAS_SUPPORT_EMAIL`. The public and Account billing controls use `billing.js`; there is no provider script or card capture in TradeGate. The server adds HSTS (`max-age=31536000; includeSubDomains`) to responses including redirects for HTTPS configured origins or `X-Forwarded-Proto: https`. Terminate TLS at a proxy that overwrites that header. CSP and default `X-Frame-Options: DENY` remain in force.

For a custom domain, point DNS at that proxy, install a certificate, and align `PUBLIC_BASE_URL`, `SAAS_PUBLIC_ORIGIN` and the registered Web callback. For branded Entra External ID use a dedicated external tenant, Web registration, sign-in user flow, company branding and tenant-specific issuer. A custom login domain must still pass exact discovery/issuer validation. See [domain and identity setup](../README.md#custom-domain-and-branded-microsoft-entra-external-id).

**Billing.** `db.py` migration 2 adds `tg_subscriptions` keyed by account and provider, `tg_billing_events` keyed by `(provider, event_id)`, and two preference fields. Existing users start with no notification email and alerts off. SQLite serializes writes with `BEGIN IMMEDIATE`; PostgreSQL uses the migration advisory lock, a per-account preference lock for ownership counts (including promotions) and workspace locks for member admission and profile creation. Any active Pro owner qualifies a workspace. Billing disabled retains the pre-existing limits; missing credentials with `BILLING_ENABLED=1` disable payments and never grant Pro.

`POST /api/saas/billing/{checkout,portal,cancel}` derives the user from the session. `billing.py` sends provider requests via Authlib's selected `oidc.http_lib`. A server-generated reference binds Stripe Checkout subscription metadata, Razorpay subscription notes or Paddle transaction custom data to a pending row. A repeated checkout reuses the pending link for up to an hour. Stripe and Paddle offer portal sessions; Razorpay uses direct cycle-end cancellation. All three support end-of-term cancellation.

`POST /api/billing/webhook/{provider}` reads at most 512 KiB. HMAC-SHA256 covers Stripe `t.body`, Paddle `ts:body` (both ±300 seconds), or Razorpay's exact body. Razorpay has no signed delivery timestamp header; use `X-Razorpay-Event-Id` or the body digest for deduplication. Only after verification does the handler decode JSON. The event receipt and subscription mutation commit together. Stale events and unrelated references do not grant access. Only an active or trialing subscription for the configured price with an unexpired period qualifies. Signed-in `/api/account` and `/api/saas/export` expose a summary, not provider credentials or links. Deleting an account removes its subscription rows, not unlinked receipts or the provider's recurring agreement.

**Email.** `email.py` uses ACS HMAC signing over the exact serialized body, Resend bearer authentication or authenticated SMTP over TLS. The fixed templates never include financial inputs. Invite and review messages are queued only after commit and may be lost on shutdown or delivery failure. Only a new pending proposal alerts distinct opted-in active reviewers and owners other than the submitter. A blocked or replayed proposal sends nothing. `POST /api/saas/email/test` sends only to the signed-in user's saved address and is rate-limited per process. Addresses are private preferences, never authorization inputs. Use a dedicated sender and credentials; [provider variables and limits](../README.md#transactional-email) are deployment-local.

### Server AI draft boundary

Server AI is optional and disabled by default. `GET /api/preflight/ai/status` exposes only whether it is configured. An explicit `POST /api/preflight/ai/draft` sends the bounded goal and currency, never holdings or orders, and returns only a verified holding cap and cash minimum. TradeGate does not persist or log these payloads. The configured provider may have its own retention policy. The endpoint enforces a 15-second deadline, limits concurrent work and requests per direct peer IP, and rejects redirects and private DNS destinations (except expressly configured loopback). A reverse proxy can make visitors share one IP quota; add operator-managed access controls before exposing this optional endpoint publicly.

The Web UI (`tradegate ui`) runs on Python's stdlib `ThreadingHTTPServer` with zero npm build steps and zero external CDN calls.

### Key Patterns Used
1. **Strategy Pattern (`SessionProvider`):**
   - `SingleSessionProvider`: local developer mode (`tradegate ui` or `--state-dir ./var/ui`).
   - `SessionManager`: hosted public demo mode (`--multi-session`), isolating every browser visitor in an independent temp directory keyed by a 32-hex `tg_sid` HttpOnly cookie (`SameSite=Lax`), with idle TTL expiration (`--session-ttl`) and LRU eviction at `--max-sessions`.
   - `GET /healthz`, `HEAD /healthz`, `GET /api/metrics`, and `HEAD /api/metrics` never allocate a session or set a cookie, so cloud health probes and traffic polling cannot exhaust visitor slots or inflate usage counts.
2. **Strict Boundary Validation (`ui/policy.py`):**
   - Every JSON POST body passes through frozen Pydantic v2 models (`OrderRequest`, `PolicySettings`, `KillSwitchRequest`) with `extra="forbid"`, rejecting booleans-as-numbers, out-of-range bounds, inconsistent caps (`max_position_weight_pct > max_gross_exposure_pct`), and unknown fields with `HTTP 400`.
   - Request bodies larger than `64 KiB` drain cleanly and return `HTTP 413` with `Connection: close`.
3. **Sandbox policy reload (`SandboxSession.update_policy`):**
   - Validates the new `RiskConfig` *before* touching the running engine.
   - Releases `DefaultRiskEngine`'s OS lock, reloads a new `DefaultRiskEngine` against the **same** SQLite positions, `risk_state.json`, `kill_switch.json`, and `audit.jsonl`, and appends a hash-chained `policy_updated` record. Editing rules does not clear a latched kill switch.
4. **Decorator Scenario Registry (`ui/scenarios.py`):**
   - `@register_scenario("<id>")` registers the standard and Chaos scenarios. They use synthetic inputs in the Paper Sandbox.
5. **Defense-in-Depth Headers (`ui/server.py`):**
   - Every response sets `Content-Security-Policy` (`script-src 'self'; frame-ancestors 'none'`), `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, and `Cache-Control: no-store`.
   - Static assets are served strictly from an explicit route allowlist (`/assets/styles.css`, `/assets/app.js`) loaded from package resources—path traversal is impossible by construction.

---

## 7. Deliberate Engineering Trade-Offs

| Decision | Why We Chose It | When to Revisit |
| --- | --- | --- |
| Stdlib `ThreadingHTTPServer` for `tradegate ui` | The base package serves the guest UI without a separate web framework. | Reassess concurrency and resource limits against measured deployment traffic. |
| Single cohesive `DefaultRiskEngine` (~980 lines) | Keeps locking, two-phase state persistence (`pending` flag), and audit ordering in one readable place rather than scattered across mixins. | Only split if adding fundamentally new asset classes (options/futures margin). |
| Local OS file locks + SQLite + JSONL | Zero external infra (no Postgres/Redis required to run locally or inside a single container). | If building a multi-node active-active enterprise control plane. |
| Vanilla HTML/CSS/JS frontend | The web UI serves packaged assets without an npm build or CDN. | Revisit if client-side routing or state management becomes complex. |

---

## 8. How to Extend TradeGate Cleanly

- **Add a new pre-trade gate or sizing rule:** Add a pure function in `src/tradegate/risk/rules.py`, append it to `GATE_RULES` (or `SIZING_RULES` if monotone in quantity), and add a focused test in `tests/test_risk_engine.py`.
- **Add a new Web UI attack scenario:** Add one function decorated with `@register_scenario("my_attack")` in `src/tradegate/ui/scenarios.py`, add its button in `src/tradegate/ui/static/index.html`, and add it to `SCENARIO_ORDER` in `app.js`.
- **Add a new paper/sandbox broker adapter:** Implement the `BrokerAdapter` protocol (`src/tradegate/core/protocols.py`), enforce paper/sandbox URL & mode refusal in `__init__`, and wire it into `build_gateway_from_env()` in `src/tradegate/mcp_server.py`.

---

## 9. Verification Commands

```bash
# Lint + format check
ruff check src tests
ruff format --check src tests

# Unit, property, CLI, MCP, UI and SQLite workspace tests
python -m pip install -e ".[dev]"
pytest -v

# Reproducible CLI benchmark
tradegate demo

# Local interactive desk (loopback by default)
tradegate ui
```

The browser tests require Playwright and Chromium. PostgreSQL race tests require a **disposable** database; they drop TradeGate tables during setup and teardown. [CI](../.github/workflows/ci.yml) also exercises the installed wheel and an isolated container.
