"""Okta joiner and leaver steps: stage on approval, activate on the start date, deactivate on exit.

Safety rules:
- The database decides who gets an account. A row in okta_accounts is claimed BEFORE any Okta
  call, and a trigger refuses that row unless the hire's plan was approved and sent.
- Dates are compared in code (start_date <= today). The model is never involved.
- Running twice never creates a duplicate: the claimed row is unique per hire, and before creating
  a user we look them up in Okta by login (their email).
- Okta never emails anyone: users are created with activate=false and lifecycle calls pass
  sendEmail=false.
- The agent only touches users it created (the ones in okta_accounts).
- Every step is logged; a failure alerts once in Slack and is retried on the next sync.
- Without OKTA_ORG_URL and OKTA_API_TOKEN, every step is skipped and logged.
"""
import os
import sqlite3
from datetime import date, datetime, timezone
from urllib.parse import quote

import requests

from .onboard import log_run

ORG_VAR = "OKTA_ORG_URL"
TOKEN_VAR = "OKTA_API_TOKEN"
# Demo only: Okta's free plan only accepts emails on the org creator's domain. When this is set
# (e.g. you@yourdomain.com), each hire's Okta login becomes you+first.last@yourdomain.com, so the
# domain matches and any email Okta might send lands in your own inbox. Unset in a real company.
DEMO_MAILBOX_VAR = "OKTA_DEMO_MAILBOX"
TIMEOUT = 15  # seconds


class OktaError(Exception):
    """An Okta call failed, or a joiner/leaver step was refused."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def is_configured() -> bool:
    return bool(os.environ.get(ORG_VAR, "").strip() and os.environ.get(TOKEN_VAR, "").strip())


def _call(method: str, path: str, body: dict | None = None, *, missing_ok: bool = False) -> dict | None:
    """One Okta API call. Returns the JSON body, or None for a 404 when missing_ok."""
    base = os.environ.get(ORG_VAR, "").strip().rstrip("/")
    headers = {
        "Authorization": f"SSWS {os.environ.get(TOKEN_VAR, '').strip()}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    try:
        resp = requests.request(method, f"{base}{path}", json=body, headers=headers, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise OktaError(f"could not reach Okta: {type(exc).__name__}") from exc
    if resp.status_code == 404 and missing_ok:
        return None
    if resp.status_code >= 400:
        try:  # Okta explains errors in errorSummary; never echo headers (they hold the token)
            summary = resp.json().get("errorSummary", "")
        except ValueError:
            summary = ""
        raise OktaError(f"Okta {method} {path.split('?')[0]} returned {resp.status_code} {summary}".strip())
    return resp.json() if resp.content else {}


def okta_login(email: str) -> str:
    """The Okta login for a hire: their email, or a plus address on the demo mailbox."""
    mailbox = os.environ.get(DEMO_MAILBOX_VAR, "").strip()
    if not mailbox:
        return email
    user, _, domain = mailbox.partition("@")
    if not user or not domain:
        raise OktaError(f"{DEMO_MAILBOX_VAR} must look like you@yourdomain.com")
    return f"{user}+{email.split('@')[0]}@{domain}"


def _split_name(name: str) -> tuple[str, str]:
    parts = name.strip().split()
    return parts[0], (" ".join(parts[1:]) or parts[0])


def stage(conn: sqlite3.Connection, employee_id: int) -> str:
    """Create the hire's Okta user as STAGED (exists, can't sign in, no email). Returns a summary."""
    emp = conn.execute("SELECT * FROM employees WHERE id = ?", (employee_id,)).fetchone()
    if emp is None:
        raise OktaError(f"no employee with id {employee_id}")
    step = f"okta stage {emp['candidate_id']}"
    existing = conn.execute("SELECT * FROM okta_accounts WHERE employee_id = ?", (employee_id,)).fetchone()
    if existing is not None and existing["status"] != "staging":
        return f"{emp['name']}: already {existing['status']}"
    try:
        if existing is None:  # claim the row first; the trigger refuses it without an approved plan
            with conn:
                conn.execute("INSERT INTO okta_accounts (employee_id, status) VALUES (?, 'staging')", (employee_id,))
    except sqlite3.IntegrityError as exc:
        log_run(conn, step, "failed", str(exc))
        raise OktaError(str(exc)) from exc
    try:
        login = okta_login(emp["email"])
        user = _call("GET", f"/api/v1/users/{quote(login, safe='')}", missing_ok=True)
        found = user is not None
        if not found:
            first, last = _split_name(emp["name"])
            user = _call("POST", "/api/v1/users?activate=false", {"profile": {
                "firstName": first, "lastName": last, "email": login, "login": login,
                "title": emp["title"], "department": emp["department"],
            }})
    except OktaError as exc:
        with conn:  # release the claim so the next sync retries
            conn.execute("DELETE FROM okta_accounts WHERE employee_id = ? AND status = 'staging'", (employee_id,))
        log_run(conn, step, "failed", f"{emp['name']}: {exc}")
        raise
    okta_status = user.get("status", "")
    local = "active" if okta_status in ("ACTIVE", "PROVISIONED", "RECOVERY", "PASSWORD_EXPIRED") else "staged"
    with conn:
        conn.execute(
            """UPDATE okta_accounts SET okta_user_id = ?, status = ?, okta_status = ?, staged_at = ?
               WHERE employee_id = ?""",
            (user["id"], local, okta_status, _now(), employee_id),
        )
    detail = f"{emp['name']}: {'found existing' if found else 'created'} Okta user ({okta_status})"
    log_run(conn, step, "ok", detail)
    return detail


def activate_due(conn: sqlite3.Connection, today: str) -> list[str]:
    """Activate every staged account whose start date has arrived. Dates compared in code."""
    rows = conn.execute(
        """SELECT o.employee_id, o.okta_user_id, e.name, e.candidate_id, e.start_date
           FROM okta_accounts o JOIN employees e ON e.id = o.employee_id
           WHERE o.status = 'staged' ORDER BY e.start_date""").fetchall()
    done = []
    for row in rows:
        if date.fromisoformat(row["start_date"]) > date.fromisoformat(today):
            continue
        step = f"okta activate {row['candidate_id']}"
        try:
            _call("POST", f"/api/v1/users/{row['okta_user_id']}/lifecycle/activate?sendEmail=false")
            user = _call("GET", f"/api/v1/users/{row['okta_user_id']}")
        except OktaError as exc:
            log_run(conn, step, "failed", f"{row['name']}: {exc}")
            continue
        with conn:
            conn.execute(
                """UPDATE okta_accounts SET status = 'active', okta_status = ?, activated_at = ?
                   WHERE employee_id = ? AND status = 'staged'""",
                (user.get("status", ""), _now(), row["employee_id"]),
            )
        detail = f"{row['name']}: start date {row['start_date']} reached, Okta user {user.get('status', '')}"
        log_run(conn, step, "ok", detail)
        done.append(detail)
    return done


def sync(conn: sqlite3.Connection, today: str | None = None) -> list[str]:
    """The daily job: stage every approved hire without an account, then activate due ones."""
    today = today or date.today().isoformat()
    if not is_configured():
        log_run(conn, "okta sync", "skipped", f"{ORG_VAR} / {TOKEN_VAR} not set: no Okta changes")
        return []
    results = []
    pending = conn.execute(
        """SELECT DISTINCT a.employee_id FROM approvals a
           LEFT JOIN okta_accounts o ON o.employee_id = a.employee_id
           WHERE a.status = 'sent' AND (o.id IS NULL OR o.status = 'staging')""").fetchall()
    for row in pending:
        try:
            results.append(stage(conn, row["employee_id"]))
        except OktaError:
            continue  # already logged and alerted; retried next sync
    results += activate_due(conn, today)
    return results


def offboard(conn: sqlite3.Connection, candidate_id: str, by: str) -> str:
    """Deactivate a leaver's Okta user. Only users this agent created can be deactivated."""
    by = (by or "").strip()
    if not by:
        raise OktaError("a name is required to offboard (use --by)")
    step = f"okta offboard {candidate_id}"
    row = conn.execute(
        """SELECT o.*, e.name FROM okta_accounts o JOIN employees e ON e.id = o.employee_id
           WHERE e.candidate_id = ?""", (candidate_id,)).fetchone()
    if row is None or row["okta_user_id"] is None:
        message = f"{candidate_id} has no Okta account created by this agent: nothing changed"
        log_run(conn, step, "failed", message)
        raise OktaError(message)
    if row["status"] == "deactivated":
        return f"{row['name']}: already deactivated"
    if not is_configured():
        raise OktaError(f"{ORG_VAR} / {TOKEN_VAR} not set: nothing changed")
    try:
        _call("POST", f"/api/v1/users/{row['okta_user_id']}/lifecycle/deactivate?sendEmail=false")
    except OktaError as exc:
        log_run(conn, step, "failed", f"{row['name']}: {exc}")
        raise
    with conn:
        conn.execute(
            """UPDATE okta_accounts SET status = 'deactivated', okta_status = 'DEPROVISIONED',
               deactivated_at = ?, deactivated_by = ? WHERE id = ?""",
            (_now(), by, row["id"]),
        )
    detail = f"{row['name']}: Okta user deactivated by {by}"
    log_run(conn, step, "ok", detail)
    return detail
