"""Okta joiner and leaver steps, against a fake Okta. No test reaches the real one."""
import sqlite3
from pathlib import Path

import pytest

from onboarding_agent import okta
from onboarding_agent.__main__ import main
from onboarding_agent.approvals import approve, console_sender, create_draft, send_approved
from onboarding_agent.db import connect, init_db
from onboarding_agent.onboard import process_event

SAMPLES = Path(__file__).resolve().parent.parent / "data" / "sample_events"


class FakeResponse:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body
        self.content = b"{}" if body is not None else b""

    def json(self):
        return self._body or {}


class FakeOkta:
    """Keeps users by login and records every call."""

    def __init__(self):
        self.users = {}
        self.calls = []
        self.fail_next = False

    def __call__(self, method, url, json=None, headers=None, timeout=None):
        path = url.split(".okta.com", 1)[1]
        self.calls.append((method, path))
        assert headers["Authorization"].startswith("SSWS ")
        if self.fail_next:
            self.fail_next = False
            return FakeResponse(500, {"errorSummary": "Okta is down"})
        if method == "GET":
            key = path.rsplit("/", 1)[1].replace("%40", "@").replace("%2B", "+")
            for user in self.users.values():
                if key in (user["id"], user["profile"]["login"]):
                    return FakeResponse(200, user)
            return FakeResponse(404, {"errorSummary": "Not found"})
        if path.startswith("/api/v1/users?activate=false"):
            uid = f"00u{len(self.users) + 1}"
            user = {"id": uid, "status": "STAGED", "profile": json["profile"]}
            self.users[uid] = user
            return FakeResponse(200, user)
        uid = path.split("/")[4]
        if path.endswith("/lifecycle/activate?sendEmail=false"):
            self.users[uid]["status"] = "PROVISIONED"
            return FakeResponse(200, {})
        if path.endswith("/lifecycle/deactivate?sendEmail=false"):
            self.users[uid]["status"] = "DEPROVISIONED"
            return FakeResponse(200, None)
        raise AssertionError(f"unexpected Okta call {method} {path}")


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv(okta.ORG_VAR, "https://example-org.okta.com")
    monkeypatch.setenv(okta.TOKEN_VAR, "test-token")
    f = FakeOkta()
    monkeypatch.setattr(okta.requests, "request", f)
    return f


@pytest.fixture
def conn():
    c = connect(":memory:")
    init_db(c)
    process_event(c, SAMPLES / "cand_1001.json")
    return c


def employee_id(conn):
    return conn.execute("SELECT id FROM employees").fetchone()["id"]


def approve_and_send(conn):
    aid = create_draft(conn, employee_id(conn), "first_week_plan", "Welcome!")
    approve(conn, aid, "Manager")
    send_approved(conn, aid, console_sender)
    return aid


def account(conn):
    return conn.execute("SELECT * FROM okta_accounts").fetchone()


def test_no_account_without_an_approved_plan(conn, fake):
    with pytest.raises(okta.OktaError):
        okta.stage(conn, employee_id(conn))
    assert fake.calls == []  # the database refused before any Okta call
    assert account(conn) is None


def test_database_trigger_refuses_a_direct_insert(conn):
    with pytest.raises(sqlite3.IntegrityError, match="approved and sent"):
        with conn:
            conn.execute("INSERT INTO okta_accounts (employee_id, status) VALUES (?, 'staged')", (employee_id(conn),))


def test_pending_or_approved_but_unsent_plan_gets_no_account(conn, fake):
    aid = create_draft(conn, employee_id(conn), "first_week_plan", "Welcome!")
    assert okta.sync(conn, "2026-01-01") == []
    approve(conn, aid, "Manager")
    assert okta.sync(conn, "2026-01-01") == []
    assert fake.calls == []


def test_sync_stages_an_approved_hire_without_email(conn, fake):
    approve_and_send(conn)
    okta.sync(conn, "2000-01-01")
    row = account(conn)
    assert row["status"] == "staged" and row["okta_status"] == "STAGED" and row["okta_user_id"]
    assert ("POST", "/api/v1/users?activate=false") in fake.calls


def test_running_twice_never_creates_a_duplicate(conn, fake):
    approve_and_send(conn)
    okta.sync(conn, "2000-01-01")
    okta.sync(conn, "2000-01-01")
    assert len(fake.users) == 1
    assert sum(1 for c in fake.calls if c[0] == "POST" and "activate=false" in c[1]) == 1


def test_existing_okta_user_is_linked_not_recreated(conn, fake):
    email = conn.execute("SELECT email FROM employees").fetchone()["email"]
    fake.users["00uX"] = {"id": "00uX", "status": "STAGED", "profile": {"login": email}}
    approve_and_send(conn)
    okta.sync(conn, "2000-01-01")
    assert account(conn)["okta_user_id"] == "00uX"
    assert len(fake.users) == 1


def test_activates_only_on_or_after_the_start_date(conn, fake):
    approve_and_send(conn)
    start = conn.execute("SELECT start_date FROM employees").fetchone()["start_date"]
    okta.sync(conn, "2000-01-01")
    assert account(conn)["status"] == "staged"
    okta.sync(conn, start)
    row = account(conn)
    assert row["status"] == "active" and row["okta_status"] == "PROVISIONED" and row["activated_at"]


def test_okta_failure_is_logged_released_and_retried(conn, fake):
    approve_and_send(conn)
    fake.fail_next = True
    okta.sync(conn, "2000-01-01")
    assert account(conn) is None  # claim released
    failed = conn.execute("SELECT detail FROM runs_log WHERE step LIKE 'okta stage%' AND status='failed'").fetchone()
    assert "500" in failed["detail"]
    okta.sync(conn, "2000-01-01")  # next run retries
    assert account(conn)["status"] == "staged"


def test_approval_still_stands_when_okta_fails(conn, fake):
    aid = approve_and_send(conn)
    fake.fail_next = True
    okta.sync(conn, "2000-01-01")
    status = conn.execute("SELECT status FROM approvals WHERE id = ?", (aid,)).fetchone()["status"]
    assert status == "sent"


def test_not_configured_skips_and_logs(conn, monkeypatch):
    approve_and_send(conn)
    monkeypatch.setattr(okta.requests, "request", lambda *a, **k: (_ for _ in ()).throw(AssertionError("called")))
    assert okta.sync(conn, "2000-01-01") == []
    row = conn.execute("SELECT status FROM runs_log WHERE step = 'okta sync'").fetchone()
    assert row["status"] == "skipped"


def test_offboard_deactivates_and_records_who(conn, fake):
    approve_and_send(conn)
    okta.sync(conn, "2000-01-01")
    cid = conn.execute("SELECT candidate_id FROM employees").fetchone()["candidate_id"]
    okta.offboard(conn, cid, "People Ops")
    row = account(conn)
    assert row["status"] == "deactivated" and row["deactivated_by"] == "People Ops"
    assert okta.offboard(conn, cid, "People Ops").endswith("already deactivated")


def test_offboard_refuses_users_the_agent_did_not_create(conn, fake):
    with pytest.raises(okta.OktaError, match="no Okta account created by this agent"):
        okta.offboard(conn, "cand_9999", "People Ops")
    assert fake.calls == []


def test_offboard_needs_a_name(conn, fake):
    with pytest.raises(okta.OktaError, match="name is required"):
        okta.offboard(conn, "cand_1001", "  ")


def test_error_message_never_contains_the_token(conn, fake):
    approve_and_send(conn)
    fake.fail_next = True
    okta.sync(conn, "2000-01-01")
    details = " ".join(r["detail"] for r in conn.execute("SELECT detail FROM runs_log"))
    assert "test-token" not in details


def test_cli_approve_send_stages_okta(tmp_path, fake):
    db = str(tmp_path / "t.db")
    c = connect(db)
    init_db(c)
    process_event(c, SAMPLES / "cand_1001.json")
    aid = create_draft(c, employee_id(c), "first_week_plan", "Welcome!")
    c.close()
    assert main(["approve", str(aid), "--by", "Manager", "--send", "--db", db]) == 0
    c = connect(db)
    # cand_1001's start date has already passed, so the same sync also activates the account
    assert account(c)["status"] == "active"
    assert ("POST", "/api/v1/users?activate=false") in fake.calls


def test_cli_offboard_unknown_exits_1(tmp_path, fake):
    assert main(["offboard", "cand_9999", "--by", "X", "--db", str(tmp_path / "t.db")]) == 1


def test_demo_mailbox_gives_each_hire_a_plus_address(conn, fake, monkeypatch):
    monkeypatch.setenv(okta.DEMO_MAILBOX_VAR, "owner@demo-domain.com")
    approve_and_send(conn)
    okta.sync(conn, "2000-01-01")
    email = conn.execute("SELECT email FROM employees").fetchone()["email"]
    user = next(iter(fake.users.values()))
    expected = f"owner+{email.split('@')[0]}@demo-domain.com"
    assert user["profile"]["login"] == expected and user["profile"]["email"] == expected
    okta.sync(conn, "2000-01-01")  # rerun finds the plus-address user: still one
    assert len(fake.users) == 1


def test_without_demo_mailbox_the_real_email_is_used():
    assert okta.okta_login("a.b@company.com") == "a.b@company.com"


def test_bad_demo_mailbox_is_refused(monkeypatch):
    monkeypatch.setenv(okta.DEMO_MAILBOX_VAR, "not-an-email")
    with pytest.raises(okta.OktaError, match="must look like"):
        okta.okta_login("a.b@company.com")
