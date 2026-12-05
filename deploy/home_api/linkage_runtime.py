"""2026-12-05 Codex: 既存の連携処理を家計簿の PostgreSQL と同じ環境で実行する。"""

import base64
import hashlib
import json
import os
from datetime import datetime, timedelta

from cryptography.fernet import Fernet

from deploy.home_api.linkage_store import JST, VERIFY_STATUSES
from src.api.kakeibo.settings.auto_linkage.autoLinkageBase import (
    AutoInput_Suica, AutoInput_TransportIc, SUPPORTED_PLACES, TRANSPORT_IC_CONNECTIONS,
)
from src.batch.kakeibo.auto_input_scheduler.autoInputScheduler import AutoInputScheduler
from src.common.api_utils import parse_json_object


SCHEDULED = ("BELC", "AMAZON", "ETC", "NITORI", "CAINZ", "MUJI", "GMAIL", "MERCARI_MARKET")
PLACES = {item["connectionType"]: item for item in SUPPORTED_PLACES}
LOCAL_SERVICES = set(SCHEDULED) | TRANSPORT_IC_CONNECTIONS


def runtime_available(service):
    if service == "GMAIL":
        return all(os.environ.get(name, "").strip() for name in (
            "GMAIL_OAUTH_CLIENT_ID", "GMAIL_OAUTH_CLIENT_SECRET", "GMAIL_OAUTH_REDIRECT_URI",
        ))
    if service == "MERCARI_MARKET":
        return os.environ.get("KAKEIBO_HOME_LINKAGE_BROWSER") == "true"
    return service in LOCAL_SERVICES


def feature_enabled(db, user_id):
    row = db.execute(
        """SELECT but_cat FROM kakeibo.setting_table WHERE cre_user_id=%s AND del_flag=0
           ORDER BY id DESC LIMIT 1""", (user_id,),
    ).fetchone()
    return bool(row and parse_json_object(row["but_cat"]).get("autoLinkageEnabled"))


def configured(db, user_id, service):
    if service == "GMAIL":
        return bool(db.execute(
            """SELECT 1 FROM kakeibo.gmail_oauth_token WHERE cre_user_id=%s AND del_flag=0
               AND nullif(refresh_token,'') IS NOT NULL LIMIT 1""", (user_id,),
        ).fetchone())
    row = db.execute(
        """SELECT nullif(login_id_1,'') IS NOT NULL AND nullif(login_pw_1,'') IS NOT NULL AS ready
           FROM kakeibo.auto_input_info WHERE cre_user_id=%s AND del_flag=0
             AND (connection_type=%s OR upper(sup_name)=%s) ORDER BY id DESC LIMIT 1""",
        (user_id, service, service),
    ).fetchone()
    return bool(row and row["ready"])


def ready(db, user_id, service):
    return runtime_available(service) and feature_enabled(db, user_id) and configured(db, user_id, service)


def cipher():
    key = os.environ["KAKEIBO_JWT_SECRET"].encode()
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"kakeibo-linkage/v1:" + key).digest()))


def seal(value):
    return cipher().encrypt(json.dumps(value, ensure_ascii=False).encode()).decode()


def open_sealed(value):
    return json.loads(cipher().decrypt(value.encode(), ttl=900)) if value else {}


def run_connector(job):
    service, user_id = job["connection_type"], job["user_id"]
    submitted = open_sealed(job["payload"].get("submitted"))
    action = "submit" if submitted else "scheduled" if job["scheduled"] else "start"
    if service == "MERCARI_MARKET":
        from src.batch.kakeibo.auto_input_scheduler.server_job_runner import ServerJobRunner

        previous = open_sealed(job["result"].get("_resume"))
        result = ServerJobRunner().browser_import(service, user_id, submitted, previous, job["id"])
        return 200, result
    if service == "SUICA":
        connector = AutoInput_Suica()
    elif service in TRANSPORT_IC_CONNECTIONS:
        connector = AutoInput_TransportIc(service)
    else:
        connector = AutoInputScheduler().batch_class_for(service)()
    result = connector.call(body={"action": action, **submitted}, headers={"x-kakeibo-user-id": user_id})
    return int(result.get("statusCode", 500)), result.get("body") or {}


def summarize(http_status, body):
    status = str(body.get("status") or "").upper()
    if status in VERIFY_STATUSES and body.get("challengeId"):
        try:
            seconds = min(max(int(body.get("expiresInSeconds") or 300), 1), 600)
        except (TypeError, ValueError):
            seconds = 300
        result = {"status": "OTP_REQUIRED" if status == "MFA_REQUIRED" else status,
                  "challengeId": str(body["challengeId"])[:100],
                  "message": "認証を完了すると取り込みを続けます。"}
        image = body.get("captchaImage")
        if status == "CAPTCHA_REQUIRED" and isinstance(image, str) and len(image) <= 250_000:
            result["captchaImage"] = image
        if body.get("storageState") and body.get("challengeUrl"):
            # ブラウザの認証状態は暗号化し、APIの応答に載せない。
            result["_resume"] = seal({key: body[key] for key in ("storageState", "challengeUrl")})
        return "AUTH_REQUIRED", result, datetime.now(JST) + timedelta(seconds=seconds)
    if not body or http_status >= 400 or body.get("ok") is False or status in {
        "FAILED", "ERROR", "LOGIN_FAILED", "CHALLENGE_REQUIRED", "SERVER_REQUIRED", "NOT_IMPLEMENTED",
    }:
        return "FAILED", {"message": "取り込めませんでした。ログイン情報や連携先の状態を確認してください。"}, None
    result = {"message": "取り込みが完了しました。"}
    for destination, keys in {
        "registeredCount": ("registeredCount", "registered"),
        "failedCount": ("failedCount", "failed"),
        "fetchedCount": ("fetchedCount", "totalFetched"),
        "insertedCount": ("insertedCount", "needToRegister"),
        "duplicateCount": ("duplicateCount", "alreadyRegistered"),
    }.items():
        count = next((body[key] for key in keys if type(body.get(key)) is int), None)
        if count is not None:
            result[destination] = count
    if result.get("failedCount"):
        result["message"] = f"{result.get('registeredCount', 0)}件登録、{result['failedCount']}件は登録できませんでした。"
        if not result.get("registeredCount"):
            return "FAILED", result, None
    return "COMPLETED", result, None
