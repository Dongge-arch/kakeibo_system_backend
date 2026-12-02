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
