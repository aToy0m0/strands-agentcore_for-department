import copy
import json
import time
import unittest
from types import SimpleNamespace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError

import generate
from app import budget, runtime

CONFIG = {"monthlyLimitUsd": "15", "inputUsdPerMillion": "0.06", "outputUsdPerMillion": "0.24"}
ENV = {"CONVERSATIONS_TABLE": "conversations", "BUDGET_TABLE": "budget", "DEPARTMENT": "sales",
       "MODEL_ID": "amazon.nova-lite-v1:0", "KB_ID": "TESTKB0001",
       "BUDGET_SETTINGS": json.dumps(budget.settings(CONFIG))}
BUDGET_SETTINGS = budget.settings(CONFIG)
NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


class CostControlTests(unittest.TestCase):
    def test_decimal_settings_require_positive_exact_rates(self):
        self.assertEqual(BUDGET_SETTINGS, {"limit": 15_000_000_000, "inputRate": 60, "outputRate": 240})
        for value in ("0", "-1", "NaN", "0.0001", 0.06):
            with self.subTest(value=value), self.assertRaises(ValueError):
                budget.settings({**CONFIG, "inputUsdPerMillion": value})

    def test_threshold_is_strongly_consistent(self):
        db = Mock()
        db.get_item.return_value = {"Item": {"spentNanoUsd": {"N": "17"}}}
        budget.assert_can_invoke(db, "budget", "MONTH#2026-12", 18)
        self.assertTrue(db.get_item.call_args.kwargs["ConsistentRead"])
        with self.assertRaises(budget.BudgetExceeded):
            budget.assert_can_invoke(db, "budget", "MONTH#2026-12", 17)

    def test_cost_and_duplicate_are_atomic(self):
        db = Mock()
        args = (db, "budget", budget.month_key(NOW), "sales", "a" * 64, "request",
                "model", {"inputTokens": 100, "outputTokens": 20}, BUDGET_SETTINGS, NOW)
        budget.record_usage(*args)
        put, global_update, runtime_update = db.transact_write_items.call_args.kwargs["TransactItems"]
        self.assertEqual(put["Put"]["ConditionExpression"], "attribute_not_exists(pk)")
        self.assertTrue(put["Put"]["Item"]["pk"]["S"].startswith(f"USAGE#sales#{'a' * 64}#"))
        for update, key in ((global_update, "MONTH#2026-12"), (runtime_update, "RUNTIME#sales#MONTH#2026-12")):
            self.assertEqual(update["Update"]["Key"], {"pk": {"S": key}})
            self.assertEqual(update["Update"]["ExpressionAttributeValues"][":cost"], {"N": "10800"})
        db.transact_write_items.side_effect = ClientError(
            {"Error": {"Code": "TransactionCanceledException"},
             "CancellationReasons": [{"Code": "ConditionalCheckFailed"}, {"Code": "None"}, {"Code": "None"}]},
            "TransactWriteItems",
        )
        db.get_item.return_value = {"Item": put["Put"]["Item"]}
        budget.record_usage(*args)
        db.get_item.return_value = {"Item": {}}
        with self.assertRaises(ClientError):
            budget.record_usage(*args)

    def test_budget_option_preserves_existing_template_shape_when_unset(self):
        cfg = generate.load_config(Path(__file__).parents[1] / "config.example.json")
        cfg.pop("costControl", None)
        self.assertNotIn("BudgetLedger", generate.stack(cfg)["Resources"])
        cfg = {**cfg, "costControl": CONFIG}
        template = generate.stack(cfg)
        ledger = template["Resources"]["BudgetLedger"]
        self.assertEqual(ledger["DeletionPolicy"], "Delete")
        self.assertEqual(ledger["UpdateReplacePolicy"], "Delete")
        self.assertEqual(ledger["Properties"]["TimeToLiveSpecification"]["AttributeName"], "expiresAt")
        self.assertIn("BudgetLedgerName", template["Outputs"])
        policy = template["Resources"]["DepartmentSalesSessionPolicy"]["Properties"]["PolicyDocument"]["Statement"]
        entry = next(item for item in policy if item["Action"] == "dynamodb:UpdateItem")
        self.assertEqual(entry["Condition"]["StringEquals"]["dynamodb:EnclosingOperation"], "TransactWriteItems")
        self.assertEqual(entry["Condition"]["ForAllValues:StringLike"]["dynamodb:LeadingKeys"], ["MONTH#????-??", "RUNTIME#sales#MONTH#????-??"])

    def test_runtime_limit_validation_and_iam_scope(self):
        cfg = generate.load_config(Path(__file__).parents[1] / "config.example.json")
        runtime_settings = cfg["departments"]["sales"]["runtimeSettings"]
        runtime_settings["monthlyLimitUsd"] = "3"
        with self.assertRaisesRegex(ValueError, "requires costControl"):
            generate.stack(cfg)
        cfg["costControl"] = {k: v for k, v in CONFIG.items() if k != "monthlyLimitUsd"}
        for invalid in ("0", ".3", True, None, "0.0000000001"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "sales.monthlyLimitUsd"):
                runtime_settings["monthlyLimitUsd"] = invalid
                generate.stack(cfg)
        runtime_settings["monthlyLimitUsd"] = "3"
        resources = generate.stack(cfg)["Resources"]
        for department in ("Sales", "Support"):
            prefix = f"Department{department}"
            env = resources[prefix + "Runtime"]["Properties"]["EnvironmentVariables"]
            limits = json.loads(env["BUDGET_SETTINGS"])
            self.assertNotIn("limit", limits)
            self.assertEqual(limits.get("runtimeLimit"), 3_000_000_000 if department == "Sales" else None)
            statements = resources[prefix + "SessionPolicy"]["Properties"]["PolicyDocument"]["Statement"]
            ledger = [item for item in statements if item["Resource"] == generate.att("BudgetLedger")]
            month = f"RUNTIME#{department.lower()}#MONTH#????-??"
            read_keys = {key for item in ledger if item["Action"] == "dynamodb:GetItem"
                         for key in item["Condition"]["ForAllValues:StringLike"]["dynamodb:LeadingKeys"]}
            usage_key = "USAGE#" + department.lower() + "#${aws:AgentCoreRuntimeSourceSid}#*"
            self.assertEqual(read_keys, {usage_key, month} if department == "Sales" else {usage_key})
            self.assertEqual(next(item["Condition"]["ForAllValues:StringLike"]["dynamodb:LeadingKeys"]
                                  for item in ledger if item["Action"] == "dynamodb:UpdateItem"),
                             ["MONTH#????-??", month])

    def test_runtime_stops_at_limit_and_records_real_usage_before_return(self):
        db, kb, model = Mock(), Mock(), Mock()
        kb.retrieve.return_value = {"retrievalResults": []}
        payload = {"prompt": "test", "deadline": int(time.time()) + 25, "requestId": "request",
                   "historySession": "a" * 64, "newConversation": True}
        base = {"stopReason": "end_turn", "output": {"message": {"role": "assistant", "content": [{"text": "answer"}]}}}
        context = {"dynamodb": db, "bedrock-agent-runtime": kb, "bedrock-runtime": model}
        session = SimpleNamespace(region_name="us-east-1", client=lambda service_name, **_: context[service_name])
        with patch.object(runtime.boto3, "Session", return_value=session), \
                patch.object(runtime, "client", side_effect=lambda _s, service, *_: context[service]), \
                patch.object(runtime, "append") as append:
            db.get_item.return_value = {"Item": {"spentNanoUsd": {"N": str(BUDGET_SETTINGS["limit"])}}}
            self.assertEqual(runtime.run(payload, ENV)["error"], "MODEL_BUDGET_EXCEEDED")
            limits = {**BUDGET_SETTINGS, "runtimeLimit": 10}
            scoped_env = {**ENV, "BUDGET_SETTINGS": json.dumps(limits)}
            db.get_item.return_value = {}
            db.get_item.side_effect = [
                {"Item": {"spentNanoUsd": {"N": "9"}}},
                {"Item": {"spentNanoUsd": {"N": "10"}}},
            ]
            self.assertEqual(runtime.run(payload, scoped_env)["error"], "MODEL_BUDGET_EXCEEDED")
            self.assertTrue(db.get_item.call_args.kwargs["Key"]["pk"]["S"].startswith("RUNTIME#sales#MONTH#"))
            model.converse.assert_not_called()
            kb.retrieve.assert_not_called()
            db.get_item.side_effect = None
            model.converse.return_value = copy.deepcopy(base)
            self.assertEqual(runtime.run(payload, ENV)["error"], "MODEL_USAGE_UNAVAILABLE")
            append.assert_not_called()
            model.converse.return_value = {**base, "usage": {"inputTokens": 1, "outputTokens": 1}}
            self.assertEqual(runtime.run(payload, ENV)["result"]["answer"], "answer")
            self.assertEqual(db.transact_write_items.call_args.kwargs["TransactItems"][1]["Update"]
                             ["ExpressionAttributeValues"][":cost"], {"N": "300"})
            append.assert_called_once()


    def test_each_converse_is_budgeted_with_a_distinct_usage_event(self):
        db, kb, model = Mock(), Mock(), Mock()
        payload = {"prompt": "test", "deadline": int(time.time()) + 25, "requestId": "request",
                   "historySession": "a" * 64, "newConversation": True}
        call = {"toolUse": {"name": "search_kb_1", "toolUseId": "kb", "input": {}}}
        usage = {"inputTokens": 1, "outputTokens": 1}
        model.converse.side_effect = [
            {"stopReason": "tool_use", "usage": usage, "output": {"message": {"role": "assistant", "content": [call]}}},
            {"stopReason": "end_turn", "usage": usage, "output": {"message": {"role": "assistant", "content": [{"text": "answer"}]}}},
        ]
        db.get_item.return_value = {}
        kb.retrieve.return_value = {"retrievalResults": []}
        context = {"dynamodb": db, "bedrock-agent-runtime": kb, "bedrock-runtime": model}
        session = SimpleNamespace(region_name="us-east-1", client=lambda service_name, **_: context[service_name])
        with patch.object(runtime.boto3, "Session", return_value=session), \
                patch.object(runtime, "client", side_effect=lambda _s, service, *_: context[service]), \
                patch.object(runtime, "append") as append:
            self.assertTrue(runtime.run(payload, ENV)["ok"])
        self.assertEqual(db.get_item.call_count, 2)
        keys = [txn.kwargs["TransactItems"][0]["Put"]["Item"]["pk"]["S"]
                for txn in db.transact_write_items.call_args_list]
        self.assertEqual(len(set(keys)), 2)
        append.assert_called_once()


if __name__ == "__main__":
    unittest.main()
