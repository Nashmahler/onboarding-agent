"""Slack button handler, deployed on Vercel at /api/slack.

When someone clicks Approve or Reject on a "plan pending approval" message, Slack sends the
click here. This function never touches the database and never sends anything to a new hire.
It only checks the click and starts the same GitHub Actions workflow as the GitHub buttons:

1. Check the request really came from Slack (signed with the app's signing secret, < 5 min old).
2. Check the person who clicked is on the approver list (Slack user ids, SLACK_APPROVER_IDS).
3. Approve: start the Approve workflow, recording the approver from Slack, not a typed name.
   Reject: open a box asking for a reason, then start the Reject workflow with it.
4. Update the Slack message so the buttons can't be clicked twice.

The approval gate itself stays in the main app: approvals.py flips approved -> sent in one
SQL statement, and a database trigger refuses any other route to 'sent'.

Standard library only, so Vercel needs no packages. Settings (Vercel environment variables):
  SLACK_SIGNING_SECRET  from the Slack app's Basic Information page
  SLACK_BOT_TOKEN       xoxb-... token, only used to open the Reject reason box
  SLACK_APPROVER_IDS    comma-separated Slack user ids allowed to approve, e.g. U012AB3CD
  GITHUB_TOKEN          fine-grained token: this repo only, Actions read and write
  GITHUB_REPO           optional, default Nashmahler/onboarding-agent
None of these are ever printed or returned in a response.
"""
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler

APPROVE_ACTION = "approve_plan"  # must match onboarding_agent/slack.py
REJECT_ACTION = "reject_plan"
REJECT_VIEW = "reject_reason"
MAX_AGE_SECONDS = 300
DEFAULT_REPO = "Nashmahler/onboarding-agent"
TIMEOUT = 8


# --- checks -----------------------------------------------------------------

def verify_signature(secret, timestamp, signature, body, now=None):
    """Slack's request signing: HMAC-SHA256 of 'v0:{timestamp}:{body}' with the signing secret.
    Old timestamps are refused so a captured request can't be replayed later."""
    if not (secret and timestamp and signature):
        return False
    try:
        if abs((now or time.time()) - int(timestamp)) > MAX_AGE_SECONDS:
            return False
    except ValueError:
        return False
    base = b"v0:" + timestamp.encode() + b":" + body
    expected = "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def approver_ids():
    return {x.strip() for x in os.environ.get("SLACK_APPROVER_IDS", "").split(",") if x.strip()}


def approver_label(user):
    """What gets saved as decided_by: the Slack name plus the Slack user id, which can't be typed in."""
    name = user.get("name") or user.get("username") or "unknown"
    return f"{name} (Slack {user.get('id', '?')})"


# --- outbound calls (replaced by fakes in tests) ------------------------------

def http_json(url, payload, headers=None):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json; charset=utf-8", **(headers or {})})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        raw = resp.read()
        return resp.status, (json.loads(raw) if raw.strip().startswith(b"{") else {})


def start_workflow(workflow, inputs):
    """Run a workflow_dispatch workflow on main. GitHub answers 204 with no body on success."""
    repo = os.environ.get("GITHUB_REPO", DEFAULT_REPO)
    url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches"
    try:
        status, _ = http_json(url, {"ref": "main", "inputs": inputs}, {
            "Authorization": f"Bearer {os.environ.get('GITHUB_TOKEN', '')}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
    except urllib.error.HTTPError as exc:
        return f"GitHub refused to start the {workflow} workflow (HTTP {exc.code})"
    except (urllib.error.URLError, TimeoutError) as exc:
        return f"could not reach GitHub ({type(exc).__name__})"
    return None if status == 204 else f"GitHub answered HTTP {status}"


def reply(response_url, payload):
    """Update or answer the Slack message through the response_url Slack gave us."""
    try:
        http_json(response_url, payload)
    except Exception:  # the click was handled; a failed cosmetic update must not undo it
        pass


def open_reason_box(trigger_id, approval_id, response_url):
    view = {
        "type": "modal",
        "callback_id": REJECT_VIEW,
        "private_metadata": json.dumps({"approval_id": approval_id, "response_url": response_url}),
        "title": {"type": "plain_text", "text": f"Reject plan #{approval_id}"},
        "submit": {"type": "plain_text", "text": "Reject"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [{
            "type": "input", "block_id": "reason",
            "label": {"type": "plain_text", "text": "Why? (saved and posted to the channel)"},
            "element": {"type": "plain_text_input", "action_id": "value", "multiline": True, "max_length": 500},
        }],
    }
    try:
        _, body = http_json("https://slack.com/api/views.open", {"trigger_id": trigger_id, "view": view},
                            {"Authorization": f"Bearer {os.environ.get('SLACK_BOT_TOKEN', '')}"})
    except Exception as exc:
        return f"could not open the reason box ({type(exc).__name__})"
    return None if body.get("ok") else f"could not open the reason box ({body.get('error', 'unknown error')})"


# --- message updates ----------------------------------------------------------

def without_buttons(message, note):
    """The original message with its buttons swapped for a one-line note, so nobody clicks twice."""
    blocks = [b for b in (message or {}).get("blocks", []) if b.get("type") != "actions"]
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": note}]})
    return {"replace_original": True, "text": note, "blocks": blocks}


def private_note(text):
    return {"response_type": "ephemeral", "replace_original": False, "text": text}


# --- the two kinds of Slack request -------------------------------------------

def handle_click(payload):
    """A button was clicked. Returns (status, body) for Slack; real work goes through reply()."""
    action = (payload.get("actions") or [{}])[0]
    user = payload.get("user") or {}
    response_url = payload.get("response_url", "")
    approval_id = str(action.get("value", ""))
    if action.get("action_id") not in (APPROVE_ACTION, REJECT_ACTION) or not approval_id.isdigit():
        return 200, ""
    if user.get("id") not in approver_ids():
        reply(response_url, private_note("You're not on the approver list for onboarding plans, so nothing was changed."))
        return 200, ""

    if action["action_id"] == APPROVE_ACTION:
        who = approver_label(user)
        error = start_workflow("approve.yml", {"approval_id": approval_id, "approver": who})
        if error:
            reply(response_url, private_note(f"Plan #{approval_id} was NOT approved: {error}. Try again, or use the Approve workflow in GitHub."))
        else:
            reply(response_url, without_buttons(payload.get("message"),
                  f":white_check_mark: Approved by <@{user['id']}>. Sending now; the welcome posts here in about a minute."))
        return 200, ""

    error = open_reason_box(payload.get("trigger_id", ""), approval_id, response_url)
    if error:
        reply(response_url, private_note(f"{error}. You can reject with the Reject workflow in GitHub instead."))
    return 200, ""


def handle_reason(payload):
    """The Reject reason box was submitted."""
    user = payload.get("user") or {}
    view = payload.get("view") or {}
    meta = json.loads(view.get("private_metadata") or "{}")
    approval_id = str(meta.get("approval_id", ""))
    reason = (((view.get("state") or {}).get("values") or {}).get("reason", {}).get("value", {}).get("value") or "").strip()
    if not reason:
        return 200, json.dumps({"response_action": "errors", "errors": {"reason": "A reason is required."}})
    if user.get("id") not in approver_ids() or not approval_id.isdigit():
        return 200, json.dumps({"response_action": "errors", "errors": {"reason": "You're not on the approver list."}})
    error = start_workflow("reject.yml", {"approval_id": approval_id, "approver": approver_label(user), "reason": reason})
    if error:
        return 200, json.dumps({"response_action": "errors", "errors": {"reason": f"Not rejected: {error}."}})
    if meta.get("response_url"):  # swap the buttons for a note; the draft stays on the dashboard
        note = f":x: Plan #{approval_id} rejected by <@{user['id']}>. The reason is being saved; nothing was sent."
        reply(meta["response_url"], {"replace_original": True, "text": note,
                                     "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": note}}]})
    return 200, ""  # an empty 200 closes the box


def handle(headers, body, now=None):
    """Entry point, separate from the HTTP plumbing so tests can call it directly."""
    if not verify_signature(os.environ.get("SLACK_SIGNING_SECRET", ""), headers.get("X-Slack-Request-Timestamp", ""),
                            headers.get("X-Slack-Signature", ""), body, now):
        return 401, "bad signature"
    form = urllib.parse.parse_qs(body.decode("utf-8", "replace"))
    try:
        payload = json.loads((form.get("payload") or ["{}"])[0])
    except json.JSONDecodeError:
        return 400, "bad payload"
    if payload.get("type") == "block_actions":
        return handle_click(payload)
    if payload.get("type") == "view_submission" and (payload.get("view") or {}).get("callback_id") == REJECT_VIEW:
        return handle_reason(payload)
    return 200, ""


class handler(BaseHTTPRequestHandler):  # Vercel's Python runtime looks for this name
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(min(length, 100_000))
        status, text = handle({k: v for k, v in self.headers.items()} | {
            "X-Slack-Request-Timestamp": self.headers.get("X-Slack-Request-Timestamp", ""),
            "X-Slack-Signature": self.headers.get("X-Slack-Signature", ""),
        }, body)
        self.send_response(status)
        self.send_header("Content-Type", "application/json" if text.startswith("{") else "text/plain")
        self.end_headers()
        self.wfile.write(text.encode())

    def do_GET(self):  # a health check you can open in a browser
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"onboarding-agent Slack approvals: up")
