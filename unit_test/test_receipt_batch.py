# -*- coding: utf-8 -*-
"""一画像の複数候補、原画像の整合性、個別確定の回帰試験。"""

import base64
import io
import json
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
import yaml
from PIL import Image

from src.api.kakeibo.receipt.ai_receipt.receiptAnalyzer import GeminiReceiptAnalyzer
from src.api.kakeibo.receipt.ai_receipt.receiptBatch import (
    BATCH_RESPONSE_SCHEMA, MAX_RECEIPTS, ReceiptBatch, parse_candidates, valid_region, verified_image,
)


def entry(name, region, amount):
    return {"region": region, "receiptInfo": {
        "supplierName": name, "totalPrice": amount,
        "receiptDetails": [{"itemName": name, "quantity": 99, "totalPrice": amount}],
    }}


def test_separate_store_and_amount_per_region():
    raw = json.dumps({"receipts": [
        entry("右店", [0.5, 0.02, 0.95, 0.9], 300.25),
        entry("左店", [0, 0.01, 0.45, 0.9], -123.45),
    ]})
    rows, partial = parse_candidates(raw, GeminiReceiptAnalyzer(), {})
    assert not partial
    assert [(receipt["supplierName"], receipt["totalPrice"]) for _, receipt, _ in rows] == [
        ("左店", -123.45), ("右店", 300.25),
    ]
    assert rows[1][1]["receiptDetails"][0]["quantity"] == 1
    assert all((item["category1"], item["category2"]) == ("その他", "未分類")
               for _, receipt, _ in rows for item in receipt["receiptDetails"])


def test_duplicate_and_unknown_region_are_not_reported_as_full_success():
    raw = json.dumps({"receipts": [entry("A", [0, 0, 1, 1], 500),
                                    entry("A", [0, 0, 1, 1], 500), entry("B", None, 700)]})
    rows, partial = parse_candidates(raw, GeminiReceiptAnalyzer(), {})
    assert partial and len(rows) == 2
    assert rows[1][0] is None and rows[1][2]
    assert valid_region([0, 0, 0, 1]) is None
    assert valid_region([0, 0, 0.5, float("nan")]) is None


def test_batch_schema_keeps_unknown_and_fractional_amounts():
    receipts = BATCH_RESPONSE_SCHEMA["properties"]["receipts"]
    item = receipts["items"]
    properties = item["properties"]
    assert set(item["required"]) == set(properties)
    assert "maxItems" not in receipts
    assert "null" in properties["region"]["type"]
    amounts = properties["receiptInfo"]["properties"]["receiptDetails"]["items"]["properties"]
    assert amounts["unitPrice"]["type"] == ["number", "null"]
    assert amounts["quantity"]["type"] == ["number", "null"]
    entries = [entry("A", None, 1.5) for _ in range(MAX_RECEIPTS + 1)]
    candidates, partial = parse_candidates(json.dumps({"receipts": entries}), GeminiReceiptAnalyzer(), {})
    assert partial and len(candidates) == MAX_RECEIPTS


def test_original_is_not_changed_by_preparation():
    buffer = io.BytesIO()
    Image.new("RGB", (72, 30)).save(buffer, format="PNG")
    original = buffer.getvalue()
    prepared = verified_image(original, "image/png")
    assert original.startswith(b"\x89PNG")
    assert prepared.startswith(b"\xff\xd8")
    with pytest.raises(ValueError):
        verified_image(original, "image/jpeg")


def make_api():
    api = object.__new__(ReceiptBatch)
    api.database = Mock()
    api.database.connector.transaction.return_value = nullcontext()
    api._s3 = Mock()
    return api


def test_upload_is_limited_to_exact_size_and_digest(monkeypatch):
    monkeypatch.setenv("AI_RECEIPT_IMAGE_BUCKET", "receipt-test")
    api = make_api()
    expected = base64.b64encode(bytes(32)).decode()
    api._s3.generate_presigned_post.return_value = {"url": "upload", "fields": {}}
    assert api.create_upload({"mimeType": "image/jpeg", "sizeBytes": 32, "checksum": expected}, "a")["statusCode"] == 201
    call = api._s3.generate_presigned_post.call_args.kwargs
    assert call["Key"].startswith("incoming/")
    assert call["Fields"]["x-amz-checksum-sha256"] == expected
    assert ["content-length-range", 32, 32] in call["Conditions"]
    assert api.create_upload({"mimeType": "image/svg+xml", "sizeBytes": 32, "checksum": expected}, "a")["statusCode"] == 400


def test_no_view_or_registration_without_ownership():
    api = make_api()
    api.database.select.return_value = []
    batch, candidate = uuid4(), uuid4()
    assert api.view(batch, "other")["statusCode"] == 404
    assert api.change_candidate(batch, candidate, "other", {}, True)["statusCode"] == 404
    api._s3.generate_presigned_url.assert_not_called()


def test_saved_candidate_retry_returns_existing_receipt():
    api = make_api()
    batch, candidate = uuid4(), uuid4()
    api.database.select.return_value = [{"id": candidate, "position": 1, "region": None, "receipt": {},
                                         "warnings": [], "status": "SAVED", "revision": 2, "receipt_id": "r1"}]
    result = api.change_candidate(batch, candidate, "a", {"revision": 1}, True)
    assert result["body"]["receiptId"] == "r1"
    assert api.database.select.call_count == 1


def test_batch_routes_do_not_catch_cors_preflight():
    # 2026-12-02 Codex: ANYだと未認証のブラウザーOPTIONSもJWT検証で拒否される。
    template = Path(__file__).resolve().parents[1] / "template.yaml"
    resources = yaml.load(template.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["Resources"]
    events = resources["AiReceiptAnalyzeFunction"]["Properties"]["Events"]
    methods = {
        event["Properties"]["Method"]
        for event in events.values()
        if event["Properties"].get("Path") == "/ai/receipt/v2/{proxy+}"
    }
    assert methods == {"GET", "POST", "PUT"}
