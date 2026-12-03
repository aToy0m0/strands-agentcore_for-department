"""Generate the department stack from one environment configuration."""
import argparse
import hashlib
import json
import re
from pathlib import Path

import yaml

from app.budget import GLOBAL_LIMIT_KEY, runtime_limit_key, runtime_month_key, settings as cost_settings
from app.contracts import DEPARTMENT, EXTERNAL_PROVIDERS, INITIAL_TARGET, INVOKE_TIMEOUT, JOB_ROUTE, PROOF_HEADER, ROUTE, TOOL_NAME
from app.proof import GENERATION
from app.contracts import canonical, strict_json
from package_runtime import RUNTIME_PYTHON

ROOT = Path(__file__).resolve().parent
REGIONS = {"us-east-1", "us-east-2", "us-west-2", "eu-north-1", "ap-southeast-2"}
MODEL = "amazon.nova-lite-v1:0"
HAIKU = "anthropic.claude-haiku-5-5"
HAIKU_PROFILES = {
    "us." + HAIKU: (("us-east-1", "us-east-2", "us-west-2"), ("us-east-1", "us-east-2", "us-west-2")),
    "eu." + HAIKU: (("eu-north-1",), ("eu-central-1", "eu-north-1", "eu-south-1", "eu-south-2", "eu-west-1", "eu-west-3")),
    "au." + HAIKU: (("ap-southeast-2",), ("ap-southeast-2", "ap-southeast-4")),
}
NAME = r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*"
BUCKET = r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]"
STAGE = "mcp"
MAX_MOUNTS = 5
MAX_KNOWLEDGE_BASES = 5


def ref(name):
    return {"Ref": name}


def att(name, field="Arn"):
    return {"Fn::GetAtt": [name, field]}


def sub(value, **bindings):
    return {"Fn::Sub": [value, bindings] if bindings else value}


def arn(tail):
    return sub("arn:${AWS::Partition}:" + tail)


def matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def check(ok, message):
    if not ok:
        raise ValueError(message)


def fields(value, required, optional=()):
    check(type(value) is dict and set(required) <= set(value) <= set(required) | set(optional),
          f"expected {required}; optional: {optional}")


def logical(value):
    return "".join(part.capitalize() for part in value.split("-"))


def validate_zip(asset, name):
    fields(asset, ("bucket", "key", "version"), ("kmsKeyId",) if name == "runtime" else ())
    check(matches(asset["bucket"], BUCKET) and matches(asset["key"], r"[A-Za-z0-9][A-Za-z0-9._/-]{0,500}\.zip")
          and not any(part in {"", ".", ".."} for part in asset["key"].split("/"))
          and matches(asset["version"], r"[A-Za-z0-9._+/=\-]{1,1024}")
          and asset["version"].lower() not in {"null", "none"}, f"{name}: expected versioned S3 ZIP")
    if "kmsKeyId" in asset:
        check(matches(asset["kmsKeyId"], r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"),
              "runtime: invalid distribution KMS key ID")


def department_sources(item):
    mounts = item.get("s3Mounts")
    if "s3Mounts" not in item:
        mounts = [{**{key: item[key] for key in ("bucket", "prefix", "documentKeyId", "contextFile")
                      if key in item}, "mountPath": "/mnt/department"}]
    kbs = item["knowledgeBases"] if "knowledgeBases" in item else [item["kb"]]
    return mounts, kbs


def load_config(path):
    cfg = strict_json(path.read_text(encoding="utf-8"))
    if type(cfg) is not dict or type(cfg.get("departments")) is not dict:
        return cfg
    base = path.resolve().parent
    for department, item in cfg["departments"].items():
        if type(item) is not dict:
            continue
        check("runtimeSettings" not in item, f"{department}: use runtimeSettingsFile in deployment config")
        if "runtimeSettingsFile" in item:
            filename = item.pop("runtimeSettingsFile")
            check(isinstance(filename, str) and filename.endswith(".json"), f"{department}: invalid runtimeSettingsFile")
            relative = Path(filename)
            target = (base / relative).resolve()
            check(not relative.is_absolute() and target.is_relative_to(base),
                  f"{department}: runtimeSettingsFile must stay under the deployment config directory")
            item["runtimeSettings"] = strict_json(target.read_text(encoding="utf-8"))
    return cfg


def telemetry_destination(settings):
    telemetry = settings.get("telemetry", {})
    fields(telemetry, (), ("enabled", "logGroup", "logStream"))
    enabled = telemetry.get("enabled", True)
    check(type(enabled) is bool, "telemetry.enabled must be boolean")
    group = telemetry.get("logGroup")
    stream = telemetry.get("logStream")
    name = r"[A-Za-z0-9_./#-]{1,512}"
    check("logGroup" not in telemetry or matches(group, name), "invalid telemetry.logGroup")
    check("logStream" not in telemetry or matches(stream, name), "invalid telemetry.logStream")
    check(not enabled or not group or stream, "telemetry.logStream is required with logGroup")
    return (group, stream) if enabled and group else None


def validate(cfg):
    fields(cfg, ("project", "region", "model", "lambda", "runtime", "departments"),
           ("mcpTargets", "acceptingRequests", "environment", "allowSharedVerificationData", "existingKeyLedgerName",
            "costControl"))
    if "costControl" in cfg:
        cost_settings(cfg["costControl"])
    check(matches(cfg["project"], NAME) and len(cfg["project"]) <= 24, "invalid project")
    region, model = cfg["region"], cfg["model"]
    check(isinstance(region, str) and region in REGIONS and isinstance(model, str)
          and (model == MODEL or (model in HAIKU_PROFILES and region in HAIKU_PROFILES[model][0])),
          "unsupported combination of V2 region and Bedrock model")
    check(type(cfg.get("acceptingRequests", True)) is bool, "acceptingRequests must be boolean")
    if "existingKeyLedgerName" in cfg:
        check(matches(cfg["existingKeyLedgerName"], r"[a-zA-Z0-9_.-]{3,255}"), "invalid existingKeyLedgerName")
    environment = cfg.get("environment", "production")
    share = cfg.get("allowSharedVerificationData", False)
    check(environment in ("production", "verification"), "invalid environment")
    check(type(share) is bool and (not share or environment == "verification"),
          "allowSharedVerificationData requires environment=verification")
    for artifact in ("lambda", "runtime"):
        validate_zip(cfg[artifact], artifact)
    check(cfg["lambda"]["bucket"] == cfg["runtime"]["bucket"], "use the same distribution bucket for both ZIPs")
    check(cfg["lambda"]["key"] != cfg["runtime"]["key"], "Lambda and Runtime ZIP keys must differ")
    departments = cfg["departments"]
    check(type(departments) is dict and 1 <= len(departments) <= 10, "configure 1 to 10 departments")
    buckets, kbs = [], set()
    for dep, item in departments.items():
        check(matches(dep, DEPARTMENT), f"invalid department: {dep}")
        legacy_mount = {"bucket", "prefix", "documentKeyId", "contextFile"}
        fields(item, ("label",), (*sorted(legacy_mount), "kb", "s3Mounts", "knowledgeBases",
                                  "keyGenerations", "signingGeneration", "knowledgeBaseDescriptions", "runtimeSettings"))
        runtime_settings = item.get("runtimeSettings", {})
        if type(runtime_settings) is dict and "monthlyLimitUsd" in runtime_settings:
            raise ValueError(f"{dep}: move monthlyLimitUsd to the BudgetLedger {runtime_limit_key(dep)} row before deployment")
        fields(runtime_settings, (), ("telemetry", "providers"))
        telemetry_destination(runtime_settings)
        providers = runtime_settings.get("providers", {})
        check(type(providers) is dict and providers.keys() <= set(EXTERNAL_PROVIDERS),
              f"{dep}: unsupported external model provider")
        for provider, options in providers.items():
            label = f"{dep}: {provider}"
            fields(options, ("modelId", "secretResourceName"), ("costControl",))
            check(matches(options["modelId"], r"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}"),
                  f"{label}: invalid modelId")
            check(matches(options["secretResourceName"], r"[A-Za-z0-9/_+=.@-]{1,512}-[A-Za-z0-9]{6}"),
                  f"{label}: expected the full Secrets Manager resource name including its AWS suffix")
            check("costControl" in options if "costControl" in cfg else "costControl" not in options,
                  f"{label}: provider costControl must match stack costControl being enabled")
            if "costControl" in options:
                cost_settings(options["costControl"])
        check(isinstance(item["label"], str) and 1 <= len(item["label"]) <= 40
              and item["label"].isprintable(), f"{dep}: invalid label")
        check(not (legacy_mount & item.keys()) if "s3Mounts" in item else {"bucket", "prefix"} <= item.keys(),
              f"{dep}: configure s3Mounts or the legacy S3 fields")
        check(("knowledgeBases" in item) != ("kb" in item),
              f"{dep}: configure knowledgeBases or kb")
        mounts, department_kbs = department_sources(item)
        check(isinstance(mounts, list) and 1 <= len(mounts) <= MAX_MOUNTS,
              f"{dep}: configure 1 to {MAX_MOUNTS} S3 mounts")
        paths = set()
        for mount in mounts:
            fields(mount, ("bucket", "prefix", "mountPath"), ("documentKeyId", "contextFile"))
            bucket, prefix, path = mount["bucket"], mount["prefix"], mount["mountPath"]
            check(matches(bucket, BUCKET) and matches(prefix, r"(?:[A-Za-z0-9][A-Za-z0-9._-]*/)+")
                  and len(prefix) <= 1024, f"{dep}: invalid bucket or fixed prefix")
            check(matches(path, r"/mnt/[A-Za-z0-9._-]{1,195}") and path[5:] not in {".", ".."}
                  and path not in paths, f"{dep}: invalid or duplicate mountPath")
            paths.add(path)
            check(not any(bucket == b and (prefix.startswith(p) or p.startswith(prefix))
                          and not (share and dep != owner and prefix == p) for b, p, owner in buckets),
                  f"{dep}: overlapping S3 prefix")
            check(not any(bucket == cfg[artifact]["bucket"] and cfg[artifact]["key"].startswith(prefix)
                          for artifact in ("lambda", "runtime")), f"{dep}: distribution ZIP is within the data prefix")
            buckets.append((bucket, prefix, dep))
            if "documentKeyId" in mount:
                check(matches(mount["documentKeyId"], r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"),
                      f"{dep}: invalid S3 KMS key ID")
            if "contextFile" in mount:
                check(matches(mount["contextFile"], r"[A-Za-z0-9_-]{1,64}\.txt"),
                      f"{dep}: invalid context filename")
        check(isinstance(department_kbs, list) and 1 <= len(department_kbs) <= MAX_KNOWLEDGE_BASES
              and all(matches(kb, r"[a-zA-Z0-9]{10}") for kb in department_kbs)
              and len(set(department_kbs)) == len(department_kbs)
              and (share or kbs.isdisjoint(department_kbs)), f"{dep}: expected 1 to {MAX_KNOWLEDGE_BASES} distinct KB IDs")
        kbs.update(department_kbs)
        descriptions = item.get("knowledgeBaseDescriptions", {})
        check(type(descriptions) is dict and descriptions.keys() <= set(department_kbs)
              and all(isinstance(v, str) and 1 <= len(v) <= 60 and v.strip() and v.isprintable()
                      for v in descriptions.values()), f"{dep}: invalid knowledgeBaseDescriptions")
        generations = item.get("keyGenerations", ["v1"])
        check(isinstance(generations, list) and 1 <= len(generations) <= 2
              and all(matches(g, GENERATION) for g in generations)
              and len(set(generations)) == len(generations)
              and item.get("signingGeneration", "v1") in generations, f"{dep}: invalid key generations")
    targets = cfg.get("mcpTargets", {})
    check(type(targets) is dict and len(targets) <= 2, "at most two managed MCP targets")
    seen = {logical(INITIAL_TARGET)}
    for name, target in targets.items():
        check(matches(name, NAME) and len(name) <= 30 and logical(name) not in seen,
              f"invalid or conflicting MCP target ID: {name}")
        seen.add(logical(name))
        fields(target, ("departments",))
        scopes = target["departments"]
        check(isinstance(scopes, list) and scopes and all(isinstance(dep, str) and dep in departments for dep in scopes)
              and len(set(scopes)) == len(scopes), f"{name}: invalid MCP allowlist")


def statement(action, resource, conditions=None, effect="Allow"):
    doc = {"Effect": effect, "Action": action, "Resource": resource}
    if conditions:
        doc["Condition"] = conditions
    return doc


def bedrock_model_access(model):
    if model == MODEL:
        return [statement("bedrock:InvokeModel", arn("bedrock:${AWS::Region}::foundation-model/" + model))]
    profile = arn("bedrock:${AWS::Region}:${AWS::AccountId}:inference-profile/" + model)
    targets = [arn(f"bedrock:{region}::foundation-model/{HAIKU}") for region in HAIKU_PROFILES[model][1]]
    return [statement("bedrock:InvokeModel", profile),
            statement("bedrock:InvokeModel", targets, {"StringEquals": {"bedrock:InferenceProfileArn": profile}})]


def policy(statements):
    return {"Version": "2012-10-17", "Statement": list(statements)}


def leading(*prefixes):
    return {"ForAllValues:StringLike": {"dynamodb:LeadingKeys": list(prefixes)},
            "Null": {"dynamodb:LeadingKeys": "false"}}


def dump(data):
    return json.dumps(data, ensure_ascii=True, separators=(",", ":"))


def stack(cfg):
    validate(cfg)
    cost = cost_settings(cfg["costControl"]) if "costControl" in cfg else None
    project = cfg["project"]
    departments = dict(sorted(cfg["departments"].items()))
    targets = dict(sorted(cfg.get("mcpTargets", {}).items()))
    resources = {}

    def add(name, kind, purpose, properties, *, depends=(), retain=False):
        item = {"Type": kind, "Metadata": {"Purpose": purpose}, "Properties": properties}
        if depends:
            item["DependsOn"] = list(depends)
        if retain:
            item.update(DeletionPolicy="Retain", UpdateReplacePolicy="Retain")
        elif kind in {"AWS::DynamoDB::Table", "AWS::Logs::LogGroup"}:
            item.update(DeletionPolicy="Delete", UpdateReplacePolicy="Delete")
        resources[name] = item

    def role(name, service, access=(), trust=None):
        assume = {"Effect": "Allow", "Principal": {"Service": service}, "Action": "sts:AssumeRole"}
        if trust:
            assume["Condition"] = trust
        props = {"AssumeRolePolicyDocument": policy([assume])}
        if access:
            props["Policies"] = [{"PolicyName": "Access", "PolicyDocument": policy(access)}]
        add(name, "AWS::IAM::Role", "専用の実行権限", props)

    def group(name, prefix):
        add(name, "AWS::Logs::LogGroup", "180日の運用ログ",
            {"LogGroupName": sub(prefix + "/${AWS::StackName}-" + name), "RetentionInDays": 180})

    asset = cfg["lambda"]

    def function(name, handler, purpose, access, env=None, timeout=10, *, runtime="python3.12", concurrency=None):
        group(name + "Log", "/aws/lambda")
        role(name + "Role", "lambda.amazonaws.com", [
            statement(["logs:CreateLogStream", "logs:PutLogEvents"], att(name + "Log")), *access,
        ])
        props = {"Runtime": runtime, "Handler": handler, "Role": att(name + "Role"),
                 "Code": {"S3Bucket": asset["bucket"], "S3Key": asset["key"], "S3ObjectVersion": asset["version"]},
                 "Timeout": timeout, "LoggingConfig": {"LogGroup": ref(name + "Log")}}
        if env is not None:
            props["Environment"] = {"Variables": env}
        if concurrency is not None:
            props["ReservedConcurrentExecutions"] = concurrency
        add(name, "AWS::Lambda::Function", purpose, props)

    def http_api(name, stage, purpose):
        add(name, "AWS::ApiGatewayV2::Api", purpose,
            {"Name": project + "-" + name.lower(), "ProtocolType": "HTTP"})
        group(name + "Log", "/aws/apigateway")
        add(name + "Stage", "AWS::ApiGatewayV2::Stage", "HTTP APIのステージ", {
            "ApiId": ref(name), "StageName": stage, "AutoDeploy": True,
            "DefaultRouteSettings": {"ThrottlingRateLimit": 10, "ThrottlingBurstLimit": 20},
            "AccessLogSettings": {"DestinationArn": att(name + "Log"), "Format": dump({
                "requestId": "$context.requestId", "route": "$context.routeKey",
                "status": "$context.status", "latency": "$context.responseLatency",
            })},
        })

    def integration(api, fn):
        add(api + "Integration", "AWS::ApiGatewayV2::Integration", "Lambdaプロキシ統合", {
            "ApiId": ref(api), "IntegrationType": "AWS_PROXY", "IntegrationUri": att(fn),
            "PayloadFormatVersion": "2.0", "TimeoutInMillis": 30000,
        })

    def execute_api(api, path):
        return sub("arn:${AWS::Partition}:execute-api:${AWS::Region}:${AWS::AccountId}:${Api}/" + path,
                   Api=ref(api))

    def permit_api(name, fn, source):
        add(name, "AWS::Lambda::Permission", "指定APIからのLambda起動", {
            "FunctionName": ref(fn), "Action": "lambda:InvokeFunction",
            "Principal": "apigateway.amazonaws.com", "SourceArn": source,
        })

    def route(name, api, key, authorization, **extra):
        add(name, "AWS::ApiGatewayV2::Route", "認証付きHTTPルート", {
            "ApiId": ref(api), "RouteKey": key, "AuthorizationType": authorization,
            "Target": sub("integrations/${Integration}", Integration=ref(api + "Integration")), **extra,
        })

    def schema(*pairs):
        return [{"AttributeName": n, "KeyType": k} for n, k in pairs]

    table = {"BillingMode": "PAY_PER_REQUEST", "SSESpecification": {"SSEEnabled": True},
             "PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": True},
             "KeySchema": schema(("pk", "HASH"))}
    pk = [{"AttributeName": "pk", "AttributeType": "S"}]
    if "existingKeyLedgerName" in cfg:
        ledger_name = cfg["existingKeyLedgerName"]
        ledger_arn = arn("dynamodb:${AWS::Region}:${AWS::AccountId}:table/" + ledger_name)
    else:
        add("KeyLedger", "AWS::DynamoDB::Table", "システムキー・認可と短寿命nonce", {
            **table, "AttributeDefinitions": pk,
            "TimeToLiveSpecification": {"AttributeName": "deleteAfter", "Enabled": True},
        }, retain=True)
        ledger_name, ledger_arn = ref("KeyLedger"), att("KeyLedger")
    add("Conversations", "AWS::DynamoDB::Table", "Runtimeが保存・復元する会話ターン", {
        "BillingMode": "PAY_PER_REQUEST", "SSESpecification": {"SSEEnabled": True},
        "AttributeDefinitions": pk + [{"AttributeName": "sk", "AttributeType": "S"}],
        "KeySchema": schema(("pk", "HASH"), ("sk", "RANGE")),
        "TimeToLiveSpecification": {"AttributeName": "expiresAt", "Enabled": True},
    })
    if cost:
        add("BudgetLedger", "AWS::DynamoDB::Table", "Bedrock推論の月次集計と利用イベント", {
            **table, "AttributeDefinitions": pk,
            "TimeToLiveSpecification": {"AttributeName": "expiresAt", "Enabled": True},
        })

    add("Jobs", "AWS::DynamoDB::Table", "システム・部署別の非同期ジョブと結果", {
        **table, "AttributeDefinitions": pk,
        "TimeToLiveSpecification": {"AttributeName": "expiresAt", "Enabled": True},
        "StreamSpecification": {"StreamViewType": "KEYS_ONLY"},
    })

    function("Authorizer", "app.handlers.authorize", "強整合のシステムキー認証",
             [statement("dynamodb:GetItem", ledger_arn, leading("KEY#*"))], {"KEY_TABLE": ledger_name})
    http_api("HttpApi", "$default", "業務システム用HTTP API")
    integration("HttpApi", "Invoke")
    add("HttpAuthorizer", "AWS::ApiGatewayV2::Authorizer", "キャッシュなしのREQUEST authorizer", {
        "ApiId": ref("HttpApi"), "Name": "department-key", "AuthorizerType": "REQUEST",
        "AuthorizerUri": sub("arn:${AWS::Partition}:apigateway:${AWS::Region}:lambda:path/2015-03-31/"
                             "functions/${AuthorizerArn}/invocations", AuthorizerArn=att("Authorizer")),
        "AuthorizerPayloadFormatVersion": "2.0", "EnableSimpleResponses": True,
        "AuthorizerResultTtlInSeconds": 0, "IdentitySource": ["$request.header.X-Department-Key"],
    })
    permit_api("InvokeAuthorizer", "Authorizer", sub(
        "arn:${AWS::Partition}:execute-api:${AWS::Region}:${AWS::AccountId}:${Api}/authorizers/${AuthorizerId}",
        Api=ref("HttpApi"), AuthorizerId=ref("HttpAuthorizer")))
    route("InvokeRoute", "HttpApi", ROUTE, "CUSTOM", AuthorizerId=ref("HttpAuthorizer"))
    route("JobRoute", "HttpApi", JOB_ROUTE, "CUSTOM", AuthorizerId=ref("HttpAuthorizer"))
    method, path = ROUTE.split()
    permit_api("InvokeHttpPermission", "Invoke",
               execute_api("HttpApi", f"$default/{method}" + re.sub(r"\{[^}]+\}", "*", path)))
    permit_api("JobHttpPermission", "Invoke", execute_api("HttpApi", "$default/GET/v1/departments/*/jobs/*"))

    account_region = "${AWS::Region}:${AWS::AccountId}:"
    gateway_name = project + "-tools"
    role("GatewayRole", "bedrock-agentcore.amazonaws.com", trust={
        "StringEquals": {"aws:SourceAccount": ref("AWS::AccountId")},
        "ArnLike": {"aws:SourceArn": arn("bedrock-agentcore:" + account_region + "gateway/" + gateway_name + "-*")},
    })
    add("Gateway", "AWS::BedrockAgentCore::Gateway", "共有IAM認証MCP Gateway", {
        "Name": gateway_name, "RoleArn": att("GatewayRole"), "AuthorizerType": "AWS_IAM", "ProtocolType": "MCP",
    })
    runtime_name_prefix = project.replace("-", "_") + "_"
    log_arn_prefix = "logs:" + account_region + "log-group:/aws/bedrock-agentcore/runtimes/"
    function("SetRuntimeRetention", "app.log_retention.handler", "Runtime既定ログの保持期間を設定", [
        statement(["logs:CreateLogGroup", "logs:PutRetentionPolicy", "logs:TagResource",
                   "logs:ListTagsForResource", "logs:DeleteLogGroup"],
                  arn(log_arn_prefix + runtime_name_prefix + "*-DEFAULT")),
        statement("logs:DescribeLogGroups", "*"),
    ], timeout=90)
    add("RuntimeLogCleanup", "Custom::RuntimeLogRetention", "Runtime削除後に当該スタックの既定ログを削除", {
        "ServiceToken": att("SetRuntimeRetention"), "ServiceTimeout": 100, "Mode": "cleanup",
        "LogGroupPrefix": "/aws/bedrock-agentcore/runtimes/" + runtime_name_prefix,
        "LogArnPrefix": arn(log_arn_prefix),
    })

    code = cfg["runtime"]
    code_object = arn("s3:::" + code["bucket"] + "/" + code["key"])
    keys, runtimes = {}, {}
    runtime_arns, ready = [], []
    for dep, item in departments.items():
        base = "Department" + logical(dep)
        runtime, executor = base + "Runtime", base + "Role"
        name = runtime_name_prefix + dep
        runtime_arn = att(runtime, "AgentRuntimeArn")
        runtimes["Arn" + logical(dep)] = runtime_arn
        runtime_arns.extend([runtime_arn, sub("${RuntimeArn}/endpoint/DEFAULT", RuntimeArn=runtime_arn)])

        keys[dep] = {}
        for gen in sorted(item.get("keyGenerations", ["v1"])):
            key = base + "Proof" + logical(gen)
            keys[dep][gen] = key
            add(key, "AWS::KMS::Key", f"{dep} の署名鍵 {gen}", {
                "Description": f"Department proof {dep} {gen}", "KeySpec": "HMAC_256",
                "KeyUsage": "GENERATE_VERIFY_MAC", "PendingWindowInDays": 7,
                "KeyPolicy": policy([{"Effect": "Allow", "Principal": {
                    "AWS": arn("iam::${AWS::AccountId}:root")}, "Action": "kms:*", "Resource": "*"},
                    {"Effect": "Deny", "Principal": "*", "Action": "kms:GenerateMac", "Resource": "*",
                     "Condition": {"ArnNotEquals": {"aws:PrincipalArn": att(executor)}}}]),
            })
        generation = item.get("signingGeneration", "v1")
        sign_key = att(keys[dep][generation])
        mounts, knowledge_bases = department_sources(item)
        bucket_prefixes = {}
        objects = []
        for mount in mounts:
            bucket = mount["bucket"]
            prefix = mount["prefix"]
            bucket_prefixes.setdefault(bucket, []).extend([prefix, prefix + "*"])
            objects.append(arn(f"s3:::{bucket}/{prefix}*"))
        lists = [(arn("s3:::" + bucket), prefixes) for bucket, prefixes in bucket_prefixes.items()]
        buckets = [bucket for bucket, _ in lists]
        data = [
            *(statement("s3:ListBucket", bucket, {"StringLike": {"s3:prefix": prefixes}})
              for bucket, prefixes in lists),
            statement("s3:GetObject", objects[0] if len(objects) == 1 else objects),
            {"Effect": "Deny", "Action": "s3:*", "NotResource": [*buckets, *objects, code_object]},
            *(statement("s3:ListBucket", bucket, {"StringNotLike": {"s3:prefix": prefixes}}, "Deny")
              for bucket, prefixes in lists),
            {"Effect": "Deny", "NotAction": ["s3:GetObject", "s3:ListBucket"], "Resource": [*buckets, *objects]},
            statement("s3:GetObjectVersion", code_object, {"StringEquals": {"s3:VersionId": code["version"]}}),
            statement("s3:GetObjectVersion", code_object, {"StringNotEquals": {"s3:VersionId": code["version"]}}, "Deny"),
            {"Effect": "Deny", "NotAction": "s3:GetObjectVersion", "Resource": code_object},
            *(statement("bedrock:Retrieve", arn("bedrock:" + account_region + "knowledge-base/" + kb))
              for kb in knowledge_bases),
            *bedrock_model_access(cfg["model"]),
        ]
        document_keys = dict.fromkeys(mount["documentKeyId"] for mount in mounts if "documentKeyId" in mount)
        for key in document_keys:
            data.append(statement("kms:Decrypt", arn("kms:" + account_region + "key/" + key),
                                  {"StringEquals": {"kms:ViaService": sub("s3.${AWS::Region}.${AWS::URLSuffix}")}}))
        if "kmsKeyId" in code:
            data.append(statement("kms:Decrypt", arn("kms:" + account_region + "key/" + code["kmsKeyId"]), {
                "StringEquals": {
                    "kms:ViaService": sub("s3.${AWS::Region}.${AWS::URLSuffix}"),
                    "kms:EncryptionContext:aws:s3:arn": [code_object, arn("s3:::" + code["bucket"])],
                },
            }))
        role(executor, "bedrock-agentcore.amazonaws.com", [
            *data,
            statement(["logs:CreateLogGroup", "logs:DescribeLogStreams"], arn(log_arn_prefix + name + "-*")),
            statement(["logs:CreateLogStream", "logs:PutLogEvents"], arn(log_arn_prefix + name + "-*:log-stream:*")),
            statement("logs:DescribeLogGroups", "*"),
        ], {"StringEquals": {"aws:SourceAccount": ref("AWS::AccountId")},
            "ArnLike": {"aws:SourceArn": arn("bedrock-agentcore:" + account_region + "*")}})
        active_tools = [INITIAL_TARGET] + [t for t, options in targets.items() if dep in options["departments"]]
        variables = {
            "PROOF_KEY": sign_key, "KEY_GENERATION": generation, "DEPARTMENT": dep,
            "MODEL_ID": cfg["model"],
            "CONVERSATIONS_TABLE": ref("Conversations"),
            "GATEWAY_ID": att("Gateway", "GatewayIdentifier"), "GATEWAY_URL": att("Gateway", "GatewayUrl"),
            "TOOLS": dump([f"{t}___{TOOL_NAME}" for t in active_tools]),
        }
        if "kb" in item:
            variables["KB_ID"] = item["kb"]
        else:
            variables["KB_IDS"] = dump(knowledge_bases)
        context_files = [mount["mountPath"] + "/" + mount["contextFile"]
                         for mount in mounts if "contextFile" in mount]
        if "contextFile" in item:
            variables["CONTEXT_FILE"] = context_files[0]
        elif context_files:
            variables["CONTEXT_FILES"] = dump(context_files)
        if item.get("knowledgeBaseDescriptions"):
            variables["KB_DESCRIPTIONS"] = json.dumps(item["knowledgeBaseDescriptions"], ensure_ascii=False,
                                                      separators=(",", ":"))
        telemetry = telemetry_destination(item.get("runtimeSettings", {}))
        if telemetry:
            log_group, log_stream = telemetry
            variables.update(OTEL_LOG_GROUP=log_group, OTEL_LOG_STREAM=log_stream, OTEL_AWS_REGION=cfg["region"],
                             OTEL_SERVICE_NAME=f"{project}-{dep}")
        external = {}
        secrets = []
        for provider, options in item.get("runtimeSettings", {}).get("providers", {}).items():
            secret = "arn:${AWS::Partition}:secretsmanager:" + account_region + "secret:" + options["secretResourceName"]
            secrets.append(sub(secret))
            external[provider] = {"modelId": options["modelId"], "secretArn": secret}
            if cost:
                external[provider]["rates"] = cost_settings(options["costControl"])
        if external:
            variables["EXTERNAL_MODELS"] = sub(dump(external))
        if cost:
            variables.update(BUDGET_TABLE=ref("BudgetLedger"), BUDGET_SETTINGS=dump(cost))
        add(runtime, "AWS::BedrockAgentCore::Runtime", f"{dep} 部署のV2 Runtime", {
            "AgentRuntimeName": name, "RoleArn": att(executor), "PlatformVersion": "V2",
            "NetworkConfiguration": {"NetworkMode": "PUBLIC"}, "ProtocolConfiguration": "HTTP",
            "AgentRuntimeArtifact": {"CodeConfiguration": {
                "Code": {"S3": {"Bucket": code["bucket"], "Prefix": code["key"], "VersionId": code["version"]}},
                "Runtime": "PYTHON_{}_{}".format(*RUNTIME_PYTHON), "EntryPoint": ["runtime_main.py"],
            }},
            "EnvironmentVariables": variables, "FilesystemConfigurations": [{"S3BucketMount": {
                "Bucket": mount["bucket"], "Prefix": mount["prefix"], "MountPath": mount["mountPath"],
            }} for mount in mounts],
            "LifecycleConfiguration": {"IdleRuntimeSessionTimeout": 60, "MaxLifetime": 120},
        }, depends=("RuntimeLogCleanup",))
        scope = {"ArnEquals": {"aws:AgentCoreRuntimeSourceArn": runtime_arn}}
        conversation_scope = {**scope,
            "ForAllValues:StringEquals": {"dynamodb:LeadingKeys": [dep + "#${aws:AgentCoreRuntimeSourceSid}"]},
            "Null": {"dynamodb:LeadingKeys": "false", "aws:AgentCoreRuntimeSourceSid": "false"},
        }
        telemetry_access = []
        if telemetry:
            telemetry_scope = {**scope, "StringEquals": {"aws:RequestedRegion": ref("AWS::Region")}}
            stream_arn = arn("logs:" + account_region + f"log-group:{log_group}:log-stream:{log_stream}")
            telemetry_access = [
                statement("logs:PutLogEvents", stream_arn, telemetry_scope),
                statement(["xray:PutTraceSegments", "cloudwatch:PutMetricData"], "*", telemetry_scope),
            ]
        budget_access = []
        if cost:
            budget_arn = att("BudgetLedger")
            usage_keys = "USAGE#" + dep + "#${aws:AgentCoreRuntimeSourceSid}#*"
            usage_scope = {**scope, **leading(usage_keys)}
            usage_scope["Null"]["aws:AgentCoreRuntimeSourceSid"] = "false"
            global_month = "MONTH#????-??"
            runtime_month = runtime_month_key(dep, global_month)
            limit_scope = {**scope, **leading(GLOBAL_LIMIT_KEY, runtime_limit_key(dep))}
            month_write_scope = {**scope, **leading(global_month, runtime_month)}
            enclosed = {"StringEquals": {"dynamodb:EnclosingOperation": "TransactWriteItems"}}
            budget_access = [
                statement("dynamodb:GetItem", budget_arn, usage_scope),
                statement("dynamodb:GetItem", budget_arn, limit_scope),
                statement("dynamodb:GetItem", budget_arn, month_write_scope),
                statement("dynamodb:PutItem", budget_arn, {**usage_scope, **enclosed}),
                statement("dynamodb:UpdateItem", budget_arn, {**month_write_scope, **enclosed}),
            ]
        add(base + "SessionPolicy", "AWS::IAM::Policy", "V2セッションの署名・Gateway・会話権限", {
            "PolicyName": "RuntimeSession", "Roles": [ref(executor)],
            "PolicyDocument": policy([statement("kms:GenerateMac", sign_key, scope),
                statement("kms:GenerateMac", [att(k) for k in keys[dep].values()],
                          {"ArnNotEquals": {"aws:AgentCoreRuntimeSourceArn": runtime_arn}}, "Deny"),
                statement("bedrock-agentcore:InvokeGateway", att("Gateway", "GatewayArn"), scope),
                statement(["dynamodb:GetItem", "dynamodb:Query"], att("Conversations"), conversation_scope),
                statement("dynamodb:PutItem", att("Conversations"), {
                    **conversation_scope, "StringEquals": {"dynamodb:EnclosingOperation": "TransactWriteItems"},
                }),
                *budget_access,
                *telemetry_access,
                *([statement("secretsmanager:GetSecretValue", secrets, scope)] if secrets else []),
            ]),
        })
        guard = policy([
            {"Effect": "Deny", "Principal": "*", "Resource": "${RuntimeArn}",
             "Action": ["bedrock-agentcore:InvokeAgentRuntime", "bedrock-agentcore:InvokeAgentRuntimeForUser",
                        "bedrock-agentcore:InvokeAgentRuntimeCommand"],
             "Condition": {"ArnNotEquals": {"aws:PrincipalArn": ["${InvokerArn}", "${WorkerArn}"]}}},
            {"Effect": "Allow", "Principal": {"AWS": ["${InvokerArn}", "${WorkerArn}"]},
             "Action": "bedrock-agentcore:InvokeAgentRuntime", "Resource": "${RuntimeArn}"},
        ])
        add(base + "InvokeGuard", "AWS::BedrockAgentCore::ResourcePolicy", "直接起動を呼び出しLambdaに限定", {
            "ResourceArn": runtime_arn, "Policy": sub(dump(guard), RuntimeArn=runtime_arn,
                                                    InvokerArn=att("InvokeRole"), WorkerArn=att("JobWorkerRole")),
        })
        add(base + "RuntimeLog", "Custom::RuntimeLogRetention", "既定Runtimeログを180日に設定", {
            "ServiceToken": att("SetRuntimeRetention"), "ServiceTimeout": 60,
            "LogGroupName": sub("/aws/bedrock-agentcore/runtimes/${RuntimeId}-DEFAULT",
                                RuntimeId=att(runtime, "AgentRuntimeId")),
            "LogArnPrefix": arn(log_arn_prefix),
        })
        ready += [base + "SessionPolicy", base + "InvokeGuard", base + "RuntimeLog"]

    invoke_access = statement("bedrock-agentcore:InvokeAgentRuntime", runtime_arns)
    invoke_env = {"RUNTIMES": sub(dump({
        dep: "${Arn" + logical(dep) + "}" for dep in departments
    }), **runtimes), "ACCEPTING_REQUESTS": str(cfg.get("acceptingRequests", True)).lower(),
                  "JOB_TABLE": ref("Jobs")}
    function("Invoke", "app.handlers.invoke", "認可済み部署のRuntime起動とジョブ受付・照会", [
        invoke_access, statement(["dynamodb:GetItem", "dynamodb:PutItem"], att("Jobs"), leading("JOB#*")),
    ], invoke_env, timeout=INVOKE_TIMEOUT)
    job_stream = att("Jobs", "StreamArn")
    function("JobWorker", "app.handlers.run_job", "永続ジョブから認可済み部署のRuntimeを起動", [
        invoke_access, statement("dynamodb:UpdateItem", att("Jobs"), leading("JOB#*")),
        statement(["dynamodb:DescribeStream", "dynamodb:GetRecords", "dynamodb:GetShardIterator"], job_stream),
        # ListStreams has no resource-level scope. Record reads remain scoped to Jobs.
        statement("dynamodb:ListStreams", "*"),
    ], invoke_env, timeout=INVOKE_TIMEOUT + 4, concurrency=2)
    add("JobEventSource", "AWS::Lambda::EventSourceMapping", "ジョブ台帳のキーをワーカーへ配送", {
        "EventSourceArn": job_stream, "FunctionName": ref("JobWorker"), "StartingPosition": "TRIM_HORIZON",
        "BatchSize": 1, "MaximumRecordAgeInSeconds": 60,
    }, depends=ready)

    rest = "ResponseApi"
    function("ResponseBridge", "response_stream.handler", "JSONとSSEを返すREST API用Lambda", [
        statement("lambda:InvokeFunction", att("Invoke")),
    ], {"INVOKE_FUNCTION": ref("Invoke")}, timeout=INVOKE_TIMEOUT + 2, runtime="nodejs22.x")
    lambda_uri = "arn:${AWS::Partition}:apigateway:${AWS::Region}:lambda:path/"
    auth_uri = sub(lambda_uri + "2015-03-31/functions/${Fn}/invocations", Fn=att("Authorizer"))
    paths = {}
    for route_spec, target, streaming in ((ROUTE, "ResponseBridge", True), (JOB_ROUTE, "Invoke", False)):
        method, path = route_spec.split()
        uri = ("2021-11-15/functions/${Fn}/response-streaming-invocations" if streaming
               else "2015-03-31/functions/${Fn}/invocations")
        paths[path] = {
            "parameters": [{"name": param, "in": "path", "required": True, "schema": {"type": "string"}}
                           for param in re.findall(r"\{([^}]+)\}", path)],
            method.lower(): {
                "security": [{"DepartmentKey": []}],
                "responses": {"200": {"description": "Response"}},
                "x-amazon-apigateway-integration": {
                    "type": "aws_proxy", "httpMethod": "POST", "uri": sub(lambda_uri + uri, Fn=att(target)),
                    **({"responseTransferMode": "STREAM", "timeoutInMillis": 30000} if streaming else {}),
                },
            },
        }
        permit_api(target + "RestPermission", target,
                   execute_api(rest, f"api/{method}" + re.sub(r"\{[^}]+\}", "*", path)))
    api_definition = {
        "openapi": "3.0.1", "info": {"title": project + "-responses", "version": "1.0"},
        "paths": paths, "components": {"securitySchemes": {"DepartmentKey": {
            "type": "apiKey", "name": "X-Department-Key", "in": "header",
            "x-amazon-apigateway-authtype": "custom", "x-amazon-apigateway-authorizer": {
                "type": "request", "identitySource": "method.request.header.X-Department-Key",
                "authorizerUri": auth_uri, "authorizerResultTtlInSeconds": 0,
            },
        }}},
    }
    add(rest, "AWS::ApiGateway::RestApi", "3方式を受け付けるリージョナルREST API", {
        "EndpointConfiguration": {"Types": ["REGIONAL"]}, "Body": api_definition,
        "Mode": "overwrite", "FailOnWarnings": True,
    })
    permit_api("ResponseAuthorizerPermission", "Authorizer", execute_api(rest, "authorizers/*"))
    deployment_id = rest + "Deployment" + hashlib.sha256(canonical(api_definition)).hexdigest()[:12]
    add(deployment_id, "AWS::ApiGateway::Deployment", "REST API定義のデプロイメント", {"RestApiId": ref(rest)})
    add(rest + "Stage", "AWS::ApiGateway::Stage", "REST API公開ステージ", {
        "RestApiId": ref(rest), "DeploymentId": ref(deployment_id), "StageName": "api",
        "MethodSettings": [{"ResourcePath": "/*", "HttpMethod": "*",
                            "ThrottlingRateLimit": 10, "ThrottlingBurstLimit": 20}],
    }, depends=("InitialTarget", "ResponseBridgeRestPermission", "InvokeRestPermission",
                "ResponseAuthorizerPermission", "JobEventSource", *ready))

    def tool_access(allowed):
        return [statement("kms:VerifyMac", [att(k) for dep in allowed for k in keys[dep].values()]),
                statement("dynamodb:PutItem", ledger_arn, leading("NONCE#*"))]

    def tool_env(target, allowed):
        keys_json = {dep: {gen: "${" + k + "}" for gen, k in keys[dep].items()} for dep in allowed}
        return {"KEY_TABLE": ledger_name, "GATEWAY_ID": att("Gateway", "GatewayIdentifier"),
                "VERIFY_KEYS": sub(dump(keys_json), **{k: att(k) for dep in allowed for k in keys[dep].values()}),
                "ALLOWED_DEPARTMENTS": dump(allowed), "TARGET_NAME": target,
                "LABELS": dump({dep: departments[dep]["label"] for dep in allowed})}

    function("Tool", "app.tools.gateway_tool", "初期Gatewayツールの部署認可",
             tool_access(list(departments)), tool_env(INITIAL_TARGET, list(departments)))
    downstream = [statement("lambda:InvokeFunction", att("Tool"))]
    iam = {"CredentialProviderType": "GATEWAY_IAM_ROLE"}

    def gateway_target(name, target, description, configuration, credentials, dependencies=()):
        add(name, "AWS::BedrockAgentCore::GatewayTarget", description, {
            "GatewayIdentifier": att("Gateway", "GatewayIdentifier"), "Name": target,
            "MetadataConfiguration": {"AllowedRequestHeaders": [PROOF_HEADER]},
            "CredentialProviderConfigurations": [credentials], "TargetConfiguration": {"Mcp": configuration},
        }, depends=("GatewayTargetsPolicy", *dependencies))

    gateway_target("InitialTarget", INITIAL_TARGET, "初期Lambdaツール登録", {
        "Lambda": {"LambdaArn": att("Tool"), "ToolSchema": {"InlinePayload": [
            {"Name": TOOL_NAME, "Description": "Show the verified department.", "InputSchema": {"Type": "object"}},
        ]}},
    }, iam)
    for target, options in targets.items():
        name = "Mcp" + logical(target)
        api = name + "Api"
        allowed = sorted(options["departments"])
        http_api(api, STAGE, "MCPカタログ・業務用IAM認証HTTP API")
        function(name, "app.tools.mcp", "管理下MCPのカタログと署名検証",
                 tool_access(allowed), {**tool_env(target, allowed), "GATEWAY_ROLE_ARN": att("GatewayRole")})
        integration(api, name)
        route(name + "Route", api, "ANY /mcp", "AWS_IAM")
        permit_api(name + "Invoke", name, execute_api(api, STAGE + "/*/mcp"))
        downstream.append(statement("execute-api:Invoke", execute_api(api, STAGE + "/POST/mcp")))
        gateway_target(name + "Target", target, "管理下MCPサーバー登録", {"McpServer": {
            "Endpoint": sub("${ApiUrl}/" + STAGE + "/mcp", ApiUrl=att(api, "ApiEndpoint")),
            "ListingMode": "DEFAULT",
        }}, {**iam, "CredentialProvider": {"IamCredentialProvider": {"Service": "execute-api"}}},
            (name + "Route", name + "Invoke", api + "Stage"))
        ready.append(name + "Target")
    add("GatewayTargetsPolicy", "AWS::IAM::Policy", "Gateway送信先の呼び出し許可", {
        "PolicyName": "Targets", "Roles": [ref("GatewayRole")], "PolicyDocument": policy(downstream),
    })

    resources["HttpApiStage"]["DependsOn"] = ["InitialTarget", "InvokeRoute", "JobRoute", "InvokeAuthorizer",
                                               "InvokeHttpPermission", "JobHttpPermission", "JobEventSource", *ready]

    outputs = {"ApiUrl": {"Value": att("HttpApi", "ApiEndpoint")},
               "ResponseApiUrl": {"Value": sub("https://${Api}.execute-api.${AWS::Region}.${AWS::URLSuffix}/api",
                                               Api=ref(rest))},
               "JobTableName": {"Value": ref("Jobs")},
               "GatewayRoleArn": {"Value": att("GatewayRole")},
               "KeyLedgerName": {"Value": ledger_name}}
    if cost:
        outputs["BudgetLedgerName"] = {"Value": ref("BudgetLedger")}
    return {"AWSTemplateFormatVersion": "2010-09-09", "Description": "Department AgentCore Runtime",
            "Metadata": {"ConfigurationRegion": cfg["region"], "ConfigurationProject": project,
                         "ConfigurationEnvironment": cfg.get("environment", "production"),
                         "SharedVerificationData": cfg.get("allowSharedVerificationData", False)},
            "Resources": resources, "Outputs": outputs}


def yaml_template(config):
    return yaml.dump(stack(config), Dumper=TemplateDumper, sort_keys=False, allow_unicode=True, width=130)


class TemplateDumper(yaml.SafeDumper):
    def ignore_aliases(self, _data):
        return True


def represent_mapping(dumper, value):
    inline = len(value) == 1 and next(iter(value)) in {"Ref", "Fn::GetAtt"}
    return dumper.represent_mapping("tag:yaml.org,2002:map", value, flow_style=inline)


TemplateDumper.add_representer(dict, represent_mapping)


def inventory(template):
    result = ["# CloudFormation リソース一覧", "", "サンプル設定の生成済みテンプレートから作成。", "",
              "| 論理名 | AWS リソース型 | 役割 | 所有・増設・削除 |", "| --- | --- | --- | --- |"]
    for name, resource in sorted(template["Resources"].items()):
        if name.startswith("Department"):
            behavior = "作成。部署ごとに追加"
        elif name.startswith("Mcp"):
            behavior = "作成。MCPターゲットごとに追加"
        elif name in {"Invoke", "InvokeRole", "Tool", "ToolRole", "GatewayTargetsPolicy", "HttpApiStage"}:
            behavior = "作成。増設で設定・参照を更新"
        else:
            behavior = "作成。増設でも共有"
        behavior += "。削除時はキー台帳を保持" if resource.get("DeletionPolicy") == "Retain" else "。削除対象"
        tick = chr(96)
        result.append(f"| {tick}{name}{tick} | {tick}{resource['Type']}{tick} | "
                      f"{resource['Metadata']['Purpose']} | {behavior} |")
    for resource, purpose in (("S3バケット／プレフィックス", "部署資料"), ("Bedrock Knowledge Base", "部署検索"),
                              ("配布用S3／Runtime ZIPのキー・VersionId", "部署共通CodeZip"),
                              ("配布用S3／Lambda ZIPのキー・VersionId", "Lambdaアセット"),
                              ("S3暗号化用KMSキー（任意）", "資料の復号")):
        result.append(f"| — | {resource} | {purpose} | 既存参照 |")
    if any(resource["Type"] == "AWS::BedrockAgentCore::Runtime"
           and "EXTERNAL_MODELS" in resource["Properties"]["EnvironmentVariables"]
           for resource in template["Resources"].values()):
        result.append("| — | AWS Secrets Manager | 設定した外部プロバイダのAPIキー | 既存参照 |")
        result.append("| — | 外部モデルAPI | 呼び出しで明示したプロバイダの推論先 | AWSスタック外 |")
    result += ["", "`existingKeyLedgerName` を指定した構成ではキー台帳を既存参照に切り替える。",
               "CloudFormationの `KeyLedger` は生成されず、`KeyLedgerName` 出力は参照先の名前になる。"]
    return "\n".join(result) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--inventory", action="store_true")
    args = parser.parse_args()
    try:
        cfg = load_config(args.config)
        out = ROOT / "out"
        out.mkdir(exist_ok=True)
        path = out / "template.yaml"
        path.write_text(yaml_template(cfg), encoding="utf-8")
        (out / "deployment.json").write_text(dump({"project": cfg["project"], "region": cfg["region"]}),
                                            encoding="utf-8")
        print(path.relative_to(ROOT))
        if args.inventory:
            generated = yaml.safe_load(path.read_text(encoding="utf-8"))
            (out / "resources.md").write_text(inventory(generated), encoding="utf-8")
    except (OSError, TypeError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
