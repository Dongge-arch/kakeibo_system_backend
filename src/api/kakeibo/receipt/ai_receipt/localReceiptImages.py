"""2026-12-03 Codex: S3 を使わず、原画像を非公開のローカル領域へ保存する。"""

import base64
import hashlib
import hmac
import os
import shutil
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID

MAX_BYTES = 20 * 1024 * 1024
LOCAL_VERSION = "local-v1"
TICKET_SECONDS = 300


class LocalReceiptImages:
    def __init__(self, directory, key):
        self.directory = Path(directory)
        self.key = key.encode("utf-8")
        if (not self.directory.is_absolute() or not self.directory.is_dir()
                or self.directory.is_symlink() or len(self.key) < 32):
            raise ValueError("Local receipt storage requires an existing private directory and signing key")

    @classmethod
    def configured(cls):
        directory = os.environ.get("KAKEIBO_RECEIPT_IMAGE_DIR")
        return cls(directory, os.environ.get("KAKEIBO_IMAGE_SIGNING_KEY", "")) if directory else None

    def path(self, image):
        return self.directory / str(UUID(str(image)))

    def _signature(self, image, purpose, expires):
        return hmac.digest(self.key, f"{purpose}:{image}:{expires}".encode(), "sha256").hex()

    def url(self, image, purpose):
        expires = int(time.time()) + TICKET_SECONDS
        signature = self._signature(image, purpose, expires)
        return f"/ai/receipt/files/{image}?ticket={expires}.{signature}"

    def accepts(self, image, purpose, ticket):
        try:
            expires, signature = ticket.split(".", 1)
            if len(expires) > 12 or len(signature) != 64 or not signature.isascii():
                return False
            until = int(expires)
        except (AttributeError, ValueError):
            return False
        now = int(time.time())
        return now <= until <= now + TICKET_SECONDS and hmac.compare_digest(
            self._signature(image, purpose, until), signature,
        )

    @staticmethod
    def verify(raw, row):
        if (not 0 < len(raw) <= MAX_BYTES or len(raw) != row["size_bytes"]
                or hashlib.sha256(raw).digest() != base64.b64decode(row["checksum"], validate=True)):
            raise ValueError("Unexpected stored image size or checksum")

    def write(self, image, raw, row):
        self.verify(raw, row)
        target = self.path(image)
        if shutil.disk_usage(self.directory).free < len(raw) + 256 * 1024 * 1024:
            raise OSError("Insufficient local receipt storage")
        temporary = None
        try:
            with NamedTemporaryFile(dir=self.directory, prefix=".upload-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            # 再送や同時送信は確定済み画像を差し替えない。
            try:
                os.link(temporary, target)
            except FileExistsError:
                self.read(image, row)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def read(self, image, row):
        path = self.path(image)
        if path.is_symlink():
            raise ValueError("Unexpected image path")
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        self.verify(raw, row)
        return raw
