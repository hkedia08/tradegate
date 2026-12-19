"""Public TradeGate pages. Independent of sign-in and the optional SaaS dependencies."""

from __future__ import annotations

import os
import re
from html import escape

PAGES = {"/pricing": "Pricing", "/privacy": "Privacy", "/terms": "Terms"}
_SUPPORT = "harshkedia600@gmail.com"


def _pricing(enabled: bool) -> str:
    action = (
        '<div id="pricingActions" aria-live="polite"><a class="primary" href="/auth/login">'
        "Sign in to upgrade or manage billing</a></div>"
        if enabled
        else '<p class="notice">Team Pro billing coming soon — Free tier is active</p>'
    )
    return f"""
    <header><p class="kicker">Plans &amp; pricing</p>
      <h1>One desk or a whole team.</h1>
      <p>Check orders in your browser for free. Add a private workspace for paper reviews.
      Neither plan sends orders to a broker.</p></header>
    <div class="plans">
      <section><h2>Free</h2><p class="price">₹0 / US$0</p><p>For a small review group</p>
        <ul><li>1 workspace</li><li>Up to 3 members, including owners</li><li>2 agent profiles</li>
        <li>In-app approvals and review alerts</li><li>Browser-only order preflight</li></ul>
        <a class="secondary" href="/#workspace">Open Team Workspace</a></section>
      <section class="featured"><h2>Team Pro</h2><p class="price">₹999 / US$12 <small>per month</small></p>
        <p>Per subscribing owner, not per seat</p>
        <ul><li>Up to 20 workspaces</li><li>50 members per workspace</li><li>25 agent profiles per workspace</li>
        <li>In-app approvals, email invites &amp; reviewer alerts</li><li>Full SHA-256 audit export</li></ul>
        {action}</section>
    </div>
    <section><h2>Frequently asked questions</h2>
      <details open><summary>What will I pay?</summary><p>Monthly list prices are in INR and USD.
      The available currency, taxes and final recurring amount appear at checkout before you pay.</p></details>
      <details><summary>How do cancellations and refunds work?</summary>
      <p>Cancel renewal in Account. You keep access through your paid period. Contact support within 14 days
      of a charge to request a refund.</p></details>
      <details><summary>Do I need an account?</summary><p>No sign-in is needed for Order Preflight or Paper Sandbox.
      Private workspaces require sign-in. Self-hosted installations may disable billing or email and use different
      limits.</p></details>
      <details><summary>What happens when my plan ends?</summary><p>We keep existing workspace records.
      Free limits apply to new workspaces, members and profiles. You can still export your account data.</p></details>
    </section>"""


_PRIVACY = """
<header><p class="kicker">Privacy policy</p><h1>Your data in TradeGate</h1>
<p>Order checks stay on your device. Saving a team proposal is a separate, explicit action.</p></header>
<section><h2>In your browser</h2>
<p>Holdings CSVs, cash, order inputs and preflight results stay in your browser. If you explicitly
choose server AI, only your goal and currency go to the configured model provider. Its privacy terms apply.
The Paper Sandbox uses a separate simulation session.</p></section>
<section><h2>Private workspaces</h2>
<p>We use OpenID Connect (OIDC) to sign you in, storing the verified issuer and subject, not your password.
A host-only cookie identifies your revocable session. Hosted TradeGate uses a dedicated PostgreSQL database for
preferences, memberships, notifications, feedback and paper-only governance records. Workspace members can
see your chosen display name, proposals, reviews and audit history. Do not enter broker credentials.</p></section>
<section><h2>Optional services</h2>
<p>Usage counting is opt-in. Active days are linked to your internal account ID. Turning it off removes
those days; daily action totals have no account link. Counts exclude financial inputs.</p>
<p>Owners can request email delivery of a private invite link. Review emails are opt-in; the configured
mail provider receives the destination and message, not proposal details. Change your address or disable alerts in
Account. Delivery does not verify identity.</p>
<p>Checkout is handled by the billing provider. We retain subscription references, status, period dates
and event identifiers, not card details. Providers have their own retention obligations.</p></section>
<section><h2>Export and deletion</h2>
<p>Use Account to export JSON or confirm deletion. Deletion removes your account, address, preferences,
sessions, feedback, activity days and local subscription records. Transfer ownership or delete shared workspaces
first if you are the only owner. Shared governance history remains, attributed to a deleted account.
Deleting a workspace removes its records and retains a minimal audit receipt. Unlinked billing event IDs remain
to prevent replay. Cancel any recurring subscription before deleting your account.</p></section>"""

_TERMS = """
<header><p class="kicker">Terms of service</p><h1>Rules for using TradeGate</h1>
<p>TradeGate provides software for risk checks and team review, not brokerage or advisory services.</p></header>
<section><h2>Paper only</h2><p>Workspace proposals, approvals, budgets and audit events are strictly
paper-only governance records. The hosted service never places or routes broker orders. A successful check
does not guarantee a safe trade, compliance or returns. Nothing here is financial advice.</p></section>
<section><h2>Your responsibilities</h2><p>Keep sign-in and one-time links private. Only submit data you
are authorized to share. Invite people with their permission. Do not use the service for spam, unauthorized
access or live execution. Owners manage access to workspace records.</p></section>
<section><h2>Billing, cancellation and refunds</h2>
<p>Team Pro renews monthly at the amount and currency shown at checkout, including applicable taxes.
Cancel renewal from Account before the next billing date. Access continues through the current paid period,
then Free limits apply. Cancel before deleting your account; removing local records does not cancel a provider
subscription.</p>
<p>Our 14-day refund policy lets you request a refund within 14 days of a charge by contacting support
with your payment reference. Never send card details. Refunds return to the original payment method.
These terms do not limit statutory consumer rights.</p></section>"""


def render_page(path: str, billing_enabled: bool) -> bytes:
    email = os.getenv("SAAS_SUPPORT_EMAIL", "").strip()
    if not re.fullmatch(r"[a-zA-Z0-9._+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", email):
        email = _SUPPORT
    content = _pricing(billing_enabled) if path == "/pricing" else _PRIVACY if path == "/privacy" else _TERMS
    nav = "".join(
        f'<a href="{url}"' + (' aria-current="page"' if path == url else "") + f">{label}</a>"
        for url, label in PAGES.items()
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{PAGES[path]} | TradeGate</title><link rel="stylesheet" href="/assets/public.css">
<script src="/assets/billing.js" defer></script></head>
<body><div class="page"><nav aria-label="Main"><a class="brand" href="/">TradeGate</a>{nav}
<button type="button" id="theme" aria-label="Toggle color theme">Theme</button></nav>
<main>{content}</main><footer>Support: <a href="mailto:{escape(email)}">{escape(email)}</a>
<a href="/">Back to TradeGate</a></footer></div></body></html>""".encode()
