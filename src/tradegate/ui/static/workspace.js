/* TradeGate Team Workspace — signed-in, server-saved, paper-only governance records.
 *
 * Privacy contract: this module never reads holdings, preflight inputs, sandbox state or credentials.
 * It only sends values the user explicitly types into workspace forms. All user-supplied text is
 * rendered with textContent (never innerHTML).
 */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const INVITE_KEY = "tg-ws-invite";
  const POLL_MS = 30000;
  const ROLE_LABELS = { owner: "Owner", reviewer: "Reviewer", member: "Member", viewer: "Viewer" };
  const ROLE_HELP = {
    owner: "Manages workspace, people, agent profiles and reviews proposals.",
    reviewer: "Reviews proposals from others. Can submit when bound to an agent.",
    member: "Submits proposals for agent profiles they are bound to.",
    viewer: "Read-only access to proposals, agents and the audit trail.",
  };
  const STATUS_LABELS = {
    pending: "Awaiting review",
    blocked: "Blocked by policy",
    approved: "Approved (paper)",
    rejected: "Rejected",
    withdrawn: "Withdrawn",
  };
  const AUTH_ERRORS = {
    cancelled: "Sign-in was cancelled. You can try again.",
    expired: "That sign-in link expired or was already used. Please sign in again.",
    failed: "We couldn't verify your sign-in with the identity provider. Please try again.",
    unavailable: "The identity provider is unreachable right now. Please try again shortly.",
    rate_limited: "Too many sign-in attempts. Please wait a minute and try again.",
  };
  const ACTION_LABELS = {
    workspace_created: "Workspace created",
    workspace_settings_updated: "Workspace settings updated",
    invite_created: "Invite created",
    invite_revoked: "Invite revoked",
    member_joined: "Member joined",
    member_role_changed: "Role changed",
    member_revoked: "Access revoked",
    member_left: "Member left",
    member_account_deleted: "Member deleted their account",
    agent_profile_created: "Agent profile created",
    agent_profile_updated: "Agent profile updated",
    agent_budget_reset: "Agent budget reset",
    agent_bound: "Identity bound to agent",
    agent_unbound: "Identity unbound from agent",
    proposal_submitted: "Proposal submitted",
    proposal_approved: "Proposal approved",
    proposal_rejected: "Proposal rejected",
    proposal_withdrawn: "Proposal withdrawn",
  };
  const CURRENCIES = ["USD", "EUR", "GBP", "INR", "JPY", "CAD", "AUD", "SGD", "CHF", "HKD"];

  const state = {
    status: "loading", // loading | disabled | error | signed_out | signed_in
    account: null,
    workspaces: [],
    currentId: null,
    detail: null,
    tab: "proposals",
    proposalFilter: "all",
    notifications: { items: [], unread: 0 },
    draftKey: null,
    editingProfileId: null,
    lastInvite: null,
    pollTimer: null,
    loadedOnce: false,
    errorMessage: "",
  };

  class ApiError extends Error {
    constructor(status, message) {
      super(message);
      this.status = status;
    }
  }

  // ---------------------------------------------------------------- DOM helpers
  function h(tag, attrs, ...children) {
    const el = document.createElement(tag);
    if (attrs) {
      for (const [key, value] of Object.entries(attrs)) {
        if (value === undefined || value === null || value === false) continue;
        if (key === "class") el.className = value;
        else if (key === "text") el.textContent = value;
        else if (key.startsWith("on") && typeof value === "function") el.addEventListener(key.slice(2), value);
        else if (value === true) el.setAttribute(key, "");
        else el.setAttribute(key, String(value));
      }
    }
    for (const child of children.flat()) {
      if (child === null || child === undefined || child === false) continue;
      el.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return el;
  }

  function announce(message) {
    const live = $("wsLive");
    if (live) {
      live.textContent = "";
      window.setTimeout(() => {
        live.textContent = message;
      }, 30);
    }
    if (window.TradeGateApp && window.TradeGateApp.showToast) window.TradeGateApp.showToast(message);
  }

  function fmtTime(epoch) {
    if (!epoch) return "";
    return new Date(epoch * 1000).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
  }

  function money(value, currency) {
    if (value === null || value === undefined || value === "") return "—";
    const n = Number(value);
    if (!Number.isFinite(n)) return `${value} ${currency || ""}`.trim();
    try {
      return new Intl.NumberFormat(undefined, { style: "currency", currency: currency || "USD", maximumFractionDigits: 4 }).format(value);
    } catch {
      return `${n.toLocaleString()} ${currency || ""}`.trim();
    }
  }

  function newKey() {
    if (window.crypto && window.crypto.randomUUID) return window.crypto.randomUUID().replace(/-/g, "");
    const buf = new Uint8Array(16);
    window.crypto.getRandomValues(buf);
    return Array.from(buf, (b) => b.toString(16).padStart(2, "0")).join("");
  }

  function splitSymbols(raw) {
    return String(raw || "")
      .split(/[\s,]+/)
      .map((s) => s.trim())
      .filter(Boolean);
  }

  let fieldSeq = 0;
  function field(label, input, hint) {
    if (!input.id) {
      fieldSeq += 1;
      input.id = `ws-f-${fieldSeq}`;
    }
    const hintEl = hint ? h("span", { class: "ws-hint", id: `${input.id}-hint`, text: hint }) : null;
    if (hintEl) input.setAttribute("aria-describedby", hintEl.id);
    return h("div", { class: "ws-field" }, h("label", { for: input.id, text: label }), input, hintEl);
  }

  function button(text, opts = {}) {
    const cls = ["ws-btn", opts.variant ? `ws-btn-${opts.variant}` : "", opts.small ? "ws-btn-sm" : ""].filter(Boolean).join(" ");
    return h("button", { type: opts.type || "button", class: cls, onclick: opts.onclick, disabled: opts.disabled, "aria-label": opts.ariaLabel, title: opts.title }, text);
  }

  function emptyState(title, body, action) {
    return h("div", { class: "ws-empty" }, h("p", { class: "ws-empty-title", text: title }), body ? h("p", { class: "ws-muted", text: body }) : null, action || null);
  }

  function errorBox(message) {
    return h("div", { class: "ws-alert ws-alert-error", role: "alert", text: message });
  }

  async function withBusy(btn, fn) {
    if (btn) {
      btn.disabled = true;
      btn.setAttribute("aria-busy", "true");
    }
    try {
      return await fn();
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.removeAttribute("aria-busy");
      }
    }
  }

  // ---------------------------------------------------------------- API
  async function api(method, path, body) {
    const session = state.account?.csrf_token;
    const opts = { method, credentials: "same-origin", cache: "no-store", headers: { Accept: "application/json" } };
    if (method !== "GET") {
      opts.headers["Content-Type"] = "application/json";
      opts.headers["X-CSRF-Token"] = (state.account && state.account.csrf_token) || "";
      opts.body = JSON.stringify(body || {});
    }
    let res;
    try {
      res = await fetch(path, opts);
    } catch {
      throw new ApiError(0, "Network error — check your connection and try again.");
    }
    let data = null;
    try {
      data = await res.json();
    } catch {
      data = null;
    }
    if (session !== state.account?.csrf_token) throw new ApiError(401, "Your account changed. Refresh to continue.");
    if (res.status === 401) {
      clearPrivateState();
      state.status = "signed_out";
      render();
      throw new ApiError(401, "Your session ended. Please sign in again.");
    }
    if (!res.ok) throw new ApiError(res.status, (data && data.error) || `Request failed (${res.status}).`);
    return data;
  }

  // ---------------------------------------------------------------- lifecycle
  function clearPrivateState() {
    state.account = null;
    state.workspaces = [];
    selectWorkspace(null);
    state.tab = "proposals";
    state.notifications = { items: [], unread: 0 };
    stopPolling();
    ["wsAccountDialog", "wsNotifDialog", "wsConfirmDialog"].forEach((id) => {
      const dlg = $(id);
      if (dlg) {
        if (dlg.open) dlg.close();
        dlg.replaceChildren();
      }
    });
    updateTopbar();
  }

  async function fetchAccount() {
    const res = await fetch("/api/account", { credentials: "same-origin", cache: "no-store" });
    const acct = await res.json();
    if (!res.ok) throw new Error((acct && acct.error) || "account service unavailable");
    return acct;
  }

  async function loadAccount() {
    state.status = "loading";
    render();
    try {
      const acct = await fetchAccount();
      if (!acct.enabled) {
        state.status = "disabled";
      } else if (!acct.authenticated) {
        clearPrivateState();
        state.status = "signed_out";
      } else {
        state.account = acct;
        state.status = "signed_in";
        await refreshWorkspaces(acct.preferences && acct.preferences.default_workspace_id);
        await refreshNotifications();
        startPolling();
      }
    } catch (err) {
      if (state.status !== "signed_out") {
        state.status = "error";
        state.errorMessage = "We couldn't reach the account service. Order Preflight still works locally.";
      }
    }
    state.loadedOnce = true;
    updateTopbar();
    render();
  }

  async function refreshAccount() {
    const session = state.account?.csrf_token;
    const acct = await fetchAccount();
    if (session !== state.account?.csrf_token) return;
    if (!acct.authenticated) {
      clearPrivateState();
      state.status = acct.enabled ? "signed_out" : "disabled";
    } else {
      state.account = acct;
    }
    updateTopbar();
  }

  async function refreshWorkspaces(preferId) {
    const data = await api("GET", "/api/saas/workspaces");
    state.workspaces = data.workspaces;
    const ids = state.workspaces.map((w) => w.id);
    const pick = [preferId, state.currentId].find((id) => id && ids.includes(id)) || ids[0] || null;
    selectWorkspace(pick);
    await refreshDetail();
  }

  function selectWorkspace(id) {
    state.currentId = id;
    state.detail = null;
    state.draftKey = null;
    state.editingProfileId = null;
    state.lastInvite = null;
    state.proposalFilter = "all";
  }

  async function refreshDetail() {
    const id = state.currentId;
    if (!id) return;
    const detail = await api("GET", `/api/saas/workspaces/${id}`);
    if (id === state.currentId) state.detail = detail;
  }

  async function openWorkspace(id) {
    selectWorkspace(id);
    render();
    try {
      await refreshDetail();
    } catch (err) {
      if (id !== state.currentId) return;
      announce(err.message);
      if (state.status === "signed_in" && err.status === 404) {
        await refreshWorkspaces();
      } else {
        selectWorkspace(null);
      }
    }
    render();
  }

  function applyDetail(detail, message) {
    if (state.status !== "signed_in" || state.currentId !== detail.workspace.id) return;
    state.detail = detail;
    if (!detail.invites.some((inv) => inv.id === state.lastInvite?.invite_id && inv.status === "active")) {
      state.lastInvite = null;
    }
    const entry = state.workspaces.find((w) => w.id === detail.workspace.id);
    if (entry) {
      entry.name = detail.workspace.name;
      entry.role = detail.me.role;
      entry.pending_proposals = detail.proposals.filter((p) => p.status === "pending").length;
    }
    if (message) announce(message);
    render();
  }

  async function refreshNotifications() {
    if (state.status !== "signed_in") return;
    try {
      state.notifications = await api("GET", "/api/saas/notifications");
    } catch {
      return;
    }
    updateTopbar();
  }

  function canApplyPoll(previous) {
    if (!previous || previous !== state.detail || $("workspaceView").hidden) return false;
    const root = $("wsRoot");
    if (!root.querySelector('[data-ws-edited], input:focus, textarea:focus, select:focus, [aria-busy="true"]')) return true;
    if (!$("wsRefreshNotice")) {
      root.querySelector(".ws-header").append(h("p", {
        id: "wsRefreshNotice", class: "ws-alert ws-alert-info", role: "status",
        text: "New review activity. Finish editing, then select this workspace again to refresh. Refreshing clears unsaved changes.",
      }));
    }
    return false;
  }

  function startPolling() {
    stopPolling();
    state.pollTimer = window.setInterval(async () => {
      if (document.hidden || state.status !== "signed_in") return;
      const before = state.notifications.unread;
      const previous = state.detail;
      await refreshNotifications();
      if (state.notifications.unread > before) {
        announce("New review activity in your workspaces.");
        if (canApplyPoll(previous)) {
          try {
            const detail = await api("GET", `/api/saas/workspaces/${state.currentId}`);
            // The user may have started editing or changed workspaces during the request.
            if (canApplyPoll(previous)) applyDetail(detail);
          } catch {
            /* keep current view */
          }
        }
      }
    }, POLL_MS);
  }

  function stopPolling() {
    if (state.pollTimer) window.clearInterval(state.pollTimer);
    state.pollTimer = null;
  }

  function forgetInvite() {
    try {
      window.sessionStorage.removeItem(INVITE_KEY);
    } catch {
      /* storage unavailable */
    }
  }

  async function signOut(everywhere) {
    try {
      await api("POST", everywhere ? "/api/saas/sessions/revoke-all" : "/auth/logout");
    } catch (err) {
      if (err.status !== 401) {
        announce(err.message);
        return;
      }
    }
    clearPrivateState();
    forgetInvite();
    state.status = "signed_out";
    render();
    announce(everywhere ? "Signed out on all devices." : "Signed out. Private workspace data was cleared from this page.");
  }

  // ---------------------------------------------------------------- topbar
  function updateTopbar() {
    const acctBtn = $("wsAccountBtn");
    const notifBtn = $("wsNotifBtn");
    const count = $("wsNotifCount");
    const signedIn = state.status === "signed_in" && !!state.account;
    if (acctBtn) {
      acctBtn.hidden = !signedIn;
      const label = signedIn ? state.account.display_name || state.account.fallback_name : "Account";
      acctBtn.replaceChildren(h("span", { class: "ws-acct-name", text: label }));
      acctBtn.setAttribute("aria-label", signedIn ? `Account settings for ${label}` : "Account");
      acctBtn.title = signedIn ? label : "";
    }
    if (notifBtn) notifBtn.hidden = !signedIn;
    if (count) {
      const unread = signedIn ? state.notifications.unread : 0;
      count.hidden = unread === 0;
      count.textContent = unread > 9 ? "9+" : String(unread);
      if (notifBtn) notifBtn.setAttribute("aria-label", `Review notifications, ${unread} unread`);
    }
  }

  // ---------------------------------------------------------------- render: top-level states
  function render() {
    const root = $("wsRoot");
    if (!root) return;
    let view;
    if (state.status === "loading") view = h("div", { class: "ws-card ws-center" }, h("p", { class: "ws-muted", text: "Loading team workspace…" }));
    else if (state.status === "disabled") view = renderDisabled();
    else if (state.status === "error") view = renderError();
    else if (state.status === "signed_out") view = renderSignedOut();
    else view = renderSignedIn();
    root.replaceChildren(view);
  }

  function privacyNote() {
    return h(
      "p",
      { class: "ws-privacy" },
      "Holdings and preflight inputs stay on your device. Paper Sandbox uses a separate simulation session. Only records you explicitly enter in this workspace are saved here. ",
      h("strong", { text: "Nothing here places, routes or connects to real orders." }),
    );
  }

  function renderDisabled() {
    return h(
      "div",
      { class: "ws-card ws-hero" },
      h("h1", { class: "ws-title", text: "Team workspaces aren’t enabled here" }),
      h("p", { class: "ws-muted", text: "This deployment runs TradeGate anonymously. Order Preflight and the Paper Sandbox work fully without an account." }),
      h("p", { class: "ws-muted", text: "Operators can enable signed-in team governance with an OpenID Connect provider and a database — see “Team workspaces (optional sign-in)” in the README." }),
      h("div", { class: "ws-actions" }, button("Back to Order Preflight", { variant: "primary", onclick: () => window.TradeGateApp && window.TradeGateApp.setAppMode("preflight") })),
    );
  }

  function renderError() {
    return h(
      "div",
      { class: "ws-card ws-hero" },
      h("h1", { class: "ws-title", text: "Workspace temporarily unavailable" }),
      errorBox(state.errorMessage || "Something went wrong."),
      h("div", { class: "ws-actions" }, button("Try again", { variant: "primary", onclick: loadAccount })),
    );
  }

  function pendingInvite() {
    try {
      return window.sessionStorage.getItem(INVITE_KEY);
    } catch {
      return null;
    }
  }

  function renderSignedOut() {
    const params = new URLSearchParams(window.location.search);
    const authError = AUTH_ERRORS[params.get("auth_error") || ""];
    const features = [
      ["Private workspaces", "Separate data per team, enforced on the server."],
      ["Roles & revocation", "Owner, reviewer, member and viewer — revoke access instantly."],
      ["Verified agent bindings", "Bind signed-in identities to agent profiles. Agent IDs alone are never trusted."],
      ["Deterministic checks", "Every proposal is evaluated against agent and workspace policy and budget."],
      ["Four-eyes approvals", "A different reviewer must decide. No self-approval, no double budget debit."],
      ["Tamper-evident audit", "SHA-256 hash-chained history you can verify and export."],
    ];
    return h(
      "div",
      { class: "ws-card ws-hero" },
      h("p", { class: "ws-eyebrow", text: "Team Workspace · Paper-only" }),
      h("h1", { class: "ws-title", text: "Govern your AI trading agents as a team" }),
      h("p", { class: "ws-lead", text: "Propose, evaluate and approve paper trades with a durable audit trail — one sign-in, private per-team data." }),
      authError ? errorBox(authError) : null,
      pendingInvite() ? h("div", { class: "ws-alert ws-alert-info", text: "You have a workspace invite waiting. Sign in to join." }) : null,
      h("ul", { class: "ws-feature-grid" }, features.map(([t, d]) => h("li", null, h("strong", { text: t }), h("span", { text: d })))),
      h("div", { class: "ws-actions" }, h("a", { class: "ws-btn ws-btn-primary", href: "/auth/login", id: "wsSignInLink", text: "Sign in to continue" })),
      privacyNote(),
    );
  }

  // ---------------------------------------------------------------- render: signed in
  function renderSignedIn() {
    // Track edits on this view only, including blurred decision notes outside forms.
    const markEdited = () => wrap.setAttribute("data-ws-edited", "");
    const wrap = h("div", { class: "ws-shell", oninput: markEdited, onchange: markEdited });
    const prefs = (state.account && state.account.preferences) || {};
    if (!prefs.onboarding_done) wrap.append(renderOnboarding());
    if (pendingInvite()) wrap.append(renderInviteBanner());
    wrap.append(h("div", { class: "ws-layout" }, renderSidebar(), renderMain()));
    return wrap;
  }

  function renderInviteBanner() {
    const joinBtn = button("Join workspace", { variant: "primary", small: true });
    joinBtn.addEventListener("click", () => withBusy(joinBtn, () => acceptInvite(pendingInvite())));
    return h(
      "div",
      { class: "ws-alert ws-alert-info ws-row ws-space" },
      h("span", { text: "You were invited to a workspace." }),
      h(
        "div",
        { class: "ws-actions" },
        joinBtn,
        button("Dismiss", {
          small: true,
          onclick: () => {
            forgetInvite();
            render();
          },
        }),
      ),
    );
  }

  function renderOnboarding() {
    const nameInput = h("input", { type: "text", maxlength: "60", autocomplete: "nickname", value: state.account.display_name || "", placeholder: "e.g. Priya (Risk)" });
    const metrics = h("input", { type: "checkbox", id: "wsOnbMetrics" });
    const finish = button("Save and continue", { variant: "primary" });
    const skip = button("Skip for now");
    const save = (btn, withValues) =>
      withBusy(btn, async () => {
        const body = { onboarding_done: true };
        if (withValues) {
          body.display_name = nameInput.value;
          body.metrics_opt_in = metrics.checked;
        }
        try {
          await api("POST", "/api/saas/preferences", body);
          await refreshAccount();
          await refreshDetail();
          render();
          announce("Preferences saved.");
        } catch (err) {
          announce(err.message);
        }
      });
    finish.addEventListener("click", () => save(finish, true));
    skip.addEventListener("click", () => save(skip, false));
    return h(
      "section",
      { class: "ws-card ws-onboarding", "aria-labelledby": "wsOnbTitle" },
      h("h2", { id: "wsOnbTitle", class: "ws-h2", text: "Welcome — set up in under a minute" }),
      h(
        "ol",
        { class: "ws-steps" },
        h("li", null, h("strong", { text: "Pick a display name" }), h("span", { text: " teammates will see (optional; never taken from your identity provider)." })),
        h("li", null, h("strong", { text: "Create a workspace" }), h("span", { text: " or join one with an invite code from its owner." })),
        h("li", null, h("strong", { text: "Add an agent profile" }), h("span", { text: ", bind teammates to it, then submit a paper proposal for review." })),
      ),
      field("Display name", nameInput, "Shown to members of workspaces you join. Leave blank to use an anonymous label."),
      h(
        "div",
        { class: "ws-check" },
        metrics,
        h("label", { for: "wsOnbMetrics", text: "Share usage signals with this deployment’s operator: the days your account was active (linked to an internal account ID, not your name or email) and per-day action totals not linked to you. Never symbols, amounts or order details. Off by default; turning it off later deletes your active-day records." }),
      ),
      h("div", { class: "ws-actions" }, finish, skip),
    );
  }

  function renderSidebar() {
    const list = h("ul", { class: "ws-nav-list", "aria-label": "Your workspaces" });
    for (const w of state.workspaces) {
      const current = w.id === state.currentId;
      list.append(
        h(
          "li",
          null,
          h(
            "button",
            { type: "button", class: `ws-nav-item${current ? " active" : ""}`, "aria-current": current ? "page" : null, onclick: () => openWorkspace(w.id) },
            h("span", { class: "ws-nav-name", text: w.name }),
            h("span", { class: "ws-nav-meta", text: `${ROLE_LABELS[w.role] || w.role}${w.pending_proposals ? ` · ${w.pending_proposals} pending` : ""}` }),
          ),
        ),
      );
    }
    const createInput = h("input", { type: "text", maxlength: "80", required: true, placeholder: "e.g. Momentum Desk", id: "wsNewWsName" });
    const currency = h("select", { id: "wsNewWsCurrency" }, CURRENCIES.map((c) => h("option", { value: c, text: c })));
    const createBtn = button("Create workspace", { type: "submit", variant: "primary", small: true });
    const createForm = h(
      "form",
      {
        class: "ws-mini-form",
        onsubmit: async (ev) => {
          ev.preventDefault();
          if (!createInput.value.trim()) {
            createInput.focus();
            announce("Enter a workspace name.");
            return;
          }
          await withBusy(createBtn, async () => {
            try {
              const detail = await api("POST", "/api/saas/workspaces", { name: createInput.value, currency: currency.value });
              state.workspaces.push({ id: detail.workspace.id, name: detail.workspace.name, role: "owner", currency: detail.workspace.currency, pending_proposals: 0 });
              selectWorkspace(detail.workspace.id);
              state.tab = "agents";
              applyDetail(detail, `Workspace “${detail.workspace.name}” created. Next: add an agent profile.`);
            } catch (err) {
              announce(err.message);
            }
          });
        },
      },
      field("New workspace", createInput),
      field("Currency", currency),
      createBtn,
    );
    const codeInput = h("input", { type: "text", maxlength: "2048", autocomplete: "off", spellcheck: "false", placeholder: "Paste invite code or link", id: "wsJoinCode" });
    const joinBtn = button("Join", { type: "submit", small: true });
    const joinForm = h(
      "form",
      {
        class: "ws-mini-form",
        onsubmit: async (ev) => {
          ev.preventDefault();
          let code = codeInput.value.trim();
          if (code.includes("?")) code = new URLSearchParams(code.split("?")[1].split("#")[0]).get("invite");
          await withBusy(joinBtn, () => acceptInvite(code));
        },
      },
      field("Join with invite code or link", codeInput),
      joinBtn,
    );
    return h(
      "aside",
      { class: "ws-card ws-sidebar", "aria-label": "Workspaces" },
      h("h2", { class: "ws-h3", text: "Workspaces" }),
      state.workspaces.length ? list : h("p", { class: "ws-muted ws-small", text: "No workspaces yet. Create one or join with an invite code." }),
      h("details", { class: "ws-collapsible", open: state.workspaces.length === 0 }, h("summary", { text: "New or join" }), createForm, joinForm),
    );
  }

  async function acceptInvite(code) {
    if (!code || !/^[A-Za-z0-9_-]{16,64}$/.test(code)) {
      announce("Enter a valid invite code or link.");
      return;
    }
    try {
      const detail = await api("POST", "/api/saas/invites/accept", { code });
      forgetInvite();
      await refreshWorkspaces(detail.workspace.id);
      state.tab = "proposals";
      applyDetail(detail, `Joined “${detail.workspace.name}” as ${ROLE_LABELS[detail.me.role]}.`);
    } catch (err) {
      if (err.status === 404 || err.status === 409) forgetInvite();
      announce(err.message);
      render();
    }
  }

  function renderMain() {
    const main = h("div", { class: "ws-main" });
    if (!state.currentId) {
      main.append(
        h(
          "div",
          { class: "ws-card" },
          emptyState("Create your first workspace", "A workspace holds your team, agent profiles, paper proposals and audit trail. Data is private to its members."),
          privacyNote(),
        ),
      );
      return main;
    }
    if (!state.detail) {
      main.append(h("div", { class: "ws-card ws-center" }, h("p", { class: "ws-muted", text: "Loading workspace…" })));
      return main;
    }
    const d = state.detail;
    const toReview = d.proposals.filter((p) => p.can_review).length;
    const header = h(
      "header",
      { class: "ws-card ws-header" },
      h(
        "div",
        { class: "ws-row ws-space" },
        h("h1", { class: "ws-title ws-title-sm", text: d.workspace.name }),
        h("span", { class: `ws-chip ws-role-${d.me.role}`, title: ROLE_HELP[d.me.role], text: ROLE_LABELS[d.me.role] }),
      ),
      h("p", { class: "ws-banner", text: "Paper-only governance records. Approving a proposal records a decision — it never places or routes an order." }),
    );
    const tabs = [
      ["proposals", toReview ? `Proposals (${toReview} to review)` : "Proposals"],
      ["agents", "Agents"],
      ["team", "Team"],
      ["activity", "Audit trail"],
    ];
    if (d.me.can_manage) tabs.push(["settings", "Settings"]);
    if (!tabs.some(([id]) => id === state.tab)) state.tab = "proposals";
    const selectTab = (id) => {
      state.tab = id;
      render();
      const tab = $(`ws-tab-${id}`);
      if (tab) tab.focus();
    };
    const tablist = h("div", { class: "ws-tabs", role: "tablist", "aria-label": "Workspace sections" });
    tabs.forEach(([id, label]) => {
      const selected = id === state.tab;
      tablist.append(
        h("button", {
          type: "button",
          role: "tab",
          id: `ws-tab-${id}`,
          "aria-selected": String(selected),
          "aria-controls": "ws-panel",
          tabindex: selected ? "0" : "-1",
          class: selected ? "active" : null,
          text: label,
          onclick: () => selectTab(id),
          onkeydown: (ev) => {
            if (ev.key !== "ArrowRight" && ev.key !== "ArrowLeft") return;
            ev.preventDefault();
            const idx = tabs.findIndex(([t]) => t === state.tab);
            selectTab(tabs[(idx + (ev.key === "ArrowRight" ? 1 : tabs.length - 1)) % tabs.length][0]);
          },
        }),
      );
    });
    const panel = h("div", { class: "ws-panel", id: "ws-panel", role: "tabpanel", "aria-labelledby": `ws-tab-${state.tab}` });
    const renderers = { proposals: renderProposals, agents: renderAgents, team: renderTeam, activity: renderActivity, settings: renderSettings };
    panel.append(renderers[state.tab](d));
    main.append(header, tablist, panel);
    return main;
  }

  // ---------------------------------------------------------------- proposals
  function renderProposals(d) {
    const frag = h("div", { class: "ws-stack" });
    const myProfiles = d.profiles.filter((p) => p.bound_to_me && p.status === "active");
    if (d.me.can_submit && myProfiles.length) frag.append(renderProposalForm(d, myProfiles));
    else if (d.me.can_submit)
      frag.append(
        h(
          "div",
          { class: "ws-card" },
          emptyState(
            "You aren’t bound to an agent profile yet",
            d.me.can_manage
              ? "Open Agents, create a profile and bind your identity (or a teammate’s) to it before submitting proposals."
              : "Ask a workspace owner to bind your signed-in identity to an agent profile.",
            d.me.can_manage
              ? button("Go to Agents", {
                  small: true,
                  onclick: () => {
                    state.tab = "agents";
                    render();
                  },
                })
              : null,
          ),
        ),
      );

    if (d.me.can_review) {
      const review = d.proposals.filter((p) => p.can_review);
      frag.append(
        h(
          "section",
          { class: "ws-card", "aria-labelledby": "wsReviewTitle" },
          h("h2", { class: "ws-h3", id: "wsReviewTitle", text: `Needs your review (${review.length})` }),
          review.length ? h("div", { class: "ws-list" }, review.map((p) => proposalCard(d, p))) : emptyState("You’re all caught up", "New proposals from teammates appear here and in your notifications."),
        ),
      );
    }

    const filters = [
      ["all", "All"],
      ["pending", "Pending"],
      ["approved", "Approved"],
      ["rejected", "Rejected"],
      ["blocked", "Blocked"],
      ["withdrawn", "Withdrawn"],
    ];
    const chips = h("div", { class: "ws-filter", role: "group", "aria-label": "Filter proposals by status" });
    filters.forEach(([id, label]) =>
      chips.append(
        h("button", {
          type: "button",
          class: state.proposalFilter === id ? "active" : null,
          "aria-pressed": String(state.proposalFilter === id),
          text: label,
          onclick: () => {
            state.proposalFilter = id;
            render();
          },
        }),
      ),
    );
    const items = d.proposals.filter((p) => state.proposalFilter === "all" || p.status === state.proposalFilter);
    frag.append(
      h(
        "section",
        { class: "ws-card", "aria-labelledby": "wsAllTitle" },
        h("div", { class: "ws-row ws-space" }, h("h2", { class: "ws-h3", id: "wsAllTitle", text: "Proposals" }), chips),
        h("p", { class: "ws-small ws-muted", text: "All pending proposals and the latest 100 records. Use Account export for older decisions." }),
        items.length
          ? h("div", { class: "ws-list" }, items.map((p) => proposalCard(d, p)))
          : emptyState(d.proposals.length ? "No proposals match this filter" : "No proposals yet", d.proposals.length ? null : "Proposals submitted by bound members show up here with their policy checks."),
      ),
    );
    return frag;
  }

  function renderProposalForm(d, profiles) {
    if (!state.draftKey) state.draftKey = newKey();
    const profile = h("select", { required: true, id: "wsPropProfile" }, profiles.map((p) => h("option", { value: p.id, text: `${p.name} · ${money(p.budget_remaining, d.workspace.currency)} left` })));
    const symbol = h("input", { type: "text", required: true, maxlength: "12", autocomplete: "off", spellcheck: "false", placeholder: "AAPL", class: "ws-upper", id: "wsPropSymbol" });
    const side = h("select", { id: "wsPropSide" }, h("option", { value: "BUY", text: "Buy" }), h("option", { value: "SELL", text: "Sell" }));
    const qty = h("input", { type: "number", required: true, min: "1", max: "1000000000", step: "1", inputmode: "numeric", placeholder: "10", id: "wsPropQty" });
    const price = h("input", { type: "number", required: true, min: "0.0001", max: "10000000", step: "0.0001", inputmode: "decimal", placeholder: "200.00", id: "wsPropPrice" });
    const rationale = h("textarea", { rows: "2", maxlength: "500", placeholder: "Why this trade? (optional, visible to the workspace)", id: "wsPropWhy" });
    const paper = h("input", { type: "checkbox", required: true, id: "wsPaperAck" });
    const notional = h("p", { class: "ws-muted ws-small", "aria-live": "polite" });
    const updateNotional = () => {
      notional.textContent = "";
      if (!qty.validity.valid || !price.validity.valid || !/^\d+(?:\.0+)?$/.test(qty.value) ||
          !/^\d*\.?\d+$/.test(price.value)) return;
      const [integer, fraction = ""] = price.value.split(".");
      if (/[1-9]/.test(fraction.slice(4))) return;
      const scaled = BigInt(qty.value.split(".")[0]) * BigInt(integer + fraction.slice(0, 4).padEnd(4, "0"));
      const total = `${scaled / 10000n}.${String(scaled % 10000n).padStart(4, "0")}`;
      notional.textContent = `Notional ${money(total, d.workspace.currency)}`;
    };
    qty.addEventListener("input", updateNotional);
    price.addEventListener("input", updateNotional);
    const result = h("div", { "aria-live": "polite" });
    const submit = button("Submit for review", { type: "submit", variant: "primary" });
    const form = h(
      "form",
      {
        class: "ws-form",
        novalidate: true,
        onsubmit: async (ev) => {
          ev.preventDefault();
          result.replaceChildren();
          if (!form.reportValidity()) return;
          await withBusy(submit, async () => {
            try {
              const res = await api("POST", `/api/saas/workspaces/${d.workspace.id}/proposals`, {
                profile_id: profile.value,
                symbol: symbol.value.trim(),
                side: side.value,
                quantity: qty.value,
                reference_price: price.value,
                rationale: rationale.value,
                idempotency_key: state.draftKey,
                paper_only: paper.checked,
              });
              state.draftKey = null;
              const created = res.workspace.proposals.find((p) => p.id === res.proposal_id);
              let msg = "Submitted. Reviewers were notified.";
              if (res.replayed) msg = "This proposal was already recorded (safe retry).";
              else if (created && created.status === "blocked") msg = "Recorded as blocked — it failed a policy check and cannot be approved.";
              state.proposalFilter = "all";
              applyDetail(res.workspace, msg);
            } catch (err) {
              // Keep the same idempotency key so a retry after a network error can't create a duplicate.
              result.replaceChildren(errorBox(err.message));
            }
          });
        },
      },
      h("div", { class: "ws-grid-3" }, field("Agent profile", profile), field("Symbol", symbol), field("Side", side)),
      h(
        "div",
        { class: "ws-grid-3" },
        field("Quantity", qty),
        field("Reference price", price, `Explicit paper price in ${d.workspace.currency}. No market data or holdings are read.`),
        h("div", { class: "ws-field ws-notional" }, notional),
      ),
      field("Rationale", rationale),
      h("div", { class: "ws-check" }, paper, h("label", { for: "wsPaperAck", text: "I confirm this is a paper-only proposal. It will not be sent to any broker." })),
      result,
      h("div", { class: "ws-actions" }, submit),
    );
    return h("section", { class: "ws-card", "aria-labelledby": "wsNewTitle" }, h("h2", { class: "ws-h3", id: "wsNewTitle", text: "New paper proposal" }), form);
  }

  function checksList(evaluation) {
    if (!evaluation || !evaluation.checks) return null;
    return h(
      "ul",
      { class: "ws-checks" },
      evaluation.checks.map((c) =>
        h(
          "li",
          { class: c.passed ? "pass" : "fail" },
          h("span", { class: "ws-check-icon", "aria-hidden": "true", text: c.passed ? "✓" : "✕" }),
          h("span", { class: "ws-sr", text: c.passed ? "Passed: " : "Failed: " }),
          h("strong", { text: c.label }),
          h("span", { text: ` — ${c.detail}` }),
        ),
      ),
    );
  }

  function proposalCard(d, p) {
    const ev = p.evaluation.approval || p.evaluation.submission;
    const card = h(
      "article",
      { class: `ws-proposal ws-status-${p.status}`, "aria-label": `${p.side} ${p.quantity} ${p.symbol}, ${STATUS_LABELS[p.status] || p.status}` },
      h(
        "div",
        { class: "ws-row ws-space" },
        h(
          "div",
          { class: "ws-prop-title" },
          h("span", { class: `ws-side ws-side-${p.side.toLowerCase()}`, text: p.side }),
          h("strong", { class: "ws-mono", text: `${p.quantity} ${p.symbol}` }),
          h("span", { class: "ws-muted", text: `@ ${money(p.reference_price, d.workspace.currency)} = ${money(p.notional, d.workspace.currency)}` }),
        ),
        h("span", { class: `ws-chip ws-chip-${p.status}`, text: STATUS_LABELS[p.status] || p.status }),
      ),
      h("p", { class: "ws-small ws-muted", text: `Agent ${p.profile_name} · by ${p.is_mine ? "you" : p.submitted_by_name} · ${fmtTime(p.created_at)}` }),
      p.rationale ? h("p", { class: "ws-rationale", text: p.rationale }) : null,
      p.decided_by_name ? h("p", { class: "ws-small", text: `${STATUS_LABELS[p.status]} by ${p.decided_by_name} · ${fmtTime(p.decided_at)}${p.decision_note ? ` — “${p.decision_note}”` : ""}` }) : null,
      p.status === "withdrawn" && p.decision_note && !p.decided_by_name ? h("p", { class: "ws-small ws-muted", text: `Withdrawn: ${p.decision_note}` }) : null,
      h("details", { class: "ws-details" }, h("summary", { text: `Policy checks${ev ? ` · fingerprint ${ev.policy_fingerprint}` : ""}` }), checksList(ev)),
    );
    const actions = h("div", { class: "ws-actions" });
    if (p.can_review) {
      const note = h("input", { type: "text", maxlength: "500", placeholder: "Decision note (required to reject)", "aria-label": `Decision note for ${p.side} ${p.quantity} ${p.symbol}` });
      const approve = button("Approve (paper)", { variant: "primary", small: true });
      const reject = button("Reject", { variant: "danger", small: true });
      const decide = (btn, decision) =>
        withBusy(btn, async () => {
          if (decision === "reject" && !note.value.trim()) {
            note.focus();
            announce("Add a short note explaining the rejection.");
            return;
          }
          try {
            applyDetail(
              await api("POST", `/api/saas/workspaces/${d.workspace.id}/proposals/${p.id}/decision`, { decision, note: note.value }),
              decision === "approve" ? "Approved as a paper decision. Budget updated." : "Rejected. The submitter was notified.",
            );
          } catch (err) {
            announce(err.message);
            if (err.status === 409) {
              try {
                applyDetail(await api("GET", `/api/saas/workspaces/${d.workspace.id}`));
              } catch {
                /* ignore */
              }
            }
          }
        });
      approve.addEventListener("click", () => decide(approve, "approve"));
      reject.addEventListener("click", () => decide(reject, "reject"));
      actions.append(note, approve, reject);
    } else if (p.status === "pending" && p.is_mine) {
      actions.append(h("span", { class: "ws-muted ws-small", text: "Waiting for a different reviewer — you can’t approve your own proposal." }));
    }
    if (p.can_withdraw) {
      const wd = button("Withdraw", { small: true });
      wd.addEventListener("click", () =>
        withBusy(wd, async () => {
          try {
            applyDetail(await api("POST", `/api/saas/workspaces/${d.workspace.id}/proposals/${p.id}/withdraw`), "Proposal withdrawn.");
          } catch (err) {
            announce(err.message);
          }
        }),
      );
      actions.append(wd);
    }
    if (actions.childNodes.length) card.append(actions);
    return card;
  }

  // ---------------------------------------------------------------- agents
  function renderAgents(d) {
    const frag = h("div", { class: "ws-stack" });
    if (d.me.can_manage) frag.append(renderProfileForm(d));
    if (!d.profiles.length) {
      frag.append(
        h(
          "div",
          { class: "ws-card" },
          emptyState("No agent profiles yet", d.me.can_manage ? "Create a profile above to define what an agent may propose and its notional budget." : "A workspace owner hasn’t created any agent profiles yet."),
        ),
      );
      return frag;
    }
    const members = d.members.filter((m) => m.status === "active");
    const nameOf = (mid) => (members.find((m) => m.membership_id === mid) || {}).display_name || "Former member";
    for (const p of d.profiles) {
      const used = Number(p.budget_used);
      const total = Number(p.budget_notional);
      const pct = total > 0 ? Math.min(100, Math.round((used / total) * 100)) : 0;
      const bar = h("span");
      bar.style.width = `${pct}%`;
      const card = h(
        "article",
        { class: `ws-card ws-agent${p.status === "archived" ? " ws-archived" : ""}`, "aria-label": `Agent profile ${p.name}` },
        h("div", { class: "ws-row ws-space" }, h("h3", { class: "ws-h3 ws-mono", text: p.name }), h("span", { class: "ws-chip", text: p.status === "active" ? "Active" : "Archived" })),
        h(
          "div",
          { class: "ws-budget" },
          h(
            "div",
            { class: "ws-row ws-space ws-small" },
            h("span", { text: `Used ${money(p.budget_used, d.workspace.currency)} of ${money(p.budget_notional, d.workspace.currency)}` }),
            h("span", { text: `${money(p.budget_remaining, d.workspace.currency)} left` }),
          ),
          h("div", { class: "ws-meter", role: "meter", "aria-valuemin": "0", "aria-valuemax": "100", "aria-valuenow": String(pct), "aria-label": `${pct}% of budget used` }, bar),
        ),
        h(
          "dl",
          { class: "ws-dl" },
          h("dt", { text: "Sides" }),
          h("dd", { text: p.allowed_sides.length ? p.allowed_sides.join(", ") : "None (read-only agent)" }),
          h("dt", { text: "Allowed symbols" }),
          h("dd", { text: p.allowed_symbols ? p.allowed_symbols.join(", ") || "None" : "Any not blocked" }),
          h("dt", { text: "Blocked symbols" }),
          h("dd", { text: p.blocked_symbols.length ? p.blocked_symbols.join(", ") : "None" }),
          h("dt", { text: "Per-order cap" }),
          h("dd", { text: p.max_order_notional ? money(p.max_order_notional, d.workspace.currency) : "None" }),
          h("dt", { text: "Bound identities" }),
          h("dd", { text: p.bound_membership_ids.length ? p.bound_membership_ids.map(nameOf).join(", ") : "Nobody yet" }),
        ),
      );
      if (d.me.can_manage) {
        const eligible = members.filter((m) => m.role !== "viewer" && !p.bound_membership_ids.includes(m.membership_id));
        const pick = h("select", { "aria-label": `Member to bind to ${p.name}` }, eligible.map((m) => h("option", { value: m.membership_id, text: `${m.display_name}${m.is_me ? " (you)" : ""} · ${ROLE_LABELS[m.role]}` })));
        const bind = button("Bind identity", { small: true, disabled: !eligible.length });
        bind.addEventListener("click", () =>
          withBusy(bind, async () => {
            try {
              applyDetail(await api("POST", `/api/saas/workspaces/${d.workspace.id}/profiles/${p.id}/bind`, { membership_id: pick.value }), "Identity bound to agent.");
            } catch (err) {
              announce(err.message);
            }
          }),
        );
        const unbindRow = h("div", { class: "ws-actions" });
        p.bound_membership_ids.forEach((mid) => {
          const btn = button(`Unbind ${nameOf(mid)}`, { small: true });
          btn.addEventListener("click", () =>
            withBusy(btn, async () => {
              try {
                applyDetail(await api("POST", `/api/saas/workspaces/${d.workspace.id}/profiles/${p.id}/unbind`, { membership_id: mid }), "Identity unbound.");
              } catch (err) {
                announce(err.message);
              }
            }),
          );
          unbindRow.append(btn);
        });
        const edit = button("Edit", {
          small: true,
          onclick: () => {
            state.editingProfileId = p.id;
            render();
            const first = $("wsProfName");
            if (first) first.focus();
          },
        });
        const reset = button("Reset budget", { small: true });
        reset.addEventListener("click", () =>
          confirmAction({
            title: `Reset ${p.name}’s budget?`,
            body: "Used budget returns to zero for future approvals. Past approvals stay in the audit trail.",
            confirmLabel: "Reset budget",
            run: async () => applyDetail(await api("POST", `/api/saas/workspaces/${d.workspace.id}/profiles/${p.id}/budget-reset`), "Budget reset."),
          }),
        );
        const archive = button(p.status === "active" ? "Archive" : "Restore", { small: true });
        archive.addEventListener("click", () =>
          withBusy(archive, async () => {
            try {
              applyDetail(await api("POST", `/api/saas/workspaces/${d.workspace.id}/profiles/${p.id}`, { status: p.status === "active" ? "archived" : "active" }), "Agent profile updated.");
            } catch (err) {
              announce(err.message);
            }
          }),
        );
        card.append(
          h("div", { class: "ws-actions" }, eligible.length ? pick : h("span", { class: "ws-muted ws-small", text: "All eligible members are bound." }), bind),
          p.bound_membership_ids.length ? unbindRow : null,
          h("div", { class: "ws-actions" }, edit, reset, archive),
        );
      }
      frag.append(card);
    }
    return frag;
  }

  function renderProfileForm(d) {
    const editing = d.profiles.find((p) => p.id === state.editingProfileId) || null;
    const name = h("input", { type: "text", required: true, maxlength: "64", pattern: "[A-Za-z0-9][A-Za-z0-9_.\\-]{0,63}", placeholder: "allocator", value: editing ? editing.name : "", id: "wsProfName" });
    const buy = h("input", { type: "checkbox", id: "wsSideBuy", checked: editing ? editing.allowed_sides.includes("BUY") : true });
    const sell = h("input", { type: "checkbox", id: "wsSideSell", checked: editing ? editing.allowed_sides.includes("SELL") : true });
    const allowed = h("input", { type: "text", placeholder: "AAPL, MSFT (blank = any)", value: editing && editing.allowed_symbols ? editing.allowed_symbols.join(", ") : "", id: "wsProfAllowed" });
    const blocked = h("input", { type: "text", placeholder: "GME", value: editing ? editing.blocked_symbols.join(", ") : "", id: "wsProfBlocked" });
    const cap = h("input", { type: "number", min: "0.01", step: "0.01", placeholder: "Optional", value: editing && editing.max_order_notional ? editing.max_order_notional : "", id: "wsProfCap" });
    const budget = h("input", { type: "number", required: true, min: "0.01", step: "0.01", placeholder: "10000", value: editing ? editing.budget_notional : "", id: "wsProfBudget" });
    const result = h("div", { "aria-live": "polite" });
    const save = button(editing ? "Save changes" : "Create agent profile", { type: "submit", variant: "primary" });
    const form = h(
      "form",
      {
        class: "ws-form",
        novalidate: true,
        onsubmit: async (ev) => {
          ev.preventDefault();
          result.replaceChildren();
          if (!form.reportValidity()) return;
          const sides = [buy.checked && "BUY", sell.checked && "SELL"].filter(Boolean);
          const allowedList = splitSymbols(allowed.value);
          const body = {
            name: name.value.trim(),
            allowed_sides: sides,
            allowed_symbols: allowedList.length || editing?.allowed_symbols?.length === 0 ? allowedList : null,
            blocked_symbols: splitSymbols(blocked.value),
            max_order_notional: cap.value || null,
            budget_notional: budget.value,
          };
          await withBusy(save, async () => {
            try {
              const path = editing ? `/api/saas/workspaces/${d.workspace.id}/profiles/${editing.id}` : `/api/saas/workspaces/${d.workspace.id}/profiles`;
              const detail = await api("POST", path, body);
              state.editingProfileId = null;
              applyDetail(detail, editing ? "Agent profile saved." : "Agent profile created. Bind a member so they can submit proposals.");
            } catch (err) {
              result.replaceChildren(errorBox(err.message));
            }
          });
        },
      },
      h(
        "div",
        { class: "ws-grid-3" },
        field("Agent name", name, "Letters, digits, dot, dash or underscore."),
        field("Notional budget", budget, `Total approved notional (${d.workspace.currency}) until reset.`),
        field("Per-order cap", cap),
      ),
      h(
        "div",
        { class: "ws-grid-3" },
        field("Allowed symbols", allowed),
        field("Blocked symbols", blocked),
        h(
          "fieldset",
          { class: "ws-field ws-fieldset" },
          h("legend", { text: "Allowed sides" }),
          h("div", { class: "ws-check" }, buy, h("label", { for: "wsSideBuy", text: "Buy" })),
          h("div", { class: "ws-check" }, sell, h("label", { for: "wsSideSell", text: "Sell" })),
        ),
      ),
      result,
      h(
        "div",
        { class: "ws-actions" },
        save,
        editing
          ? button("Cancel", {
              onclick: () => {
                state.editingProfileId = null;
                render();
              },
            })
          : null,
      ),
    );
    return h("section", { class: "ws-card", "aria-labelledby": "wsProfileTitle" }, h("h2", { class: "ws-h3", id: "wsProfileTitle", text: editing ? `Edit ${editing.name}` : "New agent profile" }), form);
  }

  // ---------------------------------------------------------------- team
  function renderTeam(d) {
    const frag = h("div", { class: "ws-stack" });
    const list = h("ul", { class: "ws-members", "aria-label": "Workspace members" });
    for (const m of d.members) {
      const row = h(
        "li",
        { class: `ws-member${m.status !== "active" ? " ws-archived" : ""}` },
        h(
          "div",
          null,
          h("strong", { text: `${m.display_name}${m.is_me ? " (you)" : ""}` }),
          h("span", { class: "ws-small ws-muted", text: ` · joined ${fmtTime(m.joined_at)}${m.status !== "active" ? " · access revoked" : ""}` }),
        ),
      );
      if (d.me.can_manage && m.status === "active" && !m.is_me) {
        const role = h("select", { "aria-label": `Role for ${m.display_name}` }, Object.keys(ROLE_LABELS).map((r) => h("option", { value: r, selected: r === m.role, text: ROLE_LABELS[r] })));
        role.addEventListener("change", async () => {
          role.disabled = true;
          try {
            applyDetail(await api("POST", `/api/saas/workspaces/${d.workspace.id}/members/${m.membership_id}/role`, { role: role.value }), `${m.display_name} is now ${ROLE_LABELS[role.value]}.`);
          } catch (err) {
            announce(err.message);
            render();
          }
        });
        const revoke = button("Revoke access", { small: true, variant: "danger" });
        revoke.addEventListener("click", () =>
          confirmAction({
            title: `Revoke ${m.display_name}’s access?`,
            body: "They lose access immediately, their agent bindings are removed and their pending proposals are withdrawn. The audit trail keeps the history.",
            confirmLabel: "Revoke access",
            danger: true,
            run: async () => applyDetail(await api("POST", `/api/saas/workspaces/${d.workspace.id}/members/${m.membership_id}/revoke`), "Access revoked."),
          }),
        );
        row.append(h("div", { class: "ws-actions" }, role, revoke));
      } else {
        row.append(h("span", { class: `ws-chip ws-role-${m.role}`, text: ROLE_LABELS[m.role] }));
      }
      list.append(row);
    }
    frag.append(
      h(
        "section",
        { class: "ws-card", "aria-labelledby": "wsTeamTitle" },
        h("h2", { class: "ws-h3", id: "wsTeamTitle", text: `Members (${d.members.filter((m) => m.status === "active").length})` }),
        list,
        h("p", { class: "ws-small ws-muted", text: Object.entries(ROLE_HELP).map(([r, t]) => `${ROLE_LABELS[r]}: ${t}`).join(" ") }),
      ),
    );

    if (d.me.can_manage) {
      const role = h("select", { id: "wsInviteRole" }, ["member", "reviewer", "viewer"].map((r) => h("option", { value: r, text: ROLE_LABELS[r] })));
      const email = d.me.can_email_invites ? h("input", { type: "email", maxlength: 254, autocomplete: "off" }) : null;
      const create = button("Create invite", { variant: "primary", small: true });
      create.addEventListener("click", () =>
        withBusy(create, async () => {
          try {
            const invitee = email?.value.trim();
            const invite = await api("POST", `/api/saas/workspaces/${d.workspace.id}/invites`, { role: role.value, invitee_email: invitee });
            if (state.currentId !== d.workspace.id) return;
            state.lastInvite = invite;
            const notice = !invitee ? "Invite created." : state.lastInvite.email_queued ? "Invite email queued." : "Email unavailable. Share the link privately.";
            applyDetail(await api("GET", `/api/saas/workspaces/${d.workspace.id}`), `${notice} Copy it now — it’s shown only once.`);
          } catch (err) {
            announce(err.message);
          }
        }),
      );
      const inviteBox = h("div", { class: "ws-stack-sm" });
      if (state.lastInvite) {
        const link = `${window.location.origin}/?invite=${encodeURIComponent(state.lastInvite.code)}#workspace`;
        const linkEl = h("input", { type: "text", readonly: true, value: link, class: "ws-mono", "aria-label": "One-time invite link", id: "wsInviteLink" });
        const copy = button("Copy link", { small: true });
        copy.addEventListener("click", async () => {
          try {
            await navigator.clipboard.writeText(link);
            announce("Invite link copied.");
          } catch {
            linkEl.select();
            announce("Select and copy the invite link.");
          }
        });
        inviteBox.append(
          h(
            "div",
            { class: "ws-alert ws-alert-info" },
            h("p", { text: `One-time ${ROLE_LABELS[state.lastInvite.role]} invite, expires ${fmtTime(state.lastInvite.expires_at)}. Share privately — whoever signs in with it joins this workspace.` }),
            h("div", { class: "ws-row" }, linkEl, copy),
          ),
        );
      }
      const invites = d.invites.length
        ? h(
            "ul",
            { class: "ws-members" },
            d.invites.map((inv) => {
              const li = h("li", { class: "ws-member" }, h("span", { text: `${ROLE_LABELS[inv.role]} invite · ${inv.status} · expires ${fmtTime(inv.expires_at)}` }));
              if (inv.status === "active") {
                const rv = button("Revoke", { small: true });
                rv.addEventListener("click", () =>
                  withBusy(rv, async () => {
                    try {
                      applyDetail(await api("POST", `/api/saas/workspaces/${d.workspace.id}/invites/${inv.id}/revoke`), "Invite revoked.");
                    } catch (err) {
                      announce(err.message);
                    }
                  }),
                );
                li.append(rv);
              }
              return li;
            }),
          )
        : h("p", { class: "ws-muted ws-small", text: "No invites yet." });
      frag.append(
        h(
          "section",
          { class: "ws-card", "aria-labelledby": "wsInviteTitle" },
          h("h2", { class: "ws-h3", id: "wsInviteTitle", text: "Invite people" }),
          h("p", { class: "ws-muted ws-small", text: "Invites are one-time codes. The person who redeems one is identified by their verified sign-in, not by email." }),
          email && field("Invitee email (optional)", email, "Anyone who receives the link can use it once. Check the address before sending."),
          h("div", { class: "ws-actions ws-align-end" }, field("Role", role), create),
          inviteBox,
          invites,
        ),
      );
    }
    const leave = button("Leave workspace", { small: true, variant: "danger" });
    leave.addEventListener("click", () =>
      confirmAction({
        title: `Leave “${d.workspace.name}”?`,
        body: "You lose access immediately and your pending proposals are withdrawn. An owner can invite you again.",
        confirmLabel: "Leave workspace",
        danger: true,
        run: async () => {
          await api("POST", `/api/saas/workspaces/${d.workspace.id}/leave`);
          selectWorkspace(null);
          await refreshWorkspaces();
          render();
          announce("You left the workspace.");
        },
      }),
    );
    frag.append(h("div", { class: "ws-actions" }, leave));
    return frag;
  }

  // ---------------------------------------------------------------- audit
  function describeDetails(details) {
    const parts = [];
    for (const [k, v] of Object.entries(details || {})) {
      if (k.endsWith("_id") || k === "policy_fingerprint" || v === null || v === undefined || (Array.isArray(v) && !v.length)) continue;
      parts.push(`${k.replace(/_/g, " ")}: ${Array.isArray(v) ? v.join(", ") : v}`);
    }
    return parts.join(" · ");
  }

  function renderActivity(d) {
    const v = d.audit.verified;
    const status = h(
      "div",
      { class: `ws-alert ${v.ok ? "ws-alert-ok" : "ws-alert-error"}`, role: v.ok ? null : "alert" },
      v.ok ? `Hash chain verified · ${v.events} events · head ${v.head.slice(0, 16)}…` : `Hash chain broken at event ${v.broken_at}. Treat this workspace history as untrusted.`,
    );
    const verify = button("Re-verify chain", { small: true });
    verify.addEventListener("click", () =>
      withBusy(verify, async () => {
        try {
          d.audit.verified = await api("GET", `/api/saas/workspaces/${d.workspace.id}/audit/verify`);
          render();
          announce(d.audit.verified.ok ? "Audit chain verified." : "Audit chain verification failed.");
        } catch (err) {
          announce(err.message);
        }
      }),
    );
    const list = h(
      "ol",
      { class: "ws-audit" },
      d.audit.events.map((e) => {
        const summary = describeDetails(e.details);
        return h(
          "li",
          null,
          h("div", { class: "ws-row ws-space" }, h("strong", { text: ACTION_LABELS[e.action] || e.action }), h("span", { class: "ws-small ws-muted", text: fmtTime(e.created_at) })),
          h("p", { class: "ws-small", text: `${e.actor_name}${summary ? ` — ${summary}` : ""}` }),
          h("p", { class: "ws-small ws-muted ws-mono", text: `#${e.seq} · ${e.hash.slice(0, 16)}…` }),
        );
      }),
    );
    return h(
      "section",
      { class: "ws-card", "aria-labelledby": "wsAuditTitle" },
      h("div", { class: "ws-row ws-space" }, h("h2", { class: "ws-h3", id: "wsAuditTitle", text: "Audit trail" }), verify),
      status,
      d.audit.events.length ? list : emptyState("No events yet"),
      h("p", { class: "ws-muted ws-small", text: d.me.full_audit_export
        ? "Showing the latest 100 events. Account export includes the full SHA-256 chain."
        : "Showing the latest 100 events. Team Pro includes a verifiable SHA-256 chain in account exports." }),
    );
  }

  // ---------------------------------------------------------------- settings
  function renderSettings(d) {
    const name = h("input", { type: "text", required: true, maxlength: "80", value: d.workspace.name, id: "wsSetName" });
    const blocked = h("input", { type: "text", value: d.workspace.blocked_symbols.join(", "), placeholder: "GME, AMC", id: "wsSetBlocked" });
    const cap = h("input", { type: "number", min: "0.01", step: "0.01", value: d.workspace.max_order_notional || "", placeholder: "Optional", id: "wsSetCap" });
    const save = button("Save settings", { type: "submit", variant: "primary" });
    const result = h("div", { "aria-live": "polite" });
    const form = h(
      "form",
      {
        class: "ws-form",
        onsubmit: async (ev) => {
          ev.preventDefault();
          result.replaceChildren();
          await withBusy(save, async () => {
            try {
              applyDetail(
                await api("POST", `/api/saas/workspaces/${d.workspace.id}/settings`, { name: name.value, blocked_symbols: splitSymbols(blocked.value), max_order_notional: cap.value || null }),
                "Workspace settings saved.",
              );
            } catch (err) {
              result.replaceChildren(errorBox(err.message));
            }
          });
        },
      },
      h(
        "div",
        { class: "ws-grid-3" },
        field("Workspace name", name),
        field("Restricted symbols", blocked, "Blocked for every agent in this workspace."),
        field(`Per-order cap (${d.workspace.currency})`, cap),
      ),
      result,
      h("div", { class: "ws-actions" }, save),
    );
    const confirmInput = h("input", { type: "text", autocomplete: "off", placeholder: d.workspace.name, id: "wsDeleteConfirm" });
    const del = button("Delete workspace", { variant: "danger" });
    const delMsg = h("div", { "aria-live": "polite" });
    del.addEventListener("click", () =>
      withBusy(del, async () => {
        if (confirmInput.value !== d.workspace.name) {
          delMsg.replaceChildren(errorBox("Type the exact workspace name to confirm."));
          confirmInput.focus();
          return;
        }
        try {
          await api("POST", `/api/saas/workspaces/${d.workspace.id}/delete`, { confirm_name: confirmInput.value });
          selectWorkspace(null);
          await refreshWorkspaces();
          render();
          announce("Workspace deleted. A minimal receipt with the final audit hash was kept.");
        } catch (err) {
          delMsg.replaceChildren(errorBox(err.message));
        }
      }),
    );
    return h(
      "div",
      { class: "ws-stack" },
      h("section", { class: "ws-card", "aria-labelledby": "wsSetTitle" }, h("h2", { class: "ws-h3", id: "wsSetTitle", text: "Workspace policy" }), form),
      h(
        "section",
        { class: "ws-card ws-danger", "aria-labelledby": "wsDangerTitle" },
        h("h2", { class: "ws-h3", id: "wsDangerTitle", text: "Delete workspace" }),
        h("p", { class: "ws-small", text: "Permanently removes members, agent profiles, proposals, notifications and the audit trail for everyone. Only a minimal receipt (event count and final audit hash) is retained. Export first if you need records." }),
        field(`Type “${d.workspace.name}” to confirm`, confirmInput),
        delMsg,
        h("div", { class: "ws-actions" }, del),
      ),
    );
  }

  // ---------------------------------------------------------------- dialogs
  function confirmAction({ title, body, confirmLabel, danger, run }) {
    const dlg = $("wsConfirmDialog");
    const ok = button(confirmLabel, { variant: danger ? "danger" : "primary" });
    const cancel = button("Cancel", { onclick: () => dlg.close() });
    const err = h("div", { "aria-live": "polite" });
    ok.addEventListener("click", () =>
      withBusy(ok, async () => {
        try {
          await run();
          if (dlg.open) dlg.close();
        } catch (e) {
          err.replaceChildren(errorBox(e.message));
        }
      }),
    );
    dlg.replaceChildren(
      h("div", { class: "dlg-hdr" }, h("span", { id: "wsConfirmTitle", text: title })),
      h("div", { class: "dlg-body" }, h("p", { text: body }), err),
      h("div", { class: "dlg-ftr" }, cancel, ok),
    );
    dlg.showModal();
    cancel.focus();
  }

  async function openNotifications() {
    const dlg = $("wsNotifDialog");
    await refreshNotifications();
    if (state.status !== "signed_in") return;
    const items = state.notifications.items;
    const kindText = { review_requested: "Review requested", proposal_approved: "Your proposal was approved", proposal_rejected: "Your proposal was rejected" };
    const markAll = button("Mark all read", { small: true, disabled: !state.notifications.unread });
    markAll.addEventListener("click", () =>
      withBusy(markAll, async () => {
        try {
          state.notifications = await api("POST", "/api/saas/notifications/read", {});
          updateTopbar();
          dlg.close();
          announce("Notifications marked as read.");
        } catch (err) {
          announce(err.message);
        }
      }),
    );
    dlg.replaceChildren(
      h("div", { class: "dlg-hdr" }, h("span", { id: "wsNotifTitle", text: "Review notifications" }), button("Close", { small: true, onclick: () => dlg.close() })),
      h(
        "div",
        { class: "dlg-body" },
        items.length
          ? h(
              "ul",
              { class: "ws-notifs" },
              items.map((n) =>
                h(
                  "li",
                  { class: n.read ? "read" : "unread" },
                  h(
                    "button",
                    {
                      type: "button",
                      class: "ws-notif",
                      onclick: async () => {
                        dlg.close();
                        if (!n.read) {
                          try {
                            state.notifications = await api("POST", "/api/saas/notifications/read", { ids: [n.id] });
                            updateTopbar();
                          } catch {
                            /* ignore */
                          }
                        }
                        if (window.TradeGateApp) window.TradeGateApp.setAppMode("workspace");
                        state.tab = "proposals";
                        await openWorkspace(n.workspace_id);
                      },
                    },
                    h("strong", { text: kindText[n.kind] || n.kind }),
                    h("span", { text: ` · ${n.workspace_name}${n.summary ? ` · ${n.summary}` : ""}` }),
                    h("span", { class: "ws-small ws-muted", text: ` · ${fmtTime(n.created_at)}${n.read ? "" : " · new"}` }),
                  ),
                ),
              ),
            )
          : emptyState("No notifications", "You’ll be notified here when a teammate needs your review or a decision is made on your proposal."),
      ),
      h("div", { class: "dlg-ftr" }, markAll),
    );
    dlg.showModal();
  }

  function openAccount() {
    const dlg = $("wsAccountDialog");
    const a = state.account;
    if (!a) return;
    const name = h("input", { type: "text", maxlength: "60", value: a.display_name || "", placeholder: a.fallback_name, id: "wsAcctName" });
    const metrics = h("input", { type: "checkbox", id: "wsAcctMetrics", checked: a.preferences.metrics_opt_in });
    const email = h("input", { type: "email", maxlength: 254, autocomplete: "email", value: a.preferences.notification_email || "" });
    const alerts = h("input", { type: "checkbox", id: "wsAlerts", checked: a.preferences.email_alerts_enabled });
    const billing = h("div", { class: "ws-actions" });
    window.TradeGateBilling.render(billing, a);
    const limits = a.billing.limits;
    const test = button("Send test email", { small: true });
    const delivery = h("div", { role: "status" });
    test.addEventListener("click", () => withBusy(test, async () => {
      if (!email.value.trim() || email.value.trim() !== state.account.preferences.notification_email) {
        delivery.textContent = "Save your notification email first.";
        return;
      }
      try {
        await api("POST", "/api/saas/email/test");
        delivery.textContent = "Test accepted for delivery. Check your inbox.";
      } catch (err) {
        delivery.textContent = err.message;
      }
    }));
    const defaultWs = h(
      "select",
      { id: "wsAcctDefault" },
      h("option", { value: "", text: "First workspace" }),
      state.workspaces.map((w) => h("option", { value: w.id, selected: w.id === a.preferences.default_workspace_id, text: w.name })),
    );
    const save = button("Save preferences", { variant: "primary", small: true });
    const msg = h("div", { "aria-live": "polite" });
    save.addEventListener("click", () =>
      withBusy(save, async () => {
        try {
          await api("POST", "/api/saas/preferences", {
            display_name: name.value, metrics_opt_in: metrics.checked, default_workspace_id: defaultWs.value || null,
            notification_email: email.value.trim() || null, email_alerts_enabled: alerts.checked,
          });
          await refreshAccount();
          await refreshDetail();
          render();
          msg.replaceChildren(h("p", { class: "ws-alert ws-alert-ok", text: "Saved. Preferences sync to your other signed-in devices." }));
        } catch (err) {
          msg.replaceChildren(errorBox(err.message));
        }
      }),
    );
    const fbCat = h("select", { id: "wsFbCat" }, ["idea", "problem", "praise", "other"].map((c) => h("option", { value: c, text: c[0].toUpperCase() + c.slice(1) })));
    const fbText = h("textarea", { rows: "3", maxlength: "2000", id: "wsFbText", placeholder: "What would make TradeGate better for your team? Please don’t include account numbers, holdings or personal details." });
    const fbSend = button("Send feedback", { small: true });
    const fbMsg = h("div", { "aria-live": "polite" });
    fbSend.addEventListener("click", () =>
      withBusy(fbSend, async () => {
        try {
          await api("POST", "/api/saas/feedback", { category: fbCat.value, message: fbText.value });
          fbText.value = "";
          fbMsg.replaceChildren(h("p", { class: "ws-alert ws-alert-ok", text: "Thanks — feedback received." }));
        } catch (err) {
          fbMsg.replaceChildren(errorBox(err.message));
        }
      }),
    );
    const delInput = h("input", { type: "text", autocomplete: "off", placeholder: "DELETE", id: "wsAcctDelete" });
    const delBtn = button("Delete my account", { small: true, variant: "danger" });
    const delInfo = h("div", { "aria-live": "polite" });
    delBtn.addEventListener("click", () =>
      withBusy(delBtn, async () => {
        try {
          const preview = await api("GET", "/api/saas/account/deletion-preview");
          if (!preview.can_delete) {
            delInfo.replaceChildren(errorBox(`Promote another owner or delete these shared workspaces first: ${preview.workspaces_blocking.join(", ")}.`));
            return;
          }
          if (delInput.value !== "DELETE") {
            const lines = [];
            if (preview.workspaces_deleted.length) lines.push(`Deleted with your account: ${preview.workspaces_deleted.join(", ")}.`);
            if (preview.workspaces_left.length) lines.push(`You will leave: ${preview.workspaces_left.join(", ")} (history there shows “Deleted account”).`);
            lines.push("Type DELETE and press the button again to confirm.");
            delInfo.replaceChildren(h("p", { class: "ws-alert ws-alert-info", text: lines.join(" ") }));
            delInput.focus();
            return;
          }
          await api("POST", "/api/saas/account/delete", { confirm: "DELETE" });
          dlg.close();
          clearPrivateState();
          state.status = "signed_out";
          render();
          announce("Your account and private workspace data were deleted.");
        } catch (err) {
          delInfo.replaceChildren(errorBox(err.message));
        }
      }),
    );
    const out = button("Sign out", {
      small: true,
      onclick: () => {
        dlg.close();
        signOut(false);
      },
    });
    const outAll = button("Sign out everywhere", {
      small: true,
      onclick: () => {
        dlg.close();
        signOut(true);
      },
    });
    dlg.replaceChildren(
      h("div", { class: "dlg-hdr" }, h("span", { id: "wsAccountTitle", text: "Account" }), button("Close", { small: true, onclick: () => dlg.close() })),
      h(
        "div",
        { class: "dlg-body ws-stack" },
        h(
          "section",
          { class: "ws-stack-sm" },
          h("h3", { class: "ws-h3", text: "Profile & preferences" }),
          field("Display name", name, "Visible to members of your workspaces."),
          field("Open by default", defaultWs),
          field("Notification email", email, "Private to you. Save before sending a test. Clear the address and turn off alerts to remove it."),
          h("div", { class: "ws-check" }, alerts, h("label", { for: "wsAlerts", text: "Email me when another member needs a paper review in an eligible workspace." })),
          a.email_enabled ? h("div", { class: "ws-actions" }, test, delivery) : h("p", { class: "ws-muted", text: "Email delivery is disabled on this server." }),
          h("div", { class: "ws-check" }, metrics, h("label", { for: "wsAcctMetrics", text: "Share usage signals: your active days (linked to an internal account ID, not your name or email) and per-day action totals not linked to you. Turning this off deletes your active-day records; unlinked totals remain." })),
          h("div", { class: "ws-actions" }, save),
          msg,
        ),
        h("section", { class: "ws-stack-sm" },
          h("h3", { class: "ws-h3", text: "Plan & billing" }), billing,
          h("p", { class: "ws-small", text: `Ownership limits: ${limits.workspaces} workspace(s), ${limits.members} members and ${limits.profiles} profiles per workspace.` }),
          h("a", { class: "ws-btn ws-btn-sm", href: "/pricing", text: "Compare plans" })),
        h("section", { class: "ws-stack-sm" }, h("h3", { class: "ws-h3", text: "Feedback" }), field("Type", fbCat), field("Message", fbText), h("div", { class: "ws-actions" }, fbSend), fbMsg),
        h(
          "section",
          { class: "ws-stack-sm" },
          h("h3", { class: "ws-h3", text: "Your data & sessions" }),
          h("p", { class: "ws-small ws-muted", text: "Download everything stored for your account and the workspaces you belong to as JSON." }),
          h("div", { class: "ws-actions" }, h("a", { class: "ws-btn ws-btn-sm", href: "/api/saas/export", download: "tradegate-workspace-export.json", text: "Export data" }), out, outAll),
        ),
        h(
          "section",
          { class: "ws-stack-sm ws-danger" },
          h("h3", { class: "ws-h3", text: "Delete account" }),
          a.billing.can_manage && h("p", { class: "ws-alert ws-alert-info", text: "Cancel renewal before deleting. Removing your account does not cancel external billing." }),
          h("p", { class: "ws-small", text: "Removes your account, sessions, preferences, notifications, feedback and usage signals. Workspaces only you belong to are deleted; you leave shared ones." }),
          field("Type DELETE to confirm", delInput),
          h("div", { class: "ws-actions" }, delBtn),
          delInfo,
        ),
      ),
    );
    dlg.showModal();
  }

  // ---------------------------------------------------------------- boot
  function captureInvite() {
    const params = new URLSearchParams(window.location.search);
    const code = params.get("invite");
    if (!code) return;
    try {
      if (/^[A-Za-z0-9_-]{16,64}$/.test(code)) window.sessionStorage.setItem(INVITE_KEY, code);
      else forgetInvite();
    } catch {
      /* ignore */
    }
    params.delete("invite");
    const qs = params.toString();
    window.history.replaceState(null, "", `${window.location.pathname}${qs ? `?${qs}` : ""}#workspace`);
    if (window.TradeGateApp) window.TradeGateApp.setAppMode("workspace");
  }

  function init() {
    if (!$("workspaceView")) return;
    // Stay silent until the workspace is opened: the anonymous preflight makes no account/network calls.
    let started = false;
    const start = () => {
      if (started) return;
      started = true;
      loadAccount();
    };
    document.addEventListener("tradegate:mode", (ev) => {
      if (ev.detail && ev.detail.mode === "workspace") start();
    });
    captureInvite();
    const acctBtn = $("wsAccountBtn");
    const notifBtn = $("wsNotifBtn");
    if (acctBtn) acctBtn.addEventListener("click", openAccount);
    if (notifBtn) notifBtn.addEventListener("click", openNotifications);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) refreshNotifications();
    });
    if (!$("workspaceView").hidden || window.location.hash === "#workspace") start();
  }

  init();
})();
