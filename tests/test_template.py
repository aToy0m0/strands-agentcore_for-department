import copy
import json
import unittest
from collections import Counter
from pathlib import Path

import yaml

import generate


class TemplateTests(unittest.TestCase):
    def setUp(self):
        self.example = json.loads(Path("config.example.json").read_text(encoding="utf-8"))
        # Exercise compatibility by expressing the first source of each sample department in the old format.
        self.config = copy.deepcopy(self.example)
        for department in self.config["departments"].values():
            department.pop("knowledgeBaseDescriptions", None)
            mount = department.pop("s3Mounts")[0]
            department.update(bucket=mount["bucket"], prefix=mount["prefix"], kb=department.pop("knowledgeBases")[0])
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

    def test_external_key_ledger_is_unmanaged_and_keeps_prefix_boundaries(self):
        cfg = copy.deepcopy(self.config)
        cfg["existingKeyLedgerName"] = "example-retained-keys"
        cfg["mcpTargets"] = {"sales-info": {"departments": ["sales"]}}
        stack = generate.stack(cfg)
        resources = stack["Resources"]
        self.assertNotIn("KeyLedger", resources)
        self.assertEqual(stack["Outputs"]["KeyLedgerName"], {"Value": "example-retained-keys"})
        self.assertFalse(any(res.get("DeletionPolicy") == "Retain" for res in resources.values()))
        arn = generate.arn("dynamodb:${AWS::Region}:${AWS::AccountId}:table/example-retained-keys")
        for name, action, prefix in (("Authorizer", "dynamodb:GetItem", "KEY#*"),
                                     ("Tool", "dynamodb:PutItem", "NONCE#*"),
                                     ("McpSalesInfo", "dynamodb:PutItem", "NONCE#*")):
            env = resources[name]["Properties"]["Environment"]["Variables"]
            self.assertEqual(env["KEY_TABLE"], "example-retained-keys")
            statements = resources[name + "Role"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
            self.assertEqual([s for s in statements if s.get("Resource") == arn],
                             [generate.statement(action, arn, generate.leading(prefix))])
        self.assertEqual(resources["Conversations"]["DeletionPolicy"], "Delete")
        with self.assertRaisesRegex(ValueError, "invalid existingKeyLedgerName"):
            generate.stack({**cfg, "existingKeyLedgerName": "arn:aws:dynamodb:example"})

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
            self.assertEqual(runtime["ProtocolConfiguration"], "HTTP")
            self.assertEqual(runtime["AgentRuntimeArtifact"], {"CodeConfiguration": {
                "Code": {"S3": {"Bucket": self.config["runtime"]["bucket"],
                                 "Prefix": self.config["runtime"]["key"],
                                 "VersionId": self.config["runtime"]["version"]}},
                "Runtime": "PYTHON_3_12", "EntryPoint": ["runtime_main.py"],
            }})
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
            zip_resource = generate.arn("s3:::" + self.config["runtime"]["bucket"] + "/" + self.config["runtime"]["key"])
            deny_outside = next(s["NotResource"] for s in data if s.get("Action") == "s3:*")
            self.assertEqual(len(deny_outside), 3)
            self.assertIn(zip_resource, deny_outside)
            self.assertNotIn("lambda/example.zip", json.dumps(data))
            version = self.config["runtime"]["version"]
            self.assertIn(generate.statement("s3:GetObjectVersion", zip_resource,
                                             {"StringEquals": {"s3:VersionId": version}}), data)
            self.assertIn(generate.statement("s3:GetObjectVersion", zip_resource,
                                             {"StringNotEquals": {"s3:VersionId": version}}, "Deny"), data)
            self.assertIn({"Effect": "Deny", "NotAction": "s3:GetObjectVersion", "Resource": zip_resource}, data)
            self.assertTrue(any(s.get("NotAction") == ["s3:GetObject", "s3:ListBucket"] for s in data))
            self.assertNotIn("RetrieveAndGenerate", json.dumps(data))
            self.assertNotIn("ecr:", json.dumps(data))
        auth = self.base["AuthorizerRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
        tool = self.base["ToolRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
        self.assertEqual(auth[1]["Condition"]["ForAllValues:StringLike"]["dynamodb:LeadingKeys"], ["KEY#*"])
        self.assertEqual(tool[2]["Condition"]["ForAllValues:StringLike"]["dynamodb:LeadingKeys"], ["NONCE#*"])

    def test_multiple_sources_keep_resources_and_scope_by_bucket(self):
        self.assertEqual(set(generate.stack(self.example)["Resources"]), set(self.base))
        cfg = copy.deepcopy(self.config)
        sales = cfg["departments"]["sales"]
        sales.pop("kb")
        sales.pop("bucket")
        sales.pop("prefix")
        sales.update(knowledgeBases=["EXAMPLE001", "EXAMPLE004"], s3Mounts=[
            {"bucket": "example-department-data", "prefix": "sales/", "mountPath": "/mnt/primary"},
            {"bucket": "example-department-data", "prefix": "sales-archive/", "mountPath": "/mnt/archive",
             "contextFile": "archive.txt"},
            {"bucket": "example-secondary-data", "prefix": "sales/", "mountPath": "/mnt/secondary"},
        ])
        resources = generate.stack(cfg)["Resources"]
        self.assertEqual(set(resources), set(self.base))
        self.assertEqual(resources["DepartmentSupportRuntime"], self.base["DepartmentSupportRuntime"])
        properties = resources["DepartmentSalesRuntime"]["Properties"]
        self.assertEqual([cfg["S3BucketMount"]["MountPath"] for cfg in properties["FilesystemConfigurations"]],
                         ["/mnt/primary", "/mnt/archive", "/mnt/secondary"])
        self.assertEqual(json.loads(properties["EnvironmentVariables"]["KB_IDS"]), sales["knowledgeBases"])
        self.assertEqual(json.loads(properties["EnvironmentVariables"]["CONTEXT_FILES"]), ["/mnt/archive/archive.txt"])
        data = resources["DepartmentSalesRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
        denies = {s["Resource"]["Fn::Sub"]: s["Condition"]["StringNotLike"]["s3:prefix"] for s in data
                  if s.get("Action") == "s3:ListBucket" and s["Effect"] == "Deny"}
        self.assertEqual(denies, {
            "arn:${AWS::Partition}:s3:::example-department-data": ["sales/", "sales/*", "sales-archive/", "sales-archive/*"],
            "arn:${AWS::Partition}:s3:::example-secondary-data": ["sales/", "sales/*"],
        })
        retrieve = [s["Resource"]["Fn::Sub"].split("/")[-1] for s in data if s.get("Action") == "bedrock:Retrieve"]
        self.assertEqual(retrieve, sales["knowledgeBases"])
        for case, message in (
            ({"kb": "EXAMPLE001"}, "knowledgeBases or kb"),
            ({"knowledgeBases": ["EXAMPLE001", "EXAMPLE002"]}, "distinct KB"),
            ({"knowledgeBases": ["EXAMPLE001", "EXAMPLE001"]}, "distinct KB"),
            ({"s3Mounts": [{**m, "mountPath": "/mnt/same"} for m in sales["s3Mounts"]]}, "mountPath"),
            ({"s3Mounts": [sales["s3Mounts"][0], {**sales["s3Mounts"][1], "prefix": "support/sub/"}]}, "overlapping"),
            ({"s3Mounts": sales["s3Mounts"] * 2}, "1 to 5 S3 mounts"),
        ):
            invalid = copy.deepcopy(cfg)
            invalid["departments"]["sales"].update(case)
            with self.subTest(case=case), self.assertRaisesRegex(ValueError, message):
                generate.stack(invalid)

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

    def test_shared_data_requires_named_verification_and_explicit_opt_in(self):
        cfg = copy.deepcopy(self.config)
        original = cfg["departments"]["sales"]
        for dep in cfg["departments"].values():
            dep.update(bucket=original["bucket"], prefix=original["prefix"], kb=original["kb"])
        with self.assertRaisesRegex(ValueError, "overlapping"):
            generate.stack(cfg)
        cfg["environment"] = "verification"
        with self.assertRaisesRegex(ValueError, "overlapping"):
            generate.stack(cfg)
        cfg["allowSharedVerificationData"] = True
        self.assertEqual(set(generate.stack(cfg)["Resources"]), set(self.base))
        cfg["departments"]["systems"]["prefix"] += "child/"
        with self.assertRaisesRegex(ValueError, "overlapping"):
            generate.stack(cfg)
        cfg["environment"] = "production"
        with self.assertRaisesRegex(ValueError, "requires environment=verification"):
            generate.stack(cfg)

    def test_zip_parameters_must_be_distinct_versioned_and_outside_mount(self):
        for reason, settings in (("versioned", {"version": "null"}),
                ("keys must differ", {"key": self.config["lambda"]["key"]}),
                ("same distribution bucket", {"bucket": "another-example-bucket"})):
            cfg = copy.deepcopy(self.config)
            cfg["runtime"].update(settings)
            with self.assertRaisesRegex(ValueError, reason):
                generate.stack(cfg)
        cfg = copy.deepcopy(self.config)
        cfg["departments"]["sales"].update(bucket=cfg["runtime"]["bucket"], prefix="runtime/")
        with self.assertRaisesRegex(ValueError, "ZIP is within"):
            generate.stack(cfg)

    def test_kms_distribution_zip_decryption_is_scoped(self):
        cfg = copy.deepcopy(self.config)
        code = cfg["runtime"]
        code["kmsKeyId"] = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        resources = generate.stack(cfg)["Resources"]
        policies = resources["DepartmentSalesRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
        decrypt, = [s for s in policies if s.get("Action") == "kms:Decrypt"]
        self.assertEqual(decrypt["Resource"], generate.arn(
            "kms:${AWS::Region}:${AWS::AccountId}:key/" + code["kmsKeyId"]))
        self.assertEqual(decrypt["Condition"]["StringEquals"], {
            "kms:ViaService": generate.sub("s3.${AWS::Region}.${AWS::URLSuffix}"),
            "kms:EncryptionContext:aws:s3:arn": [generate.arn("s3:::" + code["bucket"] + "/" + code["key"]),
                                                generate.arn("s3:::" + code["bucket"])],
        })
