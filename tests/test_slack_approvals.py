"""The Vercel function behind the Slack Approve / Reject buttons. Every outbound call is faked."""
import hashlib
import hmac
import importlib.util
import json
import urllib.parse
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parent.parent / "slack_approvals" / "api" / "slack.py"
spec = importlib.util.spec_from_file_location("slack_approvals_fn", PATH)
fn = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fn)

SECRET, NOW = "test-signing-secret", 1_800_000_000
APPROVER = {"id": "U_APPROVER", "name": "eli.moss"}
STRANGER = {"id": "U_STRANGER", "name": "someone"}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("SLACK_SIGNING_SECRET", SECRET)
    monkeypatch.setenv("SLACK_APPROVER_IDS", "U_APPROVER, U_OTHER")
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")


@pytest.fixture
def calls(monkeypatch):
    """Record every outbound call instead of making it. GitHub answers 204, Slack answers ok."""
    recorded = []

    def fake(url, payload, headers=None):
        recorded.append((url, payload, headers or {}))
        if "api.github.com" in url:
            return 204, {}
        return 200, {"ok": True}

    monkeypatch.setattr(fn, "http_json", fake)
    return recorded


def signed(payload, *, secret=SECRET, ts=NOW):
    body = urllib.parse.urlencode({"payload": json.dumps(payload)}).encode()
    sig = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()
    return {"X-Slack-Request-Timestamp": str(ts), "X-Slack-Signature": sig}, body


def click(action, user=APPROVER, approval_id="2"):
    return {"type": "block_actions", "user": user, "response_url": "https://hooks.slack.test/resp",
            "trigger_id": "trig", "actions": [{"action_id": action, "value": approval_id}],
            "message": {"blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "draft"}},
                                   {"type": "actions", "elements": []}]}}


def github_calls(calls):
    return [c for c in calls if "api.github.com" in c[0]]


def test_unsigned_or_wrongly_signed_requests_are_refused(calls):
    headers, body = signed(click(fn.APPROVE_ACTION), secret="wrong")
    assert fn.handle(headers, body, now=NOW)[0] == 401
    assert fn.handle({}, body, now=NOW)[0] == 401
    assert calls == []


def test_old_requests_are_refused_so_they_cant_be_replayed(calls):
    headers, body = signed(click(fn.APPROVE_ACTION), ts=NOW - 600)
    assert fn.handle(headers, body, now=NOW)[0] == 401
    assert calls == []


def test_approve_starts_the_approve_workflow_with_the_slack_identity(calls):
    headers, body = signed(click(fn.APPROVE_ACTION))
    assert fn.handle(headers, body, now=NOW) == (200, "")
    (url, payload, hdrs), = github_calls(calls)
    assert url.endswith("/repos/Nashmahler/onboarding-agent/actions/workflows/approve.yml/dispatches")
    assert payload == {"ref": "main", "inputs": {"approval_id": "2", "approver": "eli.moss (Slack U_APPROVER)"}}
    assert hdrs["Authorization"] == "Bearer test-token"
    update = calls[-1][1]  # buttons removed so nobody clicks twice
    assert update["replace_original"] is True
    assert all(b["type"] != "actions" for b in update["blocks"]) and "Approved by <@U_APPROVER>" in update["text"]


def test_someone_not_on_the_list_changes_nothing(calls):
    headers, body = signed(click(fn.APPROVE_ACTION, user=STRANGER))
    fn.handle(headers, body, now=NOW)
    assert github_calls(calls) == []
    assert calls[-1][1]["response_type"] == "ephemeral" and "not on the approver list" in calls[-1][1]["text"]


def test_a_non_numeric_id_is_ignored(calls):
    headers, body = signed(click(fn.APPROVE_ACTION, approval_id="2; rm -rf /"))
    fn.handle(headers, body, now=NOW)
    assert calls == []


def test_if_github_refuses_the_buttons_stay_and_the_clicker_is_told(monkeypatch, calls):
    monkeypatch.setattr(fn, "start_workflow", lambda wf, inputs: "GitHub refused (HTTP 403)")
    headers, body = signed(click(fn.APPROVE_ACTION))
    fn.handle(headers, body, now=NOW)
    note = calls[-1][1]
    assert note["response_type"] == "ephemeral" and "NOT approved" in note["text"] and "replace_original" in note
    assert note["replace_original"] is False


def test_reject_opens_a_reason_box_and_starts_nothing_yet(calls):
    headers, body = signed(click(fn.REJECT_ACTION))
    fn.handle(headers, body, now=NOW)
    assert github_calls(calls) == []
    url, payload, _ = calls[0]
    assert url == "https://slack.com/api/views.open" and payload["view"]["callback_id"] == fn.REJECT_VIEW
    assert json.loads(payload["view"]["private_metadata"])["approval_id"] == "2"


def reason_submit(reason, user=APPROVER):
    return {"type": "view_submission", "user": user,
            "view": {"callback_id": fn.REJECT_VIEW,
                     "private_metadata": json.dumps({"approval_id": "2", "response_url": "https://hooks.slack.test/resp"}),
                     "state": {"values": {"reason": {"value": {"value": reason}}}}}}


def test_reason_submit_starts_the_reject_workflow(calls):
    headers, body = signed(reason_submit("Wrong start date"))
    assert fn.handle(headers, body, now=NOW) == (200, "")
    (_, payload, _), = github_calls(calls)
    assert payload["inputs"] == {"approval_id": "2", "approver": "eli.moss (Slack U_APPROVER)", "reason": "Wrong start date"}


def test_an_empty_reason_is_refused_in_the_box(calls):
    headers, body = signed(reason_submit("   "))
    status, text = fn.handle(headers, body, now=NOW)
    assert json.loads(text)["response_action"] == "errors" and github_calls(calls) == []


def test_a_stranger_cannot_reject_through_the_box_either(calls):
    headers, body = signed(reason_submit("no", user=STRANGER))
    status, text = fn.handle(headers, body, now=NOW)
    assert "approver list" in text and github_calls(calls) == []


def test_no_secret_ever_appears_in_a_response(calls, monkeypatch):
    monkeypatch.setattr(fn, "start_workflow", lambda wf, inputs: "GitHub refused (HTTP 401)")
    for payload in (click(fn.APPROVE_ACTION), reason_submit("x")):
        headers, body = signed(payload)
        _, text = fn.handle(headers, body, now=NOW)
        sent = json.dumps([c[1] for c in calls]) + text
        assert "test-token" not in sent and SECRET not in sent and "xoxb-test" not in sent
