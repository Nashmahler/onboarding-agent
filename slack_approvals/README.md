# Slack approval buttons

A small function on Vercel that receives clicks on the **Approve and send** and **Reject** buttons in Slack.

It doesn't touch the database or send anything itself. It checks the click, then starts the same GitHub Actions workflow as the GitHub buttons, so every approval still goes through `approvals.py` and the database trigger.

1. **Is it really Slack?** Every request must carry a valid Slack signature, made with the app's signing secret, and be less than 5 minutes old.
2. **Is this person allowed?** The clicker's Slack user id must be in `SLACK_APPROVER_IDS`. Anyone else gets a private "you're not on the approver list" note, and nothing changes.
3. **Who approved?** `decided_by` is saved as the Slack name plus the Slack user id (for example `eli.moss (Slack U012AB3CD)`). It comes from Slack, so it can't be typed in.
4. **No double clicks.** After a click, the buttons are replaced with a note. If two clicks still arrive, the second run is refused by the approval gate and alerted.

Reject opens a box that asks for a reason. An empty reason is refused.

## Settings (Vercel environment variables)

| Name | What it is |
|---|---|
| `SLACK_SIGNING_SECRET` | Slack app → Basic Information → Signing Secret |
| `SLACK_BOT_TOKEN` | Slack app → OAuth & Permissions → Bot User OAuth Token (only used to open the Reject reason box) |
| `SLACK_APPROVER_IDS` | Comma-separated Slack user ids allowed to approve |
| `GITHUB_TOKEN` | Fine-grained token for this repo only, with Actions read and write |

The Slack app's Interactivity Request URL is `https://<your-vercel-project>.vercel.app/api/slack`. Opening that URL in a browser shows a one-line health check.

If Vercel is down, the Approve and Reject workflows under GitHub Actions still work the same way.
