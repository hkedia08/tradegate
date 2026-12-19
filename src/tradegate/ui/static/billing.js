(() => {
  "use strict";

  function render(container, account) {
    const plan = account.billing;
    const status = document.createElement("p");
    status.setAttribute("role", "status");
    container.replaceChildren(status);
    if (!plan?.enabled) {
      status.textContent = "Team Pro billing coming soon — Free tier is active";
      return;
    }
    const end = plan.current_period_end && new Date(plan.current_period_end * 1000).toLocaleDateString();
    const description = `${plan.plan === "pro" ? "Team Pro" : "Free"} · ${plan.provider} · ${plan.status}`;
    status.textContent = description + (end ? ` · ${plan.cancel_at_period_end ? "Ends" : "Period ends"} ${end}` : "");
    function add(label, action) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "ws-btn ws-btn-sm " + (action === "checkout" ? "ws-btn-primary primary" : "secondary");
      button.textContent = label;
      button.addEventListener("click", async () => {
        if (action === "cancel" && !window.confirm("Cancel renewal at the end of this billing period?")) return;
        const buttons = container.querySelectorAll("button");
        buttons.forEach((b) => { b.disabled = true; });
        try {
          const response = await fetch(`/api/saas/billing/${action}`, {
            method: "POST", credentials: "same-origin", cache: "no-store",
            headers: { "Content-Type": "application/json", "X-CSRF-Token": account.csrf_token },
            body: "{}",
          });
          const data = await response.json();
          if (!response.ok) {
            status.textContent = data.error || "Billing unavailable. Refresh to try again.";
          } else if (action === "cancel" && data.cancel_at_period_end) {
            plan.cancel_at_period_end = true;
            render(container, account);
          } else if (data.url && new URL(data.url).protocol === "https:") {
            window.location.assign(data.url);
          } else {
            status.textContent = "No secure billing link returned. Please contact support.";
          }
        } catch {
          status.textContent = "Could not confirm this change. Check your account before retrying.";
        } finally {
          buttons.forEach((b) => { b.disabled = false; });
        }
      });
      container.append(button);
    }
    if (plan.can_manage) {
      if (plan.provider !== "razorpay") add("Manage billing", "portal");
      if (!plan.cancel_at_period_end) add("Cancel at period end", "cancel");
    } else {
      add("Upgrade to Team Pro", "checkout");
    }
  }
  window.TradeGateBilling = { render };

  const theme = document.getElementById("theme");
  if (theme) {
    const root = document.documentElement;
    let preferred = matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
    try { preferred = localStorage.getItem("tg-theme") || preferred; } catch { /* Storage is optional. */ }
    function apply(value) {
      root.dataset.theme = value;
      theme.textContent = value === "dark" ? "Light" : "Dark";
    }
    apply(preferred);
    theme.addEventListener("click", () => {
      apply(root.dataset.theme === "dark" ? "light" : "dark");
      try { localStorage.setItem("tg-theme", root.dataset.theme); } catch { /* Session-only theme. */ }
    });
  }

  const pricing = document.getElementById("pricingActions");
  if (pricing) {
    fetch("/api/account", { credentials: "same-origin", cache: "no-store" })
      .then((res) => {
        if (!res.ok) throw new Error();
        return res.json();
      })
      .then((account) => { if (account.authenticated) render(pricing, account); })
      .catch(() => { pricing.textContent = "Could not load your plan. Refresh to try again."; });
  }
})();
