"""Home Server 版 API ゲートウェイの契約を検証する。"""

from types import SimpleNamespace

import pytest
TestClient = pytest.importorskip("fastapi.testclient").TestClient
from deploy.home_api import gateway


API_KEY = "a" * 48


@pytest.fixture
def staging_env(monkeypatch):
    monkeypatch.setenv(
        "KAKEIBO_DATABASE_URL",
        "host=/tmp/kakeibo port=15434 dbname=kakeibo_home_api_staging user=kakeibo_home_api",
    )
    monkeypatch.setenv("KAKEIBO_DATABASE_INITIALIZE", "false")
    monkeypatch.setenv("KAKEIBO_API_KEY", API_KEY)
    monkeypatch.setenv("KAKEIBO_JWT_SECRET", "b" * 48)


@pytest.fixture
def client_with_events(monkeypatch, staging_env):
    events = []

    def handler(event, context):
        assert context.aws_request_id
        events.append(event)
        return {"statusCode": 200, "headers": {"Content-Type": "application/json"}, "body": '{"ok": true}'}

    monkeypatch.setattr(gateway, "import_module", lambda name: SimpleNamespace(lambda_handler=handler))
    return TestClient(gateway.create_app()), events


def test_pilot_routes_share_sam_paths_and_exclude_side_effect_services():
    routes = gateway.pilot_routes()
    assert routes["POST", "/receipt/receiptReference"] == "receipt_reference"
    assert routes["PUT", "/recurring-expenses/{rule_id}"] == "recurring_expenses_update"
    assert not any(path.startswith(("/ai/", "/auto-linkages/")) for _, path in routes)
    assert ("POST", "/recurring-expenses/run-due") not in routes


def test_local_household_proxies_preserve_aliases_without_arbitrary_methods():
    routes = gateway.pilot_routes(enabled=gateway.LOCAL_HOUSEHOLD_HANDLERS)
    assert len(routes) == 13
    assert routes["POST", "/recurring-expenses/run-due"] == "recurring_expenses_run_due"
    for prefix, handler in (("meal", "meal"), ("kitchen", "meal"), ("childcare", "childcare")):
        assert {method for method, path in routes if path == f"/{prefix}/{{proxy:path}}"} == {
            "GET", "POST", "PUT", "DELETE",
        }
        assert routes["GET", f"/{prefix}/{{proxy:path}}"] == handler


def test_local_receipt_export_requires_verified_login(monkeypatch, staging_env):
    from src.common.auth_token import issue_token

    monkeypatch.setenv("KAKEIBO_HOME_API_HOUSEHOLD", "true")
    monkeypatch.setattr(gateway, "import_module", lambda name: SimpleNamespace(
        lambda_handler=lambda event, context: {"statusCode": 200, "body": {"ok": True}},
    ))
    client = TestClient(gateway.create_app())
    route = "/export/receipt/file"
    headers = {"x-api-key": API_KEY}
    assert client.post(route, headers=headers, json={}).status_code == 401
    token = issue_token({"userId": "fixture-user", "username": "fixture@example.invalid"})
    response = client.post(route, headers={**headers, "Authorization": "Bearer " + token}, json={})
    assert response.status_code == 200


@pytest.mark.parametrize("dsn", [
    "", "postgresql://user@db.example.invalid/kakeibo",
    "host=/tmp/kakeibo hostaddr=::1 dbname=kakeibo_home_api_staging user=kakeibo_home_api",
    "host=/tmp/kakeibo dbname=postgres user=kakeibo_home_api",
    "host=/tmp/kakeibo,db.example.invalid dbname=kakeibo_home_api_staging user=kakeibo_home_api",
])
def test_staging_refuses_non_pilot_database(monkeypatch, staging_env, dsn):
    monkeypatch.setenv("KAKEIBO_DATABASE_URL", dsn)
    with pytest.raises(ValueError, match="private staging database"):
        gateway.create_app()


def test_production_rejects_other_database_and_conflicting_mode(monkeypatch, staging_env, tmp_path):
    monkeypatch.setenv("KAKEIBO_HOME_PRODUCTION_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="designated database"):
        gateway._check_configuration()
    monkeypatch.setenv("KAKEIBO_DATABASE_URL",
                       "host=/tmp/kakeibo dbname=kakeibo_home_production user=kakeibo_home_production")
    gateway._check_configuration()
    monkeypatch.setenv("KAKEIBO_LAN_PREVIEW_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="cannot run together"):
        gateway._check_configuration()


def test_preserves_method_query_params_body_and_verified_header_boundary(client_with_events):
    client, events = client_with_events
    result = client.put(
        "/recurring-expenses/17?mode=edit",
        headers={"x-api-key": API_KEY, "authorization": "Bearer jwt", "x-kakeibo-user-id": "ignored"},
        json={"name": "fixture"},
    )
    assert result.status_code == 200 and result.json() == {"ok": True}
    assert result.headers["cache-control"] == "no-store"
    assert events[0]["pathParameters"] == {"rule_id": "17"}
    assert events[0]["queryStringParameters"] == {"mode": "edit"}
    assert events[0]["requestContext"]["http"]["method"] == "PUT"
    assert events[0]["headers"]["authorization"] == "Bearer jwt"
    assert "x-kakeibo-user-id" not in events[0]["headers"]
    assert events[0]["body"] == {"name": "fixture"}


def test_rejects_missing_api_key_and_invalid_or_oversized_body(client_with_events):
    client, events = client_with_events
    route = "/user/login"
    assert client.post(route, json={}).status_code == 403
    headers = {"x-api-key": API_KEY}
    assert client.post(route, headers=headers, content=b"{").status_code == 400
    assert client.post(route, headers=headers, json=[]).status_code == 400
    assert client.post(route, headers=headers, content=b"a" * (gateway.MAX_BODY_BYTES + 1)).status_code == 413
    assert events == []


def test_request_scope_closes_connections_after_success_or_exception(monkeypatch, staging_env):
    from src.common.base.base import Singleton
    from src.common.database import factory

    class TestHandler(Singleton):
        pass

    class FakeDatabase:
        def __init__(self, **kwargs):
            self.closed = False

        def close(self):
            self.closed = True

    instances, connections = [], []
    monkeypatch.setattr(factory, "Postgresql", FakeDatabase)

    def handler(event, context):
        instances.append(TestHandler())
        connections.append(factory.create_database())
        if event["fail"]:
            raise RuntimeError("test")
        return {"statusCode": 200}

    singleton = TestHandler()
    assert gateway._call_handler(handler, {"fail": False}, "first")["statusCode"] == 200
    with pytest.raises(RuntimeError, match="test"):
        gateway._call_handler(handler, {"fail": True}, "second")
    assert all(conn.closed for conn in connections)
    assert instances[0] is not instances[1] and instances[0] is not singleton
    assert TestHandler() is singleton


def test_lan_preview_never_uses_staging_database(monkeypatch, staging_env, tmp_path):
    monkeypatch.setenv("KAKEIBO_LAN_PREVIEW_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="private staging database"):
        gateway.create_app()


def test_lan_preview_host_and_test_account_only(monkeypatch, staging_env, tmp_path):
    monkeypatch.setenv("KAKEIBO_LAN_PREVIEW_DIR", str(tmp_path))
    monkeypatch.setenv("KAKEIBO_DATABASE_URL",
                       "host=/tmp/kakeibo dbname=kakeibo_home_api_preview user=kakeibo_home_api_preview")
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<title>Preview</title>", encoding="utf-8")
    monkeypatch.setattr(gateway, "import_module", lambda name: SimpleNamespace(
        lambda_handler=lambda event, context: {"statusCode": 200, "body": {"ok": True}},
    ))
    app = gateway.create_app()
    base_url = f"http://{gateway.LAN_HOST}:18746"
    client = TestClient(app, base_url=base_url, client=("192.168.0.40", 50000))
    outside = TestClient(app, base_url=base_url, client=("203.0.113.22", 50000))
    assert client.get("/").status_code == 200
    assert f"http://{gateway.LAN_HOST}:18746" in client.get("/config.js").text
    assert client.get("/", headers={"host": "untrusted.example"}).status_code == 400
    assert outside.get("/").status_code == 403
    assert client.post("/user/login", headers={"x-api-key": API_KEY},
                       json={"email": "person@example.com"}).status_code == 400
    assert client.post("/user/login", headers={"x-api-key": API_KEY},
                       json={"email": "test@example.invalid"}).status_code == 200


def test_snapshot_exposes_only_read_routes(monkeypatch, staging_env):
    database = "kakeibo_neon_20261203_063251"
    monkeypatch.setenv("KAKEIBO_HOME_API_SNAPSHOT_DB", database)
    monkeypatch.setenv("KAKEIBO_HOME_API_HOUSEHOLD", "true")
    monkeypatch.setenv("KAKEIBO_DATABASE_URL",
                       f"host=/tmp/kakeibo dbname={database} user=kakeibo_home_api_snapshot")
    monkeypatch.setattr(gateway, "import_module", lambda name: SimpleNamespace(
        lambda_handler=lambda event, context: {"statusCode": 200, "body": {"ok": True}},
    ))
    client = TestClient(gateway.create_app())
    headers = {"x-api-key": API_KEY}
    assert client.post("/receipt/receiptReference", headers=headers, json={}).status_code == 200
    assert client.post("/receipt/newReceiptRegistration", headers=headers, json={}).status_code == 404
    assert client.post("/user/register", headers=headers, json={}).status_code == 404
    assert client.get("/childcare/families", headers=headers).status_code == 404
    assert client.post("/recurring-expenses/run-due", headers=headers).status_code == 404
    assert client.post("/budget/budgets", headers=headers, json={}).status_code == 405


def test_snapshot_cannot_enable_lan_preview(monkeypatch, staging_env, tmp_path):
    monkeypatch.setenv("KAKEIBO_HOME_API_SNAPSHOT_DB", "kakeibo_neon_20261203_063251")
    monkeypatch.setenv("KAKEIBO_LAN_PREVIEW_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="without LAN preview"):
        gateway.create_app()
