CREATE TABLE conversations (
  id text PRIMARY KEY,
  title text NOT NULL,
  created timestamptz NOT NULL DEFAULT now(),
  updated timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX conversations_updated ON conversations (updated DESC);

-- content = exact Gemini Content JSON (incl. thought signatures), ui = what the browser renders.
-- json, not jsonb: jsonb reorders keys, which would change the prompt prefix and miss Gemini's cache.
CREATE TABLE messages (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  conversation_id text NOT NULL REFERENCES conversations (id) ON DELETE CASCADE,
  role text NOT NULL CHECK (role IN ('user', 'model', 'tool')),
  content json NOT NULL,
  ui json NOT NULL,
  created timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX messages_conversation ON messages (conversation_id, id);

CREATE TABLE memories (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  text text NOT NULL UNIQUE,
  created timestamptz NOT NULL DEFAULT now()
);

-- status: draft (needs human approval) | enabled | disabled
CREATE TABLE extensions (
  id text PRIMARY KEY,
  kind text NOT NULL CHECK (kind IN ('skill', 'plugin')),
  name text NOT NULL UNIQUE,
  description text NOT NULL,
  spec json NOT NULL,
  status text NOT NULL CHECK (status IN ('draft', 'enabled', 'disabled')),
  created timestamptz NOT NULL DEFAULT now()
);

-- secret is encrypted; tools = pinned definitions; policies = {tool: allow|ask|block} set by the user
CREATE TABLE connectors (
  id text PRIMARY KEY,
  catalog text NOT NULL,
  slug text NOT NULL UNIQUE,
  name text NOT NULL,
  url text NOT NULL UNIQUE,
  auth text NOT NULL,
  access text NOT NULL,
  secret text NOT NULL,
  tools json NOT NULL DEFAULT '[]',
  policies json NOT NULL DEFAULT '{}',
  created timestamptz NOT NULL DEFAULT now()
);
