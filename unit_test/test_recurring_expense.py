"""2026-12-03 Codex: 定期出費が同じ DB 接続を使い、分類なしの設定を実行できることを検証する。"""

from datetime import datetime
from unittest.mock import Mock

from src.api.kakeibo.receipt.recurring_expense import recurringExpenseBase
from src.api.kakeibo.receipt.recurring_expense.run_due.recurringExpenseRunDue import RecurringExpenseRunDue


def test_recurring_receipt_uses_shared_database_and_fallback_category(monkeypatch):
    api = object.__new__(RecurringExpenseRunDue)
    api.database = object()
    factory = Mock()
    factory.return_value.register_receipt.return_value = {"body": {"receiptId": "fixture"}}
    monkeypatch.setattr(recurringExpenseBase, "NewReceiptRegistration", factory)

    rule = {"RULE_NAME": "test", "AMOUNT": 394.25, "CAT1": "", "CAT2": ""}
    assert api.create_receipt_from_rule(rule, datetime(2026, 12, 1), "test-user") == "fixture"
    factory.assert_called_once_with(database=api.database)
    receipt, user = factory.return_value.register_receipt.call_args.args
    assert receipt["totalPrice"] == 394.25 and user == "test-user"
    detail = receipt["receiptDetails"][0]
    assert (detail["category1"], detail["category2"]) == ("その他", "未分類")
