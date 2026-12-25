-- Messages form a tree. A conversation shows the path from its leaf up to the root.
ALTER TABLE messages
  ADD COLUMN parent_id bigint REFERENCES messages (id) ON DELETE CASCADE,
  ADD COLUMN summary text NOT NULL DEFAULT '';   -- of everything up to and including this message on its path
CREATE INDEX messages_parent ON messages (parent_id);
ALTER TABLE conversations ADD COLUMN leaf_id bigint;

-- Before this, edited messages were marked 'replaced'. A message continued whatever was visible when it was written.
UPDATE messages m SET parent_id = (
  SELECT max(p.id) FROM messages p
  WHERE p.conversation_id = m.conversation_id AND p.id < m.id AND (p.replaced IS NULL OR p.replaced > m.created));
UPDATE conversations c SET leaf_id = (
  SELECT max(m.id) FROM messages m WHERE m.conversation_id = c.id AND m.replaced IS NULL);
UPDATE messages m SET summary = c.summary FROM conversations c WHERE c.summary <> '' AND m.id = c.summary_until;

-- An agent = instructions + model + allowed tools + connectors + its own documents.
CREATE TABLE agents (
  id text PRIMARY KEY,
  user_id text NOT NULL REFERENCES users (id) ON DELETE CASCADE,
  name text NOT NULL,
  description text NOT NULL DEFAULT '',
  instructions text NOT NULL DEFAULT '',
  model text NOT NULL,
  level text NOT NULL,
  tools json NOT NULL,                 -- names of tool groups
  connectors json NOT NULL DEFAULT '[]',
  created timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE conversations ADD COLUMN agent_id text REFERENCES agents (id) ON DELETE SET NULL;
ALTER TABLE schedules     ADD COLUMN agent_id text REFERENCES agents (id) ON DELETE SET NULL;
ALTER TABLE documents     ADD COLUMN agent_id text REFERENCES agents (id) ON DELETE CASCADE;
ALTER TABLE documents DROP CONSTRAINT documents_unique_file,
  ADD CONSTRAINT documents_unique_file UNIQUE NULLS NOT DISTINCT (user_id, project_id, agent_id, sha256);

-- Turns in progress only. After a restart they continue from here.
CREATE TABLE runs (
  id text PRIMARY KEY,
  conversation_id text NOT NULL UNIQUE REFERENCES conversations (id) ON DELETE CASCADE,
  args json NOT NULL,
  checkpoint json,                     -- a model answer whose tool calls are not all finished
  attempts int NOT NULL DEFAULT 1,
  created timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE approvals (
  id text PRIMARY KEY,
  run_id text NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
  call_index int NOT NULL,
  resumable boolean NOT NULL,          -- false: the tool had already started when it asked
  decision json,
  expires timestamptz NOT NULL
);
CREATE INDEX approvals_run ON approvals (run_id, call_index);
