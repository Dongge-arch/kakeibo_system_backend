"""2026-12-05 Codex: 実行時刻・予約の排他・認証情報の非公開を検証する。"""

from datetime import datetime, time, timedelta
from unittest.mock import Mock

import pytest

from deploy.home_api import gateway, linkage_store
from deploy.home_api.linkage_runtime import open_sealed, runtime_available, summarize


def jst(year, month, day, hour=0, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=linkage_store.JST)


def test_daily_weekly_monthly_use_japanese_time():
    assert linkage_store.next_run(jst(2026, 12, 5, 10), "daily", time(10)) == jst(2026, 12, 6, 10)
    assert linkage_store.next_run(jst(2026, 12, 5), "weekly", time(21), weekday=0) == jst(2026, 12, 7, 21)
    assert linkage_store.next_run(jst(2027, 2, 1), "monthly", time(7), month_day=31) == jst(2027, 2, 28, 7)
    assert linkage_store.next_run(jst(2027, 2, 28, 7), "monthly", time(7), month_day=31) == jst(2027, 3, 31, 7)


@pytest.mark.parametrize("field,value", [("enabled", "false"), ("time", "24:00"), ("cadence", "hourly"),
                                        ("weekday", 7), ("weekday", True)])
def test_invalid_schedule_is_not_saved(field, value):
    with pytest.raises(ValueError):
        linkage_store.parse_schedule({"enabled": True, "time": "03:40", "cadence": "weekly", "weekday": 2, field: value})


def test_saved_schedule_and_cancellation_stay_in_the_same_account():
    db = Mock()
    linkage_store.save_schedule(db, "owner", "AMAZON", False, "daily", time(0), None, None)
    first, second = db.execute.call_args_list
    assert first.args[1] == ("owner", "AMAZON", False, "daily", time(0), None, None, None)
    assert second.args[1] == ("owner", "AMAZON")
    assert "scheduled AND status IN ('QUEUED','AUTH_REQUIRED')" in second.args[0]


def test_one_active_job_after_conflict_and_no_other_user():
    db = Mock()
    db.execute.side_effect = [Mock(fetchone=lambda: None), Mock(fetchone=lambda: {"id": 7})]
    assert linkage_store.enqueue(db, "owner", "BELC", scheduled=True)["id"] == 7
    assert db.execute.call_args_list[1].args[1] == ("owner", "BELC")
    assert "ON CONFLICT DO NOTHING" in db.execute.call_args_list[0].args[0]


def test_provider_cookies_are_encrypted_and_not_returned(monkeypatch):
    monkeypatch.setenv("KAKEIBO_JWT_SECRET", "fixture-key" * 8)
    status, result, expires = summarize(200, {"status": "OTP_REQUIRED", "challengeId": "42",
                                         "storageState": {"cookies": ["private"]}, "challengeUrl": "https://example.invalid/"})
    assert status == "AUTH_REQUIRED"
    assert open_sealed(result["_resume"])["storageState"]["cookies"] == ["private"]
    assert "private" not in str(result)
    exposed = linkage_store.public_job({"id": 42, "status": status, "result": result,
                                      "updated_at": datetime.now(linkage_store.JST), "expires_at": expires + timedelta(seconds=1)})
    assert exposed["status"] == "OTP_REQUIRED" and "_resume" not in exposed


def test_expired_and_cancelled_jobs_show_reason_without_auth_data():
    db = Mock()
    linkage_store.expire_jobs(db)
    query, arguments = db.execute.call_args.args
    assert "payload='{}'" in query
    assert "有効期限" in arguments[0].obj["message"]
    exposed = linkage_store.public_job({
        "id": 42, "status": "CANCELLED", "updated_at": jst(2026, 12, 5),
    })
    assert exposed["ok"] is False and exposed["message"]


def test_home_linkage_uses_existing_public_api_routes():
    routes = gateway.pilot_routes(enabled=gateway.LOCAL_LINKAGE_HANDLERS)
    assert routes["POST", "/auto-linkages/{connection_type}/run"] == "auto_linkage_run"
    assert routes["GET", "/auto-linkages"] == "auto_linkage_list"
    assert routes["GET", "/expense-sources"] == "expense_source_list"


def test_unconfigured_oauth_does_not_affect_other_services(monkeypatch):
    for key in ("GMAIL_OAUTH_CLIENT_ID", "GMAIL_OAUTH_CLIENT_SECRET", "GMAIL_OAUTH_REDIRECT_URI"):
        monkeypatch.delenv(key, raising=False)
    assert not runtime_available("GMAIL")
    assert runtime_available("BELC")
