-- 2026-12-05 Codex: 旧AWSの実行状態とは分け、利用者が設定した本番スケジュールだけを実行する。
CREATE TABLE IF NOT EXISTS kakeibo.home_linkage_schedule (
    user_id TEXT NOT NULL,
    connection_type TEXT NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    cadence TEXT NOT NULL CHECK (cadence IN ('daily', 'weekly', 'monthly')),
    local_time TIME NOT NULL,
    weekday SMALLINT CHECK (weekday BETWEEN 0 AND 6),
    month_day SMALLINT CHECK (month_day BETWEEN 1 AND 31),
    next_run_at TIMESTAMPTZ,
    PRIMARY KEY (user_id, connection_type),
    CHECK ((weekday IS NOT NULL) = (cadence = 'weekly')),
    CHECK ((month_day IS NOT NULL) = (cadence = 'monthly')),
    CHECK (enabled = (next_run_at IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS kakeibo.home_linkage_job (
    id BIGSERIAL PRIMARY KEY,
    user_id TEXT NOT NULL,
    connection_type TEXT NOT NULL,
    scheduled BOOLEAN NOT NULL,
    status TEXT NOT NULL DEFAULT 'QUEUED'
        CHECK (status IN ('QUEUED', 'RUNNING', 'AUTH_REQUIRED', 'COMPLETED', 'FAILED', 'CANCELLED')),
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    result JSONB NOT NULL DEFAULT '{}'::jsonb,
    expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS home_linkage_job_active
ON kakeibo.home_linkage_job (user_id, connection_type)
WHERE status IN ('QUEUED', 'RUNNING', 'AUTH_REQUIRED');

CREATE INDEX IF NOT EXISTS home_linkage_job_latest
ON kakeibo.home_linkage_job (user_id, connection_type, id DESC);

CREATE INDEX IF NOT EXISTS home_linkage_schedule_due
ON kakeibo.home_linkage_schedule (next_run_at) WHERE enabled;
