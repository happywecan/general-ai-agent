CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE documents (
  id text PRIMARY KEY,
  name text NOT NULL,
  sha256 text NOT NULL UNIQUE,
  bytes bigint NOT NULL,
  status text NOT NULL DEFAULT 'processing' CHECK (status IN ('processing', 'ready', 'failed')),
  attempts int NOT NULL DEFAULT 0,
  error text NOT NULL DEFAULT '',
  chunks int NOT NULL DEFAULT 0,
  embedding_model text NOT NULL,   -- vectors from different models must never be compared
  created timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE chunks (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  document_id text NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
  position int NOT NULL,
  page int,
  text text NOT NULL,
  embedding vector(768) NOT NULL,
  search tsvector NOT NULL,
  UNIQUE (document_id, position)
);
CREATE INDEX chunks_embedding ON chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX chunks_search ON chunks USING gin (search);
