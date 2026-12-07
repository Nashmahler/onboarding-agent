"""Slack delivery through one incoming webhook, with a console fallback.

The webhook URL is a secret: it is read from ONBOARDING_SLACK_WEBHOOK, and it is
never printed, logged or put in an error message. Without it, every message is
printed to the console instead, so the whole project still runs with no Slack.
"""
import os
import sqlite3
import sys
from datetime import datetime, timezone

import requests

WEBHOOK_VAR = "ONBOARDING_SLACK_WEBHOOK"
TIMEOUT_SECONDS = 10
ALERT_FAILED_STEP = "slack alert"  # runs_log step used when an alert itself could not be delivered


class SlackError(Exception):
    """A message could not be delivered. The text never contains the webhook URL."""


def is_configured() -> bool:
    """True when a webhook is set, i.e. messages really go to Slack and not the console."""
    return bool(os.environ.get(WEBHOOK_VAR, "").strip())


def escape(text: str) -> str:
    """Slack treats & < > as markup, so escape them in anything we did not write."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def post(text: str, *, blocks: list | None = None, stream=None) -> bool:
    """Send one message. Return True if it went to Slack, False if it was printed instead.

    `blocks` (optional) is Slack's rich layout, used for the Approve / Reject buttons.
    `text` is always sent too: Slack shows it in notifications and wherever blocks can't render."""
    url = os.environ.get(WEBHOOK_VAR, "").strip()
    if not url:
        print(f"[console, no {WEBHOOK_VAR}]\n{text}", file=stream or sys.stdout)
        return False
    try:
        body = {"text": text} | ({"blocks": blocks} if blocks else {})
        response = requests.post(url, json=body, timeout=TIMEOUT_SECONDS)
    except requests.RequestException as exc:
        # Only the exception's class name: its text can include the URL.
        raise SlackError(f"Slack post failed ({type(exc).__name__})") from None
    if not response.ok:
        raise SlackError(f"Slack post failed (HTTP {response.status_code})")
    return True


def alert(conn: sqlite3.Connection, step: str, detail: str) -> bool:
    """Tell someone a step failed. Never raises (it runs inside the failure path).

    Return True if the alert reached Slack or the console. If Slack itself is down, say so
    on stderr AND write a 'slack alert' failed row to runs_log, so it can't pass unnoticed."""
    try:
        post(f":rotating_light: *Step failed:* `{escape(step)}`\n{escape(detail)}", stream=sys.stderr)
        return True
    except SlackError as exc:
        print(f"warning: could not deliver the alert for {step!r}: {exc}", file=sys.stderr)
        # A raw insert, not log_run: log_run would try to alert again and loop.
        with conn:
            conn.execute(
                "INSERT INTO runs_log (ran_at, step, status, detail) VALUES (?, ?, 'failed', ?)",
                (datetime.now(timezone.utc).isoformat(timespec="seconds"), ALERT_FAILED_STEP,
                 f"alert for {step!r} not delivered: {exc}"),
            )
        return False


def pending_message(approval_id: int, employee: sqlite3.Row, draft: str) -> str:
    return (
        f":hourglass_flowing_sand: *Plan pending approval #{approval_id}* for "
        f"{escape(employee['name'])} ({escape(employee['title'])}), manager {escape(employee['manager_name'])}.\n"
        f"Nothing has been sent to the new hire. The checklist at the bottom is a preview: when the plan "
        f"is sent, its dates are re-read from the database, so the welcome always shows current dates. Use the *Approve* or "
        f"*Reject* button below (or, as a backup, the Approve / Reject workflows in GitHub with approval id *{approval_id}*).\n"
        f"--- DRAFT ---\n{escape(draft)}"
    )


APPROVE_ACTION = "approve_plan"
REJECT_ACTION = "reject_plan"
SECTION_LIMIT = 2900  # Slack allows 3,000 characters per text section; leave room


def pending_blocks(approval_id: int, employee: sqlite3.Row, draft: str) -> list:
    """The pending message as Slack blocks, ending in Approve and Reject buttons.

    A click goes to the small Vercel function in slack_approvals/, which checks Slack's
    signature and the approver list, then runs the same Approve / Reject workflow as the
    GitHub buttons. The approval gate itself (approvals.py and the database trigger) is unchanged."""
    text = pending_message(approval_id, employee, draft)
    chunks = [text[i:i + SECTION_LIMIT] for i in range(0, len(text), SECTION_LIMIT)]
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": chunk}} for chunk in chunks]
    blocks.append({
        "type": "actions",
        "block_id": f"approval_{approval_id}",
        "elements": [
            {"type": "button", "action_id": APPROVE_ACTION, "value": str(approval_id), "style": "primary",
             "text": {"type": "plain_text", "text": "Approve and send"},
             "confirm": {"title": {"type": "plain_text", "text": "Send this plan?"},
                         "text": {"type": "mrkdwn", "text": f"This sends plan #{approval_id} to {escape(employee['name'])}."},
                         "confirm": {"type": "plain_text", "text": "Approve and send"},
                         "deny": {"type": "plain_text", "text": "Cancel"}}},
            {"type": "button", "action_id": REJECT_ACTION, "value": str(approval_id), "style": "danger",
             "text": {"type": "plain_text", "text": "Reject"}},
        ],
    })
    return blocks


def rejected_message(approval_id: int, by: str, reason: str) -> str:
    return f":x: Plan #{approval_id} rejected by {escape(by)}: {escape(reason)}"


def welcome_message(approval: sqlite3.Row, employee: sqlite3.Row) -> str:
    return (
        f":tada: *Welcome to Juniper Labs, {escape(employee['name'])}!*\n"
        f"To: {escape(employee['email'])}, cc manager {escape(employee['manager_name'])} "
        f"({escape(employee['manager_email'])})\n"
        f"_Plan #{approval['id']} approved by {escape(approval['decided_by'] or 'unknown')}_\n\n"
        f"{escape(approval['draft'])}"
    )


def slack_sender(approval: sqlite3.Row, employee: sqlite3.Row) -> None:
    """The sender for send_approved(): post the welcome and approved plan.
    send_approved has already checked the approval; this only delivers."""
    post(welcome_message(approval, employee))
