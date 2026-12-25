-- 'local' is the only user while no login is configured. The first person who signs in takes it over,
-- together with everything created before there was a login.
CREATE TABLE users (
  id text PRIMARY KEY,
  name text NOT NULL DEFAULT '',
  email text NOT NULL DEFAULT '',            -- for display only, never used to decide who someone is
  instructions text NOT NULL DEFAULT '',
  created timestamptz NOT NULL DEFAULT now(),
  last_login timestamptz
);
INSERT INTO users (id, instructions) VALUES ('local', coalesce((SELECT value FROM settings WHERE key = 'instructions'), ''));

-- Who someone is: the subject given by one issuer. Several can lead to the same user.
CREATE TABLE identities (
  issuer text NOT NULL,
  subject text NOT NULL,
  provider text NOT NULL,
  email text NOT NULL DEFAULT '',
  user_id text NOT NULL REFERENCES users (id) ON DELETE CASCADE,
  created timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (issuer, subject)
);

-- Only a hash is stored: a copy of this table does not let anyone in.
CREATE TABLE sessions (
  token_hash text PRIMARY KEY,
  user_id text NOT NULL REFERENCES users (id) ON DELETE CASCADE,
  created timestamptz NOT NULL DEFAULT now(),
  expires timestamptz NOT NULL
);

-- The default keeps the previous version working during an update. Tests drop it, so that code which forgets
-- the owner fails there. A later migration can remove it.
ALTER TABLE conversations ADD COLUMN user_id text NOT NULL DEFAULT 'local' REFERENCES users (id) ON DELETE CASCADE;
ALTER TABLE memories      ADD COLUMN user_id text NOT NULL DEFAULT 'local' REFERENCES users (id) ON DELETE CASCADE;
ALTER TABLE extensions    ADD COLUMN user_id text NOT NULL DEFAULT 'local' REFERENCES users (id) ON DELETE CASCADE;
ALTER TABLE connectors    ADD COLUMN user_id text NOT NULL DEFAULT 'local' REFERENCES users (id) ON DELETE CASCADE;
ALTER TABLE projects      ADD COLUMN user_id text NOT NULL DEFAULT 'local' REFERENCES users (id) ON DELETE CASCADE;
ALTER TABLE documents     ADD COLUMN user_id text NOT NULL DEFAULT 'local' REFERENCES users (id) ON DELETE CASCADE;
ALTER TABLE schedules     ADD COLUMN user_id text NOT NULL DEFAULT 'local' REFERENCES users (id) ON DELETE CASCADE;

ALTER TABLE memories   DROP CONSTRAINT memories_text_key,   ADD UNIQUE (user_id, text);
ALTER TABLE extensions DROP CONSTRAINT extensions_name_key, ADD UNIQUE (user_id, name);
ALTER TABLE connectors DROP CONSTRAINT connectors_slug_key, DROP CONSTRAINT connectors_url_key,
  ADD UNIQUE (user_id, slug), ADD UNIQUE (user_id, url);
ALTER TABLE documents  DROP CONSTRAINT documents_unique_file,
  ADD CONSTRAINT documents_unique_file UNIQUE NULLS NOT DISTINCT (user_id, project_id, sha256);

DROP INDEX conversations_updated;
CREATE INDEX conversations_user ON conversations (user_id, updated DESC);
