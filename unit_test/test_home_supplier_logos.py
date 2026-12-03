"""2026-12-03 Codex: S3 には接続せず、署名済みの店舗画像だけを返すことを検証する。"""

import base64
import io
from urllib.parse import parse_qs, urlsplit

import pytest
from PIL import Image, UnidentifiedImageError

from src.api.kakeibo.receipt.localSupplierLogos import LocalSupplierLogos
from src.api.kakeibo.receipt.supplierLogoStorage import SupplierLogoStorage


INVOICE = "T1234567890123"
OWNER = "a" * 32


def test_supplier_logo_storage_uses_local_file_without_aws(monkeypatch, tmp_path):
    monkeypatch.setenv("KAKEIBO_SUPPLIER_LOGO_DIR", str(tmp_path))
    monkeypatch.setenv("KAKEIBO_JWT_SECRET", "x" * 40)
    monkeypatch.setenv("SUPPLIER_LOGO_S3_BUCKET", "not-used")
    monkeypatch.setattr(SupplierLogoStorage, "_client", lambda *_: pytest.fail("S3 is not used"))
    monkeypatch.setattr("src.api.kakeibo.receipt.supplierLogoStorage.get_current_user_id", lambda: OWNER)
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32)).save(buffer, "PNG")
    data = buffer.getvalue()

    store = SupplierLogoStorage()
    assert store.upload(INVOICE, "data:image/png;base64," + base64.b64encode(data).decode()) == INVOICE
    assert store.local.read(INVOICE, OWNER) == (data, "image/png")
    url = urlsplit(store.url_for(INVOICE))
    token = parse_qs(url.query)
    expires, signature = int(token["expires"][0]), token["signature"][0]
    assert url.path == f"/supplier-logos/{INVOICE}"
    assert store.local.accepts(INVOICE, expires, signature, OWNER)
    assert not store.local.accepts(INVOICE, expires - 1, signature, OWNER)
    assert not store.local.accepts("T1234567890124", expires, signature, OWNER)
    assert not store.local.accepts(INVOICE, expires, signature, "b" * 32)
    assert store.local.url(INVOICE, "b" * 32) == ""
    assert store.url_for("../" + INVOICE) == ""


def test_local_logos_reject_invalid_and_active_content(tmp_path):
    store = LocalSupplierLogos(tmp_path, "x" * 40)
    with pytest.raises(UnidentifiedImageError):
        store.write(INVOICE, b'<svg xmlns="http://www.w3.org/2000/svg"/>')
    assert store.write("../../other", b"ignored") == ""
    assert store.url(INVOICE) == ""
