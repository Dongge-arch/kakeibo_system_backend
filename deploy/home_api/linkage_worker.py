"""2026-12-05 Codex: 家計簿サービスと同じ配布物で予約実行と取り込みを処理する。"""

import logging
import os
import time

import psycopg
from psycopg.rows import dict_row

from deploy.home_api.gateway import _check_configuration
from deploy.home_api.linkage_runtime import ready, run_connector, summarize
from deploy.home_api.linkage_store import claim_job, expire_jobs, finish_job, queue_due
from src.common.base.base import transient_base_instances
from src.common.database.factory import close_request_connections


LOGGER = logging.getLogger(__name__)
WORKER_LOCK = 74060219849903


def process_one(db, connector=run_connector):
    with db.transaction():
        expire_jobs(db)
        queue_due(db, ready)
        job = claim_job(db)
        if job and not ready(db, job["user_id"], job["connection_type"]):
            finish_job(db, job["id"], "CANCELLED", {}, None)
            return True
    if not job:
        return False
    try:
        with transient_base_instances(), close_request_connections():
            outcome = summarize(*connector(job))
    except Exception as exc:
        LOGGER.warning("Home linkage failed: provider=%s type=%s", job["connection_type"], type(exc).__name__)
        outcome = "FAILED", {"message": "取り込みに失敗しました。時間をおいて再実行してください。"}, None
    with db.transaction():
        finish_job(db, job["id"], *outcome)
    return True


def main():
    dsn, _, preview, snapshot = _check_configuration()
    if preview or snapshot or os.environ.get("KAKEIBO_HOME_LINKAGE") != "true":
        raise SystemExit("Home linkage requires an enabled writable Home Server database")
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        if not db.execute("SELECT pg_try_advisory_lock(%s) AS acquired", (WORKER_LOCK,)).fetchone()["acquired"]:
            raise SystemExit("The Home linkage worker is already running")
        # 途中終了した処理を自動再送せず、二重取り込みを避ける。
        db.execute(
            """UPDATE kakeibo.home_linkage_job SET status='FAILED', payload='{}',
               result='{"message":"前回の実行が中断されました。結果を確認して再実行してください。"}'
               WHERE status='RUNNING'""",
        )
        while True:
            if not process_one(db):
                time.sleep(3)


if __name__ == "__main__":
    main()
