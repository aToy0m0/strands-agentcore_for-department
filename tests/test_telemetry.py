import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from botocore.credentials import Credentials

import generate
from app import telemetry


class TelemetryTests(unittest.TestCase):
    def test_uses_only_existing_destination_for_enabled_department(self):
        cfg = generate.load_config(Path("config.example.json"))
        self.assertNotIn("OTEL_LOG_GROUP", generate.stack(cfg)["Resources"]
                         ["DepartmentSystemsRuntime"]["Properties"]["EnvironmentVariables"])
        base = generate.stack(cfg)
        systems = cfg["departments"]["systems"]
        systems["runtimeSettings"] = {"telemetry": {
            "enabled": True, "logGroup": "/example/otel", "logStream": "systems",
        }}
        resources = generate.stack(cfg)["Resources"]
        modified = {name for name, resource in resources.items() if resource != base["Resources"][name]}
        self.assertEqual(modified, {"DepartmentSystemsRuntime", "DepartmentSystemsSessionPolicy"})
        env = resources["DepartmentSystemsRuntime"]["Properties"]["EnvironmentVariables"]
        self.assertEqual(env["OTEL_LOG_GROUP"], "/example/otel")
        self.assertEqual(env["OTEL_AWS_REGION"], cfg["region"])
        statements = resources["DepartmentSystemsSessionPolicy"]["Properties"]["PolicyDocument"]["Statement"]
        self.assertIn("log-group:/example/otel:log-stream:systems", json.dumps(statements))
        for settings in ({"enabled": False, "logGroup": "/example/otel", "logStream": "systems"}, {"enabled": True}):
            disabled = copy.deepcopy(cfg)
            disabled["departments"]["systems"]["runtimeSettings"] = {"telemetry": settings}
            self.assertEqual(generate.stack(disabled), base)
        systems["runtimeSettings"]["telemetry"]["logStream"] = "*"
        with self.assertRaisesRegex(ValueError, "invalid telemetry.logStream"):
            generate.stack(cfg)

    def test_settings_file_is_relative_to_deployment_config(self):
        with tempfile.TemporaryDirectory() as folder:
            main = Path(folder) / "config.json"
            base = json.loads(Path("config.example.json").read_text(encoding="utf-8"))
            for item in base["departments"].values():
                item.pop("runtimeSettingsFile")
            base["departments"]["sales"]["runtimeSettingsFile"] = "../other.json"
            main.write_text(json.dumps(base), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "must stay under"):
                generate.load_config(main)
            base["departments"]["sales"]["runtimeSettingsFile"] = "sales.json"
            main.write_text(json.dumps(base), encoding="utf-8")
            (main.parent / "sales.json").write_text('{"telemetry":{"enabled":false}}', encoding="utf-8")
            self.assertEqual(generate.load_config(main)["departments"]["sales"]["runtimeSettings"],
                             {"telemetry": {"enabled": False}})

    def test_three_payloads_share_trace_context_and_use_regional_sigv4(self):
        config = {"OTEL_AWS_REGION": "ap-northeast-1", "OTEL_LOG_GROUP": "/example/otel",
                  "OTEL_LOG_STREAM": "systems", "OTEL_SERVICE_NAME": "example-systems"}
        request = telemetry.RequestTelemetry(config, "request-123", "systems")
        with request.span("model"):
            pass
        logs, traces, metrics = request.messages("SUCCESS", request.start + 1_000_000)
        event = telemetry.ExportLogsServiceRequest.FromString(logs[2]).resource_logs[0].scope_logs[0].log_records[0]
        spans = telemetry.ExportTraceServiceRequest.FromString(traces[2]).resource_spans[0].scope_spans[0].spans
        self.assertEqual(event.trace_id, spans[0].trace_id)
        self.assertEqual(event.span_id, spans[1].parent_span_id)
        self.assertEqual([span.name for span in spans], ["department.invoke", "model"])
        points = telemetry.ExportMetricsServiceRequest.FromString(metrics[2]).resource_metrics[0].scope_metrics[0].metrics
        self.assertEqual(points[0].sum.data_points[0].as_int, 1)
        self.assertEqual(points[1].histogram.data_points[0].sum, 1)
        self.assertNotIn(b"request-123", metrics[2])
        http = Mock()
        creds = Credentials("example-access", "example-secret", "example-token").get_frozen_credentials()
        for payload, service in zip((logs, traces, metrics), ("logs", "xray", "monitoring")):
            signal, headers, body = payload
            telemetry.send(http, "ap-northeast-1", creds, signal, headers, body)
            args, kwargs = http.post.call_args
            self.assertEqual(args[0], f"https://{service}.ap-northeast-1.amazonaws.com/v1/{signal}")
            self.assertIn(f"/ap-northeast-1/{service}/aws4_request", kwargs["headers"]["Authorization"])
            self.assertEqual(kwargs["headers"].get("x-aws-log-group"), "/example/otel" if signal == "logs" else None)
