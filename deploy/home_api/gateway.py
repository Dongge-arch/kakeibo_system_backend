# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Home Kakeibo System Contributors

"""既存 Lambda API を Home Server の検証用 ASGI サービスで実行する。"""

import base64
import binascii
import hmac
import json
import logging
import os
import re
import uuid
from importlib import import_module
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import psycopg
import yaml
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from psycopg.conninfo import conninfo_to_dict
from starlette.concurrency import run_in_threadpool

TEMPLATE = Path(__file__).resolve().parents[2] / "template.yaml"
MAX_BODY_BYTES = 2 * 1024 * 1024
HTTP_METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH"}
EVENT_HEADERS = {"accept", "authorization", "content-type", "x-api-key"}
PILOT_HANDLERS = frozenset({
    "app_settings_get", "app_settings_save", "budget_list", "budget_reference",
    "budget_registration", "budget_upsert", "category1_add", "category1_delete",
    "category1_list", "category2_add", "category2_delete", "category2_list",
    "dashboard_layout_get", "dashboard_layout_save", "default_categories_add",
    "income_create", "income_delete", "income_list", "income_update",
    "receipt_reference", "receipt_registration", "receipt_update_delete",
    "recurring_expenses_create", "recurring_expenses_delete", "recurring_expenses_list",
    "recurring_expenses_update", "salary_category_add", "salary_category_delete",
    "salary_category_list", "user_login", "user_logout", "user_me", "user_profile",
    "user_register",
})
LOGGER = logging.getLogger(__name__)


def pilot_routes(template=TEMPLATE):
    """2026-12-03 Codex: SAM と API パスを共有し、検証済み対象だけ登録する。"""
    resources = yaml.load(template.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["Resources"]
    routes = {}
    for resource in resources.values():
        if resource.get("Type") != "AWS::Serverless::Function":
            continue
        properties = resource["Properties"]
        module = PurePosixPath(properties.get("CodeUri", "")).name
        if module not in PILOT_HANDLERS:
            continue
        for event in properties.get("Events", {}).values():
            if event.get("Type") != "HttpApi":
                continue
            settings = event["Properties"]
            method, path = settings["Method"], settings["Path"]
            if (method not in HTTP_METHODS
                    or not re.fullmatch(r"/[A-Za-z0-9_/{}/-]+", path)
                    or (method, path) in routes):
                raise ValueError("Invalid or duplicate HTTP route in the SAM template")
            routes[method, path] = module
    if set(routes.values()) != PILOT_HANDLERS:
        raise ValueError("Missing pilot handler in the SAM template")
    return routes


def _check_configuration():
    dsn = os.environ.get("KAKEIBO_DATABASE_URL", "")
    api_key = os.environ.get("KAKEIBO_API_KEY", "")
    signing_key = os.environ.get("KAKEIBO_JWT_SECRET", "")
    config = conninfo_to_dict(dsn)
    # 本番 Neon や誤った DB への接続を起動前に拒否する。
    if (not config.get("host", "").startswith("/") or config.get("hostaddr")
            or any("," in config.get(name, "") for name in ("host", "port"))
            or "service" in config or config.get("user") != "kakeibo_home_api"
            or config.get("dbname") != "kakeibo_home_api_staging"
            or os.environ.get("KAKEIBO_DATABASE_INITIALIZE") != "false"
            or len(api_key) < 32 or len(signing_key) < 32 or api_key == signing_key):
        raise ValueError("Home API requires its private staging database and distinct credentials")
    return dsn, api_key.encode()


def _json_error(status, message):
    return JSONResponse({"errorMessage": message}, status, headers={"Cache-Control": "no-store"})


def _event(request, body):
    context = {
        "http": {"method": request.method, "path": request.url.path},
    }
    return {
        "version": "2.0",
        "rawPath": request.url.path,
        "rawQueryString": request.url.query,
        "requestContext": context,
        "headers": {k: v for k, v in request.headers.items() if k in EVENT_HEADERS},
        "queryStringParameters": dict(request.query_params),
        "pathParameters": request.path_params,
        "body": body,
        "isBase64Encoded": False,
    }


def _response(result):
    status = int(result["statusCode"])
    headers = {str(k).lower(): str(v) for k, v in (result.get("headers") or {}).items()}
    safe_headers = {"Cache-Control": "no-store"}
    for allowed in ("content-type", "content-disposition"):
        if allowed in headers:
            safe_headers[allowed] = headers[allowed]
    body = result.get("body")
    if status in (204, 304):
        return Response(status_code=status, headers=safe_headers)
    if result.get("isBase64Encoded"):
        return Response(base64.b64decode(body, validate=True), status_code=status, headers=safe_headers)
    if isinstance(body, str):
        return Response(body, status_code=status, headers=safe_headers, media_type="application/json")
    return JSONResponse(body, status_code=status, headers=safe_headers)


def _endpoint(handler, api_key):
    async def invoke(request: Request):
        if not hmac.compare_digest(request.headers.get("x-api-key", "").encode(), api_key):
            return _json_error(403, "アクセスが許可されていません。")
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > MAX_BODY_BYTES:
                return _json_error(413, "リクエストが大きすぎます。")
            raw.extend(chunk)
        try:
            body = json.loads(raw) if raw else {}
            if not isinstance(body, dict):
                raise ValueError()
        except (ValueError, UnicodeError):
            return _json_error(400, "JSON オブジェクトを入力してください。")

        request_id = uuid.uuid4().hex
        try:
            result = await run_in_threadpool(handler, _event(request, body), SimpleNamespace(aws_request_id=request_id))
            return _response(result)
        except (KeyError, TypeError, ValueError, binascii.Error, psycopg.Error) as exc:
            LOGGER.error("Home API failed: request_id=%s type=%s", request_id, type(exc).__name__)
            return _json_error(500, "処理に失敗しました。")
    return invoke


def create_app():
    """接続とルートを確認し、プレビュー用の API を作成する。"""
    dsn, api_key = _check_configuration()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    @app.get("/healthz")
    def health():
        try:
            with psycopg.connect(dsn, connect_timeout=3) as conn:
                ready = conn.execute(
                    "SELECT to_regclass('kakeibo.receipt_info') IS NOT NULL "
                    "AND to_regclass('kakeibo.user_info') IS NOT NULL"
                ).fetchone()[0]
        except psycopg.Error:
            ready = False
        if not ready:
            return _json_error(503, "検証用データベースに接続できません。")
        return JSONResponse({"ok": True, "mode": "staging"}, headers={"Cache-Control": "no-store"})

    for (method, path), module in pilot_routes().items():
        handler = import_module(f"lambda_api.{module}.lambda_handler").lambda_handler
        app.add_api_route(path, _endpoint(handler, api_key), methods=[method])
    return app
