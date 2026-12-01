CREATE TABLE IF NOT EXISTS kakeibo.ai_receipt_batch (
    id UUID PRIMARY KEY,
    user_id TEXT NOT NULL,
    mime TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    checksum TEXT NOT NULL,
    object_version TEXT,
    status TEXT NOT NULL DEFAULT 'UPLOADING',
    attempt UUID,
    message TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (id, user_id)
);

CREATE INDEX IF NOT EXISTS ix_ai_receipt_batch_user
    ON kakeibo.ai_receipt_batch(user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS kakeibo.ai_receipt_candidate (
    id UUID PRIMARY KEY,
    batch_id UUID NOT NULL,
    user_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    region JSONB,
    receipt JSONB NOT NULL,
    warnings JSONB NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    revision INTEGER NOT NULL DEFAULT 0,
    receipt_id TEXT,
    FOREIGN KEY (batch_id, user_id) REFERENCES kakeibo.ai_receipt_batch(id, user_id),
    UNIQUE (batch_id, position)
);
