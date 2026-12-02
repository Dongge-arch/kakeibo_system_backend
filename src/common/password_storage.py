"""2026-12-03 Codex: 既存の認証項目を使い、パスワードを平文保存しない。"""

import hashlib
import hmac
import re
import secrets

PREFIX = "pbkdf2-sha256-v1:"
ITERATIONS = 600_000
MAX_PASSWORD_BYTES = 4096


def derive_password(password):
    salt = secrets.token_hex(16)
    raw = password.encode("utf-8")
    if len(raw) > MAX_PASSWORD_BYTES:
        raise ValueError("Password is too long")
    digest = hashlib.pbkdf2_hmac("sha256", raw, bytes.fromhex(salt), ITERATIONS).hex()
    return digest, PREFIX + salt


def verify_password(password, plain, digest, salt):
    raw = password.encode("utf-8")
    if not raw or len(raw) > MAX_PASSWORD_BYTES:
        return False
    if salt.startswith(PREFIX):
        value = salt[len(PREFIX):]
        if not re.fullmatch(r"[0-9a-f]{32}", value):
            return False
        expected = hashlib.pbkdf2_hmac("sha256", raw, bytes.fromhex(value), ITERATIONS).hex()
        return hmac.compare_digest(expected, digest)
    if plain and hmac.compare_digest(raw, plain.encode("utf-8")):
        return True
    if not digest:
        return False
    # 旧ハッシュの値そのものでは認証しない。
    if salt:
        expected = hashlib.pbkdf2_hmac("sha256", raw, salt.encode("utf-8"), 120_000).hex()
        return hmac.compare_digest(expected, digest)
    return hmac.compare_digest(raw, digest.encode("utf-8"))
