"""2026-12-03 Codex: 店舗画像を外部ストレージなしで保存し、短時間の署名 URL で配信する。"""

import hashlib
import hmac
import io
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import urlencode

from PIL import Image


INVOICE = re.compile(r"[TA][0-9]{13}")
OWNER = re.compile(r"[a-z0-9]{32}")
MAX_BYTES = 2 * 1024 * 1024
CONTENT_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp", "GIF": "image/gif"}


class LocalSupplierLogos:
    def __init__(self, directory, key):
        self.directory = Path(directory)
        if not self.directory.is_absolute() or not self.directory.is_dir() or len(key) < 32:
            raise ValueError("Local supplier logos require a private directory and signing key")
        self.key = key.encode()

    @classmethod
    def configured(cls):
        directory = os.environ.get("KAKEIBO_SUPPLIER_LOGO_DIR")
        return cls(directory, os.environ.get("KAKEIBO_JWT_SECRET", "")) if directory else None

    def path(self, invoice, owner=""):
        if not INVOICE.fullmatch(invoice) or (owner and not OWNER.fullmatch(owner)):
            return None
        return self.directory / (f"{owner}-{invoice}" if owner else invoice)

    def _signature(self, invoice, expires, owner):
        message = f"supplier-logo/v1:{invoice}:{expires}:{owner}".encode()
        return hmac.new(self.key, message, hashlib.sha256).hexdigest()

    def url(self, invoice, owner=""):
        # 2026-12-03 Codex: 画像の差し替えはアカウント単位。移行済みの店舗画像は共通の既定値。
        path = self.path(invoice, owner)
        if owner and (not path or path.is_symlink() or not path.is_file()):
            owner = ""
            path = self.path(invoice)
        if not path or path.is_symlink() or not path.is_file():
            return ""
        expires = int(time.time()) + 300
        query = urlencode({"expires": expires, "signature": self._signature(invoice, expires, owner), "owner": owner})
        return f"/supplier-logos/{invoice}?{query}"

    def accepts(self, invoice, expires, signature, owner=""):
        if not self.path(invoice, owner) or len(signature) != 64 or not signature.isascii():
            return False
        if not int(time.time()) <= expires <= int(time.time()) + 300:
            return False
        return hmac.compare_digest(signature, self._signature(invoice, expires, owner))

    @staticmethod
    def content_type(data):
        # 2026-12-03 Codex: SVG や拡張子だけを変えたファイルは同一オリジンから配信しない。
        if not 0 < len(data) <= MAX_BYTES:
            raise ValueError("Logo size is invalid")
        with Image.open(io.BytesIO(data), formats=list(CONTENT_TYPES)) as image:
            if image.width * image.height > 8_000_000:
                raise ValueError("Logo dimensions are invalid")
            media_type = CONTENT_TYPES[image.format]
            image.verify()
        return media_type

    def read(self, invoice, owner=""):
        path = self.path(invoice, owner)
        if not path or path.is_symlink() or not path.is_file():
            raise FileNotFoundError()
        with path.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        return data, self.content_type(data)

    def write(self, invoice, data, owner=""):
        path = self.path(invoice, owner)
        if not path:
            return ""
        self.content_type(data)
        with tempfile.NamedTemporaryFile(dir=self.directory, prefix=".pending-", delete=False) as tmp:
            temporary_path = Path(tmp.name)
            try:
                tmp.write(data)
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp.close()
                temporary_path.replace(path)
            finally:
                temporary_path.unlink(missing_ok=True)
        return invoice
