# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Home Kakeibo System Contributors

"""既存 Lambda API を Home Server の ASGI サービスで実行する。"""

import asyncio
import base64
import binascii
import hmac
import json
import logging
import os
import re
import uuid
from importlib import import_module
from ipaddress import ip_address, ip_network
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import psycopg
import yaml
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from psycopg.conninfo import conninfo_to_dict
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

TEMPLATE = Path(__file__).resolve().parents[2] / "template.yaml"
MAX_BODY_BYTES = 2 * 1024 * 1024
HTTP_METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH"}
EVENT_HEADERS = {"accept", "authorization", "content-type", "x-api-key"}
LAN_HOST = "192.168.0.172"
LAN_NETWORK = ip_network("192.168.0.0/24")
PUBLIC_SNAPSHOT_HOST = "kakeibo.donghomesys.dpdns.org"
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
SNAPSHOT_HANDLERS = frozenset({
    "app_settings_get", "budget_list", "budget_reference", "category1_list",
    "category2_list", "dashboard_layout_get", "income_list", "receipt_reference",
    "salary_category_list", "user_login", "user_logout", "user_me",
})
LOCAL_AI_HANDLERS = frozenset({
    "ai_receipt_analyze", "ai_receipt_usage", "ai_receipt_history", "ai_receipt_history_detail",
    "ai_receipt_history_final",
})
LOCAL_HOUSEHOLD_HANDLERS = frozenset({"childcare", "meal", "recurring_expenses_run_due"})
LOCAL_HOUSEHOLD_PROXY_PATHS = {
    "childcare": {"/childcare/{proxy+}"},
    "meal": {"/meal/{proxy+}", "/kitchen/{proxy+}"},
}
LOCAL_HOUSEHOLD_METHODS = ("GET", "POST", "PUT", "DELETE")
LOCAL_STORE_HANDLERS = frozenset({"supplier_by_invoice", "invoice_list", "invoice_update", "invoice_delete"})
LOCAL_LINKAGE_HANDLERS = frozenset({
    "auto_linkage_list", "auto_linkage_detail", "auto_linkage_update", "auto_linkage_delete",
    "auto_linkage_login", "auto_linkage_run", "expense_source_list", "expense_source_update",
    "gmail_oauth_start", "gmail_oauth_callback",
})
LOGGER = logging.getLogger(__name__)


def pilot_routes(template=TEMPLATE, enabled=PILOT_HANDLERS):
    """2026-12-03 Codex: SAM と API パスを共有し、検証済み対象だけ登録する。"""
    resources = yaml.load(template.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["Resources"]
    routes = {}
    for resource in resources.values():
        if resource.get("Type") != "AWS::Serverless::Function":
            continue
        properties = resource["Properties"]
        module = PurePosixPath(properties.get("CodeUri", "")).name
        if module not in enabled:
            continue
        for event in properties.get("Events", {}).values():
            if event.get("Type") != "HttpApi":
                continue
            settings = event["Properties"]
            method, path = settings["Method"], settings["Path"]
            methods = (method,)
            if module == "ai_receipt_analyze" and path == "/ai/receipt/v2/{proxy+}":
                path = "/ai/receipt/v2/{proxy:path}"
            # 2026-12-03 Codex: 育児・献立の ANY は業務で使う四つのメソッドだけに展開する。
            elif method == "ANY" and path in LOCAL_HOUSEHOLD_PROXY_PATHS.get(module, ()):
                path = path.removesuffix("{proxy+}") + "{proxy:path}"
                methods = LOCAL_HOUSEHOLD_METHODS
            for verb in methods:
                if (verb not in HTTP_METHODS
                        or not re.fullmatch(r"/[A-Za-z0-9_/{}/:-]+", path)
                        or (verb, path) in routes):
                    raise ValueError("Invalid or duplicate HTTP route in the SAM template")
                routes[verb, path] = module
    if set(routes.values()) != enabled:
        raise ValueError("Missing pilot handler in the SAM template")
    return routes


def _check_configuration():
    dsn = os.environ.get("KAKEIBO_DATABASE_URL", "")
    api_key = os.environ.get("KAKEIBO_API_KEY", "")
    signing_key = os.environ.get("KAKEIBO_JWT_SECRET", "")
    config = conninfo_to_dict(dsn)
    # 本番 Neon や誤った DB への接続を起動前に拒否する。
    preview = os.environ.get("KAKEIBO_LAN_PREVIEW_DIR")
    snapshot = os.environ.get("KAKEIBO_HOME_API_SNAPSHOT_DB")
    production = os.environ.get("KAKEIBO_HOME_PRODUCTION_DIR")
    # 2026-12-05 Codex: 本番は専用 DB と既存 Access 配下の画面を組み合わせる。
    if production and (preview or snapshot or os.environ.get("KAKEIBO_PUBLIC_SNAPSHOT_DIR")):
        raise ValueError("Production, snapshot and LAN preview cannot run together")
    if snapshot and (preview or not re.fullmatch(r"kakeibo_neon_[0-9]{8}_[0-9]{6}", snapshot)):
        raise ValueError("Snapshot API requires a private migrated database without LAN preview")
    if snapshot:
        expected = (snapshot, "kakeibo_home_api_snapshot")
    elif preview:
        expected = ("kakeibo_home_api_preview", "kakeibo_home_api_preview")
    elif production:
        expected = ("kakeibo_home_production", "kakeibo_home_production")
    else:
        expected = ("kakeibo_home_api_staging", "kakeibo_home_api",)
    if (not config.get("host", "").startswith("/") or config.get("hostaddr")
            or any("," in config.get(name, "") for name in ("host", "port"))
            or "service" in config or (config.get("dbname"), config.get("user")) != expected
            or os.environ.get("KAKEIBO_DATABASE_INITIALIZE") != "false"
            or len(api_key) < 32 or len(signing_key) < 32 or api_key == signing_key):
        raise ValueError("Home API requires its private staging database or designated database and distinct credentials")
    return dsn, api_key.encode(), Path(preview) if preview else None, snapshot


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


def _call_handler(handler, event, request_id):
    from src.common.base.base import transient_base_instances
    from src.common.database.factory import close_request_connections

    with transient_base_instances(), close_request_connections():
        return handler(event, SimpleNamespace(aws_request_id=request_id))


def _endpoint(handler, api_key, preview, working_slots, requires_export_token=False, requires_api_key=True):
    async def invoke(request: Request):
        if requires_api_key and not hmac.compare_digest(request.headers.get("x-api-key", "").encode(), api_key):
            return _json_error(403, "アクセスが許可されていません。")
        if requires_export_token:
            from src.common.auth_token import verify_token

            authorization = request.headers.get("authorization", "")
            if not authorization.lower().startswith("bearer ") or not verify_token(authorization[7:]).get("userId"):
                return _json_error(401, "ログインしてください。")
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

        if preview and request.url.path in {"/user/register", "/user/login"}:
            email = body.get("email") or body.get("username")
            if not isinstance(email, str) or not email.strip().lower().endswith("@example.invalid"):
                return _json_error(400, "プレビューでは example.invalid のテストアカウントを使用してください。")

        request_id = uuid.uuid4().hex
        try:
            async with working_slots:
                result = await run_in_threadpool(_call_handler, handler, _event(request, body), request_id)
            return _response(result)
        except (KeyError, TypeError, ValueError, binascii.Error, psycopg.Error) as exc:
            LOGGER.error("Home API failed: request_id=%s type=%s", request_id, type(exc).__name__)
            return _json_error(500, "処理に失敗しました。")
    return invoke


def create_app():
    """接続先と公開モードを検証して API を作成する。"""
    dsn, api_key, preview, snapshot = _check_configuration()
    production = os.environ.get("KAKEIBO_HOME_PRODUCTION_DIR")
    snapshot_dir = os.environ.get("KAKEIBO_PUBLIC_SNAPSHOT_DIR")
    public_dir = production or snapshot_dir
    if snapshot_dir and not snapshot:
        raise ValueError("The public Cloudflare route requires a read-only snapshot")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    working_slots = asyncio.Semaphore(2 if public_dir else 6)
    enabled = PILOT_HANDLERS
    home_linkage = bool(not snapshot and not preview and os.environ.get("KAKEIBO_HOME_LINKAGE") == "true")
    if home_linkage:
        from deploy.home_api.linkage_api import linkage_handler

        enabled |= LOCAL_LINKAGE_HANDLERS
        app.add_api_route("/auto-linkage-schedules", _endpoint(linkage_handler("list"), api_key, False, working_slots),
                          methods=["GET"])
        app.add_api_route("/auto-linkage-schedules/{connection_type}",
                          _endpoint(linkage_handler("save"), api_key, False, working_slots), methods=["PUT"])
    if not snapshot and not preview and os.environ.get("KAKEIBO_HOME_API_HOUSEHOLD") == "true":
        enabled |= LOCAL_HOUSEHOLD_HANDLERS | {"receipt_export"}
    if not snapshot and not preview and os.environ.get("KAKEIBO_SUPPLIER_LOGO_DIR"):
        _mount_supplier_logos(app)
        enabled |= LOCAL_STORE_HANDLERS
    if not snapshot and os.environ.get("KAKEIBO_RECEIPT_IMAGE_DIR"):
        from deploy.home_api.receipt_images import mount_receipt_images
        from src.api.kakeibo.receipt.ai_receipt.localReceiptImages import LocalReceiptImages

        mount_receipt_images(app, dsn, LocalReceiptImages.configured(), working_slots)
        enabled |= LOCAL_AI_HANDLERS

    @app.get("/healthz")
    def health():
        try:
            with psycopg.connect(dsn, connect_timeout=3) as conn:
                ready = conn.execute(
                    "SELECT to_regclass('kakeibo.receipt_info') IS NOT NULL "
                    "AND to_regclass('kakeibo.user_info') IS NOT NULL "
                    "AND (NOT %s OR current_setting('transaction_read_only') = 'on') "
                    "AND (NOT %s OR (current_setting('transaction_read_only') = 'off' "
                    "AND has_table_privilege(to_regclass('kakeibo.receipt_info'), 'INSERT')))",
                    (bool(snapshot), bool(production)),
                ).fetchone()[0]
        except psycopg.Error:
            ready = False
        if not ready:
            return _json_error(503, "データベースに接続できません。")
        mode = "production" if production else "snapshot-readonly" if snapshot else "preview" if preview else "staging"
        return JSONResponse({"ok": True, "mode": mode},
                            headers={"Cache-Control": "no-store"})

    for (method, path), module in pilot_routes(enabled=enabled).items():
        # 2026-12-03 Codex: 読み取り専用の復元 DB に書き込みルートを登録しない。
        if snapshot and module not in SNAPSHOT_HANDLERS:
            continue
        local_actions = {"auto_linkage_run": "run", "auto_linkage_list": "places", "auto_linkage_detail": "place",
                         "auto_linkage_update": "credentials", "auto_linkage_delete": "delete",
                         "gmail_oauth_start": "gmail_start"}
        handler = (linkage_handler(local_actions[module]) if home_linkage and module in local_actions else
                   import_module(f"lambda_api.{module}.lambda_handler").lambda_handler)
        # 2026-12-05 Codex: OAuth の戻りはブラウザー遷移のため、Access と既存 state 検証を使う。
        app.add_api_route(path, _endpoint(handler, api_key, preview is not None, working_slots,
                                         requires_export_token=module == "receipt_export",
                                         requires_api_key=module != "gmail_oauth_callback"), methods=[method])
    if preview:
        _mount_preview(app, preview, api_key)
    if public_dir:
        _mount_public_web(app, Path(public_dir), api_key, read_only=bool(snapshot))
    return app


def _mount_supplier_logos(app):
    from PIL.Image import DecompressionBombError
    from src.api.kakeibo.receipt.localSupplierLogos import LocalSupplierLogos

    storage = LocalSupplierLogos.configured()

    @app.get("/supplier-logos/{invoice}")
    def supplier_logo(invoice: str, expires: int = 0, signature: str = "", owner: str = ""):
        if not storage.accepts(invoice, expires, signature, owner):
            return _json_error(404, "画像が見つかりません。")
        try:
            data, media_type = storage.read(invoice, owner)
        except (OSError, ValueError, SyntaxError, DecompressionBombError):
            return _json_error(404, "画像が見つかりません。")
        return Response(data, media_type=media_type,
                        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


def _mount_preview(app, directory, api_key):
    """LAN では隔離 DB に接続する React 資産だけを提供する。"""
    index = directory / "index.html"
    if not index.is_file():
        raise ValueError("The LAN preview frontend is missing")
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[LAN_HOST])

    @app.middleware("http")
    async def restrict_lan(request, call_next):
        # プロキシヘッダーではなく、接続元を確認する。
        if request.client is None or ip_address(request.client.host) not in LAN_NETWORK:
            return _json_error(403, "LAN 内から接続してください。")
        return await call_next(request)

    app.mount("/assets", StaticFiles(directory=directory / "assets"), name="preview-assets")

    @app.get("/")
    def preview_index():
        return FileResponse(index, headers={"Cache-Control": "no-store"})

    @app.get("/config.js")
    def preview_config():
        config = json.dumps({"apiBaseUrl": f"http://{LAN_HOST}:18746", "apiKey": api_key.decode()})
        return Response(f"window.__KAKEIBO_CONFIG__ = {config};\n", media_type="text/javascript",
                        headers={"Cache-Control": "no-store"})


def _mount_public_web(app, directory, api_key, read_only):
    from deploy.home_api.cloudflare_access import AccessVerifier

    # 2026-12-03 Codex: Tunnel 内でも Access の署名と対象アプリを照合する。
    verifier = AccessVerifier(os.environ.get("KAKEIBO_CF_ACCESS_TEAM", ""),
                              os.environ.get("KAKEIBO_CF_ACCESS_AUD", ""))
    index = directory / "index.html"
    if not index.is_file():
        raise ValueError("The Home Server frontend is missing")
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[PUBLIC_SNAPSHOT_HOST])

    @app.middleware("http")
    async def require_access(request, call_next):
        token = request.headers.get("cf-access-jwt-assertion")
        if not await run_in_threadpool(verifier.permits, token):
            return _json_error(403, "アクセスが許可されていません。")
        response = await call_next(request)
        response.headers["Cache-Control"] = "private, no-store"
        return response

    app.mount("/assets", StaticFiles(directory=directory / "assets"), name="home-assets")

    @app.get("/")
    def public_index():
        return FileResponse(index)

    @app.get("/config.js")
    def public_config():
        config = json.dumps({"apiBaseUrl": f"https://{PUBLIC_SNAPSHOT_HOST}",
                             "apiKey": api_key.decode(), "readOnlySnapshot": read_only,
                             "homeLinkageSchedules": not read_only and os.environ.get("KAKEIBO_HOME_LINKAGE") == "true"})
        return Response(f"window.__KAKEIBO_CONFIG__ = {config};\n", media_type="text/javascript")
