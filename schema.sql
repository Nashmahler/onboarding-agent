-- One SQLite file. Dates are ISO strings (YYYY-MM-DD).
CREATE TABLE IF NOT EXISTS employees (
  id INTEGER PRIMARY KEY,
  candidate_id TEXT UNIQUE NOT NULL,   -- from the "offer accepted" event; prevents duplicates
  name TEXT NOT NULL,
  email TEXT NOT NULL,
  title TEXT NOT NULL,
  department TEXT NOT NULL,
  manager_name TEXT NOT NULL,
  manager_email TEXT NOT NULL,
  location TEXT NOT NULL,
  offer_accepted_date TEXT NOT NULL,
  start_date TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS onboarding_tasks (
  id INTEGER PRIMARY KEY,
  employee_id INTEGER NOT NULL REFERENCES employees(id),
  task TEXT NOT NULL,
  owner_role TEXT NOT NULL,            -- IT, Manager, People Ops, Payroll, New hire
  due_date TEXT NOT NULL,
  completed_date TEXT,                 -- NULL until done
  UNIQUE (employee_id, task)
);

CREATE TABLE IF NOT EXISTS approvals (
  id INTEGER PRIMARY KEY,
  employee_id INTEGER NOT NULL REFERENCES employees(id),
  kind TEXT NOT NULL,                  -- e.g. first_week_plan
  draft TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected', 'sent')),
  decided_by TEXT,
  decided_at TEXT,
  reason TEXT                          -- why a draft was rejected
);

CREATE TABLE IF NOT EXISTS runs_log (
  id INTEGER PRIMARY KEY,
  ran_at TEXT NOT NULL,
  step TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('ok', 'failed', 'skipped')),
  detail TEXT,
  alerted INTEGER NOT NULL DEFAULT 0   -- 1 once a failure was actually posted to Slack
);

-- Database-level guard. Even a direct edit with the sqlite3 tool can't skip approval.
-- (CREATE TRIGGER IF NOT EXISTS, so init_db also adds these to an older database file.)
CREATE TRIGGER IF NOT EXISTS approvals_only_approved_can_be_sent
BEFORE UPDATE OF status ON approvals
WHEN NEW.status = 'sent' AND OLD.status IS NOT 'approved'
BEGIN
  SELECT RAISE(ABORT, 'only an approved draft can be sent');
END;

-- A row also can't be created already 'sent', which would skip the UPDATE check.
CREATE TRIGGER IF NOT EXISTS approvals_cannot_start_sent
BEFORE INSERT ON approvals
WHEN NEW.status = 'sent'
BEGIN
  SELECT RAISE(ABORT, 'a new draft cannot start as sent');
END;

-- One Okta account per hire, created only by this agent. The audit trail for joiner and leaver steps.
-- status: 'staging' (row claimed, Okta call in progress), 'staged' (exists, can't sign in),
-- 'active' (start date reached), 'deactivated' (offboarded).
CREATE TABLE IF NOT EXISTS okta_accounts (
  id INTEGER PRIMARY KEY,
  employee_id INTEGER UNIQUE NOT NULL REFERENCES employees(id),
  okta_user_id TEXT,                   -- NULL only while 'staging'
  status TEXT NOT NULL CHECK (status IN ('staging', 'staged', 'active', 'deactivated')),
  okta_status TEXT,                    -- what Okta itself reports, e.g. STAGED, PROVISIONED
  staged_at TEXT,
  activated_at TEXT,
  deactivated_at TEXT,
  deactivated_by TEXT
);

-- Database-level guard: no Okta account for a hire whose plan was never approved and sent.
CREATE TRIGGER IF NOT EXISTS okta_needs_approved_plan
BEFORE INSERT ON okta_accounts
WHEN NOT EXISTS (SELECT 1 FROM approvals WHERE employee_id = NEW.employee_id AND status = 'sent')
BEGIN
  SELECT RAISE(ABORT, 'no Okta account without an approved and sent plan');
END;
