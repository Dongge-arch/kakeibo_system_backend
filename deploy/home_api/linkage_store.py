"""2026-12-05 Codex: 家計簿本番内のスケジュールと連携ジョブを管理する。"""

from calendar import monthrange
from datetime import datetime, time, timedelta
import re
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb


JST = ZoneInfo("Asia/Tokyo")
VERIFY_STATUSES = {"CAPTCHA_REQUIRED", "OTP_REQUIRED", "MFA_REQUIRED"}


def parse_schedule(data):
    cadence = data.get("cadence")
    clock = data.get("time")
    if cadence not in ("daily", "weekly", "monthly") or type(data.get("enabled")) is not bool:
        raise ValueError("自動取り込みの設定を確認してください。")
    if not isinstance(clock, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", clock):
        raise ValueError("実行時刻を 00:00〜23:59 で指定してください。")
    weekday = data.get("weekday") if cadence == "weekly" else None
    month_day = data.get("monthDay") if cadence == "monthly" else None
    if cadence == "weekly" and (type(weekday) is not int or not 0 <= weekday <= 6):
        raise ValueError("実行する曜日を選んでください。")
    if cadence == "monthly" and (type(month_day) is not int or not 1 <= month_day <= 31):
        raise ValueError("実行日は 1〜31 日から指定してください。")
    return data["enabled"], cadence, time.fromisoformat(clock), weekday, month_day


def next_run(now, cadence, clock, weekday=None, month_day=None):
    today = now.astimezone(JST).date()
    for offset in range(63):
        day = today + timedelta(days=offset)
        if cadence == "weekly" and day.weekday() != weekday:
            continue
        if cadence == "monthly" and day.day != min(month_day, monthrange(day.year, day.month)[1]):
            continue
        option = datetime.combine(day, clock, JST)
        if option > now:
            return option
    raise ValueError("次回の実行日を算出できません。")


def enqueue(db, user_id, service, scheduled):
    args = (user_id, service)
    row = db.execute(
        """INSERT INTO kakeibo.home_linkage_job (user_id, connection_type, scheduled)
           VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING *""", (*args, scheduled),
    ).fetchone()
    return row or db.execute(
        """SELECT * FROM kakeibo.home_linkage_job WHERE user_id=%s AND connection_type=%s
           AND status IN ('QUEUED','RUNNING','AUTH_REQUIRED')""", args,
    ).fetchone()


def expire_jobs(db):
    # 2026-12-05 Codex: 認証内容を破棄しても、再実行できるように期限切れの理由を残す。
    db.execute(
        """UPDATE kakeibo.home_linkage_job SET status='FAILED', payload='{}', result=%s, updated_at=now()
           WHERE status IN ('QUEUED','AUTH_REQUIRED') AND expires_at <= now()""",
        (Jsonb({"message": "確認コードの有効期限が切れました。取り込みを再実行してください。"}),),
    )


def public_job(row):
    if not row:
        return None
    status = row["status"]
    job = {"jobId": row["id"], "updatedAt": row["updated_at"].isoformat()}
    if status in {"QUEUED", "RUNNING"}:
        return {**job, "ok": True, "status": "SERVER_QUEUED", "message": "家計簿で取り込みを処理中です。"}
    if status == "CANCELLED":
        return {**job, "ok": False, "status": status, "message": "取り込みは実行されませんでした。"}
    if status == "AUTH_REQUIRED" and row["expires_at"] and row["expires_at"] <= datetime.now(JST):
        return {**job, "ok": False, "status": "FAILED", "message": "確認コードの有効期限が切れました。"}
    return {**job, "ok": status in {"COMPLETED", "AUTH_REQUIRED"}, "status": status,
            **{key: value for key, value in row["result"].items() if key != "_resume"}}


def save_schedule(db, user_id, service, enabled, cadence, clock, weekday, month_day):
    due = next_run(datetime.now(JST), cadence, clock, weekday, month_day) if enabled else None
    db.execute(
        """INSERT INTO kakeibo.home_linkage_schedule
           (user_id, connection_type, enabled, cadence, local_time, weekday, month_day, next_run_at)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (user_id, connection_type) DO UPDATE SET enabled=excluded.enabled,
             cadence=excluded.cadence, local_time=excluded.local_time, weekday=excluded.weekday,
             month_day=excluded.month_day, next_run_at=excluded.next_run_at""",
        (user_id, service, enabled, cadence, clock, weekday, month_day, due),
    )
    if not enabled:
        db.execute(
            """UPDATE kakeibo.home_linkage_job SET status='CANCELLED', payload='{}', result='{}', updated_at=now()
               WHERE user_id=%s AND connection_type=%s AND scheduled AND status IN ('QUEUED','AUTH_REQUIRED')""",
            (user_id, service),
        )
    return due


def queue_due(db, is_ready):
    now = datetime.now(JST)
    rows = db.execute(
        """SELECT * FROM kakeibo.home_linkage_schedule WHERE enabled AND next_run_at <= %s
           ORDER BY next_run_at LIMIT 25 FOR UPDATE SKIP LOCKED""", (now,),
    ).fetchall()
    for row in rows:
        user_id, service = row["user_id"], row["connection_type"]
        due = next_run(now, row["cadence"], row["local_time"], row["weekday"], row["month_day"])
        db.execute(
            """UPDATE kakeibo.home_linkage_schedule SET next_run_at=%s WHERE user_id=%s AND connection_type=%s""",
            (due, user_id, service),
        )
        if is_ready(db, user_id, service):
            enqueue(db, user_id, service, scheduled=True)


def claim_job(db):
    row = db.execute(
        """SELECT * FROM kakeibo.home_linkage_job WHERE status='QUEUED'
           ORDER BY scheduled, id LIMIT 1 FOR UPDATE SKIP LOCKED""",
    ).fetchone()
    if row:
        # 確認コードは実行に渡した時点でDBから消す。
        db.execute("UPDATE kakeibo.home_linkage_job SET status='RUNNING', payload='{}', updated_at=now() WHERE id=%s",
                   (row["id"],))
    return row


def finish_job(db, job_id, status, result, expires_at):
    db.execute(
        """UPDATE kakeibo.home_linkage_job SET status=%s, payload='{}', result=%s, expires_at=%s, updated_at=now()
           WHERE id=%s AND status='RUNNING'""", (status, Jsonb(result), expires_at, job_id),
    )
