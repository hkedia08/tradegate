"""Domain consistency and concurrency tests for team workspaces, run on SQLite and (when configured) Postgres.

Postgres runs only against a disposable database named by ``TRADEGATE_TEST_POSTGRES_URL``; every table is
dropped before and after each test, so never point it at a database holding real data.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("sqlalchemy")

from sqlalchemy import Connection, delete, select, update

from tradegate.saas import db
from tradegate.saas.billing import BillingConfig
from tradegate.saas.errors import ConflictError, NotFoundError, Principal, SaasError
from tradegate.saas.store import SaasStore

PG_URL = (os.environ.get("TRADEGATE_TEST_POSTGRES_URL") or os.environ.get("SAAS_TEST_POSTGRES_URL") or "").strip()


@pytest.fixture(params=["sqlite", "postgres"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[SaasStore]:
    if request.param == "postgres":
        if not PG_URL:
            pytest.skip("set TRADEGATE_TEST_POSTGRES_URL (or SAAS_TEST_POSTGRES_URL) to a disposable Postgres database")
        url = PG_URL
    else:
        url = f"sqlite:///{(tmp_path / 'concurrency.sqlite3').as_posix()}"
    engine = db.create_db_engine(url)
    db.metadata.drop_all(engine)
    db.migrate(engine)
    assert db.migrate(engine) == db.SCHEMA_VERSION  # idempotent
    try:
        yield SaasStore(engine, product="tradegate")
    finally:
        db.metadata.drop_all(engine)
        engine.dispose()


def _user(store: SaasStore, subject: str, issuer: str = "https://idp.test") -> Principal:
    user_id = store.upsert_user(issuer=issuer, subject=subject)
    token, _ = store.create_session(user_id, absolute_seconds=3600)
    principal = store.resolve_session(token, idle_seconds=3600)
    assert principal is not None
    return principal


def _join(store: SaasStore, owner: Principal, joiner: Principal, ws_id: str, role: str) -> str:
    code = store.create_invite(owner, ws_id, {"role": role})["code"]
    return store.accept_invite(joiner, {"code": code})["me"]["membership_id"]


def _proposal(profile_id: str, **over: Any) -> dict[str, Any]:
    body = {
        "profile_id": profile_id,
        "symbol": "AAPL",
        "side": "BUY",
        "quantity": "10",
        "reference_price": "200",
        "rationale": "",
        "idempotency_key": uuid.uuid4().hex,
        "paper_only": True,
    }
    body.update(over)
    return body


def _profile(store: SaasStore, owner: Principal, ws_id: str, name: str, budget: str = "5000") -> str:
    detail = store.save_profile(
        owner, ws_id, {"name": name, "allowed_sides": ["BUY", "SELL"], "budget_notional": budget}
    )
    return next(p["id"] for p in detail["profiles"] if p["name"] == name)


def _team(store: SaasStore) -> dict[str, Any]:
    owner, member, rev1, rev2 = (_user(store, s) for s in ("owner", "member", "rev1", "rev2"))
    ws_id = store.create_workspace(owner, {"name": "Desk", "currency": "USD"})["workspace"]["id"]
    member_mid = _join(store, owner, member, ws_id, "member")
    rev1_mid = _join(store, owner, rev1, ws_id, "reviewer")
    _join(store, owner, rev2, ws_id, "reviewer")
    profile_id = _profile(store, owner, ws_id, "allocator")
    store.set_binding(owner, ws_id, profile_id, {"membership_id": member_mid}, bind=True)
    return {
        "owner": owner,
        "member": member,
        "rev1": rev1,
        "rev2": rev2,
        "ws": ws_id,
        "member_mid": member_mid,
        "rev1_mid": rev1_mid,
        "profile": profile_id,
    }


def _race(*calls: Callable[[], Any]) -> list[Any]:
    """Run calls concurrently behind a barrier; return each result or raised exception."""
    barrier = threading.Barrier(len(calls))
    results: list[Any] = [None] * len(calls)

    def run(i: int, fn: Callable[[], Any]) -> None:
        barrier.wait()
        try:
            results[i] = fn()
        except Exception as exc:  # collected for assertions
            results[i] = exc

    threads = [threading.Thread(target=run, args=(i, fn)) for i, fn in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    return results


def _status(store: SaasStore, t: dict[str, Any], proposal_id: str) -> str:
    detail = store.workspace_detail(t["owner"], t["ws"])
    return next(p["status"] for p in detail["proposals"] if p["id"] == proposal_id)


def test_review_queue_and_unread_counts_outlive_the_recent_page(store: SaasStore) -> None:
    team = _team(store)
    owner, ws_id = team["owner"], team["ws"]
    pid = store.submit_proposal(team["member"], ws_id, _proposal(team["profile"]))["proposal_id"]
    with store.engine.begin() as conn:
        original = conn.execute(select(db.proposals).where(db.proposals.c.id == pid)).mappings().one()
        conn.execute(
            db.proposals.insert(),
            [
                dict(original)
                | {
                    "id": uuid.uuid4().hex,
                    "idempotency_key": uuid.uuid4().hex,
                    "created_at": original["created_at"] + i,
                    "status": "blocked",
                }
                for i in range(1, 102)
            ],
        )
        conn.execute(
            db.notifications.insert(),
            [
                {
                    "id": uuid.uuid4().hex,
                    "workspace_id": ws_id,
                    "user_id": owner.user_id,
                    "created_at": store.now() + i,
                    "kind": "proposal_approved",
                }
                for i in range(1, 52)
            ],
        )
    assert _status(store, team, pid) == "pending"
    page = store.notifications(owner)
    assert len(page["items"]) == 50
    assert page["unread"] == store.account(owner)["unread_notifications"] == 52
    rest = store.mark_notifications_read(owner, {"ids": [item["id"] for item in page["items"]]})
    assert rest["unread"] == 2 and not rest["items"][0]["read"]
    assert store.mark_notifications_read(owner, {})["unread"] == 0
    store.decide_proposal(team["rev1"], ws_id, pid, {"decision": "approve"})
    assert _budget_used(store, team) == "2000"


def _budget_used(store: SaasStore, t: dict[str, Any]) -> str:
    detail = store.workspace_detail(t["owner"], t["ws"])
    return next(p["budget_used"] for p in detail["profiles"] if p["id"] == t["profile"])


# ---------------------------------------------------------------------------- races


def _wait_for_blocked_writer(conn: Connection, writer: Future[None]) -> None:
    if conn.dialect.name != "postgresql":
        return  # SQLite serializes writers at transaction start.
    # Wait for the competing operation to block on this transaction, not a scheduling delay.
    deadline = time.monotonic() + 10
    while not writer.done():
        if conn.exec_driver_sql(
            "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
        ).scalar_one():
            return
        assert time.monotonic() < deadline, "competing writer did not reach a lock"
        time.sleep(0.01)


def test_account_deletion_racing_invite_acceptance(store: SaasStore, monkeypatch: pytest.MonkeyPatch) -> None:
    owner, joiner = _user(store, "sole-owner"), _user(store, "invitee")
    ws_id = store.create_workspace(owner, {"name": "Desk"})["workspace"]["id"]
    code = store.create_invite(owner, ws_id, {"role": "member"})["code"]
    joining = threading.Barrier(2, timeout=10)
    record = store.record_activity

    def hold_join(conn: Connection, user_id: str, action: str) -> None:
        record(conn, user_id, action)
        joining.wait()  # The new membership is still uncommitted.
        _wait_for_blocked_writer(conn, deletion)

    def delete_owner() -> None:
        joining.wait()
        store.delete_account(owner, {"confirm": "DELETE"})

    monkeypatch.setattr(store, "record_activity", hold_join)
    with ThreadPoolExecutor(max_workers=1) as pool:
        deletion = pool.submit(delete_owner)
        store.accept_invite(joiner, {"code": code})
        with pytest.raises(ConflictError, match="promote another owner"):
            deletion.result(timeout=10)
    membership = store.workspace_detail(joiner, ws_id)["me"]
    assert membership["role"] == "member"
    assert store.verify_audit(owner, ws_id)["ok"] is True
    store.set_role(owner, ws_id, membership["membership_id"], {"role": "owner"})
    assert store.delete_account(owner, {"confirm": "DELETE"})["workspaces_left"] == 1
    assert store.workspace_detail(joiner, ws_id)["me"]["role"] == "owner"


def test_invite_acceptance_racing_account_deletion(store: SaasStore, monkeypatch: pytest.MonkeyPatch) -> None:
    owner, joiner = _user(store, "sole-owner"), _user(store, "invitee")
    ws_id = store.create_workspace(owner, {"name": "Desk"})["workspace"]["id"]
    code = store.create_invite(owner, ws_id, {"role": "member"})["code"]
    deleting = threading.Barrier(2, timeout=10)
    remove = store._delete_workspace

    def hold_deletion(conn: Connection, workspace_id: str, actor_id: str | None) -> None:
        deleting.wait()  # The owner check has passed, but the invite still exists.
        _wait_for_blocked_writer(conn, acceptance)
        remove(conn, workspace_id, actor_id)

    def join() -> None:
        deleting.wait()
        store.accept_invite(joiner, {"code": code})

    monkeypatch.setattr(store, "_delete_workspace", hold_deletion)
    with ThreadPoolExecutor(max_workers=1) as pool:
        acceptance = pool.submit(join)
        assert store.delete_account(owner, {"confirm": "DELETE"})["workspaces_deleted"] == 1
        with pytest.raises(NotFoundError):
            acceptance.result(timeout=10)
    assert store.list_workspaces(joiner) == []


def test_export_racing_approval_uses_one_snapshot(store: SaasStore, monkeypatch: pytest.MonkeyPatch) -> None:
    t = _team(store)
    pid = store.submit_proposal(t["member"], t["ws"], _proposal(t["profile"]))["proposal_id"]
    reviewer = SaasStore(store.engine, product=store.product)
    proposals_read = threading.Barrier(2, timeout=10)
    budget_used = store._budget_used

    def approve() -> None:
        proposals_read.wait()
        reviewer.decide_proposal(t["rev1"], t["ws"], pid, {"decision": "approve"})

    def read_budget(conn: Connection, profile_id: str, epoch: int) -> Decimal:
        proposals_read.wait()
        # PostgreSQL can commit mid-export. SQLite serializes the writer behind the reader.
        if conn.dialect.name == "postgresql":
            decision.result(timeout=10)
        return budget_used(conn, profile_id, epoch)

    monkeypatch.setattr(store, "_budget_used", read_budget)
    with ThreadPoolExecutor(max_workers=1) as pool:
        decision = pool.submit(approve)
        exported = store.export(t["owner"])
        decision.result(timeout=10)
    workspace = exported["workspaces"][0]
    assert workspace["proposals"][0]["status"] == "pending"
    approved = sum(Decimal(p["notional"]) for p in workspace["proposals"] if p["status"] == "approved")
    assert Decimal(workspace["profiles"][0]["budget_used"]) == approved == 0
    audit = workspace["audit"]
    assert audit["verified"]["ok"] is True
    assert audit["verified"]["events"] == len(audit["events"])
    assert audit["verified"]["head"] == audit["events"][0]["hash"]
    assert exported["account"]["unread_notifications"] == 1
    assert _status(reviewer, t, pid) == "approved"
    assert _budget_used(reviewer, t) == "2000"
    assert reviewer.account(t["owner"])["unread_notifications"] == 0


def test_competing_decisions_record_exactly_one(store: SaasStore) -> None:
    t = _team(store)
    pid = store.submit_proposal(t["member"], t["ws"], _proposal(t["profile"]))["proposal_id"]
    results = _race(
        lambda: store.decide_proposal(t["rev1"], t["ws"], pid, {"decision": "approve"}),
        lambda: store.decide_proposal(t["rev2"], t["ws"], pid, {"decision": "reject", "note": "No"}),
    )
    assert sum(isinstance(r, dict) for r in results) == 1
    assert sum(isinstance(r, ConflictError) for r in results) == 1
    assert _status(store, t, pid) in {"approved", "rejected"}
    assert store.verify_audit(t["owner"], t["ws"])["ok"] is True


def test_concurrent_approvals_never_overspend_budget(store: SaasStore) -> None:
    t = _team(store)
    # Each proposal is 3000 against a 5000 budget: only one may be approved.
    p1 = store.submit_proposal(t["member"], t["ws"], _proposal(t["profile"], quantity="15"))["proposal_id"]
    p2 = store.submit_proposal(t["member"], t["ws"], _proposal(t["profile"], quantity="15"))["proposal_id"]
    results = _race(
        lambda: store.decide_proposal(t["rev1"], t["ws"], p1, {"decision": "approve"}),
        lambda: store.decide_proposal(t["rev2"], t["ws"], p2, {"decision": "approve"}),
    )
    assert sum(isinstance(r, dict) for r in results) == 1
    assert _budget_used(store, t) == "3000"


def test_duplicate_submit_is_single_proposal_and_single_debit(store: SaasStore) -> None:
    t = _team(store)
    body = _proposal(t["profile"], idempotency_key="dup-key-0001")
    results = _race(*[lambda: store.submit_proposal(t["member"], t["ws"], dict(body)) for _ in range(4)])
    assert all(isinstance(r, dict) for r in results), results
    ids = {r["proposal_id"] for r in results}
    assert len(ids) == 1
    assert sorted(r["replayed"] for r in results) == [False, True, True, True]
    pid = ids.pop()
    store.decide_proposal(t["rev1"], t["ws"], pid, {"decision": "approve"})
    store.submit_proposal(t["member"], t["ws"], dict(body))  # late retry after approval
    with pytest.raises(ConflictError):
        store.decide_proposal(t["rev2"], t["ws"], pid, {"decision": "approve"})
    assert _budget_used(store, t) == "2000"
    assert len(store.workspace_detail(t["owner"], t["ws"])["proposals"]) == 1


def test_role_change_racing_approval_stays_consistent(store: SaasStore) -> None:
    t = _team(store)
    pid = store.submit_proposal(t["member"], t["ws"], _proposal(t["profile"]))["proposal_id"]
    results = _race(
        lambda: store.decide_proposal(t["rev1"], t["ws"], pid, {"decision": "approve"}),
        lambda: store.set_role(t["owner"], t["ws"], t["member_mid"], {"role": "viewer"}),
    )
    assert isinstance(results[1], dict)
    status = _status(store, t, pid)
    if isinstance(results[0], dict):
        assert status == "approved"  # approval committed first and remains historical
        assert _budget_used(store, t) == "2000"
    else:
        assert isinstance(results[0], ConflictError)
        assert status == "withdrawn"
        assert _budget_used(store, t) == "0"
    assert store.verify_audit(t["owner"], t["ws"])["ok"] is True


def test_reviewer_revoked_mid_race_cannot_decide(store: SaasStore) -> None:
    t = _team(store)
    pid = store.submit_proposal(t["member"], t["ws"], _proposal(t["profile"]))["proposal_id"]
    results = _race(
        lambda: store.revoke_member(t["owner"], t["ws"], t["rev1_mid"]),
        lambda: store.decide_proposal(t["rev1"], t["ws"], pid, {"decision": "approve"}),
    )
    assert isinstance(results[0], dict)
    if isinstance(results[1], dict):
        assert _status(store, t, pid) == "approved"
    else:
        assert isinstance(results[1], SaasError)
        assert _status(store, t, pid) == "pending"


def test_auth_request_is_consumed_by_exactly_one_caller(store: SaasStore) -> None:
    store.create_auth_request(state="state-abc", browser_token="browser-1", nonce="n", verifier="v", ttl=600)
    # A caller without the matching browser binding cannot burn the legitimate flow.
    assert store.consume_auth_request(state="state-abc", browser_token="attacker") is None
    results = _race(*[lambda: store.consume_auth_request(state="state-abc", browser_token="browser-1")] * 6)
    assert results.count(("n", "v")) == 1
    assert results.count(None) == 5


# ---------------------------------------------------------------------------- binding consistency


def test_unbinding_withdraws_only_that_membership_and_profile(store: SaasStore) -> None:
    t = _team(store)
    other_profile = _profile(store, t["owner"], t["ws"], "hedger")
    store.set_binding(t["owner"], t["ws"], other_profile, {"membership_id": t["member_mid"]}, bind=True)
    store.set_binding(t["owner"], t["ws"], t["profile"], {"membership_id": t["rev1_mid"]}, bind=True)

    approved = store.submit_proposal(t["member"], t["ws"], _proposal(t["profile"], quantity="1"))["proposal_id"]
    store.decide_proposal(t["rev1"], t["ws"], approved, {"decision": "approve"})
    affected = store.submit_proposal(t["member"], t["ws"], _proposal(t["profile"]))["proposal_id"]
    other_profile_pending = store.submit_proposal(t["member"], t["ws"], _proposal(other_profile))["proposal_id"]
    other_member_pending = store.submit_proposal(t["rev1"], t["ws"], _proposal(t["profile"]))["proposal_id"]
    assert any(n["proposal_id"] == affected for n in store.notifications(t["rev2"])["items"])

    store.set_binding(t["owner"], t["ws"], t["profile"], {"membership_id": t["member_mid"]}, bind=False)

    assert _status(store, t, affected) == "withdrawn"
    assert _status(store, t, other_profile_pending) == "pending"
    assert _status(store, t, other_member_pending) == "pending"
    assert _status(store, t, approved) == "approved"
    assert _budget_used(store, t) == "200"
    for reviewer in (t["rev1"], t["rev2"], t["owner"]):
        assert all(n["proposal_id"] != affected for n in store.notifications(reviewer)["items"])
    assert any(n["proposal_id"] == other_profile_pending for n in store.notifications(t["rev2"])["items"])
    with pytest.raises(ConflictError):
        store.decide_proposal(t["rev2"], t["ws"], affected, {"decision": "approve"})
    events = store.workspace_detail(t["owner"], t["ws"])["audit"]["events"]
    withdrawn = [e for e in events if e["action"] == "proposal_withdrawn"]
    assert [e["details"]["proposal_id"] for e in withdrawn] == [affected]
    assert store.verify_audit(t["owner"], t["ws"])["ok"] is True


@pytest.mark.parametrize("drift", ["binding", "role", "membership"])
def test_approval_rechecks_submitter_access_in_transaction(store: SaasStore, drift: str) -> None:
    t = _team(store)
    pid = store.submit_proposal(t["member"], t["ws"], _proposal(t["profile"]))["proposal_id"]
    # Simulate state drift that bypassed the normal withdrawal path (e.g. a manual data fix).
    with store.engine.begin() as conn:
        if drift == "binding":
            conn.execute(delete(db.agent_bindings).where(db.agent_bindings.c.membership_id == t["member_mid"]))
        elif drift == "role":
            conn.execute(update(db.memberships).where(db.memberships.c.id == t["member_mid"]).values(role="viewer"))
        else:
            conn.execute(update(db.memberships).where(db.memberships.c.id == t["member_mid"]).values(status="revoked"))
    with pytest.raises(ConflictError):
        store.decide_proposal(t["rev1"], t["ws"], pid, {"decision": "approve"})
    assert _status(store, t, pid) == "pending"
    store.decide_proposal(t["rev1"], t["ws"], pid, {"decision": "reject", "note": "Submitter lost access"})
    assert _status(store, t, pid) == "rejected"
    assert _budget_used(store, t) == "0"


# ---------------------------------------------------------------------------- metrics consent


def _activity_state(store: SaasStore, user_id: str) -> tuple[int, int]:
    with store.engine.connect() as conn:
        days = conn.execute(select(db.activity_days).where(db.activity_days.c.user_id == user_id)).all()
        total = conn.execute(select(db.action_counts.c.count)).scalars().all()
    return len(days), sum(total)


def test_opt_out_clears_activity_recorded_by_an_in_flight_transaction(store: SaasStore) -> None:
    user = _user(store, "consent-a")
    store.update_preferences(user, {"metrics_opt_in": True})
    with ThreadPoolExecutor(max_workers=1) as pool:
        with store.engine.begin() as event_tx:
            store.record_activity(event_tx, user.user_id, "workspace_created")
            opt_out = pool.submit(store.update_preferences, user, {"metrics_opt_in": False})
            time.sleep(0.5)
            assert not opt_out.done()  # waits on the consent row instead of missing the uncommitted day
        assert opt_out.result(timeout=10)["preferences"]["metrics_opt_in"] is False
    assert _activity_state(store, user.user_id) == (0, 1)  # linked day cleared, unlinked total kept
    assert store.export(user)["activity_days"] == []


def test_activity_waiting_on_an_opt_out_is_not_recorded(store: SaasStore) -> None:
    user = _user(store, "consent-b")
    store.update_preferences(user, {"metrics_opt_in": True})

    def record() -> None:
        with store.engine.begin() as conn:
            store.record_activity(conn, user.user_id, "workspace_created")

    with ThreadPoolExecutor(max_workers=1) as pool:
        with store.engine.begin() as consent_tx:  # the opt-out transaction, held open mid-flight
            consent_tx.execute(
                select(db.preferences.c.user_id).where(db.preferences.c.user_id == user.user_id).with_for_update()
            )
            consent_tx.execute(
                update(db.preferences).where(db.preferences.c.user_id == user.user_id).values(metrics_opt_in=False)
            )
            activity = pool.submit(record)
            time.sleep(0.5)
            assert not activity.done()
        activity.result(timeout=10)
    assert _activity_state(store, user.user_id) == (0, 0)


def test_persisted_state_survives_new_engine(store: SaasStore) -> None:
    t = _team(store)
    pid = store.submit_proposal(t["member"], t["ws"], _proposal(t["profile"]))["proposal_id"]
    store.decide_proposal(t["rev1"], t["ws"], pid, {"decision": "approve"})
    fresh = SaasStore(db.create_db_engine(store.engine.url.render_as_string(hide_password=False)), product="tradegate")
    try:
        assert _status(fresh, t, pid) == "approved"
        assert fresh.verify_audit(t["owner"], t["ws"])["ok"] is True
        with fresh.engine.connect() as conn:
            assert sorted(conn.execute(select(db.schema_migrations.c.version)).scalars()) == [1, db.SCHEMA_VERSION]
    finally:
        fresh.engine.dispose()


def test_v1_to_v2_keeps_existing_preferences(store: SaasStore) -> None:
    person = _user(store, "upgrade")
    store.update_preferences(person, {"metrics_opt_in": True})
    with store.engine.begin() as conn:
        db.subscriptions.drop(conn)
        db.billing_events.drop(conn)
        conn.exec_driver_sql("ALTER TABLE tg_preferences DROP COLUMN notification_email")
        conn.exec_driver_sql("ALTER TABLE tg_preferences DROP COLUMN email_alerts_enabled")
        conn.execute(delete(db.schema_migrations).where(db.schema_migrations.c.version == 2))
    for _ in range(2):
        assert db.migrate(store.engine) == 2
    prefs = store.account(person)["preferences"]
    assert prefs["metrics_opt_in"] and prefs["notification_email"] is None and not prefs["email_alerts_enabled"]
    with store.engine.connect() as conn:
        assert not conn.execute(select(db.subscriptions)).first()
        assert not conn.execute(select(db.billing_events)).first()


def test_concurrent_free_limits_and_signed_billing_event(store: SaasStore) -> None:
    user = _user(store, "subscriber")
    billing = store.billing
    billing.config = BillingConfig(True, "stripe", "sk_test", "whsec_fixture", "price_test")
    results = _race(*[lambda: store.create_workspace(user, {"name": "Only one"})] * 3)
    assert sum(isinstance(v, ConflictError) for v in results) == 2
    assert len(store.list_workspaces(user)) == 1
    now = store.now()
    with store.engine.begin() as conn:
        conn.execute(
            db.subscriptions.insert().values(
                user_id=user.user_id,
                provider="stripe",
                checkout_ref="ref",
                price_id="price_test",
                status="pending",
                checkout_at=now,
            )
        )
    body = json.dumps(
        {
            "type": "customer.subscription.created",
            "id": "evt_01",
            "created": now,
            "data": {
                "object": {
                    "id": "sub_01",
                    "status": "active",
                    "metadata": {"tradegate_ref": "ref"},
                    "items": {"data": [{"price": {"id": "price_test"}}]},
                    "current_period_end": now + 86400,
                }
            },
        }
    ).encode()
    mac = hmac.new(b"whsec_fixture", f"{now}.".encode() + body, hashlib.sha256).hexdigest()
    headers = {"Stripe-Signature": f"t={now},v1={mac}"}
    results = _race(*[lambda: billing.webhook("stripe", headers, body)] * 4)
    assert results.count({"duplicate": True}) == 3
    assert results.count({"ok": True}) == 1
    assert store.account(user)["billing"]["plan"] == "pro"
    store.create_workspace(user, {"name": "Second"})


@pytest.mark.parametrize(("pro", "workspaces", "members", "profiles"), [(False, 1, 3, 2), (True, 20, 50, 25)])
def test_enforce_plan_limits(store: SaasStore, pro: bool, workspaces: int, members: int, profiles: int) -> None:
    owner = _user(store, "owner")
    store.billing.config = BillingConfig(True, "stripe", "sk_test", "whsec_test", "price_test")
    if pro:
        with store.engine.begin() as conn:
            conn.execute(
                db.subscriptions.insert().values(
                    user_id=owner.user_id,
                    provider="stripe",
                    subscription_id="sub_1",
                    checkout_ref="ref",
                    price_id="price_test",
                    status="active",
                    checkout_at=store.now(),
                    current_period_end=store.now() + 86400,
                )
            )
    ws_id = store.create_workspace(owner, {"name": "Primary"})["workspace"]["id"]
    for i in range(1, workspaces):
        store.create_workspace(owner, {"name": f"Workspace {i}"})
    with pytest.raises(ConflictError):
        store.create_workspace(owner, {"name": "Over limit"})
    for i in range(profiles):
        _profile(store, owner, ws_id, f"Profile-{i}")
    with pytest.raises(ConflictError):
        _profile(store, owner, ws_id, "Extra")
    for i in range(1, members):
        _join(store, owner, _user(store, f"member{i}"), ws_id, "member")
    extra = _user(store, "extra")
    with pytest.raises(ConflictError):
        _join(store, owner, extra, ws_id, "member")
    first = next(m for m in store.workspace_detail(owner, ws_id)["members"] if not m["is_me"])
    store.revoke_member(owner, ws_id, first["membership_id"])
    mid = _join(store, owner, extra, ws_id, "member")
    store.create_workspace(extra, {"name": "My own"})
    with pytest.raises(ConflictError):
        store.set_role(owner, ws_id, mid, {"role": "owner"})
    event = store.export(owner)["workspaces"][0]["audit"]["events"][0]
    assert ("prev_hash" in event) is pro
    assert store.account(extra)["billing"]["plan"] == "free"
