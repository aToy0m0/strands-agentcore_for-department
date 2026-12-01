import copy
import json
import unittest
from collections import Counter
from pathlib import Path

import yaml

import generate


class TemplateTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads(Path("config.example.json").read_text(encoding="utf-8"))
        self.base = generate.stack(self.config)["Resources"]

    def test_initial_shape_and_explicit_log_retention(self):
        counts = Counter(r["Type"] for r in self.base.values())
        self.assertEqual(counts["AWS::Lambda::Function"], 4)
        self.assertEqual(counts["AWS::DynamoDB::Table"], 2)
        self.assertEqual(counts["AWS::BedrockAgentCore::Runtime"], 3)
        self.assertEqual(counts["AWS::BedrockAgentCore::Gateway"], 1)
        self.assertEqual(counts["AWS::BedrockAgentCore::GatewayTarget"], 1)
        self.assertEqual(counts["AWS::ApiGatewayV2::Route"], 1)
        self.assertEqual(counts["AWS::Logs::LogGroup"], 5)
        self.assertEqual(counts["Custom::RuntimeLogRetention"], 4)
        for name in ("AWS::Scheduler::Schedule", "AWS::SQS::Queue", "AWS::CloudWatch::Alarm",
                     "AWS::BedrockAgentCore::Memory", "AWS::S3::Bucket"):
            self.assertNotIn(name, counts)
        self.assertTrue(all(r["Properties"]["RetentionInDays"] == 180 for r in self.base.values()
                            if r["Type"] == "AWS::Logs::LogGroup"))
        self.assertEqual(self.base["HttpAuthorizer"]["Properties"]["AuthorizerResultTtlInSeconds"], 0)
        self.assertEqual(self.base["HttpApiIntegration"]["Properties"]["TimeoutInMillis"], 30000)
        self.assertEqual(self.base["Invoke"]["Properties"]["Timeout"], 28)
        self.assertEqual(self.base["Conversations"]["Properties"]["TimeToLiveSpecification"],
                         {"AttributeName": "expiresAt", "Enabled": True})
        text = generate.yaml_template(self.config)
        self.assertNotRegex(text, r"[&*]id\d{3}")
        self.assertEqual(self.base, yaml.safe_load(text)["Resources"])

    def test_only_key_ledger_survives_stack_deletion(self):
        retained = [name for name, r in self.base.items() if r.get("DeletionPolicy") == "Retain"]
        self.assertEqual(retained, ["KeyLedger"])
        self.assertEqual(self.base["KeyLedger"]["UpdateReplacePolicy"], "Retain")
        for name, resource in self.base.items():
            if resource["Type"] == "AWS::Logs::LogGroup" or name == "Conversations":
                self.assertEqual(resource["DeletionPolicy"], "Delete")
                self.assertEqual(resource["UpdateReplacePolicy"], "Delete")
            if resource["Type"] == "AWS::BedrockAgentCore::Runtime":
                self.assertIn("RuntimeLogCleanup", resource["DependsOn"])
        self.assertEqual(self.base["RuntimeLogCleanup"]["Properties"]["Mode"], "cleanup")

    def test_department_then_managed_mcp_without_removing_existing_resources(self):
        added = copy.deepcopy(self.config)
        added["departments"]["legal"] = {
            "label": "法務部", "bucket": "example-department-data", "prefix": "legal/", "kb": "EXAMPLE004"}
        more = generate.stack(added)["Resources"]
        self.assertEqual(len(set(more) - set(self.base)), 6)
        self.assertTrue(set(self.base) < set(more))
        for name in ("HttpApi", "KeyLedger", "Conversations", "Gateway", "InitialTarget", "DepartmentSalesRuntime"):
            self.assertEqual(more[name], self.base[name])
        added["mcpTargets"] = {"legal-info": {"departments": ["legal"]}}
        extended = generate.stack(added)["Resources"]
        self.assertTrue(set(more) < set(extended))
        self.assertEqual(extended["InitialTarget"], self.base["InitialTarget"])
        self.assertEqual(extended["McpLegalInfoRoute"]["Properties"]["AuthorizationType"], "AWS_IAM")
        self.assertEqual(extended["McpLegalInfoTarget"]["Properties"]["TargetConfiguration"]["Mcp"]["McpServer"]["ListingMode"],
                         "DEFAULT")
        self.assertIn("legal-info___get_department_info",
                      extended["DepartmentLegalRuntime"]["Properties"]["EnvironmentVariables"]["TOOLS"])
        self.assertNotIn("legal-info",
                         extended["DepartmentSalesRuntime"]["Properties"]["EnvironmentVariables"]["TOOLS"])

    def test_scope_separation(self):
        for dep in self.config["departments"]:
            base = "Department" + generate.logical(dep)
            runtime = self.base[base + "Runtime"]["Properties"]
            self.assertEqual(runtime["PlatformVersion"], "V2")
            self.assertEqual(runtime["FilesystemConfigurations"][0]["S3BucketMount"]["Prefix"], dep + "/")
            resource_arn = {"Fn::GetAtt": [base + "Runtime", "AgentRuntimeArn"]}
            statements = self.base[base + "SessionPolicy"]["Properties"]["PolicyDocument"]["Statement"]
            sign = next(s for s in statements if s["Action"] == "kms:GenerateMac" and s["Effect"] == "Allow")
            self.assertEqual(sign["Condition"]["ArnEquals"]["aws:AgentCoreRuntimeSourceArn"], resource_arn)
            history = next(s for s in statements if isinstance(s["Action"], list) and "dynamodb:Query" in s["Action"])
            self.assertEqual(history["Condition"]["ForAllValues:StringEquals"]["dynamodb:LeadingKeys"],
                             [dep + "#$" + "{aws:AgentCoreRuntimeSourceSid}"])
            self.assertEqual(history["Resource"], {"Fn::GetAtt": ["Conversations", "Arn"]})
            self.assertEqual(history["Condition"]["Null"]["aws:AgentCoreRuntimeSourceSid"], "false")
            guard = self.base[base + "InvokeGuard"]["Properties"]["Policy"]["Fn::Sub"]
            self.assertEqual(guard[1]["InvokerArn"], {"Fn::GetAtt": ["InvokeRole", "Arn"]})
            data = self.base[base + "Role"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
            resource = next(s["Resource"]["Fn::Sub"] for s in data if s.get("Action") == "bedrock:Retrieve")
            self.assertEqual(resource.split("/")[-1], self.config["departments"][dep]["kb"])
            denied_lists = [s["Condition"]["StringNotLike"]["s3:prefix"] for s in data
                            if s.get("Action") == "s3:ListBucket" and s["Effect"] == "Deny"]
            self.assertEqual(denied_lists, [[dep + "/", dep + "/*"]])
            self.assertTrue(any(s.get("NotResource") and s.get("Action") == "s3:*" for s in data))
            self.assertTrue(any(s.get("NotAction") == ["s3:GetObject", "s3:ListBucket"] for s in data))
            self.assertNotIn("RetrieveAndGenerate", json.dumps(data))
        auth = self.base["AuthorizerRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
        tool = self.base["ToolRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
        self.assertEqual(auth[1]["Condition"]["ForAllValues:StringLike"]["dynamodb:LeadingKeys"], ["KEY#*"])
        self.assertEqual(tool[2]["Condition"]["ForAllValues:StringLike"]["dynamodb:LeadingKeys"], ["NONCE#*"])

    def test_reject_invalid_scope(self):
        invalid = copy.deepcopy(self.config)
        invalid["departments"]["systems"]["prefix"] = "sales/inside/"
        with self.assertRaisesRegex(ValueError, "overlapping"):
            generate.stack(invalid)
        invalid = copy.deepcopy(self.config)
        invalid["departments"]["systems"]["kb"] = invalid["departments"]["sales"]["kb"]
        with self.assertRaisesRegex(ValueError, "distinct"):
            generate.stack(invalid)
        invalid = copy.deepcopy(self.config)
        invalid["mcpTargets"] = {"additional": {"departments": ["unknown"]}}
        with self.assertRaisesRegex(ValueError, "allowlist"):
            generate.stack(invalid)
