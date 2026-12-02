"""2026-12-03 Codex: 公開帳簿の Cloudflare Access アプリトークンを検証する。"""

import re

import jwt


class AccessVerifier:
    def __init__(self, team, audience):
        if (not re.fullmatch(r"[a-z0-9-]+\.cloudflareaccess\.com", team)
                or not re.fullmatch(r"[0-9a-f]{64}", audience)):
            raise ValueError("Cloudflare Access team and application audience are required")
        self.issuer = "https://" + team
        self.audience = audience
        self.keys = jwt.PyJWKClient(self.issuer + "/cdn-cgi/access/certs", timeout=4)

    def permits(self, token):
        if not token or len(token) > 8192:
            return False
        try:
            if jwt.get_unverified_header(token).get("alg") != "RS256":
                return False
            key = self.keys.get_signing_key_from_jwt(token)
            claims = jwt.decode(token, key, algorithms=["RS256"], audience=self.audience,
                                issuer=self.issuer, options={"require": ["exp", "iat", "sub"]})
            return claims.get("type") == "app" and bool(claims.get("email"))
        except (jwt.PyJWTError, ValueError, OSError):
            return False
