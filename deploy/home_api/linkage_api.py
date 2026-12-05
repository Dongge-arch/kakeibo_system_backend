"""2026-12-05 Codex: 連携先ごとの設定・確認コード・履歴取り込みの入口。"""

from datetime import datetime

from psycopg.types.json import Jsonb

from deploy.home_api.linkage_runtime import (
    LOCAL_SERVICES, PLACES, SCHEDULED, configured, feature_enabled, ready, runtime_available, seal,
)
from deploy.home_api.linkage_store import JST, enqueue, expire_jobs, parse_schedule, public_job, save_schedule
from src.api.kakeibo.settings.auto_linkage.autoLinkageReference import AutoLinkageReference
from src.common.base import BaseRestApi
from src.common.functions.response import response


def error(status, message):
    return response(status, {"ok": False, "errorMessage": message})


class HomeLinkageApi(BaseRestApi):
    """認証済みの利用者だけに自分の連携設定とジョブを返す。"""

    def __init__(self):
        super().__init__(class_name=self.__class__.__name__)

    def main(self, request_dict):
        user = self.require_user_id(request_dict)
        db = self.database.connector
        body = request_dict["body"]
        action, service = body["_homeAction"], body.get("_homeConnection")
        if action == "gmail_start":
            if not runtime_available("GMAIL"):
                return error(503, "Home Server の Google OAuth 設定が必要です。")
            from src.api.kakeibo.settings.gmail_oauth.gmailOAuth import GmailOAuthStart

            return GmailOAuthStart().main(request_dict)
        if action == "places":
            return response(200, [local_place(row) for row in AutoLinkageReference().list_places(user)])
        if action == "place":
            return response(200, local_place(AutoLinkageReference().get_place({"connectionType": service}, user)))
        if action == "delete":
            if service not in LOCAL_SERVICES:
                return error(404, "対応していない連携先です。")
            service_api = AutoLinkageReference()
            result = service_api.delete_place({"connectionType": service}, user)
            conn = service_api.database.connector
            conn.execute(
                """UPDATE kakeibo.home_linkage_schedule SET enabled=FALSE, next_run_at=NULL
                   WHERE user_id=%s AND connection_type=%s""", (user, service),
            )
            conn.execute(
                """UPDATE kakeibo.home_linkage_job SET status='CANCELLED', payload='{}', result='{}', updated_at=now()
                   WHERE user_id=%s AND connection_type=%s AND status IN ('QUEUED','AUTH_REQUIRED')""",
                (user, service),
            )
            conn.commit()
            return response(200, result)
        if action == "credentials":
            if service not in LOCAL_SERVICES or not runtime_available(service):
                return error(409, "この連携先は家計簿本体でまだ利用できません。")
            # 旧環境のフラグを変更せず、スケジュールのON/OFFと認証情報を別々に保存する。
            service_api = AutoLinkageReference()
            current = service_api.find_row(service, user)
            result = service_api.update_place(
                {**body, "connectionType": service, "enabled": bool(current.get("enabled"))}, user,
            )
            service_api.database.connector.commit()
            return response(200, result)
        if action == "list":
            return response(200, self.schedules(db, user))
        if action == "save":
            if service not in SCHEDULED:
                return error(404, "予約実行に対応する連携先ではありません。")
            try:
                schedule = parse_schedule(body)
            except ValueError as exc:
                return error(400, str(exc))
            if schedule[0] and not ready(db, user, service):
                return error(409, "アプリ設定と連携先のログイン情報を確認してください。")
            save_schedule(db, user, service, *schedule)
            return response(200, {"ok": True})
        if service not in LOCAL_SERVICES or not runtime_available(service):
            return error(409, "この連携先は家計簿本体でまだ利用できません。")
        if not ready(db, user, service):
            return error(409, "アプリ設定と連携先のログイン情報を確認してください。")
        return self.job(db, user, service, body)

    @staticmethod
    def schedules(db, user):
        records = db.execute("SELECT * FROM kakeibo.home_linkage_schedule WHERE user_id=%s", (user,)).fetchall()
        by_service = {row["connection_type"]: row for row in records}
        latest = db.execute(
            """SELECT DISTINCT ON (connection_type) * FROM kakeibo.home_linkage_job
               WHERE user_id=%s ORDER BY connection_type, id DESC""", (user,),
        ).fetchall()
        recent = {row["connection_type"]: public_job(row) for row in latest}
        result = []
        for service in SCHEDULED:
            row = by_service.get(service, {})
            due = row.get("next_run_at")
            clock = row.get("local_time")
            result.append({
                "connectionType": service,
                "displayName": PLACES[service]["displayName"],
                "configured": configured(db, user, service),
                "available": runtime_available(service),
                "enabled": bool(row.get("enabled")),
                "cadence": row.get("cadence", "daily"),
                "time": clock.strftime("%H:%M") if clock else "00:00",
                "weekday": row.get("weekday"),
                "monthDay": row.get("month_day"),
                "nextRunAt": due.astimezone(JST).isoformat() if due else None,
                "job": recent.get(service),
            })
        return {"featureEnabled": feature_enabled(db, user), "schedules": result}

    @staticmethod
    def job(db, user, service, body):
        job_id = body.get("jobId")
        action = body.get("runAction") or "start"
        if action not in {"start", "submit"}:
            return error(400, "取り込み操作を確認してください。")
        if job_id is not None and (type(job_id) is not int or not 0 < job_id < 2**53):
            return error(400, "取り込み番号を確認してください。")
        if action == "submit" and job_id is None:
            return error(400, "確認コードを入力する取り込みを選んでください。")
        if job_id is None:
            expire_jobs(db)
            row = enqueue(db, user, service, scheduled=False)
            return response(202, public_job(row)) if row else error(409, "取り込みの状態を更新してください。")

        row = db.execute(
            """SELECT * FROM kakeibo.home_linkage_job WHERE id=%s AND user_id=%s AND connection_type=%s
               FOR UPDATE""", (job_id, user, service),
        ).fetchone()
        if not row:
            return error(404, "取り込みが見つかりません。")
        if action == "submit":
            code = body.get("verificationCode") or body.get("captcha")
            challenge = body.get("challengeId")
            if (row["status"] != "AUTH_REQUIRED" or not row["expires_at"] or row["expires_at"] <= datetime.now(JST)
                    or not challenge or challenge != row["result"].get("challengeId")):
                return error(409, "確認コードの有効期限または状態を確認してください。")
            if not isinstance(code, str) or not 1 <= len(code.strip()) <= 100:
                return error(400, "確認コードを入力してください。")
            payload = seal({"challengeId": challenge, "verificationCode": code.strip(), "captcha": code.strip()})
            row = db.execute(
                """UPDATE kakeibo.home_linkage_job SET status='QUEUED', payload=%s, updated_at=now()
                   WHERE id=%s RETURNING *""", (Jsonb({"submitted": payload}), job_id),
            ).fetchone()
        return response(200, public_job(row))


def local_place(row):
    service = row["connectionType"]
    available = runtime_available(service)
    result = {**row, "executionLocation": "server", "runtimeAvailable": available}
    if not available and service not in {"GMAIL"} and row.get("supportStatus") == "supported":
        result.update(supportStatus="planned", automationMode="planned",
                      setupMessage="この連携先の実サービス接続を確認中です。")
    if service == "GMAIL" and not available:
        result["setupMessage"] = "Home Server の Google OAuth 設定が必要です。"
    return result


def linkage_handler(action):
    def handler(event, context):
        service = (event.get("pathParameters") or {}).get("connection_type")
        body = {**event["body"], "_homeAction": action, "_homeConnection": service}
        return HomeLinkageApi().lambda_handler({**event, "body": body}, context)
    return handler
