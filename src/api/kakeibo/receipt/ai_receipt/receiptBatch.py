# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT

"""原画像を残し、一画像の複数レシートを個別に確認・登録する。"""

import base64
import hashlib
import io
import json
import math
import os
from uuid import UUID, uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from PIL import Image, ImageOps

from src.api.kakeibo.receipt.ai_receipt.aiReceiptBase import AiReceiptBase
from src.api.kakeibo.receipt.ai_receipt.localReceiptImages import LOCAL_VERSION, MAX_BYTES, LocalReceiptImages
from src.api.kakeibo.receipt.ai_receipt.receiptAnalyzer import (
    GeminiReceiptAnalyzer, build_category_prompt, category_pairs, clean_json_text, loads_ai_json,
)
from src.api.kakeibo.receipt.new_receipt_registration.newReceiptRegistration import NewReceiptRegistration
from src.common.functions.response import response


MAX_PIXELS = 30_000_000
MAX_RECEIPTS = 8
IMAGE_FORMATS = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}

# 2026-12-03 Codex: 複数レシートの構造を Gemini に指定し、JSON の崩れを防ぐ。
TEXT_FIELD = {"type": "string"}
AMOUNT_FIELD = {"type": ["number", "null"]}
BATCH_RESPONSE_SCHEMA = {
    "type": "object",
    "required": ["partial", "receipts"],
    "properties": {
        "partial": {"type": "boolean"},
        "receipts": {
            "type": "array", "maxItems": MAX_RECEIPTS,
            "items": {
                "type": "object",
                "required": ["region", "receiptInfo"],
                "properties": {
                    "region": {"type": ["array", "null"], "minItems": 4, "maxItems": 4,
                               "items": {"type": "number"}},
                    "receiptInfo": {
                        "type": "object",
                        "required": ["receiptDetails"],
                        "properties": {
                            **{key: TEXT_FIELD for key in (
                                "invoiceRegistrationNumber", "supplierName", "storeName",
                                "receiptNo", "receiptDate", "receiptTime",
                            )},
                            "totalPrice": AMOUNT_FIELD,
                            "receiptDetails": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "required": ["itemName"],
                                    "properties": {
                                        **{key: TEXT_FIELD for key in (
                                            "itemName", "category1", "category2", "quantityEvidence",
                                        )},
                                        **{key: AMOUNT_FIELD for key in (
                                            "quantity", "unitPrice", "totalPrice", "discount",
                                        )},
                                    },
                                },
                            },
                        },
                    },
                },
            },
        },
    },
}


def valid_region(value):
    """補正後の画像に対する [左, 上, 右, 下] を検証する。"""
    if not isinstance(value, list) or len(value) != 4:
        return None
    if any(type(part) not in (float, int) or not math.isfinite(part) or not 0 <= part <= 1 for part in value):
        return None
    left, top, right, bottom = value
    return value if right - left >= 0.02 and bottom - top >= 0.02 else None


def repeated_region(region, previous):
    if not region or not previous:
        return False
    left, top, right, bottom = region
    x1, y1, x2, y2 = previous
    overlap = max(0, min(right, x2) - max(left, x1)) * max(0, min(bottom, y2) - max(top, y1))
    union = (right - left) * (bottom - top) + (x2 - x1) * (y2 - y1) - overlap
    return overlap / union > 0.85


def verified_image(raw, mime):
    """原画像は変更せず、EXIF補正した解析・プレビュー画像だけを生成する。"""
    with Image.open(io.BytesIO(raw)) as source:
        if source.format != IMAGE_FORMATS.get(mime) or source.width * source.height > MAX_PIXELS:
            raise ValueError("Unexpected image format or dimensions")
        image = ImageOps.exif_transpose(source).convert("RGB")
        image.thumbnail((2700, 2700), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        image.save(output, format="JPEG", quality=90)
        return output.getvalue()


def json_value(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def batch_prompt(categories):
    return """画像内の独立した日本のレシートを検出し、一枚につき一つの要素を返す。
別のレシートの商品、店舗、日付、合計を混ぜない。原稿にない情報を作らない。
レシートがなければ receipts は空配列。不鮮明、重なり、件数超過があれば partial を true にする。
最大8枚。各 region は画像に対する [左,上,右,下]（0〜1）、不明なら null。
通貨記号があるときはその直後の数値を価格として読み、前にある商品番号を価格や数量にしない。
印字された単価・明細額・合計を返し、消費税を足したり引いたりしない。数量の根拠がない場合は1。
分類に自信がない場合は その他 / 未分類。JSONオブジェクト以外は返さない。
日付は YYYY-MM-DD、時刻は HH:MM。不明な価格は null とする。
""" + build_category_prompt(categories)


def parse_candidates(ai_text, analyzer, categories):
    data = loads_ai_json(clean_json_text(ai_text))
    if not isinstance(data, dict) or not isinstance(data.get("receipts"), list):
        raise ValueError("Invalid batch response")
    raw = data["receipts"]
    results = []
    partial = data.get("partial") is True or len(raw) > MAX_RECEIPTS
    # 2026-12-02 Codex: 分類マスタが空でも、不明な品目を登録可能な未分類へ寄せる。
    if ("その他", "未分類") not in category_pairs(categories):
        categories = {**categories, "category2": [
            *(categories.get("category2") or []),
            {"category1Name": "その他", "category2Name": "未分類", "taxRate": 0.10},
        ]}
    for item in raw[:MAX_RECEIPTS]:
        if not isinstance(item, dict) or not isinstance(item.get("receiptInfo"), dict):
            partial = True
            continue
        region = valid_region(item.get("region"))
        if any(repeated_region(region, existing[0]) for existing in results):
            partial = True
            continue
        normalized = analyzer.normalize_ai_receipt(item["receiptInfo"], categories)
        warnings = normalized.get("reviewWarnings") or []
        if region is None:
            warnings = [*warnings, "レシートの位置を特定できません。原画像で確認してください。"]
            partial = True
        results.append((region, normalized["receiptInfo"], warnings))
    # 2026-12-01 Codex: 同じ段の小票を左から並べ、位置不明の結果は末尾に残す。
    results.sort(key=lambda item: (round(item[0][1] / 0.12), item[0][0]) if item[0] else (99, 0))
    return results, partial


class ReceiptBatch(AiReceiptBase):
    """HTTP受付とSQSワーカーで共通のバッチ状態を扱う。"""

    _schema_ready = False

    @property
    def bucket(self):
        return os.environ["AI_RECEIPT_IMAGE_BUCKET"]

    @property
    def s3(self):
        if not hasattr(self, "_s3"):
            self._s3 = boto3.client("s3", config=Config(signature_version="s3v4"))
        return self._s3

    def ensure_batch_schema(self):
        if not ReceiptBatch._schema_ready:
            self.database.execute(self.database.read_sql("CREATE_AI_RECEIPT_BATCH", location=__file__))
            self.database.connector.commit()
            ReceiptBatch._schema_ready = True

    def main(self, request_dict):
        user = self.require_user_id(request_dict)
        self.ensure_batch_schema()
        path = request_dict.get("batch_path", "").strip("/").split("/")
        method = request_dict.get("batch_method")
        body = request_dict.get("body") or {}
        try:
            if path == ["uploads"] and method == "POST":
                return self.create_upload(body, user)
            if path == ["analyses"] and method == "POST":
                return self.start(body, user)
            if path == ["analyses"] and method == "GET":
                return self.list_batches(user)
            if len(path) < 2:
                return response(404, {"errorMessage": "ページが見つかりません。"})
            batch = UUID(path[1])
            if path[0] == "images" and path[2:] == ["view"] and method == "GET":
                return self.view(batch, user)
            if path[0] == "analyses":
                if len(path) == 2 and method == "GET":
                    return self.detail(batch, user)
                if len(path) in (4, 5) and path[2] == "candidates":
                    candidate = UUID(path[3])
                    if len(path) == 4 and method == "PUT":
                        return self.change_candidate(batch, candidate, user, body, False)
                    if path[4:] == ["register"] and method == "POST":
                        return self.change_candidate(batch, candidate, user, body, True)
        except (ValueError, TypeError, KeyError):
            return response(400, {"errorMessage": "入力内容を確認してください。"})
        return response(404, {"errorMessage": "ページが見つかりません。"})

    def create_upload(self, body, user):
        mime, size, digest = body.get("mimeType"), body.get("sizeBytes"), body.get("checksum")
        try:
            decoded = base64.b64decode(digest, validate=True)
        except (TypeError, ValueError):
            decoded = b""
        if mime not in IMAGE_FORMATS or type(size) is not int or not 0 < size <= MAX_BYTES or len(decoded) != 32:
            return response(400, {"errorMessage": "20 MB 以下の JPEG、PNG、WebP を選択してください。"})
        image = uuid4()
        local = LocalReceiptImages.configured()
        if local:
            upload = {"url": local.url(image, "upload"), "method": "PUT", "fields": {}}
        else:
            fields = {"Content-Type": mime, "x-amz-checksum-algorithm": "SHA256", "x-amz-checksum-sha256": digest}
            upload = self.s3.generate_presigned_post(
                Bucket=self.bucket, Key=f"incoming/{image}", Fields=fields,
                Conditions=[*({key: value} for key, value in fields.items()), ["content-length-range", size, size]],
                ExpiresIn=300,
            )
        self.database.execute(
            """INSERT INTO kakeibo.ai_receipt_batch (id, user_id, mime, size_bytes, checksum)
               VALUES (%(id)s, %(user)s, %(mime)s, %(size)s, %(digest)s)""",
            {"id": image, "user": user, "mime": mime, "size": size, "digest": digest},
        )
        self.database.connector.commit()
        return response(201, {"imageId": str(image), "upload": upload})

    def find_batch(self, batch, user, lock=False):
        sql = """SELECT * FROM kakeibo.ai_receipt_batch WHERE id=%(id)s AND user_id=%(user)s"""
        rows = self.database.select(sql + (" FOR UPDATE" if lock else ""), {"id": batch, "user": user})
        return rows[0] if rows else None

    def start(self, body, user):
        batch = UUID(str(body.get("imageId") or ""))
        local = LocalReceiptImages.configured()
        with self.database.connector.transaction():
            row = self.find_batch(batch, user, lock=True)
            if not row:
                return response(404, {"errorMessage": "画像が見つかりません。"})
            version = row["object_version"]
            state = row["status"]
            if local:
                try:
                    local.read(batch, row)
                except (OSError, ValueError):
                    return response(409, {"errorMessage": "原画像を確認できません。再度取り込んでください。"})
                version = LOCAL_VERSION
            elif not version:
                source = f"incoming/{batch}"
                try:
                    head = self.s3.head_object(Bucket=self.bucket, Key=source, ChecksumMode="ENABLED")
                except ClientError:
                    return response(409, {"errorMessage": "画像の保存を確認できません。アップロードを再試行してください。"})
                if (head.get("ContentLength") != row["size_bytes"] or head.get("ContentType") != row["mime"]
                        or head.get("ChecksumSHA256") != row["checksum"] or not head.get("VersionId")):
                    return response(400, {"errorMessage": "画像のサイズまたはチェックサムが一致しません。"})
                # 2026-12-01 Codex: 一時アップロードが再送されても確定済み原画像は上書きしない。
                copied = self.s3.copy_object(
                    Bucket=self.bucket, Key=f"original/{batch}",
                    CopySource={"Bucket": self.bucket, "Key": source, "VersionId": head["VersionId"]},
                )
                version = copied["VersionId"]
            if state in {"UPLOADING", "FAILED"}:
                attempt = uuid4()
                self.database.execute(
                    """UPDATE kakeibo.ai_receipt_batch SET object_version=%(version)s, attempt=%(attempt)s,
                       status='QUEUED', message='', updated_at=now() WHERE id=%(id)s""",
                    {"id": batch, "version": version, "attempt": attempt},
                )
                state = "QUEUED"
            else:
                attempt = row["attempt"]
        self.database.connector.commit()
        if state == "QUEUED" and not local:
            try:
                boto3.client("sqs").send_message(
                    QueueUrl=os.environ["AI_RECEIPT_QUEUE_URL"],
                    MessageBody=json_value({"id": str(batch), "attempt": str(attempt), "user": user}),
                )
            except ClientError:
                return response(503, {"errorMessage": "画像は保存されました。解析の受付を再試行してください。"})
        return response(202, {"analysisId": str(batch), "status": state})

    def list_batches(self, user):
        rows = self.database.select(
            """SELECT id, status, updated_at FROM kakeibo.ai_receipt_batch
               WHERE user_id=%(user)s AND object_version IS NOT NULL
               ORDER BY updated_at DESC LIMIT 20""", {"user": user},
        )
        return response(200, {"analyses": [self.public_batch(row) for row in rows]})

    @staticmethod
    def public_batch(row):
        return {"analysisId": str(row["id"]), "status": row["status"], "updatedAt": row["updated_at"].isoformat()}

    def detail(self, batch, user):
        row = self.find_batch(batch, user)
        if not row or not row["object_version"]:
            return response(404, {"errorMessage": "解析が見つかりません。"})
        rows = self.database.select(
            """SELECT * FROM kakeibo.ai_receipt_candidate WHERE batch_id=%(id)s AND user_id=%(user)s ORDER BY position""",
            {"id": batch, "user": user},
        )
        return response(200, {**self.public_batch(row), "message": row["message"], "imageId": str(batch),
                              "receipts": [self.public_candidate(item) for item in rows]})

    @staticmethod
    def public_candidate(row):
        return {"candidateId": str(row["id"]), "position": row["position"], "region": row["region"],
                "receiptInfo": row["receipt"], "warnings": row["warnings"], "status": row["status"],
                "revision": row["revision"], "receiptId": row["receipt_id"]}

    def view(self, batch, user):
        row = self.find_batch(batch, user)
        if not row or not row["object_version"]:
            return response(404, {"errorMessage": "画像が見つかりません。"})
        local = LocalReceiptImages.configured()
        if local:
            if not local.path(batch).is_file():
                return response(404, {"errorMessage": "原画像がローカルにありません。"})
            return response(200, {"url": local.url(batch, "view")})
        url = self.s3.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": f"original/{batch}", "VersionId": row["object_version"],
                    "ResponseCacheControl": "private, no-store"},
            ExpiresIn=300,
        )
        return response(200, {"url": url})

    def change_candidate(self, batch, candidate, user, body, register):
        params = {"batch": batch, "candidate": candidate, "user": user}
        with self.database.connector.transaction():
            rows = self.database.select(
                """SELECT * FROM kakeibo.ai_receipt_candidate WHERE batch_id=%(batch)s AND id=%(candidate)s
                   AND user_id=%(user)s FOR UPDATE""", params,
            )
            if not rows:
                return response(404, {"errorMessage": "レシート候補が見つかりません。"})
            row = rows[0]
            if row["status"] == "SAVED":
                return response(200, self.public_candidate(row))
            if type(body.get("revision")) is not int or body["revision"] != row["revision"]:
                return response(409, {"errorMessage": "別の画面で変更されました。最新の内容を読み込んでください。"})
            receipt = body.get("receiptInfo", row["receipt"])
            if not isinstance(receipt, dict):
                raise ValueError("Invalid receipt")
            status = body.get("status", row["status"])
            if status not in {"PENDING", "EXCLUDED"}:
                raise ValueError("Invalid status")
            receipt_id = None
            if register:
                if status == "EXCLUDED" or receipt.get("needsTaxSelection") or str(receipt.get("taxFlag")) not in {"0", "1"}:
                    return response(400, {"errorMessage": "税区分とレシート内容を確認してください。"})
                created = NewReceiptRegistration(database=self.database).register_receipt(receipt, user)
                receipt_id = created["body"]["receiptId"]
                status = "SAVED"
            updated = self.database.select(
                """UPDATE kakeibo.ai_receipt_candidate SET receipt=%(receipt)s::jsonb, status=%(status)s,
                   receipt_id=%(receipt_id)s, revision=revision+1
                   WHERE id=%(candidate)s AND user_id=%(user)s RETURNING *""",
                {**params, "receipt": json_value(receipt), "status": status, "receipt_id": receipt_id},
            )[0]
        self.database.connector.commit()
        return response(200, self.public_candidate(updated))

    def process_job(self, job):
        self.ensure_batch_schema()
        batch, attempt, user = UUID(job["id"]), UUID(job["attempt"]), str(job["user"])
        params = {"id": batch, "attempt": attempt, "user": user}
        # 2026-12-01 Codex: キューの重複配信を排除し、タイムアウト後の再配信は受け入れる。
        rows = self.database.select(
            """UPDATE kakeibo.ai_receipt_batch SET status='PROCESSING', updated_at=now()
               WHERE id=%(id)s AND user_id=%(user)s AND attempt=%(attempt)s AND
                 (status='QUEUED' OR (status='PROCESSING' AND updated_at < now() - interval '2 minutes'))
               RETURNING *""", params,
        )
        self.database.connector.commit()
        if not rows:
            return
        row = rows[0]
        usage = None
        phase = "image"
        try:
            local = LocalReceiptImages.configured()
            if local:
                raw = local.read(batch, row)
            else:
                obj = self.s3.get_object(Bucket=self.bucket, Key=f"original/{batch}", VersionId=row["object_version"])
                with obj["Body"] as stream:
                    raw = stream.read(MAX_BYTES + 1)
            if len(raw) != row["size_bytes"] or base64.b64encode(hashlib.sha256(raw).digest()).decode() != row["checksum"]:
                raise ValueError("Invalid stored image")
            prepared = verified_image(raw, row["mime"])
            phase = "categories"
            categories = self.merge_categories(None, user)
            phase = "gemini"
            analyzer = GeminiReceiptAnalyzer(api_key=self.gemini_api_key, model=self.gemini_model, timeout=55)
            analyzer.api_retry_count = 1
            ai_text, usage = analyzer.generate_content(
                [{"text": batch_prompt(categories)}, {"inline_data": {
                    "mime_type": "image/jpeg", "data": base64.b64encode(prepared).decode(),
                }}], {"responseMimeType": "application/json", "responseJsonSchema": BATCH_RESPONSE_SCHEMA},
            )
            phase = "parse"
            candidates, partial = parse_candidates(ai_text, analyzer, categories)
        except Exception as error:
            self.database.rollback()
            self.logger.warning("AI batch analysis failed: phase=%s type=%s", phase, type(error).__name__)
            if usage:
                self.record_usage({"usage": usage}, 422, user)
            self.finish_job(params, "FAILED", "画像は保存済みです。解析を再試行してください。")
            return

        with self.database.connector.transaction():
            self.record_usage({"usage": usage}, 200, user)
            for index, (region, receipt, warnings) in enumerate(candidates, 1):
                self.mark_tax_decision_required({"receiptInfo": receipt})
                self.database.execute(
                    """INSERT INTO kakeibo.ai_receipt_candidate
                       (id, batch_id, user_id, position, region, receipt, warnings)
                       VALUES (%(candidate)s, %(id)s, %(user)s, %(position)s, %(region)s::jsonb,
                       %(receipt)s::jsonb, %(warnings)s::jsonb)""",
                    {**params, "candidate": uuid4(), "position": index, "region": json_value(region),
                     "receipt": json_value(receipt), "warnings": json_value(warnings)},
                )
            self.finish_job(params, "PARTIAL" if partial else "READY",
                            "すべてのレシートを読み取れなかった可能性があります。" if partial else
                            "" if candidates else "レシートを検出できませんでした。", commit=False)
        self.database.connector.commit()

    def finish_job(self, params, status, message, commit=True):
        self.database.execute(
            """UPDATE kakeibo.ai_receipt_batch SET status=%(status)s, message=%(message)s, updated_at=now()
               WHERE id=%(id)s AND user_id=%(user)s AND attempt=%(attempt)s""",
            {**params, "status": status, "message": message},
        )
        if commit:
            self.database.connector.commit()
