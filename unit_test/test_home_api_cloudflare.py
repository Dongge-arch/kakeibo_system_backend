"""公開スナップショットの Access 検証と拒否経路を確認する。"""

import time
from types import SimpleNamespace

import pytest

jwt = pytest.importorskip("jwt")
rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
TestClient = pytest.importorskip("fastapi.testclient").TestClient

from deploy.home_api import cloudflare_access, gateway


TEAM = "example.cloudflareaccess.com"
AUD = "a" * 64


def test_requires_valid_access_application_jwt(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    verifier = cloudflare_access.AccessVerifier(TEAM, AUD)
    monkeypatch.setattr(verifier.keys, "get_signing_key_from_jwt", lambda token: key.public_key())
    now = int(time.time())
    claims = {"iss": f"https://{TEAM}", "sub": "access-account", "aud": [AUD],
              "type": "app", "email": "probe@example.invalid", "iat": now, "exp": now + 60}

    def sign(**overrides):
        return jwt.encode(claims | overrides, key, algorithm="RS256", headers={"kid": "unit-test"})

    assert verifier.permits(sign())
    assert not verifier.permits(None)
    assert not verifier.permits(sign(aud=["b" * 64]))
    assert not verifier.permits(sign(iss="https://other.cloudflareaccess.com"))
    assert not verifier.permits(sign(exp=now - 1))
    assert not verifier.permits(sign(type="org"))
    assert not verifier.permits(sign(email=""))
    assert not verifier.permits(jwt.encode(claims, "x" * 32, algorithm="HS256"))


@pytest.mark.parametrize("production", [False, True])
def test_public_host_protects_html_static_configuration_and_api(monkeypatch, tmp_path, production):
    if production:
        database, user = "kakeibo_home_production", "kakeibo_home_production"
        mode = {"KAKEIBO_HOME_PRODUCTION_DIR": str(tmp_path)}
    else:
        database, user = "kakeibo_neon_20261203_063251", "kakeibo_home_api_snapshot"
        mode = {"KAKEIBO_HOME_API_SNAPSHOT_DB": database, "KAKEIBO_PUBLIC_SNAPSHOT_DIR": str(tmp_path)}
    for name, value in (mode | {
        "KAKEIBO_DATABASE_URL": f"host=/tmp/kakeibo dbname={database} user={user}",
        "KAKEIBO_DATABASE_INITIALIZE": "false",
        "KAKEIBO_API_KEY": "x" * 64,
        "KAKEIBO_JWT_SECRET": "y" * 64,
        "KAKEIBO_CF_ACCESS_TEAM": TEAM,
        "KAKEIBO_CF_ACCESS_AUD": AUD,
    }).items():
        monkeypatch.setenv(name, value)
    (tmp_path / "index.html").write_text("<title>Snapshot</title>", encoding="utf-8")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "main.js").write_text("/* snapshot */", encoding="utf-8")
    monkeypatch.setattr(cloudflare_access.AccessVerifier, "permits", lambda self, token: token == "approved")
    monkeypatch.setattr(gateway, "import_module", lambda name: SimpleNamespace(
        lambda_handler=lambda event, context: {"statusCode": 200, "body": {"ok": True}},
    ))
    client = TestClient(gateway.create_app(), base_url=f"https://{gateway.PUBLIC_SNAPSHOT_HOST}")
    authorized = {"cf-access-jwt-assertion": "approved"}
    for path in ("/", "/config.js", "/assets/main.js"):
        blocked = client.get(path)
        assert blocked.status_code == 403 and "www-authenticate" not in blocked.headers
        granted = client.get(path, headers=authorized)
        assert granted.status_code == 200 and granted.headers["cache-control"] == "private, no-store"
    expected = 'false' if production else 'true'
    assert f'"readOnlySnapshot": {expected}' in client.get("/config.js", headers=authorized).text
    assert client.get("/", headers=authorized | {"host": "other.example"}).status_code == 400
    assert client.post("/user/login", headers={"x-api-key": "x" * 64}, json={}).status_code == 403
    assert client.post("/user/login", headers=authorized | {"x-api-key": "x" * 64}, json={}).status_code == 200
    path = "/receipt/newReceiptRegistration"
    assert client.post(path, headers={"x-api-key": "x" * 64}, json={}).status_code == 403
    assert client.post(path, headers=authorized | {"x-api-key": "x" * 64}, json={}).status_code == (200 if production else 404)
