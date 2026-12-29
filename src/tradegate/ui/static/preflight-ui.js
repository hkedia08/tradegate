/* TradeGate Order Preflight controller (shared by the hosted page and the offline export).
 * Renders results from window.TradeGatePreflight. Holdings, cash and orders never leave the page.
 */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  // The offline single-file export sets data-tg-offline="1": no server AI, no on-device AI, no network.
  const OFFLINE = document.documentElement.dataset.tgOffline === "1";

  let toastTimer = null;
  function hideToast() {
    clearTimeout(toastTimer);
    const el = $("toast");
    if (el) el.classList.remove("show");
  }

  function showToast(msg) {
    const el = $("toast");
    if (!el) return;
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

  // =========================================================================
  // 100% In-Browser Read-Only Cash-Equity Order Preflight Controller
  // Zero network calls, zero localStorage/sessionStorage/cookie writes.
  // =========================================================================
  (function initPreflightUI() {
    const PF = window.TradeGatePreflight;
    if (!PF || !$("pfForm")) return;

    const pfState = {
      side: "BUY",
      csvResult: null,
      hasResult: false,
      isStale: false,
    };
    const agent = $("pfAgent");
    const usage = new Map();
    let appliedProfile = "";
    let pendingReview = null;
    let recorded = false;
    let activeDraft = null;
    let activeSetup = null;
    let csvRead = 0;
    // Trading Desk names exports holdings-<CUR>-<YYYY-MM-DD>.csv. The name is a hint only, applied while the
    // loaded text is unchanged; it never sets the snapshot timestamp.
    const DESK_FILE_NAME = /^holdings-(INR|USD)-(\d{4}-\d{2}-\d{2})(?: \(\d+\))?\.csv$/i;
    let csvFileOrigin = null;

    function profileKey() {
      return agent.value && $("pfCurrency").value ? `${agent.value}:${$("pfCurrency").value}` : "";
    }

    function showPolicy() {
      const key = profileKey();
      $("pfPolicy").hidden = !agent.value;
      $("pfPermissions").textContent = key
        ? PF.agentPolicy(agent.value, $("pfCurrency").value, usage.get(key) || 0).summary
        : "Select a snapshot currency to review permissions.";
      const accepted = key && appliedProfile === key;
      $("pfAcceptPolicy").textContent = accepted ? "Profile applied to this proposal" : "Apply profile to this proposal";
      $("pfAcceptPolicy").disabled = !key || Boolean(accepted) || recorded;
      agent.disabled = recorded;
      $("pfAI").disabled = recorded || Boolean(activeDraft || activeSetup);
      $("pfServerAI").disabled = $("pfAI").disabled;
      $("pfNextProposal").hidden = !recorded;
      $("pfRunBtn").disabled = recorded;
      $("pfApply").disabled = recorded;
    }

    function clearProposal() {
      $("pfSymbol").value = $("pfQty").value = $("pfPrice").value = "";
      setPfSide("BUY");
      updateLtpHint();
      goal.value = "";
      resetDraft();
      appliedProfile = "";
      showPolicy();
      markResultStale();
    }

    let previousAgent = "";
    agent.addEventListener("change", () => {
      if (previousAgent) clearProposal();
      else {
        resetDraft();
        showPolicy();
        markResultStale();
      }
      previousAgent = agent.value;
    });
    $("pfAcceptPolicy").addEventListener("click", () => {
      appliedProfile = profileKey();
      showPolicy();
      markResultStale();
    });
    $("pfNextProposal").addEventListener("click", () => {
      recorded = false;
      clearProposal();
      agent.focus();
    });

    function recordReview() {
      if (!pendingReview || pfState.isStale || recorded || appliedProfile !== profileKey()) return;
      const { name, status, debit, reasons } = pendingReview;
      pendingReview = null;
      recorded = true;
      const currency = $("pfCurrency").value;
      usage.set(appliedProfile, (usage.get(appliedProfile) || 0) + debit);
      const entry = document.createElement("li");
      entry.textContent = `${name} · ${currency} · ${status} · ${debit ? "reviewed and counted" : "no debit: " + reasons.join(" ")}`;
      const history = $("pfHistory");
      history.prepend(entry);
      if (history.children.length > 20) history.lastElementChild.remove();
      $("pfTotals").textContent = Array.from(usage, ([key, cents]) => {
        const [id, unit] = key.split(":");
        return PF.agentPolicy(id, unit, cents).summary;
      }).join(" ");
      $("pfMonitor").hidden = false;
      $("pfRecord").replaceWith("Recorded in this simulation. Start next proposal to check another.");
      $("pfVerdictBox").querySelector(".pf-recovery-row")?.remove();
      showPolicy();
      $("pfNextProposal").focus();
    }

    const EMPTY_RESULT_HTML = $("pfResultBody").innerHTML;
    const DEFAULT_SCOPE_TEXT = "In-Browser · Not Enforced at Broker";

    function fmtCur(val, currency) {
      return PF.formatCurrency(val, currency || "USD");
    }

    function fmtSignedCur(val, currency) {
      const r = PF.roundDecimalHalfAway(val, 2);
      if (!Number.isFinite(r)) return "--";
      const safe = Object.is(r, -0) ? 0 : r;
      return (safe > 0 ? "+" : "") + PF.formatCurrency(safe, currency || "USD");
    }

    function fmtPct(val) {
      return PF.formatPct(val, 2);
    }

    function fmtPctSigned(val) {
      return PF.formatPctSigned(val, 2);
    }

    function fmtQty(val) {
      return PF.formatQty(val);
    }

    const LIMIT_IDS = [
      "pfLimPosPct",
      "pfLimOrdPct",
      "pfLimOrdNotional",
      "pfLimGrossPct",
      "pfLimMinCash",
    ];
    const OPTIONAL_NUMBER_IDS = [...LIMIT_IDS, "pfFeeBps"];

    function optionalNumberError(field) {
      const label = field.labels[0].textContent;
      if (field.validity.badInput) return `${label}: enter a valid number or leave it blank.`;
      return PF.parseOptionalNumber(field.value, label, {
        allowZero: field.min === "0",
        max: field.max ? Number(field.max) : Infinity,
      }).error;
    }

    function updateLimitsBadge() {
      const badge = $("pfLimitsSummaryBadge");
      const active = LIMIT_IDS.filter((id) => $(id).value && !optionalNumberError($(id))).length;
      const unchecked = LIMIT_IDS.length - active;
      if (badge) {
        badge.textContent =
          active > 0
            ? `${active} / ${LIMIT_IDS.length} manual limits · ${unchecked} unchecked`
            : `0 / ${LIMIT_IDS.length} manual limits`;
        badge.classList.toggle("has-active", active > 0);
      }
      const chkLim = $("pfChkLimits");
      if (chkLim) {
        chkLim.classList.toggle("done", active > 0);
        const span = chkLim.querySelector("span:last-child");
        if (span) {
          span.innerHTML =
            active > 0
              ? `<strong>Manual Limits</strong> — ${active} of ${LIMIT_IDS.length} active (${unchecked} unchecked)`
              : `<strong>Manual Limits</strong> — 0 of ${LIMIT_IDS.length} active (expand Step 3 to check caps)`;
        }
      }
    }

    function updateReadinessChecklist() {
      updateLimitsBadge();
      const chkCsv = $("pfChkCsv");
      const chkCur = $("pfChkCurrency");
      const chkCash = $("pfChkCash");
      const chkTrade = $("pfChkTrade");

      if (chkCsv) {
        const hasText = Boolean(String($("pfCsvText").value || "").trim());
        const csvOk = Boolean(pfState.csvResult && pfState.csvResult.ok);
        const csvErr = Boolean(hasText && pfState.csvResult && !pfState.csvResult.ok);
        chkCsv.classList.toggle("done", csvOk);
        chkCsv.classList.toggle("error", csvErr);
      }
      if (chkCur) {
        chkCur.classList.toggle("done", Boolean($("pfCurrency").value));
      }
      if (chkCash) {
        const rawCash = String($("pfCash").value || "").trim();
        const cashVal = Number(rawCash);
        chkCash.classList.toggle("done", rawCash !== "" && Number.isFinite(cashVal) && cashVal >= 0);
      }
      if (chkTrade) {
        const symOk = PF.normalizeEquitySymbol($("pfSymbol").value).ok;
        const qtyVal = Number($("pfQty").value);
        const priceVal = Number($("pfPrice").value);
        chkTrade.classList.toggle(
          "done",
          symOk && Number.isFinite(qtyVal) && qtyVal > 0 && Number.isFinite(priceVal) && priceVal > 0
        );
      }
    }

    function setPasteOpen(open) {
      const wrap = $("pfPasteWrap");
      const btn = $("pfPasteToggleBtn");
      if (!wrap || !btn) return;
      wrap.hidden = !open;
      btn.setAttribute("aria-expanded", String(open));
      const hasData = Boolean(String($("pfCsvText").value || "").trim());
      btn.textContent = open ? "Hide Paste Box" : hasData ? "Edit Pasted CSV" : "Paste CSV";
    }

    function focusFirstMissingField() {
      if (!String($("pfCsvText").value || "").trim() || (pfState.csvResult && !pfState.csvResult.ok)) {
        setPasteOpen(true);
        $("pfCsvText").focus();
        return;
      }
      if (!$("pfCurrency").value) {
        $("pfCurrency").focus();
        return;
      }
      if (String($("pfCash").value || "").trim() === "") {
        $("pfCash").focus();
        return;
      }
      if (!PF.normalizeEquitySymbol($("pfSymbol").value).ok) {
        $("pfSymbol").focus();
        return;
      }
      if (!(Number($("pfQty").value) > 0)) {
        $("pfQty").focus();
        return;
      }
      if (!(Number($("pfPrice").value) > 0)) {
        $("pfPrice").focus();
        return;
      }
      const det = $("pfLimitsDetails");
      if (det) det.open = true;
      $("pfLimPosPct").focus();
    }

    function markResultStale() {
      cancelDraft();
      pendingReview = null;
      if ($("pfRecord")) $("pfRecord").disabled = true;
      updateReadinessChecklist();
      const rerunLabel = recorded ? "Start next proposal" : $("pfGoal").value.trim() ? "Review goal" : "Re-run Now";
      if ($("pfStaleRerunBtn")) $("pfStaleRerunBtn").textContent = rerunLabel;
      if (!pfState.hasResult) return;
      if (pfState.isStale) {
        updateStaleVerdict();
        return;
      }
      pfState.isStale = true;
      const body = $("pfResultBody");
      const scopeEl = $("pfResultScope");
      if (scopeEl) scopeEl.textContent = "Stale · Inputs Changed — Re-run Preflight";
      if (body && !$("pfStaleBanner")) {
        const banner = document.createElement("div");
        banner.id = "pfStaleBanner";
        banner.className = "pf-stale-banner";
        banner.setAttribute("role", "status");
        banner.innerHTML =
          '<span><strong>Result is out of date:</strong> Inputs changed after the last check.</span>' +
          `<button type="button" class="btn-sm btn-white" id="pfStaleRerunBtn">${rerunLabel}</button>`;
        body.prepend(banner);
        body.classList.add("pf-result-stale");
      }
      updateStaleVerdict();
    }

    // A stale verdict must never keep reading as a current pass; invalid holdings also hide the old figures.
    function updateStaleVerdict() {
      const box = $("pfVerdictBox");
      if (!pfState.isStale || !box) return;
      if (!box.dataset.previousStatus) box.dataset.previousStatus = box.dataset.status;
      box.dataset.status = "STALE";
      box.classList.remove("ok", "breach");
      box.classList.add("warn");
      const csvErrors = pfState.csvResult?.errors || [];
      const title = box.querySelector(".pf-verdict-title");
      const note = box.querySelector(".pf-verdict-head + .pf-verdict-note");
      if (title) {
        title.textContent = csvErrors.length ? "CANNOT EVALUATE — FIX HOLDINGS CSV" : "OUT OF DATE — RE-RUN PREFLIGHT";
      }
      if (note) {
        note.textContent = csvErrors.length
          ? `The holdings CSV now has ${csvErrors.length} blocking issue${csvErrors.length === 1 ? "" : "s"}, so the previous result no longer applies. First issue: ${csvErrors[0]}`
          : "Inputs changed after this check. The figures below describe the previous inputs, not a current result.";
      }
      const recovery = box.querySelector(".pf-recovery-row");
      if (recovery) {
        recovery.innerHTML = csvErrors.length
          ? '<button type="button" class="btn-sm btn-white" data-pf-action="focus-missing">Fix Holdings CSV</button>'
          : "";
      }
      $("pfResultBody").classList.toggle("pf-result-invalid", csvErrors.length > 0);
    }

    function updateLtpHint() {
      const btn = $("pfUseLtpBtn");
      if (!btn) return;
      const symRes = PF.normalizeEquitySymbol($("pfSymbol").value);
      if (!symRes.ok) {
        btn.hidden = true;
        delete btn.dataset.ltp;
        return;
      }
      // Never offer a price from a snapshot that has blocking issues (e.g. ambiguous price columns).
      const holdings = pfState.csvResult?.ok ? pfState.csvResult.holdings : [];
      const match = holdings.find((h) => h.symbol === symRes.symbol);
      if (match) {
        btn.hidden = false;
        btn.textContent = `Use CSV LTP (${match.priceText})`;
        btn.dataset.ltp = match.priceText.replace(/^\+/, "");
      } else {
        btn.hidden = true;
        delete btn.dataset.ltp;
      }
    }

    function describeCsvMapping(parsed) {
      const names = parsed?.matchedHeaders;
      // An ambiguous header has no single accepted mapping, so none is shown.
      if (!names || parsed.errors.some((e) => e.startsWith("Ambiguous CSV"))) return "";
      return [
        ["symbol", "symbol"],
        ["quantity", "quantity"],
        ["last_price", "valuation price (LTP)"],
        ["average_price", "average cost"],
      ]
        .filter(([key]) => names[key])
        .map(([key, label]) => `${label} ← "${names[key]}"`)
        .join(" · ");
    }

    function refreshCsvPreview() {
      const text = $("pfCsvText").value || "";
      const currency = $("pfCurrency").value || "";
      const metaEl = $("pfCsvMeta");
      const diagEl = $("pfCsvDiagnostics");
      const datalist = $("pfSymbolList");

      if (!text.trim()) {
        pfState.csvResult = null;
        if (metaEl) metaEl.textContent = "No CSV loaded";
        if (diagEl) {
          diagEl.hidden = true;
          diagEl.innerHTML = "";
        }
        if (datalist) datalist.innerHTML = "";
        updateLtpHint();
        return;
      }

      let parsed = PF.parseHoldingsCsv(text, currency || null);
      const origin = csvFileOrigin && csvFileOrigin.text === text ? csvFileOrigin : null;
      if (origin && currency && currency !== origin.currency) {
        parsed = {
          ...parsed,
          ok: false,
          errors: [
            ...parsed.errors,
            `Currency conflict: the file name ${origin.name} indicates a ${origin.currency} Trading Desk export, but ${currency} is selected. Select ${origin.currency}, or paste the CSV if this file really holds ${currency} values.`,
          ],
        };
      }
      pfState.csvResult = parsed;

      if (datalist) {
        datalist.innerHTML = parsed.holdings.map((h) => `<option value="${esc(h.symbol)}"></option>`).join("");
      }

      const totalVal = parsed.holdings.reduce((acc, h) => acc + h.market_value, 0);
      if (metaEl) {
        if (parsed.ok) {
          metaEl.textContent = `${parsed.holdings.length} holdings · ${currency ? fmtCur(totalVal, currency) : totalVal.toFixed(2)}`;
        } else {
          metaEl.textContent = `${parsed.errors.length} CSV issue(s)`;
        }
      }

      if (diagEl) {
        diagEl.hidden = false;
        let cls = "ok";
        if (parsed.errors.length > 0) cls = "err";
        else if (parsed.warnings.length > 0) cls = "warn";
        diagEl.className = `pf-diag ${cls}`;

        const lines = [];
        if (origin) {
          lines.push(`<div id="pfCsvNameHint"><strong>File name:</strong> ${esc(origin.name)} suggests a ${esc(origin.currency)} export dated ${esc(origin.date)}. The name is not proof, and the snapshot timestamp is not set from it.</div>`);
        }
        if (parsed.format) {
          lines.push(`<div><strong>Detected format:</strong> ${esc(parsed.format)} (${parsed.holdings.length} valid row${parsed.holdings.length === 1 ? "" : "s"})</div>`);
        }
        const mapping = describeCsvMapping(parsed);
        if (mapping) {
          const label = parsed.errors.length ? "Columns detected (not used until the CSV issues are fixed)" : "Columns used";
          lines.push(`<div id="pfCsvMapping"><strong>${label}:</strong> ${esc(mapping)}</div>`);
        }
        if (parsed.errors.length > 0) {
          lines.push(
            `<div><strong>Blocking CSV errors:</strong><ul>${parsed.errors.map((e) => `<li>${esc(e)}</li>`).join("")}</ul></div>`
          );
        }
        if (parsed.warnings.length > 0) {
          lines.push(
            `<div><strong>CSV notes:</strong><ul>${parsed.warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul></div>`
          );
        }
        diagEl.innerHTML = lines.join("");
      }

      updateLtpHint();
    }

    function renderPreflightResult(res, draft, trade) {
      const container = $("pfResultBody");
      const cur = res.currency;
      const m = res.metrics;
      const breachingSymbols = new Set(res.breaches.filter((b) => b.code === "MAX_POSITION_WEIGHT").map((b) => b.symbol));
      const displayWeightAfter = (symbol, weight) =>
        res.breaches.find((b) => b.code === "MAX_POSITION_WEIGHT" && b.symbol === symbol)?.displayWeight || fmtPct(weight);
      const positionOver = draft && m && breachingSymbols.has(m.symbol);
      const cashBelow = draft && res.breaches.some((b) => b.code === "MIN_CASH_RESERVE");
      const weightAfter = m && displayWeightAfter(m.symbol, m.symWeightAfterPct);
      const cashBefore = m && m.exact.cashBefore;
      const cashAfter = m && m.exact.cashAfter;
      const fee = m && PF.formatBreachAmount(m.estimatedFee, 0, cur);
      const reviewLimits = draft
        ? '<button type="button" class="btn-sm" data-pf-action="review-goal">Review Limits (Goal Draft)</button>'
        : '<button type="button" class="btn-sm" data-pf-action="open-limits">Review Limits (Step 3)</button>';

      let vCls = "warn";
      let vNote = "";
      if (res.status === "WITHIN_LIMITS") {
        vCls = "ok";
        vNote =
          "No user-supplied limits were breached based on this snapshot. TradeGate did NOT submit any order and does NOT enforce this check at your broker.";
      } else if (res.status === "BREACH") {
        vCls = "breach";
        const allPreExisting =
          res.breaches.length > 0 &&
          res.breaches.every(
            (b) => b.classification === "PRE_EXISTING_UNCHANGED" || b.classification === "PRE_EXISTING_IMPROVING"
          );
        vNote = allPreExisting
          ? `${res.breaches.length} pre-existing portfolio limit breach${res.breaches.length === 1 ? "" : "es"} remain post-trade (not caused by this trade). Review before placing any order at your broker.`
          : `${res.breaches.length} limit/bound breach${res.breaches.length === 1 ? "" : "es"} detected in this read-only check. Review before placing any order at your broker.`;
      } else if (res.status === "NO_LIMITS_SET") {
        vCls = "warn";
        vNote =
          "Exposure and cash impact were computed, but you entered no custom risk limits — so this is NOT a risk-limit pass. Add your limits on the left to check breaches.";
      } else {
        vCls = "warn";
        vNote = "Fix the missing, invalid, or ambiguous inputs below before evaluating.";
      }

      let recoveryHtml = "";
      if (res.status === "CANNOT_EVALUATE") {
        recoveryHtml =
          '<div class="pf-recovery-row"><button type="button" class="btn-sm btn-white" data-pf-action="focus-missing">Jump to First Missing / Invalid Field</button></div>';
      } else if (res.status === "NO_LIMITS_SET") {
        recoveryHtml =
          '<div class="pf-recovery-row"><button type="button" class="btn-sm btn-white" data-pf-action="open-limits">Add Optional Risk Limits (Step 3)</button></div>';
      } else if (res.status === "BREACH") {
        recoveryHtml =
          `<div class="pf-recovery-row"><button type="button" class="btn-sm" data-pf-action="focus-qty">Adjust Quantity</button>${reviewLimits}</div>`;
      } else if (res.status === "WITHIN_LIMITS") {
        recoveryHtml =
          `<div class="pf-recovery-row"><button type="button" class="btn-sm" data-pf-action="focus-qty">Try another quantity</button>${draft ? reviewLimits : ""}</div>`;
      }

      if (draft) {
        const cap = fmtPct(draft.maxPositionWeightPct);
        const reserve = fmtCur(draft.minCashReserve, cur);
        vNote += ` Goal limits for this check only: max ${cap} per holding, minimum cash ${reserve}.`;
        if (m) {
          vNote += Number.isFinite(m.symWeightAfterPct)
            ? ` ${m.symbol} changes from ${fmtPct(m.symWeightBeforePct)} to ${weightAfter} of total equity${positionOver && m.symWeightAfterPct > draft.maxPositionWeightPct ? ` (${weightAfter} > ${cap} cap)` : ""}.`
            : " Post-trade concentration is unavailable because equity is not positive.";
        }
      }

      if (m) {
        const reserve = cashBelow && fmtCur(draft.minCashReserve, cur);
        const shortfall = cashBelow && (cashAfter === reserve ? "below reserve before rounding" : `${cashAfter} < ${reserve} reserve`);
        vNote += ` Cash changes from ${cashBefore} to ${cashAfter}${shortfall ? ` (${shortfall})` : ""}.`;
        if (draft) {
          vNote += m.estimatedFee > 0
            ? ` The check deducts ${fee} in estimated fees/slippage.`
            : " In this check, no fees/slippage were deducted.";
        }
      }

      pendingReview = agent.value && m ? PF.assessProposal(agent.value, usage.get(appliedProfile) || 0, res, trade) : null;
      let governance = "";
      if (pendingReview) {
        const { status, explanation } = pendingReview;
        if (status === "BLOCKED") vCls = "breach";
        else if (status === "HUMAN REVIEW") vCls = "warn";
        const action = status === "BLOCKED" ? "Log blocked proposal (no debit)"
          : status === "HUMAN REVIEW" ? "I reviewed this proposal · Count in simulation" : "Record and count in simulation";
        governance = `<div class="pf-stack" id="pfAgentResult" data-decision="${esc(status)}">
          <strong>Agent simulation: ${esc(status)}</strong>
          <div class="pf-verdict-note">${esc(explanation)} Checking alone uses no budget.</div>
          <button type="button" class="btn-sm" id="pfRecord">${esc(action)}</button>
        </div>`;
      } else if (agent.value) {
        governance = '<strong>Agent simulation: not evaluated. No budget used.</strong>';
      }
      const fresh = res.freshness;
      const freshnessBlocksPass =
        fresh &&
        (["DATE_CONFLICT", "STALE", "FUTURE", "INVALID"].includes(fresh.status) ||
          (fresh.status === "UNVERIFIED" && Boolean(fresh.fileNameDate)));
      if (vCls === "ok" && freshnessBlocksPass) vCls = "warn";
      let freshnessNote = "";
      if (fresh && fresh.status !== "FRESH") {
        const dates = fresh.status === "DATE_CONFLICT"
          ? `<div class="pf-date-pair"><span>File name date: <strong>${esc(fresh.fileNameDate)}</strong></span> <span>Snapshot timestamp date: <strong>${esc(fresh.timestampDate)}</strong></span></div>`
          : "";
        freshnessNote = `<div class="pf-freshness-note" id="pfFreshnessNote" data-freshness="${esc(fresh.status)}" role="note">
          ${fresh.status === "DATE_CONFLICT" ? "" : `<strong>Snapshot ${esc(fresh.status.toLowerCase())}:</strong> `}${esc(fresh.message)}${dates}
        </div>`;
      }
      const parts = [
        `<div class="pf-verdict-box ${vCls}" id="pfVerdictBox" data-status="${esc(res.status)}" data-freshness="${esc(fresh ? fresh.status : "")}" tabindex="-1">
          ${governance}
          <div class="pf-verdict-head">
            <span class="pf-verdict-title">${agent.value ? "Portfolio: " : ""}${esc(res.verdictLabel)}</span>
            <span class="pf-verdict-tag">INFORMATIONAL · NOT ENFORCED</span>
          </div>
          <div class="pf-verdict-note">${esc(vNote)}</div>
          ${freshnessNote}
          ${recoveryHtml}
        </div>`,
      ];

      const mappingText = m && describeCsvMapping(res.csvResult);
      if (mappingText) {
        parts.push(
          `<div class="pf-verdict-note" id="pfMappingNote"><strong>Holdings read as:</strong> ${esc(mappingText)}. Check this matches your export before relying on the figures.</div>`
        );
      }

      if (res.blockers.length > 0) {
        parts.push(`
          <div>
            <div class="pf-section-title">Blocking Input Issues (${res.blockers.length})</div>
            <div class="pf-list">
              ${res.blockers.map((b) => `<div class="pf-item breach">${esc(b)}</div>`).join("")}
            </div>
          </div>
        `);
      }

      if (res.breaches.length > 0) {
        parts.push(`
          <div>
            <div class="pf-section-title">Limit Breaches (${res.breaches.length})</div>
            <div class="pf-list">
              ${res.breaches
                .map(
                  (b) => `<div class="pf-item breach" data-code="${esc(b.code)}"><strong>${esc(b.label)}<span class="sr-only"> (${esc(b.code)})</span></strong>${esc(b.reason)}</div>`
                )
                .join("")}
            </div>
          </div>
        `);
      }

      if (m) {
        const deltaCls = m.cashDelta < 0 ? "color:var(--amber);" : "color:var(--green);";
        parts.push(`
          <div>
            <div class="pf-section-title">Before vs. After Exposure &amp; Cash Impact (${esc(cur)})</div>
            <div class="pf-order-strip mono">
              <span><strong>${esc(m.side)} ${esc(fmtQty(m.tradeQty))} ${esc(m.symbol)}</strong> @ ${esc(fmtCur(m.tradePrice, cur))}</span>
              <span>Notional: <strong>${esc(fmtCur(m.orderNotional, cur))}</strong> (${esc(fmtPct(m.orderPctEquity))} of equity)</span>
              <span>${m.estimatedFee > 0 ? `Est. fee: <strong>${esc(fee)}</strong>` : "No fee deduction"}</span>
            </div>
            <div class="pf-table-wrap">
              <table class="pf-table pf-table-responsive" id="pfImpactTable">
                <thead>
                  <tr>
                    <th>Metric</th>
                    <th class="num">Before</th>
                    <th class="num">After</th>
                    <th class="num">Change</th>
                  </tr>
                </thead>
                <tbody>
                  <tr>
                    <td class="pf-row-head">Available Cash</td>
                    <td class="num" data-label="Before">${esc(cashBefore)}</td>
                    <td class="num" data-label="After">${esc(cashAfter)}</td>
                    <td class="num" data-label="Change" style="${deltaCls}">${esc(m.exact.cashDelta)}</td>
                  </tr>
                  <tr>
                    <td class="pf-row-head">Holdings Value</td>
                    <td class="num" data-label="Before">${esc(m.exact.holdingsBefore)}</td>
                    <td class="num" data-label="After">${esc(m.exact.holdingsAfter)}</td>
                    <td class="num" data-label="Change">${esc(m.exact.holdingsDelta)}</td>
                  </tr>
                  <tr>
                    <td class="pf-row-head">Total Equity</td>
                    <td class="num" data-label="Before">${esc(m.exact.equityBefore)}</td>
                    <td class="num" data-label="After">${esc(m.exact.equityAfter)}</td>
                    <td class="num" data-label="Change">${esc(m.exact.equityDelta)}</td>
                  </tr>
                  <tr>
                    <td class="pf-row-head">${esc(m.symbol)} (${esc(fmtQty(m.symQtyBefore))} &rarr; ${esc(fmtQty(m.symQtyAfter))})</td>
                    <td class="num" data-label="Before">${esc(m.exact.symbolBefore)} (${esc(fmtPct(m.symWeightBeforePct))})</td>
                    <td class="num" data-label="After">${esc(m.exact.symbolAfter)} (${esc(weightAfter)})</td>
                    <td class="num" data-label="Change">${esc(m.exact.symbolDelta)}</td>
                  </tr>
                  <tr>
                    <td class="pf-row-head">Gross Exposure</td>
                    <td class="num" data-label="Before">${esc(fmtPct(m.grossBeforePct))}</td>
                    <td class="num" data-label="After">${esc(fmtPct(m.grossAfterPct))}</td>
                    <td class="num" data-label="Change">${esc(fmtPctSigned(m.grossAfterPct - m.grossBeforePct))}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        `);

        if (m.afterHoldings.length > 0) {
          const shownCount = Math.min(12, m.afterHoldings.length);
          const truncNote =
            m.afterHoldings.length > 12
              ? ` · showing top ${shownCount} by weight (all ${m.afterHoldings.length} checked against caps)`
              : "";
          parts.push(`
            <div>
              <div class="pf-section-title">Post-Trade Holdings Concentration (${m.afterHoldings.length} positions${truncNote})</div>
              <div class="pf-table-wrap">
                <table class="pf-table pf-table-responsive" id="pfConcentrationTable">
                  <thead>
                    <tr>
                      <th>Symbol</th>
                      <th class="num">Qty (Before &rarr; After)</th>
                      <th class="num">Value After</th>
                      <th class="num">Weight Before</th>
                      <th class="num">Weight After</th>
                    </tr>
                  </thead>
                  <tbody>
                    ${m.afterHoldings
                      .slice(0, 12)
                      .map(
                        (h) => `<tr class="${breachingSymbols.has(h.symbol) ? "pf-row-breach" : ""}">
                          <td class="pf-row-head mono" style="font-weight:650;">${esc(h.symbol)}</td>
                          <td class="num" data-label="Qty">${esc(fmtQty(h.qtyBefore))} &rarr; ${esc(fmtQty(h.qtyAfter))}</td>
                          <td class="num" data-label="Value After">${esc(fmtCur(h.valAfter, cur))}</td>
                          <td class="num" data-label="Weight Before">${esc(fmtPct(h.weightBeforePct))}</td>
                          <td class="num" data-label="Weight After" style="font-weight:650;">${esc(displayWeightAfter(h.symbol, h.weightAfterPct))}</td>
                        </tr>`
                      )
                      .join("")}
                  </tbody>
                </table>
              </div>
            </div>
          `);
        }
      }

      if (res.checksPassed.length > 0) {
        parts.push(`
          <div>
            <div class="pf-section-title">Checks Within Bounds (${res.checksPassed.length})</div>
            <div class="pf-list">
              ${res.checksPassed
                .map((c) => `<div class="pf-item pass"><strong>${esc(c.label)}</strong>${esc(c.detail)}</div>`)
                .join("")}
            </div>
          </div>
        `);
      }

      if (res.uncheckedLimits.length > 0) {
        parts.push(`
          <div>
            <div class="pf-section-title">Limits Not Set (Unchecked)</div>
            <div class="pf-chips">
              ${res.uncheckedLimits.map((u) => `<span class="pf-chip-muted">${esc(u)}</span>`).join("")}
            </div>
          </div>
        `);
      }

      if (res.warnings.length > 0) {
        parts.push(`
          <div>
            <div class="pf-section-title">Snapshot &amp; Data Warnings (${res.warnings.length})</div>
            <div class="pf-list">
              ${res.warnings.map((w) => `<div class="pf-item warn">${esc(w)}</div>`).join("")}
            </div>
          </div>
        `);
      }

      parts.push(`
        <div class="pf-disclosure">
          <div><strong>Assumptions &amp; Unchecked Broker Risks (Read-Only):</strong></div>
          <div>&bull; <strong>Freshness (${esc(res.freshness.status)}):</strong> ${esc(res.freshness.message)}</div>
          ${res.feeAssumption ? `<div>&bull; <strong>Fees &amp; slippage:</strong> ${esc(res.feeAssumption)}</div>` : ""}
          <div>&bull; <strong>Unchecked at broker:</strong> open/pending orders, intraday margin or pledged collateral, T+1/T+2 unsettled funds, circuit limits / ASM / GSM restrictions, corporate actions, market hours/holidays, live bid-ask spread, and taxes.</div>
          <div>&bull; <strong>Not enforced protection:</strong> this browser check cannot block, modify, or submit orders on your broker account.</div>
        </div>
      `);

      pfState.hasResult = true;
      pfState.isStale = false;
      container.classList.remove("pf-result-stale", "pf-result-invalid");
      if ($("pfResultScope")) $("pfResultScope").textContent = DEFAULT_SCOPE_TEXT;
      container.innerHTML = parts.join("");
      const verdictEl = $("pfVerdictBox");
      if (verdictEl) {
        if (window.innerWidth <= 1020 && typeof verdictEl.scrollIntoView === "function") {
          verdictEl.scrollIntoView({ behavior: "auto", block: "start" });
        }
        verdictEl.focus({ preventScroll: true });
      }
    }

    function setPfSide(nextSide) {
      const normalized = nextSide === "SELL" ? "SELL" : "BUY";
      if (pfState.side !== normalized) {
        pfState.side = normalized;
        markResultStale();
      }
      $("pfBuyBtn").classList.toggle("active-buy", pfState.side === "BUY");
      $("pfSellBtn").classList.toggle("active-sell", pfState.side === "SELL");
      $("pfBuyBtn").setAttribute("aria-pressed", String(pfState.side === "BUY"));
      $("pfSellBtn").setAttribute("aria-pressed", String(pfState.side === "SELL"));
    }

    $("pfResultBody").addEventListener("click", (ev) => {
      if (ev.target.closest("#pfRecord")) return recordReview();
      const rerunBtn = ev.target.closest("#pfStaleRerunBtn");
      if (rerunBtn) {
        if (recorded) return $("pfNextProposal").click();
        $("pfForm").requestSubmit();
        return;
      }
      const actBtn = ev.target.closest("button[data-pf-action]");
      if (!actBtn) return;
      const action = actBtn.dataset.pfAction;
      if (action === "focus-missing") {
        focusFirstMissingField();
      } else if (action === "open-limits") {
        const det = $("pfLimitsDetails");
        if (det) det.open = true;
        $("pfLimPosPct").focus();
      } else if (action === "review-goal") {
        $("pfAssistant").open = true;
        ($("pfDraft").hidden ? goal : draftCap).focus();
      } else if (action === "focus-qty") {
        $("pfQty").focus();
        $("pfQty").select();
      }
    });

    $("pfBuyBtn").addEventListener("click", () => setPfSide("BUY"));
    $("pfSellBtn").addEventListener("click", () => setPfSide("SELL"));

    if ($("pfPasteToggleBtn")) {
      $("pfPasteToggleBtn").addEventListener("click", () => {
        const isOpen = !$("pfPasteWrap").hidden;
        setPasteOpen(!isOpen);
        if (!isOpen) $("pfCsvText").focus();
      });
    }

    $("pfCsvFile").addEventListener("change", async (ev) => {
      const file = ev.target.files?.[0];
      if (!file) return;
      const read = ++csvRead;
      ev.target.value = "";
      // A replacement file never inherits the previous file's timestamp or name hint.
      csvFileOrigin = null;
      $("pfTimestamp").value = "";
      $("pfCsvText").value = "";
      refreshCsvPreview();
      markResultStale();
      try {
        const text = await file.text();
        if (read !== csvRead) return;
        $("pfCsvText").value = text;
        const desk = DESK_FILE_NAME.exec(file.name);
        // Compare against the textarea's normalized value (browsers turn CRLF into LF).
        csvFileOrigin = desk
          ? { text: $("pfCsvText").value, name: file.name, currency: desk[1].toUpperCase(), date: desk[2] }
          : null;
        refreshCsvPreview();
        markResultStale();
        showToast(`Loaded ${file.name} locally in browser`);
      } catch (err) {
        if (read === csvRead) showToast(`Could not read CSV file: ${err.message}`);
      }
    });

    $("pfCsvText").addEventListener("input", () => {
      csvRead++;
      refreshCsvPreview();
      markResultStale();
    });
    $("pfCurrency").addEventListener("change", () => {
      appliedProfile = "";
      showPolicy();
      resetDraft();
      refreshCsvPreview();
      markResultStale();
    });
    $("pfSymbol").addEventListener("input", () => {
      updateLtpHint();
      markResultStale();
    });

    [
      "pfTimestamp",
      "pfCash",
      ...OPTIONAL_NUMBER_IDS,
      "pfQty",
      "pfPrice",
    ].forEach((id) => {
      const el = $(id);
      if (el) {
        el.addEventListener("input", markResultStale);
        el.addEventListener("change", markResultStale);
      }
    });

    $("pfUseLtpBtn").addEventListener("click", () => {
      const ltp = $("pfUseLtpBtn").dataset.ltp;
      if (ltp) {
        $("pfPrice").value = ltp;
        markResultStale();
      }
    });

    const goal = $("pfGoal");
    const draftCap = $("pfDraftCap");
    const draftCash = $("pfDraftCash");
    const optionalError = $("pfOptionalError");
    let invalidOptionalField = null;
    const setupStatus = $("pfSetupStatus");
    const setupProgress = $("pfSetupProgress");
    let aiAvailability;
    let availabilityRevision = 0;
    let showDeviceSetup = false;
    let serverAvailabilityCheck;

    function showAIAvailability(status, message) {
      aiAvailability = status;
      $("pfSetupNotice").hidden = status !== "downloadable";
      $("pfSetupAI").hidden = status !== "downloadable";
      $("pfCancelSetup").hidden = !activeSetup;
      $("pfCheckAI").hidden = !["downloading", "check"].includes(status);
      $("pfSetupActions").hidden = $("pfSetupAI").hidden && $("pfCancelSetup").hidden && $("pfCheckAI").hidden;
      setupStatus.textContent = message ?? ({
        available: "On-device AI is ready to draft.",
        downloadable: "This browser needs to download a model before drafting.",
        downloading: "The browser reports a model download already in progress. Check again later or use local rules.",
        unavailable: "On-device AI is unavailable in this browser or on this device. Use local rules.",
      }[status] || "");
    }

    async function checkAIAvailability() {
      if (OFFLINE || activeSetup) return;
      const revision = ++availabilityRevision;
      try {
        const status = await PF.onDeviceAvailability();
        if (revision === availabilityRevision) showAIAvailability(status);
      } catch {
        if (revision === availabilityRevision) {
          showAIAvailability("check", "Could not check browser model availability. Try again or use local rules.");
        }
      }
    }

    function stopSetup(status, message) {
      if (!activeSetup) return;
      const controller = activeSetup;
      activeSetup = null;
      controller.abort();
      setupProgress.hidden = true;
      $("pfAI").disabled = recorded || Boolean(activeDraft);
      $("pfServerAI").disabled = $("pfAI").disabled;
      showAIAvailability(status, message);
    }

    $("pfAssistant").addEventListener("toggle", () => {
      if ($("pfAssistant").open) {
        if (showDeviceSetup) checkAIAvailability();
        serverAvailabilityCheck ??= checkServerAvailability();
      } else {
        stopSetup("check", "Setup stopped on this page. The browser may continue its download.");
      }
    });
    $("pfCheckAI").addEventListener("click", checkAIAvailability);
    $("pfCancelSetup").addEventListener("click", () => {
      stopSetup("check", "Setup cancelled on this page. The browser may continue its download.");
      $("pfCheckAI").focus();
    });
    $("pfSetupAI").addEventListener("click", async () => {
      if (activeSetup || activeDraft || aiAvailability !== "downloadable") return;
      ++availabilityRevision;
      const controller = new AbortController();
      activeSetup = controller;
      $("pfAI").disabled = true;
      $("pfServerAI").disabled = true;
      showAIAvailability("setting-up", "Waiting for the browser to prepare the download…");
      setupProgress.removeAttribute("value");
      setupProgress.hidden = false;
      $("pfCancelSetup").focus();
      try {
        await PF.setupOnDevice(controller.signal, (event) => {
          if (activeSetup !== controller || !Number.isFinite(event.loaded)) return;
          if (event.loaded >= 1) {
            setupProgress.removeAttribute("value");
            setupStatus.textContent = "Download complete. The browser is preparing the model…";
          } else {
            setupProgress.value = Math.max(0, event.loaded);
            setupStatus.textContent = `Browser model download: ${Math.floor(setupProgress.value * 100)}%.`;
          }
        });
        if (activeSetup !== controller) return;
        const focusWasOnCancel = document.activeElement === $("pfCancelSetup");
        stopSetup("available", "On-device AI is ready. Choose Draft with on-device AI separately.");
        if (focusWasOnCancel && !$("pfAI").disabled) $("pfAI").focus();
      } catch (error) {
        if (activeSetup !== controller) return;
        const focusWasOnCancel = document.activeElement === $("pfCancelSetup");
        const message = error?.name === "NotAllowedError"
          ? "The browser did not allow model setup."
          : error?.name === "AbortError" ? "The browser stopped model setup." : "The browser could not finish model setup.";
        stopSetup("check", `${message} Check availability or use local rules.`);
        if (focusWasOnCancel) $("pfCheckAI").focus();
      }
    });

    function cancelDraft(message = "") {
      if (!activeDraft) return;
      const controller = activeDraft;
      activeDraft = null;
      controller.abort();
      $("pfAI").disabled = recorded || Boolean(activeSetup);
      $("pfServerAI").disabled = $("pfAI").disabled;
      $("pfCancelAI").hidden = true;
      $("pfDraftStatus").textContent = message;
    }

    function showDraft(parsed, currency, source) {
      if (parsed.error) return goalError(parsed.error, goal);
      draftCap.value = parsed.maxPositionWeightPct;
      draftCash.value = parsed.minCashReserve;
      $("pfDraftUnit").textContent = currency;
      $("pfDraftStatus").textContent = source;
      $("pfDraft").hidden = false;
      draftCap.focus();
    }

    $("pfCancelAI").addEventListener("click", () => {
      cancelDraft("Draft cancelled.");
      $("pfAI").focus();
    });
    function stopAI() {
      ++availabilityRevision;
      stopSetup("check", "Setup stopped on this page. The browser may continue its download.");
      cancelDraft();
    }
    window.addEventListener("pagehide", stopAI);
    document.addEventListener("tradegate:mode", (event) => {
      if (event.detail.mode !== "preflight") stopAI();
    });
    async function checkServerAvailability() {
      if (OFFLINE) return true;
      try {
        const response = await fetch("/api/preflight/ai/status", {
          credentials: "omit", signal: AbortSignal.timeout(5000),
        });
        if (!response.ok) throw new Error("Status unavailable");
        const enabled = (await response.json()).enabled === true;
        $("pfServerAI").hidden = !enabled;
        $("pfServerAINotice").hidden = !enabled;
      } catch {
        serverAvailabilityCheck = undefined;
      }
    }

    async function draftWithAI(useServer) {
      if (OFFLINE || activeDraft || activeSetup || recorded) return;
      resetDraft();
      const currency = $("pfCurrency").value;
      const text = goal.value;
      const grounded = PF.parseRiskGoal(text, currency, true);
      if (grounded.error) {
        if (!useServer) checkAIAvailability();
        return goalError(grounded.error, goal);
      }
      markResultStale();
      const controller = new AbortController();
      activeDraft = controller;
      $("pfAI").disabled = true;
      $("pfServerAI").disabled = true;
      $("pfCancelAI").hidden = false;
      $("pfDraftStatus").textContent = useServer ? "Waiting for server AI…" : "Drafting on this device…";
      const timer = setTimeout(() => {
        if (activeDraft === controller) cancelDraft("Draft timed out. Use local rules instead.");
      }, 15000);
      controller.signal.addEventListener("abort", () => clearTimeout(timer), { once: true });
      try {
        let parsed;
        if (useServer) {
          const response = await fetch("/api/preflight/ai/draft", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ goal: text, currency }),
            signal: controller.signal,
          });
          const reply = await response.json();
          parsed = response.ok && reply.currency === currency &&
            typeof reply.maxPositionWeightPct === "string" && typeof reply.minCashReserve === "string" &&
            Number(reply.maxPositionWeightPct) === grounded.maxPositionWeightPct &&
            Number(reply.minCashReserve) === grounded.minCashReserve
            ? grounded : { error: "Server AI could not verify the draft. Use local rules or try again." };
        } else {
          parsed = await PF.draftOnDevice(text, currency, controller.signal);
        }
        if (activeDraft !== controller) return;
        cancelDraft();
        if (goal.value === text && currency === $("pfCurrency").value) {
          if (parsed.availability) {
            ++availabilityRevision;
            showAIAvailability(parsed.availability);
          }
          showDraft(parsed, currency, `${useServer ? "Server AI" : "On-device AI"} draft · Values verified against the goal before editing.`);
        }
      } catch {
        if (activeDraft !== controller) return;
        cancelDraft();
        goalError("AI drafting failed. Try Preview limits with the local rules example.", goal);
      }
    }

    $("pfAI").addEventListener("click", () => {
      showDeviceSetup = true;
      draftWithAI(false);
    });
    $("pfServerAI").addEventListener("click", () => {
      if (!$("pfServerAI").hidden) draftWithAI(true);
    });

    function clearOptionalError() {
      if (!invalidOptionalField) return;
      invalidOptionalField.removeAttribute("aria-invalid");
      invalidOptionalField.removeAttribute("aria-describedby");
      invalidOptionalField = null;
      optionalError.hidden = true;
      optionalError.textContent = "";
    }

    for (const id of OPTIONAL_NUMBER_IDS) {
      $(id).addEventListener("input", (ev) => {
        if (ev.target === invalidOptionalField) clearOptionalError();
      });
    }

    function resetDraft() {
      cancelDraft();
      $("pfDraftStatus").textContent = "";
      $("pfDraft").hidden = true;
      draftCap.value = draftCash.value = "";
      $("pfDraftUnit").textContent = "";
      $("pfGoalError").hidden = true;
      $("pfGoalError").textContent = "";
      $("pfRunBtn").textContent = goal.value.trim() ? "Review goal before running" : "Run Read-Only Preflight";
    }

    function goalError(message, field) {
      $("pfGoalError").textContent = message;
      $("pfGoalError").hidden = false;
      field.focus();
    }

    goal.addEventListener("input", () => {
      resetDraft();
      markResultStale();
    });
    $("pfDiscard").addEventListener("click", () => {
      goal.value = "";
      resetDraft();
      markResultStale();
      goal.focus();
    });
    $("pfPreview").addEventListener("click", () => {
      resetDraft();
      markResultStale();
      const currency = $("pfCurrency").value;
      showDraft(PF.parseRiskGoal(goal.value, currency), currency, "Local rules preview");
    });
    for (const field of [draftCap, draftCash]) {
      field.addEventListener("input", markResultStale);
    }
    $("pfApply").addEventListener("click", () => {
      if ($("pfDraft").hidden || $("pfDraftUnit").textContent !== $("pfCurrency").value) {
        return goalError("Preview the goal again for this currency.", goal);
      }
      for (const field of [draftCap, draftCash]) {
        if (!field.validity.valid || !/^\d+(?:\.\d{1,2})?$/.test(field.value)) {
          return goalError("Enter a cap of 0.01–100% and nonnegative cash below 10 trillion, with up to two decimals.", field);
        }
      }
      $("pfGoalError").hidden = true;
      runCheck({ maxPositionWeightPct: draftCap.valueAsNumber, minCashReserve: draftCash.valueAsNumber });
    });

    $("pfForm").addEventListener("submit", (ev) => {
      ev.preventDefault();
      if (recorded) return $("pfNextProposal").focus();
      if (goal.value.trim()) {
        $("pfAssistant").open = true;
        if ($("pfDraft").hidden) $("pfPreview").click();
        else $("pfApply").focus();
        return;
      }
      runCheck();
    });

    function runCheck(draft) {
      hideToast();
      if (recorded) return $("pfNextProposal").focus();
      if (agent.value && (!profileKey() || appliedProfile !== profileKey())) {
        showToast("Review and apply the agent profile for this currency first.");
        (profileKey() ? $("pfAcceptPolicy") : $("pfCurrency")).focus();
        return;
      }
      clearOptionalError();
      for (const id of OPTIONAL_NUMBER_IDS) {
        const field = $(id);
        const error = optionalNumberError(field);
        if (!error) continue;
        invalidOptionalField = field;
        field.setAttribute("aria-invalid", "true");
        field.setAttribute("aria-describedby", optionalError.id);
        optionalError.textContent = error;
        optionalError.hidden = false;
        $("pfLimitsDetails").open = true;
        field.focus();
        return;
      }
      if (draft) {
        for (const [field, manual] of [[draftCap, $("pfLimPosPct")], [draftCash, $("pfLimMinCash")]]) {
          if (manual.value && manual.valueAsNumber !== field.valueAsNumber) {
            return goalError("This limit conflicts with Step 3. Match the values or clear the manual limit.", field);
          }
        }
      }
      refreshCsvPreview();
      const trade = {
        side: pfState.side,
        symbol: $("pfSymbol").value,
        quantity: $("pfQty").value,
        price: $("pfPrice").value,
      };
      const csvText = $("pfCsvText").value;
      // The file name date is a hint only while the recognized Desk export is unchanged; it never sets the timestamp.
      const deskOrigin = csvFileOrigin && csvFileOrigin.text === csvText ? csvFileOrigin : null;
      const result = PF.evaluatePreflight({
        currency: $("pfCurrency").value,
        snapshotTimestamp: $("pfTimestamp").value,
        fileNameDate: deskOrigin ? deskOrigin.date : null,
        csvText,
        csvResult: pfState.csvResult,
        availableCash: $("pfCash").value,
        feeBps: $("pfFeeBps").value,
        limits: {
          maxPositionWeightPct: $("pfLimPosPct").value,
          maxOrderPctEquity: $("pfLimOrdPct").value,
          maxOrderNotional: $("pfLimOrdNotional").value,
          maxGrossExposurePct: $("pfLimGrossPct").value,
          minCashReserve: $("pfLimMinCash").value,
          ...draft,
        },
        trade,
      });
      renderPreflightResult(result, draft, trade);
    }

    $("pfClearBtn").addEventListener("click", () => {
      csvRead++;
      stopAI();
      usage.clear();
      recorded = false;
      pendingReview = null;
      agent.value = previousAgent = appliedProfile = "";
      $("pfHistory").replaceChildren();
      $("pfTotals").textContent = "";
      $("pfMonitor").hidden = true;
      showPolicy();
      clearOptionalError();
      goal.value = "";
      resetDraft();
      $("pfAssistant").open = false;
      pfState.csvResult = null;
      pfState.hasResult = false;
      pfState.isStale = false;
      pfState.side = "BUY";
      $("pfBuyBtn").classList.add("active-buy");
      $("pfSellBtn").classList.remove("active-sell");
      $("pfBuyBtn").setAttribute("aria-pressed", "true");
      $("pfSellBtn").setAttribute("aria-pressed", "false");
      $("pfCurrency").value = "";
      $("pfTimestamp").value = "";
      csvFileOrigin = null;
      $("pfCsvFile").value = "";
      $("pfCsvText").value = "";
      $("pfCash").value = "";
      $("pfFeeBps").value = "";
      $("pfLimPosPct").value = "";
      $("pfLimOrdPct").value = "";
      $("pfLimOrdNotional").value = "";
      $("pfLimGrossPct").value = "";
      $("pfLimMinCash").value = "";
      $("pfSymbol").value = "";
      $("pfQty").value = "";
      $("pfPrice").value = "";
      const det = $("pfLimitsDetails");
      if (det) det.open = false;
      const fmtDet = $("pfFormatHelp");
      if (fmtDet) fmtDet.open = false;
      setPasteOpen(false);
      refreshCsvPreview();
      $("pfResultBody").classList.remove("pf-result-stale", "pf-result-invalid");
      $("pfResultBody").innerHTML = EMPTY_RESULT_HTML;
      if ($("pfResultScope")) $("pfResultScope").textContent = DEFAULT_SCOPE_TEXT;
      updateReadinessChecklist();
      showToast("Cleared all in-memory preflight data");
    });

    updateReadinessChecklist();
  })();
})();
