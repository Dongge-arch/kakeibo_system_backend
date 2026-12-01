"""AIレシート解析Lambda。"""

from src.api.kakeibo.receipt.ai_receipt.analyze.aiReceiptAnalyze import AiReceiptAnalyze
import os
import json

from src.common.config import APP_CONFIG
from src.api.kakeibo.receipt.ai_receipt.receiptBatch import ReceiptBatch

AI_RECEIPT_CONFIG = APP_CONFIG.get("ai_receipt", {})
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY") or AI_RECEIPT_CONFIG.get("gemini_api_key", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL") or AI_RECEIPT_CONFIG.get("gemini_model", "gemini-2.5-flash-lite")

def lambda_handler(event, context):
    records = event.get("Records") or []
    if records and records[0].get("eventSource") == "aws:sqs":
        for record in records:
            ReceiptBatch(gemini_api_key=GEMINI_API_KEY, gemini_model=GEMINI_MODEL).process_job(json.loads(record["body"]))
        return None
    path = (event.get("pathParameters") or {}).get("proxy")
    if path is not None:
        api = ReceiptBatch(gemini_api_key=GEMINI_API_KEY, gemini_model=GEMINI_MODEL)
        body = event.get("body") or {}
        method = ((event.get("requestContext") or {}).get("http") or {}).get("method")
        try:
            body = json.loads(body) if isinstance(body, str) else body
        except ValueError:
            body = None
        result = (api.call(body=body, headers=event.get("headers"), batch_path=path,
                           batch_method=method, request_id=getattr(context, "aws_request_id", None))
                  if isinstance(body, dict) else
                  {"statusCode": 400, "body": {"errorMessage": "JSON の形式を確認してください。"}})
        # 2026-12-01 Codex: S3署名フォームのフィールド名は変換せずそのまま返す。
        return {"statusCode": result["statusCode"],
                "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
                "body": json.dumps(result["body"], ensure_ascii=False, default=str)}
    return AiReceiptAnalyze(gemini_api_key=GEMINI_API_KEY, gemini_model=GEMINI_MODEL).lambda_handler(event, context)
