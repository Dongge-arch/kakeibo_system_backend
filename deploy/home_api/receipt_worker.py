"""2026-12-03 Codex: PostgreSQL の永続キューを一つのローカルプロセスで処理する。"""

import logging
import os
import time

import psycopg

from deploy.home_api.gateway import _check_configuration
from src.api.kakeibo.receipt.ai_receipt.localReceiptImages import LOCAL_VERSION, LocalReceiptImages
from src.api.kakeibo.receipt.ai_receipt.receiptBatch import ReceiptBatch
from src.common.base.base import transient_base_instances
from src.common.database.factory import close_request_connections

LOGGER = logging.getLogger(__name__)
WORKER_LOCK = 74060219849902


def process_next(dsn, with_batch):
    with psycopg.connect(dsn) as connection:
        job = connection.execute(
            """SELECT id::text, attempt::text, user_id
               FROM kakeibo.ai_receipt_batch
               WHERE object_version=%s AND attempt IS NOT NULL AND
                 (status='QUEUED' OR (status='PROCESSING' AND updated_at < now() - interval '2 minutes'))
               ORDER BY updated_at, id LIMIT 1""", (LOCAL_VERSION,),
        ).fetchone()
    if job is None:
        return False
    with transient_base_instances(), close_request_connections():
        with_batch().process_job({"id": job[0], "attempt": job[1], "user": job[2]})
    return True


def main():
    dsn, _, preview, snapshot = _check_configuration()
    key = os.environ.get("GEMINI_API_KEY")
    if preview or snapshot or not LocalReceiptImages.configured() or not key:
        raise SystemExit("A writable local database, local image directory, and Gemini key are required")
    model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash-lite")

    def batch():
        return ReceiptBatch(gemini_api_key=key, gemini_model=model)

    with psycopg.connect(dsn, autocommit=True) as owner:
        if not owner.execute("SELECT pg_try_advisory_lock(%s)", (WORKER_LOCK,)).fetchone()[0]:
            raise SystemExit("The local AI receipt worker is already running")
        while True:
            try:
                # 接続が失われたら systemd の再起動でロックを取り直す。
                owner.execute("SELECT 1")
                if not process_next(dsn, batch):
                    time.sleep(2)
            except psycopg.Error:
                LOGGER.warning("Local AI queue temporarily unavailable")
                if owner.closed or owner.broken:
                    raise
                time.sleep(5)


if __name__ == "__main__":
    main()
