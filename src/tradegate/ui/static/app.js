(() => {
  "use strict";

  const state = {
    data: null,
    side: "BUY",
    ksMode: "trip",
    busy: false,
    lastSeq: 0,
    auditFilter: "all",
    attacksBlocked: 0,
  };

  const CHAOS_ORDER = [
    "chaos_fat_finger",
    "chaos_retry_storm",
    "chaos_after_hours",
    "chaos_revenge_drawdown",
    "chaos_meme_injection",
    "chaos_hitl_escalation",
  ];

  const SCENARIO_ORDER = [
    "valid_buy",
    "duplicate_retry",
    "oversized_downsize",
    "prompt_injection",
    "stale_snapshot",
    "holiday_order",
    "rogue_fill_kill_switch",
    "tamper_audit",
  ];

  const $ = (id) => document.getElementById(id);

  // Apple Light / Dark Theme Toggle
  function applyTheme(theme) {
    const resolved = theme === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", resolved);
    const btn = $("themeToggleBtn");
    if (btn) btn.textContent = resolved === "light" ? "Dark" : "Light";
    try {
      localStorage.setItem("tg-theme", resolved);
    } catch {
      /* ignore storage restrictions */
    }
  }

  (function initTheme() {
    let saved = null;
    try {
      saved = localStorage.getItem("tg-theme");
    } catch {
      saved = null;
    }
    if (saved === "light" || saved === "dark") {
      applyTheme(saved);
    } else if (window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches) {
      applyTheme("light");
    } else {
      applyTheme("dark");
    }
  })();

  let toastTimer = null;
  function hideToast() {
    clearTimeout(toastTimer);
    const el = $("toast");
    if (el) el.classList.remove("show");
  }

  function showToast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 2300);
  }

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtMoney(val) {
    const n = Number(val);
    if (!Number.isFinite(n)) return String(val ?? "--");
    return "$" + n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function shortHash(h) {
    if (!h) return "none";
    return String(h).slice(0, 12);
  }

  async function api(method, url, body) {
    const opts = { method, headers: {} };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const resp = await fetch(url, opts);
    const data = await resp.json().catch(() => ({ error: `HTTP ${resp.status}` }));
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    return data;
  }

  function setBusy(flag) {
    state.busy = flag;
    document.querySelectorAll(".scenario-btn, #runChaosAllBtn, #runSequenceBtn, #dryRunBtn, #submitOrderBtn, #resetBtn, #verifyChainBtn, #tamperQuickBtn, #policyBtn, #heroRunDemoBtn").forEach((el) => {
      el.disabled = flag;
    });
  }

  function setPipeline(steps) {
    for (let i = 1; i <= 4; i++) {
      const el = $(`pipe-${i}`);
      el.className = "pipe-step" + (steps[i - 1] ? ` ${steps[i - 1]}` : "");
    }
  }

  function selectTab(button, active) {
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", String(active));
    button.tabIndex = active ? 0 : -1;
  }

  function switchLeftTab(tab) {
    for (const name of ["Chaos", "Scenarios", "Order"]) {
      const active = tab === name.toLowerCase();
      selectTab($(`tab${name}Btn`), active);
      $(`pane${name}`).classList.toggle("active", active);
    }
  }

  for (const list of document.querySelectorAll(".mode-switcher, .segmented-tabs")) {
    list.addEventListener("keydown", (event) => {
      if (event.altKey || event.ctrlKey || event.metaKey) return;
      const tabs = [...list.querySelectorAll('[role="tab"]:not(:disabled)')];
      const index = tabs.indexOf(event.target);
      if (index < 0) return;
      const next = {
        ArrowLeft: (index + tabs.length - 1) % tabs.length,
        ArrowRight: (index + 1) % tabs.length,
        Home: 0,
        End: tabs.length - 1,
      }[event.key];
      if (next === undefined) return;
      event.preventDefault();
      tabs[next].focus();
      tabs[next].click();
    });
  }

  function updateOrderEstimate() {
    if (!state.data) return;
    const sym = $("ordSymbol").value;
    const qty = Math.max(0, Number($("ordQty").value) || 0);
    const mark = Number(state.data.marks[sym] || 0);
    const price = ($("ordType").value === "LIMIT" && Number($("ordLimit").value) > 0)
      ? Number($("ordLimit").value)
      : mark;
    const notional = qty * price;
    const equity = Number(state.data.account.equity || 100000);
    const pct = equity > 0 ? (notional / equity) * 100 : 0;
    const cap = state.data.risk.order_cap_pct || 20;
    const over = state.side === "BUY" && pct > cap;
    const color = over ? "var(--amber)" : "var(--text-primary)";
    const note = over ? (state.data.risk.allow_downsize ? " (auto-trimmed)" : " (over limit)") : "";
    $("orderEstimate").innerHTML = `
      <span style="color:var(--text-secondary);">Order Value</span>
      <span class="mono" style="font-weight:700;color:${color};">${esc(fmtMoney(notional))} · ${pct.toFixed(1)}% of account${esc(note)}</span>
    `;
  }

  function renderState(s) {
    state.data = s;

    $("sessionClock").textContent = `U.S. Market Open · ${s.session.clock_ny}`;

    const ks = s.risk.kill_switch;
    const banner = $("ksBanner");
    const ksDot = $("ksDot");
    const ksLabel = $("ksLabel");
    const ksBtn = $("ksActionBtn");
    const brandDot = $("brandDot");

    if (ks.active) {
      banner.classList.add("latched");
      ksDot.className = "status-dot dot-red";
      brandDot.className = "status-dot dot-red";
      const reason = ks.reason || "";
      const shortReason = reason.toLowerCase().includes("reconciliation")
        ? "Rogue Fill Detected"
        : (reason.length > 26 ? `${reason.slice(0, 26)}…` : reason);
      ksLabel.textContent = shortReason ? `Trading Frozen · ${shortReason}` : "Trading Frozen · Emergency Stop";
      banner.title = reason || "Emergency stop active";
      ksBtn.textContent = "Resume";
    } else {
      banner.classList.remove("latched");
      ksDot.className = "status-dot dot-green";
      brandDot.className = "status-dot dot-green";
      ksLabel.textContent = "Protection On · Ready";
      banner.title = "Protection active";
      ksBtn.textContent = "Emergency Stop";
    }

    const badge = $("auditBadge");
    if (s.audit.ok) {
      badge.className = "pill pill-green";
      badge.textContent = `SHA-256 · ${s.audit.records}`;
    } else {
      badge.className = "pill pill-red";
      badge.textContent = `Tamper Alert · ${s.audit.problems.length}`;
    }

    const pol = s.policy || {};
    const blockedText = (pol.blocked_symbols && pol.blocked_symbols.length)
      ? ` · blocked: ${pol.blocked_symbols.join(",")}`
      : "";
    $("riskCapsMeta").textContent =
      `${s.risk.position_cap_pct.toFixed(0)}% max/stock · ${s.risk.order_cap_pct.toFixed(0)}% max/trade · ` +
      `auto-trim ${s.risk.allow_downsize ? "ON" : "OFF"}${blockedText}`;

    $("kpiEquity").textContent = fmtMoney(s.account.equity);
    $("kpiCash").textContent = fmtMoney(s.account.cash);
    $("kpiGross").textContent = `${s.risk.gross_exposure_pct.toFixed(2)}%`;
    $("kpiDrawdown").textContent = `${s.risk.drawdown_pct.toFixed(2)}%`;
    $("kpiOrders").textContent = `${s.risk.daily_orders} / ${s.risk.max_orders_per_day}`;

    const grossCap = s.risk.effective_gross_cap_pct || 100;
    const grossPct = Math.min(100, (s.risk.gross_exposure_pct / grossCap) * 100);
    $("gaugeGrossText").textContent = `${s.risk.gross_exposure_pct.toFixed(2)}% / ${grossCap.toFixed(0)}% max`;
    const grossBar = $("gaugeGrossBar");
    grossBar.style.width = `${grossPct.toFixed(1)}%`;
    grossBar.className = "bar-fill" + (grossPct >= 95 ? " red" : grossPct >= 75 ? " amber" : "");

    const posCap = s.risk.position_cap_pct || 20;
    const posFill = Math.min(100, (s.risk.max_position_weight_pct / posCap) * 100);
    $("gaugePosText").textContent = `${s.risk.max_position_weight_pct.toFixed(2)}% / ${posCap.toFixed(0)}% max`;
    const posBar = $("gaugePosBar");
    posBar.style.width = `${posFill.toFixed(1)}%`;
    posBar.className = "bar-fill" + (s.risk.max_position_weight_pct >= posCap ? " red" : posFill >= 82 ? " amber" : "");

    const positions = s.account.positions || [];
    $("posCountMeta").textContent = `${positions.length} stock${positions.length === 1 ? "" : "s"} held`;
    const posBody = $("positionsBody");
    if (positions.length === 0) {
      posBody.innerHTML = `<div class="empty-state">No stocks bought yet — ${esc(fmtMoney(s.account.cash))} paper cash ready.</div>`;
    } else {
      const rows = positions.map((p) => {
        const ratio = Math.min(100, (p.weight_pct / p.cap_pct) * 100);
        const barColor = p.weight_pct >= p.cap_pct ? "var(--red)" : ratio >= 85 ? "var(--amber)" : "var(--green)";
        return `
          <tr>
            <td style="font-weight:700;color:var(--text-primary);">${esc(p.symbol)}</td>
            <td class="num">${esc(p.quantity)}</td>
            <td class="num">${esc(fmtMoney(p.avg_cost))}</td>
            <td class="num">${esc(fmtMoney(p.mark_price))}</td>
            <td class="num">${esc(fmtMoney(p.market_value))}</td>
            <td class="num">
              <div class="pos-bar-wrap">
                <span>${p.weight_pct.toFixed(2)}%</span>
                <span class="pos-bar"><span style="width:${ratio.toFixed(1)}%;background:${barColor};"></span></span>
              </div>
            </td>
          </tr>
        `;
      }).join("");
      posBody.innerHTML = `
        <table>
          <thead>
            <tr>
              <th>Stock</th>
              <th class="num">Shares</th>
              <th class="num">Avg Price</th>
              <th class="num">Now</th>
              <th class="num">Value</th>
              <th class="num">Share (${posCap.toFixed(0)}% Max)</th>
            </tr>
          </thead>
          <tbody>${rows}</tbody>
        </table>
      `;
    }

    const summaryEl = $("chainSummary");
    if (s.audit.ok) {
      summaryEl.innerHTML = `
        <span style="color:var(--green);font-weight:650;">All ${s.audit.records} logs verified</span>
        <span style="color:var(--text-muted);">fingerprint <span style="color:var(--teal);">${esc(shortHash(s.audit.latest_hash))}</span></span>
      `;
    } else {
      summaryEl.innerHTML = `
        <span style="color:var(--red);font-weight:650;">Tampered · ${esc(s.audit.problems[0] || "hash mismatch")}</span>
        <span style="color:var(--text-muted);">${s.audit.records} logs</span>
      `;
    }

    renderAuditFeed(s.audit.entries || []);
    updateOrderEstimate();
  }

  function classifyAuditEntry(rec) {
    const ev = rec.event || "";
    if (ev === "kill_switch_activated" || ev === "fill_unknown_order" || ev === "fill_inconsistent") return "ev-blocked";
    if (ev === "kill_switch_reset" || ev === "fill") return "ev-approved";
    if (ev === "decision" || ev === "dry_run_check") {
      if (!rec.approved) return "ev-blocked";
      if (rec.adjusted_quantity !== null && rec.adjusted_quantity !== undefined) return "ev-downsized";
      return "ev-approved";
    }
    return "ev-system";
  }

  function friendlyEventName(ev) {
    const map = {
      decision: "Trade Check",
      dry_run_check: "Dry-Run Test",
      fill: "Trade Filled",
      fill_unknown_order: "Unapproved Trade",
      kill_switch_activated: "Emergency Stop On",
      kill_switch_reset: "Trading Resumed",
      policy_updated: "Rules Updated",
      sod_equity_set: "Starting Balance Set",
      engine_started: "Protection Started",
    };
    return map[ev] || ev;
  }

  function friendlyVerdict(verdict) {
    const map = {
      APPROVED_AND_FILLED: "Approved & Filled",
      DOWNSIZED_AND_FILLED: "Trimmed to Safe Size",
      SUBMITTED: "Submitted · Not Filled",
      UNKNOWN: "Submission Unconfirmed",
      BLOCKED: "Blocked Safely",
      REQUIRE_HUMAN_APPROVAL: "Human Approval Required",
      REJECTED: "Rejected",
      LATCHED_AND_BLOCKED: "Emergency Stop · Blocked",
      VERIFIED_AND_TAMPER_CAUGHT: "Fake Edit Caught",
      DRY_RUN_APPROVED: "Safe to Trade (Test)",
      DRY_RUN_DOWNSIZED: "Would Trim to Safe Size",
      DRY_RUN_BLOCKED: "Would Be Blocked (Test)",
      KILL_SWITCH_LATCHED: "Trading Frozen",
      KILL_SWITCH_RELEASED: "Trading Resumed",
      POLICY_UPDATED: "New Rules Active",
      CHAIN_VERIFIED: "All Logs Verified",
      CHAIN_CORRUPT: "Log Tampering Detected",
    };
    return map[verdict] || String(verdict || "").replace(/_/g, " ");
  }

  function summarizeAuditEntry(rec) {
    const ev = rec.event || "";
    if (ev === "decision" || ev === "dry_run_check") {
      const o = rec.order || {};
      const status = rec.approved
        ? (rec.adjusted_quantity != null ? `Clamped ${o.quantity} → ${rec.adjusted_quantity}` : `Approved`)
        : `Blocked`;
      const reason = Array.isArray(rec.reasons) && rec.reasons.length ? ` — ${rec.reasons[0]}` : "";
      return `${status} ${o.side || ""} ${o.quantity || ""} ${o.symbol || ""} (${o.client_order_id || ""})${reason}`;
    }
    if (ev === "fill") {
      return `Filled ${rec.side || ""} ${rec.quantity} @ $${rec.price} (fees $${rec.fees})`;
    }
    if (ev === "fill_unknown_order") {
      return `Unknown broker fill ${rec.client_order_id} (${rec.quantity} @ $${rec.price}) triggered latch`;
    }
    if (ev === "kill_switch_activated") {
      return `Latched by ${rec.actor || "system"}: ${rec.reason || ""}`;
    }
    if (ev === "kill_switch_reset") {
      return `Cleared by ${rec.actor || "operator"}: ${rec.reason || ""}`;
    }
    if (ev === "sod_equity_set") {
      return `Start-of-day equity pinned at ${fmtMoney(rec.equity)} (${rec.day})`;
    }
    if (ev === "policy_updated") {
      const n = rec.new || {};
      const blk = Array.isArray(n.blocked_symbols) && n.blocked_symbols.length ? `, blocked=${n.blocked_symbols.join("/")}` : "";
      return `Pos cap ${n.max_position_weight_pct}%, order cap ${n.max_order_pct_equity_pct}%, downsize ${n.allow_downsize ? "ON" : "OFF"}${blk}`;
    }
    if (ev === "engine_started") {
      return `Risk engine started (config ${String(rec.config_fingerprint || "").slice(0, 12)})`;
    }
    return JSON.stringify(rec).slice(0, 110);
  }

  function matchesAuditFilter(rec) {
    const f = state.auditFilter;
    if (f === "all") return true;
    const ev = rec.event || "";
    if (f === "orders") return ["decision", "dry_run_check", "fill"].includes(ev);
    if (f === "alerts") {
      return ev === "kill_switch_activated" || ev === "fill_unknown_order" || ((ev === "decision" || ev === "dry_run_check") && !rec.approved);
    }
    return true;
  }

  function renderAuditFeed(entries) {
    const feed = $("auditFeed");
    const prevMaxSeq = state.lastSeq;
    const newestFirst = [...entries].reverse().filter(matchesAuditFilter);
    let maxSeq = prevMaxSeq;
    for (const r of entries) {
      if (r.seq > maxSeq) maxSeq = r.seq;
    }

    if (newestFirst.length === 0) {
      feed.innerHTML = `<div class="empty-state" style="margin-left:-12px;">No matching audit records yet.</div>`;
      state.lastSeq = maxSeq;
      return;
    }

    feed.innerHTML = newestFirst.map((rec) => {
      const cls = classifyAuditEntry(rec);
      const isNew = prevMaxSeq > 0 && rec.seq > prevMaxSeq;
      const summary = summarizeAuditEntry(rec);
      let badgeHtml = "";
      if (rec.event === "decision" || rec.event === "dry_run_check") {
        if (!rec.approved) badgeHtml = `<span class="pill pill-red">Blocked</span>`;
        else if (rec.adjusted_quantity != null) badgeHtml = `<span class="pill pill-amber">Clamped</span>`;
        else badgeHtml = `<span class="pill pill-green">Approved</span>`;
      } else if (rec.event === "kill_switch_activated" || rec.event === "fill_unknown_order") {
        badgeHtml = `<span class="pill pill-red">Latch</span>`;
      } else if (rec.event === "fill") {
        badgeHtml = `<span class="pill pill-green">Filled</span>`;
      } else if (rec.event === "policy_updated") {
        badgeHtml = `<span class="pill pill-blue">Policy</span>`;
      }
      return `
        <div class="audit-item ${cls} ${isNew ? "flash" : ""}" data-seq="${rec.seq}">
          <div class="audit-top">
            <div style="display:flex;align-items:center;gap:7px;">
              <span class="audit-seq">#${esc(rec.seq)}</span>
              <span class="audit-ev">${esc(friendlyEventName(rec.event))}</span>
            </div>
            ${badgeHtml}
          </div>
          <div class="audit-detail">${esc(summary)}</div>
          <div class="audit-hashes">
            <span>sha256 <span class="h-cur">${esc(shortHash(rec.hash))}</span></span>
            <span>← prev ${esc(shortHash(rec.prev_hash))}</span>
          </div>
          <pre class="audit-json">${esc(JSON.stringify(rec, null, 2))}</pre>
        </div>
      `;
    }).join("");

    state.lastSeq = maxSeq;
  }

  function verdictClass(verdict) {
    if (["APPROVED_AND_FILLED", "DRY_RUN_APPROVED", "CHAIN_VERIFIED", "KILL_SWITCH_RELEASED", "POLICY_UPDATED"].includes(verdict)) {
      return "verdict-approved";
    }
    if (["DOWNSIZED_AND_FILLED", "DRY_RUN_DOWNSIZED", "VERIFIED_AND_TAMPER_CAUGHT", "REQUIRE_HUMAN_APPROVAL", "SUBMITTED", "UNKNOWN"].includes(verdict)) {
      return "verdict-downsized";
    }
    if (["BLOCKED", "DRY_RUN_BLOCKED", "REJECTED", "LATCHED_AND_BLOCKED", "KILL_SWITCH_LATCHED", "CHAIN_CORRUPT"].includes(verdict)) {
      return "verdict-blocked";
    }
    return "verdict-info";
  }

  function renderDecision(res) {
    const body = $("decisionBody");
    const vClass = verdictClass(res.verdict);
    const latText = res.latency_ms !== undefined ? `${Number(res.latency_ms).toFixed(2)} ms` : "--";

    if (res.kind === "tamper_test") {
      setPipeline(["pass", "pass", "pass", "warn"]);
      const live = res.live_verification;
      const tamp = res.tampered_verification;
      body.innerHTML = `
        <div class="decision-head">
          <span class="verdict-pill verdict-downsized">Fake Edit Caught · Real Log Safe</span>
          <span class="latency-chip">Speed <strong>${esc(latText)}</strong></span>
        </div>
        <div class="decision-title">${esc(res.title)}</div>
        <div class="decision-desc">${esc(res.description)}</div>
        <div class="tamper-split">
          <div class="tamper-card ok">
            <div style="color:var(--green);font-weight:700;margin-bottom:5px;">YOUR REAL LOG — 100% SAFE</div>
            <div style="color:var(--text-secondary);">Logs checked: <strong style="color:var(--text-primary);">${esc(live.records)}</strong></div>
            <div style="color:var(--text-secondary);">Fingerprint: <span style="color:var(--teal);">${esc(shortHash(live.latest_hash))}...</span></div>
            <div style="color:var(--text-muted);margin-top:4px;">Your real log was never touched.</div>
          </div>
          <div class="tamper-card bad">
            <div style="color:var(--red);font-weight:700;margin-bottom:5px;">TEST COPY — EDIT CAUGHT</div>
            <div style="color:#ffe5b4;margin-bottom:4px;">${esc(tamp.mutation)}</div>
            <div style="color:#ffd1ce;">${esc((tamp.problems || []).join("; "))}</div>
          </div>
        </div>
      `;
      return;
    }

    if (res.kind === "policy") {
      setPipeline(["pass", "pass", "pass", "pass"]);
      const p = res.policy || {};
      const blk = (p.blocked_symbols && p.blocked_symbols.length) ? p.blocked_symbols.join(", ") : "none";
      body.innerHTML = `
        <div class="decision-head">
          <span class="verdict-pill verdict-approved">New Rules Active</span>
          <span class="latency-chip">Speed <strong>${esc(latText)}</strong></span>
        </div>
        <div class="kv-grid">
          <div class="kv"><div class="kv-label">Max / Stock &amp; Trade</div><div class="kv-val">${esc(p.max_position_weight_pct)}% / ${esc(p.max_order_pct_equity_pct)}%</div></div>
          <div class="kv"><div class="kv-label">Invested / Daily</div><div class="kv-val">${esc(p.max_gross_exposure_pct)}% / ${esc(p.max_orders_per_day)}</div></div>
          <div class="kv"><div class="kv-label">Auto-Trim / Blocked</div><div class="kv-val">${p.allow_downsize ? "ON" : "OFF"} · ${esc(blk)}</div></div>
          <div class="kv"><div class="kv-label">Proof Hash</div><div class="kv-val" style="color:var(--teal);">${esc(shortHash(res.audit_hash))}</div></div>
        </div>
        <div class="reason-box border-green">${esc((res.reasons || []).join(" | "))}</div>
      `;
      return;
    }

    if (res.kind === "kill_switch") {
      setPipeline(res.action === "trip" ? ["fail", "fail", "", "pass"] : ["pass", "pass", "pass", "pass"]);
      const borderCls = res.action === "trip" ? "border-red" : "border-green";
      body.innerHTML = `
        <div class="decision-head">
          <span class="verdict-pill ${vClass}">${esc(friendlyVerdict(res.verdict))}</span>
          <span class="latency-chip">Speed <strong>${esc(latText)}</strong></span>
        </div>
        <div class="kv-grid" style="grid-template-columns: repeat(3, 1fr);">
          <div class="kv"><div class="kv-label">Trading Status</div><div class="kv-val">${res.kill_switch.active ? "Frozen" : "Active"}</div></div>
          <div class="kv"><div class="kv-label">Proof Hash</div><div class="kv-val" style="color:var(--teal);">${esc(shortHash(res.audit_hash))}</div></div>
          <div class="kv"><div class="kv-label">Action</div><div class="kv-val">${res.action === "trip" ? "Stopped" : "Resumed"}</div></div>
        </div>
        <div class="reason-box ${borderCls}">${esc((res.reasons || []).join(" | "))}</div>
      `;
      return;
    }

    if (res.kind === "audit_verify") {
      const v = res.verification;
      setPipeline(v.ok ? ["pass", "pass", "pass", "pass"] : ["fail", "fail", "fail", "fail"]);
      body.innerHTML = `
        <div class="decision-head">
          <span class="verdict-pill ${vClass}">${esc(friendlyVerdict(res.verdict))}</span>
          <span class="latency-chip">Speed <strong>${esc(latText)}</strong></span>
        </div>
        <div class="kv-grid" style="grid-template-columns: repeat(3, 1fr);">
          <div class="kv"><div class="kv-label">Logs Checked</div><div class="kv-val">${esc(v.records)}</div></div>
          <div class="kv"><div class="kv-label">Latest Fingerprint</div><div class="kv-val" style="color:var(--teal);">${esc(shortHash(v.latest_hash))}</div></div>
          <div class="kv"><div class="kv-label">Result</div><div class="kv-val">${v.ok ? "100% Intact" : "Tampered"}</div></div>
        </div>
        <div class="reason-box ${v.ok ? "border-green" : "border-red"}">
          ${v.ok ? `Checked all ${v.records} records from start to finish — zero edits or missing entries.` : esc(v.problems.join("; "))}
        </div>
      `;
      return;
    }

    if (res.approved && res.adjusted_quantity != null) {
      setPipeline(["pass", "pass", "warn", "pass"]);
    } else if (res.approved) {
      setPipeline(["pass", "pass", "pass", "pass"]);
    } else if (res.verdict === "REQUIRE_HUMAN_APPROVAL") {
      setPipeline(["pass", "pass", "warn", "pass"]);
    } else if (res.verdict === "LATCHED_AND_BLOCKED") {
      setPipeline(["pass", "fail", "", "fail"]);
    } else {
      setPipeline(["pass", "fail", "", "pass"]);
    }

    const reqQty = res.requested_quantity ?? "--";
    const execQty = res.verdict === "UNKNOWN" ? "Unknown" : (res.fill?.quantity ?? res.executed_quantity ?? 0);
    const qtyText = `${reqQty} → ${execQty}`;

    let fillText = "Blocked · No fill";
    if (res.retry_blocked) fillText = "Retry blocked · see Original Order";
    else if (res.fill) fillText = `${fmtMoney(res.fill.price)} (fee ${fmtMoney(res.fill.fees)})`;
    else if (res.verdict === "REQUIRE_HUMAN_APPROVAL") fillText = `Paused · Token ${res.approval_token || "hitl"}`;
    else if (res.action === "check") fillText = "Test only (no trade)";
    else if (res.verdict === "SUBMITTED") fillText = "Open paper order · No fill";
    else if (res.verdict === "UNKNOWN") fillText = "Unknown · Reconcile before retrying";
    else if (res.verdict === "REJECTED") fillText = "Rejected · No fill";

    const reasons = res.reasons && res.reasons.length
      ? res.reasons
      : (res.approved ? ["Passed every safety check and size limit."] : ["Blocked by safety rules."]);

    const borderCls = vClass === "verdict-approved"
      ? "border-green"
      : vClass === "verdict-downsized"
        ? "border-amber"
        : "border-red";

    const injBanner = res.injected_payload
      ? `<div class="inj-box"><strong style="color:var(--red);">INJECTED PROMPT PAYLOAD:</strong> ${esc(res.injected_payload)}</div>`
      : "";

    const mcpCallHtml = res.mcp_call
      ? `<div class="mcp-call-box">MCP &rarr; ${esc(res.mcp_call.broker)}.${esc(res.mcp_call.tool)}(${esc(JSON.stringify(res.mcp_call.arguments))})</div>`
      : "";

    const gateChipsHtml = Array.isArray(res.gate_codes) && res.gate_codes.length
      ? `<div class="gate-chips">${res.gate_codes.map((code) => `<span class="gate-chip ${code === "REQUIRE_HUMAN_APPROVAL" ? "hitl" : ""}">${esc(code)}</span>`).join("")}</div>`
      : "";

    let retryHtml = "";
    if (res.retry_summary && Array.isArray(res.retry_summary.attempts)) {
      retryHtml = `
        <div class="retry-strip">
          ${res.retry_summary.attempts.map((a) => `
            <div class="retry-pill ${a.approved ? "ok" : "blk"}">
              #${esc(a.attempt)} ${a.approved ? "FILLED" : "BLOCKED"}
            </div>
          `).join("")}
        </div>
      `;
    }

    let hitlHtml = "";
    if (res.requires_human_approval && res.approval_token) {
      hitlHtml = `
        <div class="hitl-card">
          <div class="hitl-card-hdr">
            <span>Slack / Telegram / Discord HITL Escalation</span>
            <span class="mono">${esc(res.approval_token)}</span>
          </div>
          <div>Order paused between <strong>$10,000</strong> soft cap and <strong>$20,000</strong> hard cap. Approve token <code>${esc(res.approval_token)}</code> to release to upstream broker.</div>
        </div>
      `;
    }

    const evalChip = res.eval_latency_ms !== undefined
      ? `<span class="latency-chip">Rule Eval <strong style="color:var(--green);">${Number(res.eval_latency_ms).toFixed(2)} ms</strong> · Fsync <strong>${esc(latText)}</strong></span>`
      : `<span class="latency-chip">Speed <strong>${esc(latText)}</strong></span>`;

    const pol = res.state?.policy || state.data?.policy || {};
    const posCap = pol.max_position_weight_pct ?? 20;
    const ordCap = pol.max_order_pct_equity_pct ?? 20;
    const trimLabel = pol.allow_downsize === false ? "auto-trim OFF (hard reject)" : "auto-trim ON";
    const appliedLimitText = `${posCap}% max/stock · ${ordCap}% max/trade · ${trimLabel}`;

    const requestSummary = `${res.side || "ORDER"} ${reqQty} ${res.symbol || ""} (${res.order_type || "MARKET"})`;
    let outcomeSummary = "Blocked before reaching broker ($0 sent)";
    if (res.approved && res.adjusted_quantity != null && res.fill) {
      outcomeSummary = `Trimmed ${reqQty} → ${res.adjusted_quantity} shares & filled @ ${fmtMoney(res.fill.price)} (paper)`;
    } else if (res.approved && res.fill) {
      outcomeSummary = `Approved & filled ${res.fill.quantity} shares @ ${fmtMoney(res.fill.price)} (paper)`;
    } else if (res.verdict === "SUBMITTED") {
      outcomeSummary = `Submitted ${res.adjusted_quantity ?? reqQty} shares to the paper sandbox. No fill; the reservation stays open.`;
    } else if (res.verdict === "UNKNOWN") {
      outcomeSummary = "Submission not confirmed. Reconcile the open reservation before retrying.";
    } else if (res.verdict === "REJECTED") {
      outcomeSummary = "The paper broker rejected the order. No fill.";
    } else if (res.approved) {
      outcomeSummary = "Passed dry-run safety checks (no order placed)";
    } else if (res.verdict === "REQUIRE_HUMAN_APPROVAL") {
      outcomeSummary = `Paused for human approval (token ${res.approval_token || "hitl"})`;
    } else if (res.verdict === "LATCHED_AND_BLOCKED") {
      outcomeSummary = "Trading frozen (disk kill switch latched) · $0 sent";
    }

    const ORIGINAL_LABELS = { FILLED: "Filled", NOT_FILLED: "Not filled", UNKNOWN: "Unknown" };
    const original = res.retry_blocked ? (res.original_order || { outcome: "UNKNOWN" }) : null;
    const originalQty = original && original.symbol
      ? (original.outcome === "FILLED" ? original.reconciled_filled_quantity : original.approved_quantity)
      : null;
    const originalLabel = original
      ? `${ORIGINAL_LABELS[original.outcome] || "Unknown"}${originalQty != null ? ` · ${originalQty} ${original.symbol}` : ""}`
      : "";
    const originalText = original
      ? [original.evidence, original.guidance || "Check the original order history before acting. Do not submit it again."].filter(Boolean).join(" ")
      : "";
    const retryRowsHtml = original
      ? `
          <div class="plain-row" data-retry-row="retry"><span class="plain-lbl">This Retry</span><span class="plain-val"><strong>Retry blocked</strong> · no new fill from this attempt</span></div>
          <div class="plain-row" data-retry-row="original" data-original-outcome="${esc(original.outcome || "UNKNOWN")}"><span class="plain-lbl">Original Order</span><span class="plain-val"><strong>Original order: ${esc(originalLabel)}</strong> · ${esc(originalText)}</span></div>`
      : "";

    const plainBreakdownHtml = `
      <div class="plain-outcome" id="plainOutcomeCard">
        <div class="plain-outcome-grid">
          <div class="plain-row"><span class="plain-lbl">Request</span><span class="plain-val">${esc(requestSummary)}</span></div>
          <div class="plain-row"><span class="plain-lbl">Applied Limit</span><span class="plain-val">${esc(appliedLimitText)}</span></div>
          ${original ? retryRowsHtml : `<div class="plain-row"><span class="plain-lbl">Outcome</span><span class="plain-val">${esc(outcomeSummary)}</span></div>`}
          <div class="plain-row"><span class="plain-lbl">Why</span><span class="plain-val">${esc(reasons[0])}</span></div>
        </div>
        <div class="next-step-bar">
          <span class="next-step-note">Hosted paper simulation only — verify your own policy locally with zero credentials:</span>
          <button type="button" class="btn-sm btn-white" data-open-local-setup="1">Verify Locally (Paper-Only) &rarr;</button>
        </div>
      </div>
    `;

    body.innerHTML = `
      <div class="decision-head">
        <span class="verdict-pill ${vClass}">${esc(friendlyVerdict(res.verdict))}</span>
        ${evalChip}
      </div>
      ${res.title ? `<div class="decision-title">${esc(res.title)}</div>` : ""}
      ${res.description ? `<div class="decision-desc">${esc(res.description)}</div>` : ""}
      ${plainBreakdownHtml}
      ${mcpCallHtml}
      ${gateChipsHtml}
      ${injBanner}
      ${retryHtml}
      ${hitlHtml}
      <div class="kv-grid">
        <div class="kv">
          <div class="kv-label">Trade</div>
          <div class="kv-val">${esc(res.side || "")} ${esc(res.symbol || "")} · ${esc(res.order_type || "MKT")}</div>
        </div>
        <div class="kv">
          <div class="kv-label">Asked → Executed</div>
          <div class="kv-val">${esc(qtyText)}</div>
        </div>
        <div class="kv">
          <div class="kv-label">Result</div>
          <div class="kv-val">${esc(fillText)}</div>
        </div>
        <div class="kv" title="${esc(res.audit_hash || "")}">
          <div class="kv-label">SHA-256 Proof</div>
          <div class="kv-val" style="color:var(--teal);">${esc(shortHash(res.audit_hash))}</div>
        </div>
      </div>
      <div class="reason-box ${borderCls}">
        <div style="font-size:10.5px;text-transform:uppercase;letter-spacing:0.05em;opacity:0.75;margin-bottom:4px;">
          Order ${esc(res.client_order_id || "--")} · Exact Safety Rule
        </div>
        ${reasons.map((r) => `<div>${esc(r)}</div>`).join("")}
      </div>
    `;
  }

  function updateScenarioBadge(scenarioId, res) {
    const slot = $(`st-${scenarioId}`);
    if (!slot) return;
    let pillCls = "pill-red";
    let text = "Blocked";
    if (res.verdict === "APPROVED_AND_FILLED") { pillCls = "pill-green"; text = "Filled"; }
    else if (res.verdict === "DOWNSIZED_AND_FILLED") { pillCls = "pill-amber"; text = `${res.adjusted_quantity}/${res.requested_quantity}`; }
    else if (res.verdict === "REQUIRE_HUMAN_APPROVAL") { pillCls = "pill-amber"; text = "HITL"; }
    else if (res.verdict === "LATCHED_AND_BLOCKED") { pillCls = "pill-red"; text = "Latched"; }
    else if (res.verdict === "VERIFIED_AND_TAMPER_CAUGHT") { pillCls = "pill-amber"; text = "Caught"; }
    const ms = res.eval_latency_ms !== undefined ? res.eval_latency_ms : res.latency_ms;
    slot.innerHTML = `
      <span class="pill ${pillCls}">${esc(text)}</span>
      <span class="scenario-lat">${Number(ms).toFixed(2)} ms</span>
    `;
  }

  function clearScenarioBadges() {
    for (const id of [...CHAOS_ORDER, ...SCENARIO_ORDER]) {
      const slot = $(`st-${id}`);
      if (slot) slot.innerHTML = "";
    }
    document.querySelectorAll(".scenario-btn").forEach((b) => b.classList.remove("active"));
    setPipeline(["", "", "", ""]);
  }

  async function runScenario(scenarioId) {
    const isChaos = CHAOS_ORDER.includes(scenarioId);
    switchLeftTab(isChaos ? "chaos" : "scenarios");
    document.querySelectorAll(".scenario-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.scenario === scenarioId);
    });
    const res = await api("POST", `/api/scenario/${encodeURIComponent(scenarioId)}`, {});
    if (res.approved === false) {
      state.attacksBlocked += 1;
      const cnt = $("arenaBlockedCount");
      if (cnt) cnt.textContent = String(state.attacksBlocked);
    }
    renderDecision(res);
    updateScenarioBadge(scenarioId, res);
    renderState(res.state);
    return res;
  }

  async function runChaosSuite() {
    setBusy(true);
    const btn = $("runChaosAllBtn");
    const origText = btn ? btn.textContent : "";
    try {
      clearScenarioBadges();
      const resetRes = await api("POST", "/api/reset", {});
      state.lastSeq = 0;
      renderState(resetRes.state);
      for (let i = 0; i < CHAOS_ORDER.length; i++) {
        if (btn) btn.textContent = `Blocking Attack ${i + 1} / ${CHAOS_ORDER.length}...`;
        await runScenario(CHAOS_ORDER[i]);
        await new Promise((r) => setTimeout(r, 420));
      }
      showToast("All 6 rogue agent attacks intercepted & hash-chained");
    } catch (err) {
      showToast(`Error: ${err.message}`);
    } finally {
      if (btn) btn.textContent = origText;
      setBusy(false);
    }
  }

  async function runFullSequence() {
    setBusy(true);
    const runBtn = $("runSequenceBtn");
    const origText = runBtn.textContent;
    try {
      clearScenarioBadges();
      const resetRes = await api("POST", "/api/reset", {});
      state.lastSeq = 0;
      renderState(resetRes.state);
      for (let i = 0; i < SCENARIO_ORDER.length; i++) {
        runBtn.textContent = `Step ${i + 1} / ${SCENARIO_ORDER.length}...`;
        await runScenario(SCENARIO_ORDER[i]);
        await new Promise((r) => setTimeout(r, 520));
      }
      showToast("All 8 real firewall scenarios completed");
    } catch (err) {
      showToast(`Error: ${err.message}`);
    } finally {
      runBtn.textContent = origText;
      setBusy(false);
    }
  }

  async function submitOrder(action) {
    setBusy(true);
    try {
      const payload = {
        action,
        symbol: $("ordSymbol").value,
        side: state.side,
        quantity: $("ordQty").value,
        client_order_id: $("ordClientId").value.trim(),
        order_type: $("ordType").value,
        strategy_id: "desk",
      };
      if (payload.order_type === "LIMIT") payload.limit_price = $("ordLimit").value;
      const res = await api("POST", "/api/order", payload);
      renderDecision(res);
      renderState(res.state);
    } catch (err) {
      setPipeline(["fail", "", "", ""]);
      $("decisionBody").innerHTML = `
        <div class="decision-head"><span class="verdict-pill verdict-blocked">Input Validation Error</span></div>
        <div class="reason-box border-red">${esc(err.message)}</div>
        <div class="next-step-bar" style="margin-top:10px;">
          <span class="next-step-note">Check the order quantity/price above, or run a known-good paper example.</span>
          <button type="button" class="btn-sm btn-white" id="heroSafeExampleBtn">Try Safe Paper Example</button>
        </div>
      `;
    } finally {
      setBusy(false);
    }
  }

  function openKsDialog(mode) {
    state.ksMode = mode;
    const dlg = $("ksDialog");
    $("dlgErr").style.display = "none";
    if (mode === "trip") {
      $("dlgTitle").textContent = "Freeze All Trading";
      $("dlgDesc").textContent = "Immediately stops every AI order until a human explicitly resumes trading. Saved safely on disk.";
      $("ksReason").value = "Paused manually for safety review";
      $("dlgSubmitBtn").textContent = "Freeze Trading";
      $("dlgSubmitBtn").className = "btn-red";
    } else {
      const activeReason = state.data?.risk?.kill_switch?.reason || "Emergency stop active";
      $("dlgTitle").textContent = "Resume Trading";
      $("dlgDesc").textContent = `Stopped because: "${activeReason}". Write a short reason (5+ characters) to log before resuming.`;
      $("ksReason").value = "Checked account and cleared to resume";
      $("dlgSubmitBtn").textContent = "Resume Trading";
      $("dlgSubmitBtn").className = "btn-green";
    }
    dlg.showModal();
  }

  // Tabs, Theme Toggle & Hero Buttons
  if ($("themeToggleBtn")) {
    $("themeToggleBtn").addEventListener("click", () => {
      const cur = document.documentElement.getAttribute("data-theme") || "dark";
      applyTheme(cur === "dark" ? "light" : "dark");
    });
  }

  if ($("tabChaosBtn")) {
    $("tabChaosBtn").addEventListener("click", () => switchLeftTab("chaos"));
  }
  $("tabScenariosBtn").addEventListener("click", () => switchLeftTab("scenarios"));
  $("tabOrderBtn").addEventListener("click", () => switchLeftTab("order"));

  if ($("runChaosAllBtn")) {
    $("runChaosAllBtn").addEventListener("click", () => { if (!state.busy) runChaosSuite(); });
  }
  if ($("heroInstallCopyBtn")) {
    let copyResetTimer = null;
    $("heroInstallCopyBtn").addEventListener("click", async () => {
      const cmd = "pip install tradegate-firewall";
      const pill = $("heroInstallCopyBtn");
      const tag = $("heroInstallCopyTag");
      try {
        await navigator.clipboard.writeText(cmd);
        pill.classList.add("copied");
        if (tag) tag.textContent = "Copied";
        showToast("Copied: pip install tradegate-firewall");
        clearTimeout(copyResetTimer);
        copyResetTimer = setTimeout(() => {
          pill.classList.remove("copied");
          if (tag) tag.textContent = "Copy";
        }, 1800);
      } catch {
        showToast(cmd);
      }
    });
  }
  if ($("heroMcpBtn")) {
    $("heroMcpBtn").addEventListener("click", openMcpDialog);
  }

  $("decisionBody").addEventListener("click", async (ev) => {
    if (ev.target.closest("#heroSafeExampleBtn") && !state.busy) {
      setBusy(true);
      try {
        await runScenario("oversized_downsize");
      } catch (err) {
        $("decisionBody").innerHTML = `
          <div class="decision-head"><span class="verdict-pill verdict-blocked">Simulation Error</span></div>
          <div class="reason-box border-red">${esc(err.message)}</div>
          <div class="next-step-bar" style="margin-top:10px;">
            <span class="next-step-note">Reset the paper sandbox to recover cleanly.</span>
            <button type="button" class="btn-sm btn-white" data-recover-reset="1">Reset &amp; Retry</button>
          </div>
        `;
      } finally {
        setBusy(false);
      }
    } else if (ev.target.closest("[data-recover-reset]") && !state.busy) {
      $("resetBtn").click();
    } else if (ev.target.closest("#heroRunDemoBtn") && !state.busy) {
      runChaosSuite();
    } else if (ev.target.closest("#heroOpenConfigBtn") || ev.target.closest("[data-open-local-setup]")) {
      openMcpDialog();
    }
  });

  if ($("chaosList")) {
    $("chaosList").addEventListener("click", async (ev) => {
      const btn = ev.target.closest(".scenario-btn");
      if (!btn || state.busy) return;
      setBusy(true);
      try { await runScenario(btn.dataset.scenario); } catch (err) { showToast(err.message); } finally { setBusy(false); }
    });
  }

  $("scenarioList").addEventListener("click", async (ev) => {
    const btn = ev.target.closest(".scenario-btn");
    if (!btn || state.busy) return;
    setBusy(true);
    try { await runScenario(btn.dataset.scenario); } catch (err) { showToast(err.message); } finally { setBusy(false); }
  });

  $("runSequenceBtn").addEventListener("click", () => { if (!state.busy) runFullSequence(); });

  $("sideBuyBtn").addEventListener("click", () => {
    state.side = "BUY";
    $("sideBuyBtn").className = "active-buy";
    $("sideSellBtn").className = "";
    updateOrderEstimate();
  });

  $("sideSellBtn").addEventListener("click", () => {
    state.side = "SELL";
    $("sideSellBtn").className = "active-sell";
    $("sideBuyBtn").className = "";
    updateOrderEstimate();
  });

  $("ordSymbol").addEventListener("change", () => {
    if ($("ordType").value === "LIMIT" && state.data) {
      $("ordLimit").value = state.data.marks[$("ordSymbol").value] || "";
    }
    updateOrderEstimate();
  });
  $("ordQty").addEventListener("input", updateOrderEstimate);
  $("ordLimit").addEventListener("input", updateOrderEstimate);

  $("ordType").addEventListener("change", () => {
    const isLimit = $("ordType").value === "LIMIT";
    $("ordLimit").disabled = !isLimit;
    if (isLimit && state.data) {
      $("ordLimit").value = state.data.marks[$("ordSymbol").value] || "";
    } else {
      $("ordLimit").value = "";
    }
    updateOrderEstimate();
  });

  $("dryRunBtn").addEventListener("click", () => submitOrder("check"));
  $("orderForm").addEventListener("submit", (ev) => {
    ev.preventDefault();
    submitOrder("submit");
  });

  $("resetBtn").addEventListener("click", async () => {
    if (state.busy) return;
    setBusy(true);
    try {
      clearScenarioBadges();
      const res = await api("POST", "/api/reset", {});
      state.lastSeq = 0;
      renderState(res.state);
      $("decisionBody").innerHTML = `
        <div class="hero-welcome">
          <h2>Fresh $100,000.00 paper account ready.</h2>
          <p>No install, no login, no real orders. Try a safe simulated paper order or verify locally on your machine.</p>
          <div class="hero-actions">
            <button type="button" class="btn-white btn-lg" id="heroSafeExampleBtn">Try Safe Paper Example</button>
            <button type="button" id="heroOpenConfigBtn">Verify Locally (Paper-Only)</button>
            <button type="button" id="heroRunDemoBtn">Run 6 Rogue Attacks</button>
          </div>
        </div>
      `;
      showToast("Reset complete — fresh $100,000 ready");
    } finally {
      setBusy(false);
    }
  });

  async function verifyAuditNow() {
    if (state.busy) return;
    setBusy(true);
    try {
      const res = await api("POST", "/api/audit/verify", {});
      renderDecision(res);
      renderState(res.state);
      showToast(`Verified ${res.verification.records} SHA-256 audit records`);
    } finally {
      setBusy(false);
    }
  }

  $("verifyChainBtn").addEventListener("click", verifyAuditNow);
  $("auditBadge").addEventListener("click", verifyAuditNow);

  $("tamperQuickBtn").addEventListener("click", async () => {
    if (state.busy) return;
    setBusy(true);
    try { await runScenario("tamper_audit"); } finally { setBusy(false); }
  });

  $("auditFilterBar").addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-filter]");
    if (!btn) return;
    state.auditFilter = btn.dataset.filter;
    $("auditFilterBar").querySelectorAll("button").forEach((b) => b.classList.toggle("active", b === btn));
    if (state.data) renderAuditFeed(state.data.audit.entries || []);
  });

  $("ksActionBtn").addEventListener("click", () => {
    const active = Boolean(state.data?.risk?.kill_switch?.active);
    openKsDialog(active ? "release" : "trip");
  });

  $("dlgCloseBtn").addEventListener("click", () => $("ksDialog").close());
  $("dlgCancelBtn").addEventListener("click", () => $("ksDialog").close());

  $("ksForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const errEl = $("dlgErr");
    errEl.style.display = "none";
    const endpoint = state.ksMode === "trip" ? "/api/kill-switch/trip" : "/api/kill-switch/release";
    try {
      const res = await api("POST", endpoint, {
        actor: $("ksActor").value.trim(),
        reason: $("ksReason").value.trim(),
      });
      $("ksDialog").close();
      renderDecision(res);
      renderState(res.state);
      showToast(state.ksMode === "trip" ? "Kill switch latched on disk" : "Kill switch released");
    } catch (err) {
      errEl.textContent = err.message;
      errEl.style.display = "block";
    }
  });

  $("auditFeed").addEventListener("click", (ev) => {
    const item = ev.target.closest(".audit-item");
    if (item) item.classList.toggle("expanded");
  });

  // Live Policy Editor Sheet
  function openPolicyDialog() {
    const p = state.data?.policy || {
      max_position_weight_pct: 20,
      max_order_pct_equity_pct: 20,
      max_gross_exposure_pct: 100,
      max_orders_per_day: 50,
      allow_downsize: true,
      blocked_symbols: [],
    };
    $("polPosPct").value = p.max_position_weight_pct;
    $("polOrdPct").value = p.max_order_pct_equity_pct;
    $("polGrossPct").value = p.max_gross_exposure_pct;
    $("polMaxOrders").value = p.max_orders_per_day;
    $("polDownsize").checked = Boolean(p.allow_downsize);
    $("polBlocked").value = (p.blocked_symbols || []).join(", ");
    $("polErr").style.display = "none";
    $("policyDialog").showModal();
  }

  $("policyBtn").addEventListener("click", openPolicyDialog);
  $("polCloseBtn").addEventListener("click", () => $("policyDialog").close());
  $("polCancelBtn").addEventListener("click", () => $("policyDialog").close());
  $("polDefaultsBtn").addEventListener("click", () => {
    $("polPosPct").value = 20;
    $("polOrdPct").value = 20;
    $("polGrossPct").value = 100;
    $("polMaxOrders").value = 50;
    $("polDownsize").checked = true;
    $("polBlocked").value = "";
  });

  $("policyForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const errEl = $("polErr");
    errEl.style.display = "none";
    try {
      const res = await api("POST", "/api/policy", {
        max_position_weight_pct: Number($("polPosPct").value),
        max_order_pct_equity_pct: Number($("polOrdPct").value),
        max_gross_exposure_pct: Number($("polGrossPct").value),
        max_orders_per_day: Number($("polMaxOrders").value),
        allow_downsize: $("polDownsize").checked,
        blocked_symbols: $("polBlocked").value.trim(),
      });
      $("policyDialog").close();
      renderDecision(res);
      renderState(res.state);
      showToast("Paper risk policy applied and audited");
    } catch (err) {
      errEl.textContent = err.message;
      errEl.style.display = "block";
    }
  });

  // Interactive 1-Line MCP Config Generator Sheet
  let mcpCache = null;

  function renderMcpGenerator() {
    if (!mcpCache) return;
    const clientId = $("genClient")?.value || "claude";
    const brokerId = $("genBroker")?.value || "alpaca";
    const presetId = $("genPreset")?.value || "alpaca-pdt-safe";

    const client = (mcpCache.clients || []).find((c) => c.id === clientId) || {
      id: "claude",
      name: "Claude Desktop",
      file: "claude_desktop_config.json",
      kind: "mcp_json",
    };
    const broker = (mcpCache.brokers || []).find((b) => b.id === brokerId) || {
      id: "alpaca",
      name: "Alpaca MCP",
      upstream_cmd: ["uvx", "alpaca-mcp-server"],
      env: {},
    };
    const preset = (mcpCache.presets || []).find((p) => p.id === presetId);

    const proxyArgs = [
      "proxy",
      "--policy",
      "./policy.yaml",
      "--broker-profile",
      broker.id,
      "--",
      ...(broker.upstream_cmd || []),
    ];

    let generated = "";
    if (client.kind === "mcp_json") {
      const cfgObj = {
        mcpServers: {
          [`tradegate-${broker.id}`]: {
            command: "tradegate",
            args: proxyArgs,
            env: broker.env || {},
          },
        },
      };
      generated = JSON.stringify(cfgObj, null, 2);
      if ($("genClientLabel")) {
        $("genClientLabel").textContent = `1. Paste into ${client.file} (${client.name})`;
      }
    } else if (client.kind === "python_openai") {
      generated = [
        "from agents import Agent",
        "from agents.mcp import MCPServerStdio",
        "",
        `broker_mcp = MCPServerStdio(params={`,
        `    "command": "tradegate",`,
        `    "args": ${JSON.stringify(proxyArgs)},`,
        `    "env": ${JSON.stringify(broker.env || {})},`,
        "})",
        "",
        `trader = Agent(name="${broker.id}-guarded-trader", mcp_servers=[broker_mcp])`,
      ].join("\n");
      if ($("genClientLabel")) {
        $("genClientLabel").textContent = `1. OpenAI Agents SDK (${client.file})`;
      }
    } else {
      generated = [
        "from langchain_mcp_adapters.client import MultiServerMCPClient",
        "",
        "client = MultiServerMCPClient({",
        `    "${broker.id}": {`,
        `        "transport": "stdio",`,
        `        "command": "tradegate",`,
        `        "args": ${JSON.stringify(proxyArgs)},`,
        `        "env": ${JSON.stringify(broker.env || {})},`,
        "    }",
        "})",
        "tools = await client.get_tools()  # Every order tool is wrapped by TradeGate",
      ].join("\n");
      if ($("genClientLabel")) {
        $("genClientLabel").textContent = `1. LangGraph MCP Client (${client.file})`;
      }
    }

    if ($("mcpLocalVerifyCode")) {
      $("mcpLocalVerifyCode").textContent = [
        "# Option A: Published PyPI 0.3.0+ (paper-only, zero credentials; [mcp] adds the local MCP server)",
        'pip install "tradegate-firewall[mcp]>=0.3.0"',
        `tradegate init --preset ${presetId}`,
        "tradegate doctor --config policy.yaml --verify",
        "tradegate demo",
        "",
        "# Option B: From this source checkout (may include changes newer than the latest release)",
        'pip install ".[mcp]"',
        `tradegate init --preset ${presetId}`,
        "tradegate doctor --config policy.yaml --verify",
      ].join("\n");
    }
    if ($("mcpLocalServerCode")) {
      $("mcpLocalServerCode").textContent = mcpCache.local_mcp_json || "";
    }
    if ($("mcpToolList")) {
      const tools = mcpCache.tools || [];
      $("mcpToolList").textContent = `${tools.length} tools: ${tools.join(", ")}`;
    }
    if ($("mcpGeneratedConfig")) $("mcpGeneratedConfig").textContent = generated;
    if ($("genYamlLabel")) $("genYamlLabel").textContent = `2. policy.yaml — preset: ${presetId}`;
    if ($("mcpPresetYaml")) {
      $("mcpPresetYaml").textContent = preset ? preset.yaml : "# Run: tradegate init --preset " + presetId;
    }
    if ($("mcpCliCode")) {
      $("mcpCliCode").textContent = [
        "# 1. Install TradeGate 0.3.0+ (or `pip install .` from a source checkout)",
        'pip install "tradegate-firewall>=0.3.0"',
        "",
        `# 2. Generate curated paper policy.yaml (${presetId})`,
        `tradegate init --preset ${presetId}`,
        "",
        "# 3. Validate setup, verify paper behavior & run the local demo (zero credentials, no live orders)",
        "tradegate doctor --config policy.yaml --verify && tradegate demo",
        "",
        `# 4. Optional: wrap ${broker.name} (paper/sandbox) in 1 line`,
        `tradegate proxy --policy policy.yaml --broker-profile ${broker.id} -- ${(broker.upstream_cmd || []).join(" ")}`,
        "",
        "# 5. Cryptographically verify the SHA-256 audit log anytime",
        "tradegate verify tradegate_state/audit.jsonl",
      ].join("\n");
    }
  }

  async function openMcpDialog() {
    $("mcpDialog").showModal();
    if (!mcpCache) {
      try {
        mcpCache = await api("GET", "/api/mcp-config");
      } catch (err) {
        if ($("mcpGeneratedConfig")) $("mcpGeneratedConfig").textContent = `Error: ${err.message}`;
        return;
      }
    }
    renderMcpGenerator();
  }

  if ($("genBroker")) {
    $("genBroker").addEventListener("change", () => {
      if (mcpCache) {
        const b = (mcpCache.brokers || []).find((x) => x.id === $("genBroker").value);
        if (b && b.default_preset && $("genPreset")) {
          $("genPreset").value = b.default_preset;
        }
      }
      renderMcpGenerator();
    });
  }
  if ($("genClient")) $("genClient").addEventListener("change", renderMcpGenerator);
  if ($("genPreset")) $("genPreset").addEventListener("change", renderMcpGenerator);

  $("mcpBtn").addEventListener("click", openMcpDialog);
  $("mcpCloseBtn").addEventListener("click", () => $("mcpDialog").close());
  $("mcpDoneBtn").addEventListener("click", () => $("mcpDialog").close());

  $("mcpDialog").addEventListener("click", async (ev) => {
    const btn = ev.target.closest("button[data-copy]");
    if (!btn) return;
    const pre = $(btn.dataset.copy);
    if (!pre) return;
    try {
      await navigator.clipboard.writeText(pre.textContent);
      showToast("Copied to clipboard");
    } catch {
      showToast("Select text and press Ctrl+C");
    }
  });

  // Primary Mode Switcher: Read-Only Order Preflight (default) vs Paper Sandbox Demo (secondary)
  let sandboxLoaded = false;

  function ensureSandboxLoaded() {
    if (sandboxLoaded) return;
    sandboxLoaded = true;
    api("GET", "/api/state").then(renderState).catch((err) => {
      sandboxLoaded = false;
      $("decisionBody").innerHTML = `<div class="reason-box border-red">Failed to load sandbox state: ${esc(err.message)}</div>`;
    });
  }

  function setAppMode(mode) {
    const resolved = mode === "sandbox" || mode === "workspace" ? mode : "preflight";
    const isSandbox = resolved === "sandbox";
    const views = { preflight: $("preflightView"), sandbox: $("sandboxView"), workspace: $("workspaceView") };
    const buttons = { preflight: $("modePreflightBtn"), sandbox: $("modeSandboxBtn"), workspace: $("modeWorkspaceBtn") };
    Object.entries(views).forEach(([name, view]) => {
      if (view) view.hidden = name !== resolved;
    });
    Object.entries(buttons).forEach(([name, btn]) => {
      if (!btn) return;
      selectTab(btn, name === resolved);
    });

    document.querySelectorAll("[data-sandbox-only='1']").forEach((el) => {
      el.hidden = !isSandbox;
    });

    const chip = $("topModeChip");
    const chipLabel = $("topModeLabel");
    const labels = {
      preflight: "In-Browser · Read-Only",
      sandbox: "Paper Simulation",
      workspace: "Team · Paper-Only Records",
    };
    const titles = {
      preflight:
        "Holdings and orders stay in the browser. Optional server AI sends only the goal and currency when you choose it. No broker access.",
      sandbox: "Hosted paper-only simulation — no real orders, no live broker connection",
      workspace:
        "Signed-in team governance records. Only what you explicitly enter here is saved. Nothing is sent to a broker.",
    };
    if (chipLabel) chipLabel.textContent = labels[resolved];
    if (chip) chip.title = titles[resolved];

    if (isSandbox) {
      ensureSandboxLoaded();
    }
    document.dispatchEvent(new CustomEvent("tradegate:mode", { detail: { mode: resolved } }));
  }

  if ($("modePreflightBtn")) $("modePreflightBtn").addEventListener("click", () => setAppMode("preflight"));
  if ($("modeSandboxBtn")) $("modeSandboxBtn").addEventListener("click", () => setAppMode("sandbox"));
  if ($("modeWorkspaceBtn")) $("modeWorkspaceBtn").addEventListener("click", () => setAppMode("workspace"));
  window.TradeGateApp = Object.freeze({ setAppMode, showToast });
  if ($("pfSwitchSandboxBtn")) $("pfSwitchSandboxBtn").addEventListener("click", () => setAppMode("sandbox"));
  // Explicit, click-only example: a paper bot retries the same buy after a broker timeout.
  if ($("pfTryRetryBtn")) {
    $("pfTryRetryBtn").addEventListener("click", async () => {
      if (state.busy) return;
      setAppMode("sandbox");
      setBusy(true);
      try {
        await runScenario("chaos_retry_storm");
        const body = $("decisionBody");
        if (body) {
          body.setAttribute("tabindex", "-1");
          body.scrollIntoView({ block: "start" });
          body.focus({ preventScroll: true });
        }
      } catch (err) {
        showToast(err.message);
      } finally {
        setBusy(false);
      }
    });
  }

  // Initial Load: start on Read-Only Order Preflight (zero network calls) unless a team-workspace link was opened.
  setAppMode(window.location.hash === "#workspace" ? "workspace" : "preflight");
})();
