-- RAG knowledge base: documents, chunks (BM25 + vector), eval scores.
-- rag_evals holds scores only: never question/answer text or user ids.
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS lakebase_text;

CREATE TABLE IF NOT EXISTS documents (
    id       BIGSERIAL PRIMARY KEY,
    name     TEXT UNIQUE NOT NULL,
    sha256   TEXT UNIQUE NOT NULL,
    s3_key   TEXT NOT NULL,
    kind     TEXT NOT NULL CHECK (kind IN ('plain', 'structured')),
    title    TEXT NOT NULL,
    language TEXT,
    topics   TEXT[] NOT NULL DEFAULT '{}',
    chunks   INT NOT NULL,
    created  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS chunks (
    id          BIGSERIAL PRIMARY KEY,
    document_id BIGINT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    ord         INT NOT NULL,
    text        TEXT NOT NULL,
    context     TEXT,
    section     TEXT,
    page        INT,
    tsv         TSVECTOR NOT NULL,
    embedding   VECTOR(1024) NOT NULL,
    embed_model TEXT NOT NULL
);
-- BM25 corpus stats refresh only on VACUUM; the bot runs VACUUM ANALYZE after each ingest.
ALTER TABLE chunks SET (autovacuum_vacuum_insert_scale_factor = 0);
CREATE INDEX IF NOT EXISTS chunks_document ON chunks (document_id);
CREATE INDEX IF NOT EXISTS chunks_bm25 ON chunks USING lakebase_bm25 (tsv) WITH (default_limit = 20);
CREATE INDEX IF NOT EXISTS chunks_embedding ON chunks USING hnsw (embedding vector_cosine_ops);

CREATE TABLE IF NOT EXISTS rag_evals (
    id                BIGSERIAL PRIMARY KEY,
    created           TIMESTAMPTZ NOT NULL DEFAULT now(),
    chunk_ids         BIGINT[] NOT NULL,
    context_relevance REAL,
    groundedness      REAL,
    answer_relevance  REAL,
    top_relevance     REAL,
    retried           BOOLEAN NOT NULL,
    status            TEXT NOT NULL CHECK (status IN ('ok', 'low', 'skipped')),
    answer_model      TEXT,
    judge_model       TEXT,
    latency_ms        INT
);
