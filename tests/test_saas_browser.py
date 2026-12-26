"""Browser end-to-end test of the Team Workspace UI against a local fake OIDC provider and a disposable SQLite DB.

Skipped automatically when Playwright or its Chromium build is unavailable.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("authlib")
sync_api = pytest.importorskip("playwright.sync_api")

from fake_oidc import FakeOIDCProvider  # noqa: E402
from tradegate.saas import db  # noqa: E402
from tradegate.saas.billing import BillingConfig  # noqa: E402
from tradegate.saas.config import SaasConfig  # noqa: E402
from tradegate.saas.http import SaasRouter, SaasService  # noqa: E402
from tradegate.saas.oidc import http_lib  # noqa: E402
from tradegate.ui import create_ui_server  # noqa: E402

expect = sync_api.expect


@pytest.fixture()
def live(tmp_path: Path) -> Iterator[dict[str, Any]]:
    provider = FakeOIDCProvider().start()
    server = create_ui_server(host="127.0.0.1", port=0, state_dir=tmp_path / "sandbox", saas_router=SaasRouter(None))
    # Chromium treats http://*.localhost as a loopback secure context, so Secure/__Host- cookies work without TLS.
    base = f"http://tradegate.localhost:{server.server_address[1]}"
    provider.register_client("tradegate-ui", "ui-secret-value", f"{base}/auth/callback")
    service = SaasService.create(
        SaasConfig(
            issuer=provider.issuer,
            client_id="tradegate-ui",
            client_secret="ui-secret-value",
            public_origin=base,
            database_url=f"sqlite:///{(tmp_path / 'ui.sqlite3').as_posix()}",
        ),
        env={},
    )
    server.saas = SaasRouter(service)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_api.sync_playwright() as pw:
            try:
                browser = pw.chromium.launch()
            except Exception as exc:  # pragma: no cover - environment dependent
                pytest.skip(f"Chromium unavailable: {type(exc).__name__}")
            try:
                yield {"base": base, "provider": provider, "browser": browser, "service": service}
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        server.close_resources()
        thread.join(timeout=5)
        provider.stop()


def _sign_in(page: Any, provider: FakeOIDCProvider, subject: str) -> None:
    provider.next_subject = subject
    page.locator("#wsSignInLink").click()
    page.wait_for_url("**/#workspace")
    expect(page.locator("#wsAccountBtn")).to_be_visible()


def _onboard(page: Any, name: str) -> None:
    page.get_by_label("Display name").fill(name)
    page.get_by_role("button", name="Save and continue").click()
    expect(page.get_by_role("heading", name="Welcome — set up in under a minute")).to_have_count(0)


@pytest.mark.parametrize("width", [390, 1366])
def test_public_pages_and_account_preferences(live: dict[str, Any], width: int) -> None:
    ctx = live["browser"].new_context(viewport={"width": width, "height": 900}, color_scheme="light")
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(live["base"])
    for path in ("pricing", "terms", "privacy"):
        page.locator(f'footer a[href="/{path}"]').click()
        expect(page.get_by_role("heading", level=1)).to_be_visible()
        if path == "pricing":
            expect(page.get_by_text("Team Pro billing coming soon", exact=False)).to_be_visible()
            expect(page.get_by_role("button", name="Upgrade", exact=False)).to_have_count(0)
        for mode in ("light", "dark"):
            expect(page.locator("html")).to_have_attribute("data-theme", mode)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.locator("#theme").click()
        page.get_by_text("Back to TradeGate").click()
    page.locator("#modeWorkspaceBtn").click()
    _sign_in(page, live["provider"], "prefs")
    _onboard(page, "Taylor")
    page.locator("#wsAccountBtn").click()
    expect(page.get_by_role("heading", name="Plan & billing")).to_be_visible()
    page.get_by_label("Notification email", exact=True).fill("owner@example.com")
    page.get_by_label("Email me when", exact=False).check()
    page.get_by_role("button", name="Save preferences").click()
    expect(page.get_by_text("Saved. Preferences sync", exact=False)).to_be_visible()
    page.reload()
    page.locator("#wsAccountBtn").click()
    expect(page.get_by_label("Notification email", exact=True)).to_have_value("owner@example.com")
    expect(page.locator("#wsAlerts")).to_be_checked()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert not errors
    ctx.close()


def test_pricing_and_account_use_authenticated_billing_actions(live: dict[str, Any]) -> None:
    store = live["service"].store
    store.billing.config = BillingConfig(True, "stripe", "sk_test", "whsec_fixture", "price_test")
    calls = []

    def provider(request: Any) -> Any:
        calls.append(request.url.path)
        return http_lib.Response(200, json={"url": f"https://pay.example{request.url.path}"})

    store.billing.transport = http_lib.MockTransport(provider)
    ctx = live["browser"].new_context(viewport={"width": 390, "height": 900})
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.route(
        "https://pay.example/**", lambda route: route.fulfill(body="Provider fixture", content_type="text/plain")
    )
    page.goto(live["base"] + "/pricing")
    expect(page.get_by_role("link", name="Sign in to upgrade or manage billing")).to_be_visible()
    page.goto(live["base"] + "/#workspace")
    _sign_in(page, live["provider"], "subscriber")
    _onboard(page, "Subscriber")
    page.goto(live["base"] + "/pricing")
    page.get_by_role("button", name="Upgrade to Team Pro").click()
    page.wait_for_url("https://pay.example/v1/checkout/sessions")
    with store.engine.begin() as conn:
        conn.execute(
            db.subscriptions.update().values(
                status="active",
                customer_id="cus_fixture",
                subscription_id="sub_fixture",
                current_period_end=store.now() + 86400,
            )
        )
    page.goto(live["base"] + "/#workspace")
    page.locator("#wsAccountBtn").click()
    expect(page.get_by_text("Team Pro · stripe · active", exact=False)).to_be_visible()
    expect(page.get_by_role("button", name="Cancel at period end")).to_be_visible()
    page.get_by_role("button", name="Manage billing").click()
    page.wait_for_url("https://pay.example/v1/billing_portal/sessions")
    assert calls == ["/v1/checkout/sessions", "/v1/billing_portal/sessions"]
    assert not errors
    ctx.close()


@pytest.fixture()
def review_pair(live: dict[str, Any]) -> Iterator[tuple[Any, Any]]:
    base, provider, browser = live["base"], live["provider"], live["browser"]
    errors: list[str] = []

    alice_ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    alice = alice_ctx.new_page()
    alice.on("pageerror", lambda exc: errors.append(str(exc)))
    api_calls: list[str] = []
    alice.on("request", lambda req: api_calls.append(req.url) if "/api/" in req.url else None)
    alice.goto(f"{base}/")
    alice.wait_for_load_state("networkidle")
    assert api_calls == []  # the anonymous preflight stays silent until the workspace is opened
    alice.locator("#modeWorkspaceBtn").click()
    expect(alice.locator("#workspaceView")).to_be_visible()
    expect(alice.get_by_role("heading", name="Govern your AI trading agents as a team")).to_be_visible()
    _sign_in(alice, provider, "alice")
    _onboard(alice, "Alice Owner")
    expect(alice.get_by_text("Create your first workspace")).to_be_visible()

    alice.locator("#wsNewWsName").fill("Momentum Desk")
    alice.get_by_role("button", name="Create workspace").click()
    expect(alice.locator("#ws-tab-agents")).to_have_attribute("aria-selected", "true")
    alice.locator("#wsProfName").fill("allocator")
    alice.locator("#wsProfBudget").fill("100")
    alice.locator("#wsProfBlocked").fill("GME")
    alice.get_by_role("button", name="Create agent profile").click()
    expect(alice.get_by_text("Nobody yet")).to_be_visible()

    alice.locator("#ws-tab-team").click()
    alice.locator("#wsInviteRole").select_option("member")
    alice.get_by_role("button", name="Create invite").click()
    invite_link = alice.locator("#wsInviteLink").input_value()
    assert invite_link.startswith(f"{base}/?invite=")

    # Bob uses a separate device/browser profile and joins through the one-time link.
    bob_ctx = browser.new_context(
        viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True, locale="en-US"
    )
    bob = bob_ctx.new_page()
    bob.on("pageerror", lambda exc: errors.append(str(exc)))
    bob.goto(invite_link)
    expect(bob.get_by_text("You have a workspace invite waiting. Sign in to join.")).to_be_visible()
    _sign_in(bob, provider, "bob")
    _onboard(bob, "Bob Analyst")
    bob.get_by_role("button", name="Join workspace").click()
    expect(bob.get_by_role("button", name="Momentum Desk")).to_be_visible()
    expect(bob.get_by_text("You aren\u2019t bound to an agent profile yet", exact=False)).to_be_visible()

    # Owner binds Bob's verified identity to the agent profile.
    alice.reload()
    alice.locator("#ws-tab-agents").click()
    alice.get_by_label("Member to bind to allocator").select_option(label="Bob Analyst · Member")
    alice.get_by_role("button", name="Bind identity").click()
    expect(alice.get_by_role("button", name="Unbind Bob Analyst")).to_be_visible()

    yield alice, bob
    alice_ctx.close()
    bob_ctx.close()
    assert errors == []


def test_two_person_paper_review_flow_in_browser(review_pair: tuple[Any, Any]) -> None:
    alice, bob = review_pair
    bob.reload()
    bob.locator("#wsPropQty").fill("3")
    bob.locator("#wsPropPrice").fill("0.0001")
    expect(bob.locator(".ws-notional")).to_contain_text("0.0003")

    # One ten-thousandth over the $100 budget must not look like an exact fit.
    bob.locator("#wsPropSymbol").fill("MSFT")
    bob.locator("#wsPropQty").fill("1")
    bob.locator("#wsPropPrice").fill("100.0001")
    expect(bob.locator(".ws-notional")).to_contain_text("$100.0001")
    bob.locator("#wsPaperAck").check()
    bob.get_by_role("button", name="Submit for review").click()
    blocked = bob.locator(".ws-proposal", has_text="1 MSFT")
    expect(blocked.locator(".ws-chip-blocked")).to_be_visible()
    expect(blocked.locator(".ws-prop-title")).to_contain_text("= $100.0001")

    alice.get_by_role("button", name="Edit", exact=True).click()
    alice.locator("#wsProfBudget").fill("5000")
    alice.get_by_role("button", name="Save changes").click()
    expect(alice.get_by_role("button", name="Create agent profile")).to_be_visible()
    bob.reload()
    bob.locator("#wsPropSymbol").fill("aapl")
    bob.locator("#wsPropQty").fill("10")
    bob.locator("#wsPropPrice").fill("200")
    bob.locator("#wsPropWhy").fill("Rebalance toward target weight.")
    bob.locator("#wsPaperAck").check()
    bob.get_by_role("button", name="Submit for review").click()
    expect(bob.locator(".ws-proposal", has_text="10 AAPL").locator(".ws-chip-pending")).to_be_visible()
    expect(bob.get_by_text("you can\u2019t approve your own proposal", exact=False).first).to_be_visible()

    # Alice gets an in-app notification and approves as a distinct reviewer.
    alice.reload()
    expect(alice.locator("#wsNotifCount")).to_have_text("1")
    alice.locator("#ws-tab-proposals").click()
    alice.get_by_role("button", name="Approve (paper)").first.click()
    expect(alice.locator(".ws-proposal", has_text="10 AAPL").locator(".ws-chip-approved")).to_be_visible()

    # State is durable across reloads for both identities.
    bob.reload()
    expect(bob.locator(".ws-proposal", has_text="10 AAPL").locator(".ws-chip-approved")).to_be_visible()
    alice.locator("#ws-tab-activity").click()
    alice.get_by_role("button", name="Re-verify chain").click()
    expect(alice.get_by_text("Hash chain verified", exact=False).first).to_be_visible()

    # Signing out clears the private view; the anonymous preflight still works.
    bob.locator("#wsAccountBtn").click()
    bob.get_by_role("button", name="Sign out", exact=True).click()
    expect(bob.locator("#wsSignInLink")).to_be_visible()
    expect(bob.get_by_text("Momentum Desk")).to_have_count(0)
    assert bob.evaluate("fetch('/api/account').then(r => r.json())")["authenticated"] is False
    bob.locator("#modePreflightBtn").click()
    expect(bob.locator("#preflightView")).to_be_visible()


@pytest.mark.parametrize("editor", ["proposal", "decision"])
def test_notification_poll_preserves_workspace_edits(review_pair: tuple[Any, Any], editor: str) -> None:
    alice, bob = review_pair
    page = bob if editor == "proposal" else alice
    # Capture the real async poll callback so the test can await the entire refresh, not just the badge.
    page.add_init_script("""
        const interval = window.setInterval.bind(window);
        window.setInterval = (fn, ms, ...args) => {
            if (ms !== 30000) return interval(fn, ms, ...args);
            window.pollWorkspace = fn;
            return 0;
        };
    """)
    bob.reload()
    alice.reload()
    expect(alice.locator("#wsReviewTitle")).to_contain_text("(0)")

    def submit(symbol: str) -> None:
        bob.locator("#wsPropSymbol").fill(symbol)
        bob.locator("#wsPropQty").fill("1")
        bob.locator("#wsPropPrice").fill("10")
        bob.locator("#wsPaperAck").check()
        bob.get_by_role("button", name="Submit for review").click()
        expect(bob.locator(".ws-proposal", has_text=symbol).locator(".ws-chip-pending")).to_be_visible()

    submit("AAPL")
    if editor == "proposal":
        alice.reload()
        bob.locator("#wsPropSymbol").fill("TSLA")
        bob.locator("#wsPropSide").select_option("SELL")
        bob.locator("#wsPropQty").fill("3")
        bob.locator("#wsPropPrice").fill("1.2345")
        bob.locator("#wsPaperAck").check()
        rationale = bob.locator("#wsPropWhy")
        rationale.fill("Draft rationale")
        alice.get_by_role("button", name="Approve (paper)").first.click()
        expect(alice.locator(".ws-chip-approved")).to_be_visible()
        bob.evaluate("window.pollWorkspace()")
        expect(bob.locator("#wsNotifCount")).to_have_text("1")
        expect(rationale).to_have_value("Draft rationale")
        expect(rationale).to_be_focused()
        expect(bob.locator("#wsPropSymbol")).to_have_value("TSLA")
        expect(bob.locator("#wsPropSide")).to_have_value("SELL")
        expect(bob.locator("#wsPropQty")).to_have_value("3")
        expect(bob.locator("#wsPropPrice")).to_have_value("1.2345")
        expect(bob.locator("#wsPaperAck")).to_be_checked()
    else:
        # Idle workspaces can still refresh; a blurred note outside a form is also an edit.
        alice.evaluate("window.pollWorkspace()")
        expect(alice.locator("#wsReviewTitle")).to_contain_text("(1)")
        note = alice.get_by_label("Decision note for BUY 1 AAPL").first
        note.fill("Check the allocation")
        note.blur()
        submit("MSFT")
        alice.evaluate("window.pollWorkspace()")
        expect(alice.locator("#wsNotifCount")).to_have_text("2")
        expect(note).to_have_value("Check the allocation")

    notice = page.locator("#wsRefreshNotice")
    expect(notice).to_be_visible()
    expect(notice).to_contain_text("select this workspace again to refresh")
    page.locator("#wsNotifBtn").click()
    page.locator("#wsNotifDialog .ws-notif").first.click()
    expect(notice).to_have_count(0)
    if editor == "proposal":
        expect(bob.locator(".ws-chip-approved")).to_be_visible()
        expect(bob.locator("#wsPropWhy")).to_have_value("")
        expect(bob.locator("#wsPaperAck")).not_to_be_checked()
    else:
        expect(alice.locator("#wsReviewTitle")).to_contain_text("(2)")
        expect(note).to_have_value("")


def test_invite_link_paste_and_revocation(live: dict[str, Any]) -> None:
    base, provider, browser = live["base"], live["provider"], live["browser"]
    owner, member = browser.new_page(), browser.new_page()
    for user, name in ((owner, "Owner"), (member, "Teammate")):
        user.goto(base + "/#workspace")
        _sign_in(user, provider, name)
        _onboard(user, name)
    owner.locator("#wsNewWsName").fill("Review team")
    owner.get_by_role("button", name="Create workspace").click()
    owner.locator("#ws-tab-team").click()
    create = owner.get_by_role("button", name="Create invite")
    create.click()
    link = owner.locator("#wsInviteLink")
    expect(link).to_be_visible()
    owner.get_by_role("button", name="Revoke", exact=True).click()
    expect(link).to_have_count(0)
    create.click()
    invite = link.input_value()
    assert len(invite) > 64
    member.locator("#wsJoinCode").fill(invite)
    member.get_by_role("button", name="Join", exact=True).click()
    expect(member.get_by_role("heading", name="Review team", exact=True)).to_be_visible()
    owner.close()
    member.close()


_HEADER_PROBLEMS_JS = """() => {
  const box = (el) => el.getBoundingClientRect();
  const hit = (a, b) =>
    a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;
  const brand = [...document.querySelectorAll('.topbar .brand-icon, .topbar .brand-name')]
    .map((el) => [el.className, box(el)]);
  const actions = [...document.querySelectorAll('.topbar-right > *')].filter((el) => !el.hidden && el.offsetParent);
  const problems = [];
  for (const [name, b] of brand) {
    if (b.width < 1) problems.push(`${name} collapsed`);
    if (b.left < 0 || b.right > innerWidth) problems.push(`${name} outside viewport`);
  }
  const wordmark = document.querySelector('.topbar .brand-name');
  if (wordmark.scrollWidth > wordmark.clientWidth + 1) problems.push('wordmark clipped');
  for (const el of actions) {
    const a = box(el);
    if (a.left < 0 || a.right > innerWidth) problems.push(`${el.id} outside viewport`);
    for (const [name, b] of brand) if (hit(a, b)) problems.push(`${el.id} overlaps ${name}`);
  }
  for (const el of document.querySelectorAll('.mode-switcher button')) {
    const m = box(el);
    if (m.left < 0 || m.right > innerWidth || el.scrollWidth > el.clientWidth + 1) problems.push(`${el.id} clipped`);
  }
  const name = document.querySelector('#wsAccountBtn .ws-acct-name');
  if (name && name.offsetParent && name.firstChild) {
    const range = document.createRange();
    range.setStart(name.firstChild, 0);
    range.setEnd(name.firstChild, 1);
    if (range.getBoundingClientRect().left < box(name).left - 0.5) problems.push('account name start clipped');
    if (box(name).right > box(name.parentElement).right + 0.5) problems.push('account name overflows button');
  }
  return {problems, actions: actions.map((el) => el.id), topbarHeight: box(document.querySelector('.topbar')).height};
}"""


@pytest.mark.parametrize(("width", "mobile"), [(320, True), (390, True), (1280, False)])
def test_signed_in_header_never_covers_brand_and_sections_stay_reachable(
    live: dict[str, Any], width: int, mobile: bool
) -> None:
    base, provider, browser = live["base"], live["provider"], live["browser"]
    ctx = browser.new_context(viewport={"width": width, "height": 900}, is_mobile=mobile, has_touch=mobile)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(f"{base}/")
    guest = page.evaluate(_HEADER_PROBLEMS_JS)
    assert guest["problems"] == []
    assert "wsAccountBtn" not in guest["actions"]
    if not mobile:
        assert guest["topbarHeight"] <= 56  # desktop guest header stays a single 54px bar

    page.locator("#modeWorkspaceBtn").click()
    _sign_in(page, provider, f"header-{width}")
    expect(page.locator("#wsAccountBtn")).to_contain_text("Member")  # fallback name before onboarding
    assert page.evaluate(_HEADER_PROBLEMS_JS)["problems"] == []

    long_name = "Maximiliana Featherstonehaugh-Worthington of Accounts"
    _onboard(page, long_name)
    page.locator("#wsNewWsName").fill("Header Desk")
    page.get_by_role("button", name="Create workspace").click()
    expect(page.locator("#wsAccountBtn")).to_have_attribute("title", long_name)
    signed_in = page.evaluate(_HEADER_PROBLEMS_JS)
    assert signed_in["problems"] == []
    assert {"wsNotifBtn", "wsAccountBtn"} <= set(signed_in["actions"])

    for tab in ("proposals", "agents", "team", "activity", "settings"):
        locator = page.locator(f"#ws-tab-{tab}")
        rect = locator.bounding_box()
        assert rect is not None and rect["x"] >= 0 and rect["x"] + rect["width"] <= width, tab
        locator.click()
        expect(locator).to_have_attribute("aria-selected", "true")
    expect(page.get_by_role("heading", name="Workspace policy")).to_be_visible()

    page.locator("#modeSandboxBtn").click()
    expect(page.locator("#ksActionBtn")).to_be_visible()
    assert page.evaluate(_HEADER_PROBLEMS_JS)["problems"] == []
    page.locator("#modeWorkspaceBtn").click()
    expect(page.locator("#workspaceView")).to_be_visible()

    page.locator("#wsNotifBtn").click()
    expect(page.locator("#wsNotifDialog")).to_be_visible()
    page.locator("#wsNotifDialog").get_by_role("button", name="Close").click()
    page.locator("#wsAccountBtn").click()
    expect(page.locator("#wsAccountDialog")).to_be_visible()
    assert errors == []
    ctx.close()
