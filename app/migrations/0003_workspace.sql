CREATE TABLE projects (
  id text PRIMARY KEY,
  name text NOT NULL,
  instructions text NOT NULL DEFAULT '',
  created timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE settings (
  key text PRIMARY KEY,
  value text NOT NULL
);

-- summary covers every message up to and including summary_until
ALTER TABLE conversations
  ADD COLUMN project_id text REFERENCES projects (id) ON DELETE SET NULL,
  ADD COLUMN summary text NOT NULL DEFAULT '',
  ADD COLUMN summary_until bigint NOT NULL DEFAULT 0;

-- set when the user edits a message or regenerates an answer: hidden, but not lost
ALTER TABLE messages ADD COLUMN replaced timestamptz;

-- NULL = available in every conversation
ALTER TABLE documents ADD COLUMN project_id text REFERENCES projects (id) ON DELETE CASCADE;
ALTER TABLE documents DROP CONSTRAINT documents_sha256_key;
ALTER TABLE documents ADD CONSTRAINT documents_unique_file UNIQUE NULLS NOT DISTINCT (project_id, sha256);

-- first_run fixes the time of day, weekday and day of the month of every later run
CREATE TABLE schedules (
  id text PRIMARY KEY,
  title text NOT NULL,
  prompt text NOT NULL,
  repeat text NOT NULL CHECK (repeat IN ('once', 'daily', 'weekdays', 'weekly', 'monthly')),
  first_run timestamptz NOT NULL,
  next_run timestamptz NOT NULL,
  last_run timestamptz,
  enabled boolean NOT NULL DEFAULT true,
  model text NOT NULL,
  level text NOT NULL,
  connectors json NOT NULL DEFAULT '[]',
  project_id text REFERENCES projects (id) ON DELETE SET NULL,
  conversation_id text REFERENCES conversations (id) ON DELETE SET NULL,
  created timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX schedules_due ON schedules (next_run) WHERE enabled;

-- A read-only copy: later messages stay private until the user updates the share.
CREATE TABLE shares (
  token text PRIMARY KEY,
  conversation_id text NOT NULL UNIQUE REFERENCES conversations (id) ON DELETE CASCADE,
  snapshot json NOT NULL,
  updated timestamptz NOT NULL DEFAULT now()
);
