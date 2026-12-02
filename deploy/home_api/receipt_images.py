"""2026-12-03 Codex: 署名済みチケットから元画像の取込と閲覧だけを提供する。"""

from uuid import UUID

import psycopg
from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse, Response
from PIL.Image import DecompressionBombError
from psycopg.rows import dict_row
from starlette.concurrency import run_in_threadpool

from src.api.kakeibo.receipt.ai_receipt.localReceiptImages import MAX_BYTES
from src.api.kakeibo.receipt.ai_receipt.receiptBatch import IMAGE_FORMATS, verified_image

PATH = "/ai/receipt/files/{image_id}"
HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


def lookup(dsn, image):
    with psycopg.connect(dsn, row_factory=dict_row) as connection:
        return connection.execute(
            """SELECT mime, size_bytes, checksum, object_version
                FROM kakeibo.ai_receipt_batch WHERE id = %s""", (image,),
        ).fetchone()


def _save(storage, image, raw, row):
    storage.verify(raw, row)
    verified_image(raw, row["mime"])
    storage.write(image, raw, row)


def mount_receipt_images(app, dsn, storage, working_slots):
    def unavailable():
        return JSONResponse({"errorMessage": "画像が見つかりません。"}, status_code=404, headers=HEADERS)

    @app.put(PATH)
    async def upload(image_id: UUID, request: Request, ticket: str = ""):
        if not storage.accepts(image_id, "upload", ticket):
            return unavailable()
        async with working_slots:
            row = await run_in_threadpool(lookup, dsn, image_id)
            if not row or row["object_version"] or row["mime"] not in IMAGE_FORMATS:
                return unavailable()
            if request.headers.get("content-type") != row["mime"]:
                return JSONResponse({"errorMessage": "画像形式が一致しません。"}, status_code=400, headers=HEADERS)
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > min(row["size_bytes"], MAX_BYTES):
                    return JSONResponse({"errorMessage": "画像が大きすぎます。"}, status_code=413, headers=HEADERS)
                raw.extend(chunk)
            try:
                await run_in_threadpool(_save, storage, image_id, bytes(raw), row)
            except (ValueError, OSError, DecompressionBombError):
                return JSONResponse({"errorMessage": "画像を保存できません。"}, status_code=400, headers=HEADERS)
        return Response(status_code=204, headers=HEADERS)

    @app.get(PATH)
    def view(image_id: UUID, ticket: str = ""):
        if not storage.accepts(image_id, "view", ticket):
            return unavailable()
        row = lookup(dsn, image_id)
        path = storage.path(image_id)
        if not row or not row["object_version"] or row["mime"] not in IMAGE_FORMATS:
            return unavailable()
        if path.is_symlink() or not path.is_file():
            return unavailable()
        return FileResponse(path, media_type=row["mime"], headers=HEADERS)
