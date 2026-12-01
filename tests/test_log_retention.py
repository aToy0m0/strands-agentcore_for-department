import json
import unittest
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError

from app import log_retention


class RuntimeLogRetentionTests(unittest.TestCase):
    def test_create_existing_update_delete_and_failure_reply(self):
        base = {"StackId": "stack", "RequestId": "request", "LogicalResourceId": "Retention",
                "ResponseURL": "https://example.invalid/cfn-response"}
        name = "/aws/bedrock-agentcore/runtimes/department_sales-demo-DEFAULT"
        for kind, fault, expected in (
            ("Create", "ResourceAlreadyExistsException", "SUCCESS"),
            ("Update", None, "SUCCESS"),
            ("Delete", None, "SUCCESS"),
            ("Create", "AccessDeniedException", "FAILED"),
        ):
            with self.subTest(kind=kind, fault=fault):
                event = {**base, "RequestType": kind, "ResourceProperties": {
                    "LogGroupName": name, "LogArnPrefix": "arn:example:runtimes/"}}
                if kind != "Create":
                    event["PhysicalResourceId"] = name
                logs = Mock()
                logs.list_tags_for_resource.return_value = {"tags": {}}
                if fault:
                    logs.create_log_group.side_effect = ClientError({"Error": {"Code": fault}}, "CreateLogGroup")
                with patch.object(log_retention.boto3, "client", return_value=logs), \
                        patch.object(log_retention.urllib.request, "urlopen", autospec=True) as urlopen:
                    urlopen.return_value = unittest.mock.MagicMock()
                    log_retention.handler(event, None)
                reply = json.loads(urlopen.call_args.args[0].data)
                self.assertEqual(reply["Status"], expected)
                self.assertEqual(reply["PhysicalResourceId"], name)
                if kind == "Delete" or expected == "FAILED":
                    logs.put_retention_policy.assert_not_called()
                else:
                    logs.put_retention_policy.assert_called_once_with(logGroupName=name, retentionInDays=180)

    def test_cleanup_only_deletes_exactly_owned_groups(self):
        logs = Mock()
        owned = "/aws/bedrock-agentcore/runtimes/example_sales-known-DEFAULT"
        foreign = "/aws/bedrock-agentcore/runtimes/example_sales-foreign-DEFAULT"
        logs.get_paginator.return_value.paginate.return_value = [{"logGroups": [
            {"logGroupName": owned}, {"logGroupName": foreign},
        ]}]
        logs.list_tags_for_resource.side_effect = [{"tags": {log_retention.OWNER: "target"}},
                                                  {"tags": {log_retention.OWNER: "other"}}]
        log_retention.cleanup(logs, {"LogGroupPrefix": "/aws/bedrock-agentcore/runtimes/example_",
                                     "LogArnPrefix": "arn:example:runtimes/"}, "target")
        logs.delete_log_group.assert_called_once_with(logGroupName=owned)
