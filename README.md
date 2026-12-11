# Onboarding Agent

When a new hire accepts their offer, this agent starts onboarding right away: it creates the checklist with owners and due dates, drafts a first-week plan that the manager approves, posts a welcome in Slack, and flags anything overdue.

> Juniper Labs and everyone in `data/` are fictional. No real employee data.

**Live dashboard:** <https://nashmahler.github.io/onboarding-agent/> (a static page rebuilt from the demo database after every button click; it never calls an API and shows no emails or secrets).

## How it flows

![How it flows: offer accepted, checklist built in code, AI drafts a welcome saved as pending, a person approves or rejects, welcome sent to Slack; failures alert, overdue tasks are reported, and the dashboard updates every run](docs/flow.png)

Nothing reaches the new hire until a person approves. A rejected draft is saved with its reason and the next run drafts a fresh one.

## The rules and how each is enforced

| Rule | Where it is enforced |
|---|---|
| **A person approves anything sent to a person.** | Slack buttons only start the approval workflow after checking Slack's signature and the approver list. `send_approved` flips `approved -> sent` in one SQL statement that only matches an approved row. A database trigger refuses any other route to `sent`, even a hand edit with the `sqlite3` tool. |
| **Dates, counts and "overdue" come from code, never the model.** | Due dates are computed in Python (weekends and the company holidays in [data/holidays.yaml](data/holidays.yaml) are skipped); overdue, day-one and per-owner counts are SQL in [queries/](queries/). The model only writes the plan text. |
| **Every run is logged.** | `log_run` writes a `runs_log` row for each step before anything else happens. |
| **A failed step alerts someone.** | `log_run` raises the Slack alert for every `failed` row, so no failure can be logged without one. If the alert can't be delivered, a failed `slack alert` row is written. A given bad event file alerts only the first time; later failures are logged as `already alerted` and post nothing. |
| **At most 3 Claude calls per new hire.** | Each call reserves a `runs_log` row in one SQL statement that inserts only while fewer than 3 exist. A 4th is refused before any request is made. |
| **No account without an approved plan.** | `okta.stage` claims a row in `okta_accounts` before any Okta call, and a database trigger refuses that row unless the hire's plan is `sent`. Okta accounts are created with `activate=false` and every lifecycle call passes `sendEmail=false`, so Okta never emails anyone. |
| **No secrets in the repo.** | Keys live in a local `.env` or GitHub Actions secrets. The Slack URL is never printed or logged. Tests can't reach Slack or Claude (a global fixture makes any HTTP request raise). |

## How to run

```bash
pip install -r requirements.txt
python -m pytest
python -m onboarding_agent load data/sample_events
```

### Draft, approve, send

```bash
python -m onboarding_agent draft cand_1001
python -m onboarding_agent approve 1 --by "Eli Moss"      # or: reject 1 --by "Eli Moss" --reason "..."
python -m onboarding_agent send 1
```

`draft` writes a first-week plan and saves it as `pending`; nothing is sent. Only `approve` (by a named person) lets `send` deliver it, and `send` refuses anything that is pending, rejected or already sent. The plan comes from one Claude call using the key in `ONBOARDING_API_KEY` (set it in a local `.env` or your shell; never commit it). Without a key, a clearly labeled sample plan is saved instead. Delivery goes to Slack, or prints to the console if no webhook is set. See a real result in [examples/first_week_plan_maya.md](examples/first_week_plan_maya.md).

`load` reads every offer-accepted event in the folder, adds the new hire, and creates their onboarding tasks in a local SQLite file (`onboarding.db`, or pick one with `--db`). Running it again creates no duplicates. It prints one line per event, writes each result to `runs_log`, and exits with code 1 if any event failed (the sample folder includes one bad event on purpose).

### Finish a task, measure, and build the dashboard

```bash
python -m onboarding_agent complete cand_1001 --task "Add to payroll" --by "Pat"   # date set by the code
python -m onboarding_agent metrics                                                 # days to day-one done, overdue by owner
python -m onboarding_agent dashboard --out docs/index.html
```

## Approve from Slack

The "plan pending approval" message in Slack has **Approve and send** and **Reject** buttons. A click goes to a small function on Vercel ([slack_approvals/](slack_approvals/README.md)), which:

1. checks the request really came from Slack
2. checks the clicker is on the approver list
3. starts the same Approve or Reject workflow as the GitHub buttons

The approver is recorded from their Slack identity, not a typed name. The GitHub buttons stay as a backup.

Why GitHub buttons came first: a Slack button needs a public address that Slack can call, and GitHub Actions can't receive one. The first version needed no server, and every approval left a record in the repo's history. The People team works in Slack, though, so approvals moved there.

## Okta (joiner and leaver)

The agent manages each hire's Okta account through three states:

1. **Approved → staged.** When a manager approves the plan (in Slack or with the Approve button), the hire's Okta user is created as *staged*: it exists, but can't sign in, and nobody is emailed.
2. **Start date → active.** The daily **Okta sync** activates every staged account whose start date has arrived. The date check is code (`start_date <= today`), never the model.
3. **Offboard → deactivated.** The **Offboard** button deactivates a leaver's account and records who did it.

Safety: before creating a user, the agent looks them up in Okta by email, so running twice never makes a duplicate. It only activates or deactivates users it created (the ones in `okta_accounts`), never anyone else in the org. If Okta fails, the approval still stands: the failure is logged, alerted once in Slack, and retried by the next sync. Without `OKTA_ORG_URL` and `OKTA_API_TOKEN`, every Okta step is skipped and logged. The token is never logged; tests use a fake Okta.

**Free-plan demo setting:** Okta's free Integrator plan only accepts users on the org creator's email domain. Set the `OKTA_DEMO_MAILBOX` secret (your own email) and each fictional hire's Okta login becomes a plus address on it, e.g. `you+maya.chen@yourdomain.com`. Leave it unset at a real company and the hire's work email is used.

`okta_accounts` is the audit trail: the Okta user id, its state, and when (and by whom) each change happened.

## Slack

Set `ONBOARDING_SLACK_WEBHOOK` (an incoming-webhook URL) in your shell or a local `.env`; never commit it. Without it, every message prints to the console instead, so nothing here needs Slack to run.

| When | Message |
|---|---|
| A draft is saved | "Plan pending approval #N" with the hire, manager and the draft, labeled as not yet sent |
| `send` / `approve --send` on an approved draft | "Welcome to Juniper Labs, <name>" with the approved plan and the approver's name |
| Any step is logged as `failed` (first time per event file) | "Step failed: <step>" with the reason. The `runs_log` row is written first |
| `reject` | "Plan #N rejected by NAME: REASON" |
| `complete` | A short "task done" note with who marked it |
| `overdue --post` | The overdue report |

## Metrics (all SQL)

- **Days from offer accepted to all day-one tasks done** ([queries/days_to_day_one_done.sql](queries/days_to_day_one_done.sql)). A day-one task is one due on or before the start date. A hire shows "not yet" until every day-one task is done.
- **Overdue tasks by owner** ([queries/overdue_by_owner.sql](queries/overdue_by_owner.sql), plus [queries/overdue_tasks.sql](queries/overdue_tasks.sql) for the task list). A task is overdue when it is open and its due date is before today. Python picks "today" and passes it in.

## The buttons (GitHub Actions)

Add two repo secrets (Settings > Secrets and variables > Actions): `ONBOARDING_API_KEY` and `ONBOARDING_SLACK_WEBHOOK`. Then, under the Actions tab:

1. **Run onboarding**: loads `data/sample_events` and drafts a plan per hire (each posts "pending approval" to Slack). `cand_1005` is the planted failure: it is missing a start date, so it logs a failed row and posts an alert the first time. It also **reschedules open tasks**: due dates are recomputed with the current rules (including holidays), completed tasks are never changed, each change is logged in `runs_log` with the old and new date, and one Slack summary is posted when anything moved (nothing is posted when nothing changed). A hire who already has a plan waiting or sent is not drafted again, so no new Claude call is made. The run is green when every failure was logged and alerted; it goes red only for something unexpected (a crash, or an alert that could not be delivered).
2. **Approve**: inputs are the approval id (from the Slack message) and your name. It approves and sends the welcome to Slack.
3. **Reject**: inputs are the approval id, your name and a reason. It rejects a pending draft, saves the reason, and posts it to Slack. The next **Run onboarding** drafts a fresh plan for that hire (still within the 3-call cap).
4. **Overdue report**: posts the report to Slack.
5. **Complete task**: inputs are the candidate id, the exact task name and your name. It sets the completed date in code, logs it and posts a short note to Slack.
6. **Okta sync** (also daily): stages Okta accounts for approved hires and activates the ones whose start date has arrived. Needs the `OKTA_ORG_URL` and `OKTA_API_TOKEN` secrets.
7. **Offboard**: inputs are the candidate id and your name. It deactivates that hire's Okta account.

Every button then rebuilds `docs/index.html` and commits it together with the database.

**Where the database lives between runs:** a runner starts empty every time, so the SQLite file is committed to the repo at `data/demo/onboarding_demo.db`. Each workflow saves it back to `main` as `github-actions[bot]`, and the next run starts from it. The buttons share one concurrency group so two runs can't overwrite each other.

**Publishing the dashboard:** Settings > Pages > Build and deployment > Source: *Deploy from a branch* > Branch: `main`, folder `/docs` > Save.

## Known gaps

- **Okta accounts get no groups or apps yet.** Staging creates the user only; assigning department groups (and so apps) is the next step. Activation also doesn't set a password, so Okta shows the user as *Provisioned* until they set one.
- **Offboarding is a button, not an event.** Nothing listens for a termination event yet; someone presses Offboard.

- **Holidays are a hand-kept list.** `data/holidays.yaml` has only the Juniper Labs closures (Dec 24-25, Dec 31-Jan 1 for now); add a line for any other day. A task due on a holiday moves to the previous working day, which can be earlier than the nominal date.
- **Changed start dates are ignored.** If an offer-accepted event is replayed with a different start date, the existing employee and task due dates are kept (the inserts use `ON CONFLICT DO NOTHING`). It needs its own handling: update the employee and recompute due dates for tasks not yet done.
- **Retrying a failed send is manual.** If an approved plan fails to send (for example Slack is down), it goes back to `approved`; someone has to run `python -m onboarding_agent send <id>` against the pulled database.
- **The approver name is typed in the GitHub buttons.** Approving from Slack records the clicker's Slack identity and checks an approver list. The GitHub backup buttons (and Complete task) still take a typed name, so there the real control is who has write access to the repo.
- **Task completion is by exact name.** A typo is refused (and the valid names are listed), but there is no picker.

## What broke and how I fixed it

- **A task was due on Christmas Eve.** Priya's benefits enrollment landed on Dec 24 because only weekends were skipped. Due dates now also skip company holidays (previous working day), "Run onboarding" moves already-created open tasks, and the welcome checklist is rebuilt from the database when the plan is sent, so an approved plan can't show a stale date.

- **A reply cut off mid-plan was treated as fine.** Claude hit `max_tokens` and the half-written draft was saved as pending. Now a reply that stops at the limit is logged as failed, no approval row is saved, and `max_tokens` is higher.
- **A rejected draft blocked any new one.** After a rejection `draft` refused to make another. A new draft is now allowed after a rejection, with the 3-calls-per-hire cap counted in SQL so failed calls still use a slot.
- **The draft invented a job title for the manager.** A reviewer rejected plan 4 for it (the reason is saved and shown on the dashboard). I tightened the prompt: sign with the manager's name only, no invented titles, meetings or tools.
- **A queued workflow run read an old database.** A button clicked while another was running checked out the commit that was `main` at click time, so it missed the previous run's changes. The workflows now check out the latest `main`, and share one concurrency group.
- **Alerts repeated forever for the same bad file.** `cand_1005` alerted on every run. Now only the first failure of a given event file posts to Slack. If that first alert never reached Slack, the next failure alerts again.

## Status

Week 4 of my weekly builds. See [BUILD_PLAN.md](BUILD_PLAN.md).

More builds at [nashmahler.github.io/builds](https://nashmahler.github.io/builds).
