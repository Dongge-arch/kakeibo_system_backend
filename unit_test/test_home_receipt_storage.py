"""ローカル原画像・認証の置き換えを検証する。"""

import base64
import hashlib
import io
from uuid import uuid4

import pytest
from PIL import Image

from src.api.kakeibo.receipt.ai_receipt.localReceiptImages import LocalReceiptImages
from src.common.password_storage import PREFIX, derive_password, verify_password


def test_hash_storage_and_legacy_upgrade_compatibility():
    password = "long-fixture-password"
    digest, salt = derive_password(password)
    assert salt.startswith(PREFIX) and digest != password
    assert derive_password(password) != (digest, salt)
    assert verify_password(password, "", digest, salt)
    assert not verify_password(digest, digest, digest, salt)
    assert verify_password(password, "", password, "")
    old_salt = "old-format"
    old_hash = hashlib.pbkdf2_hmac("sha256", password.encode(), old_salt.encode(), 120_000).hex()
    assert verify_password(password, "", old_hash, old_salt)
    assert not verify_password(old_hash, "", old_hash, old_salt)


def test_signed_ticket_is_bound_to_image_operation_and_expiry(tmp_path, monkeypatch):
    monkeypatch.setattr("src.api.kakeibo.receipt.ai_receipt.localReceiptImages.time.time", lambda: 1000)
    storage = LocalReceiptImages(tmp_path, "test-key-" * 6)
    image = uuid4()
    ticket = storage.url(image, "upload").split("=", 1)[-1]
    assert storage.accepts(image, "upload", ticket)
    assert not storage.accepts(image, "view", ticket)
    assert not storage.accepts(uuid4(), "upload", ticket)
    monkeypatch.setattr("src.api.kakeibo.receipt.ai_receipt.localReceiptImages.time.time", lambda: 1301)
    assert not storage.accepts(image, "upload", ticket)


def test_local_image_replay_does_not_overwrite_original(tmp_path):
    storage = LocalReceiptImages(tmp_path, "test-key-" * 6)
    image = uuid4()
    data = b"fixture-data"
    row = {"size_bytes": len(data), "checksum": base64.b64encode(hashlib.sha256(data).digest()).decode()}
    storage.write(image, data, row)
    storage.write(image, data, row)
    assert storage.read(image, row) == data
    other = b"fixture-test"
    forged_row = {"size_bytes": len(other), "checksum": base64.b64encode(hashlib.sha256(other).digest()).decode()}
    with pytest.raises(ValueError):
        storage.write(image, other, forged_row)
    assert list(tmp_path.iterdir()) == [storage.path(image)]
    assert storage.read(image, row) == data


def test_local_image_http_contract(tmp_path, monkeypatch):
    test_client = pytest.importorskip("fastapi.testclient")
    from asyncio import Semaphore
    from fastapi import FastAPI
    from deploy.home_api import receipt_images

    storage = LocalReceiptImages(tmp_path, "test-key-" * 6)
    image = uuid4()
    stream = io.BytesIO()
    Image.new("RGB", (8, 8)).save(stream, format="PNG")
    raw = stream.getvalue()
    row = {"size_bytes": len(raw), "checksum": base64.b64encode(hashlib.sha256(raw).digest()).decode(),
           "mime": "image/png", "object_version": None}
    monkeypatch.setattr(receipt_images, "lookup", lambda dsn, img: row if img == image else None)
    app = FastAPI()
    receipt_images.mount_receipt_images(app, "", storage, Semaphore(2))
    client = test_client.TestClient(app)
    upload, view = storage.url(image, "upload"), storage.url(image, "view")
    assert client.put(upload, content=raw, headers={"content-type": "image/jpeg"}).status_code == 400
    assert client.put(view, content=raw, headers={"content-type": "image/png"}).status_code == 404
    assert client.put(upload, content=raw + b"x", headers={"content-type": "image/png"}).status_code == 413
    assert client.put(upload, content=raw, headers={"content-type": "image/png"}).status_code == 204
    assert client.get(view).status_code == 404
    row["object_version"] = "local-v1"
    result = client.get(view)
    assert result.content == raw and result.headers["cache-control"] == "private, no-store"
    assert client.put(upload, content=raw, headers={"content-type": "image/png"}).status_code == 404
