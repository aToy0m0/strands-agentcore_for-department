"""Send bounded, privacy-filtered OTLP from a Runtime to AWS."""
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import BoundedSemaphore

import httpx
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.metrics.v1.metrics_pb2 import AGGREGATION_TEMPORALITY_DELTA
from opentelemetry.proto.trace.v1.trace_pb2 import Span, Status

LOG = logging.getLogger(__name__)
POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="department-otel")
SLOTS = BoundedSemaphore(32)
SERVICES = {"logs": "logs", "traces": "xray", "metrics": "monitoring"}
SCOPE = "department-agentcore"


def attributes(target, values):
    for key, value in values.items():
        target.add(key=key).value.string_value = value


def send(client, region, credentials, signal, headers, payload):
    service = SERVICES[signal]
    url = f"https://{service}.{region}.amazonaws.com/v1/{signal}"
    request = AWSRequest(method="POST", url=url, data=payload,
                         headers={"Content-Type": "application/x-protobuf", **headers})
    SigV4Auth(credentials, service, region).add_auth(request)
    client.post(url, content=payload, headers=dict(request.headers)).raise_for_status()


def export(region, credentials, messages):
    try:
        with httpx.Client(timeout=1.5, follow_redirects=False, trust_env=False) as client:
            for signal, headers, payload in messages:
                try:
                    send(client, region, credentials, signal, headers, payload)
                except Exception:
                    LOG.warning("otel_export signal=%s result=FAILED", signal)
    finally:
        SLOTS.release()


class RequestTelemetry:
    """Collect application spans with an explicit set of non-content fields."""

    def __init__(self, config, request_id, department):
        self.region = config["OTEL_AWS_REGION"]
        self.destination = {"x-aws-log-group": config["OTEL_LOG_GROUP"],
                            "x-aws-log-stream": config["OTEL_LOG_STREAM"]}
        self.request_id = request_id
        self.resource = {"service.name": config["OTEL_SERVICE_NAME"], "department.id": department}
        self.start = time.time_ns()
        self.trace = (self.start // 1_000_000_000).to_bytes(4, "big") + os.urandom(12)
        self.root = os.urandom(8)
        self.spans = []

    @contextmanager
    def span(self, name):
        start = time.time_ns()
        status = Status.STATUS_CODE_OK
        try:
            yield
        except Exception:
            status = Status.STATUS_CODE_ERROR
            raise
        finally:
            self.spans.append(Span(trace_id=self.trace, span_id=os.urandom(8), parent_span_id=self.root,
                                   name=name, kind=Span.SPAN_KIND_INTERNAL,
                                   start_time_unix_nano=start, end_time_unix_nano=time.time_ns(),
                                   status=Status(code=status)))

    def messages(self, result, end):
        ok = result == "SUCCESS"
        status = Status.STATUS_CODE_OK if ok else Status.STATUS_CODE_ERROR
        fields = {"request.id": self.request_id, "result": result}
        traces = ExportTraceServiceRequest()
        rs = traces.resource_spans.add()
        attributes(rs.resource.attributes, self.resource)
        ss = rs.scope_spans.add()
        ss.scope.name = SCOPE
        root = ss.spans.add(trace_id=self.trace, span_id=self.root, name="department.invoke",
                            kind=Span.SPAN_KIND_SERVER, start_time_unix_nano=self.start,
                            end_time_unix_nano=end, status=Status(code=status))
        attributes(root.attributes, fields)
        ss.spans.extend(self.spans)

        logs = ExportLogsServiceRequest()
        rl = logs.resource_logs.add()
        attributes(rl.resource.attributes, self.resource)
        sl = rl.scope_logs.add()
        sl.scope.name = SCOPE
        event = sl.log_records.add(time_unix_nano=end, observed_time_unix_nano=end, trace_id=self.trace,
                                   span_id=self.root, flags=1, severity_number=9 if ok else 17,
                                   severity_text="INFO" if ok else "ERROR", event_name="department.runtime.completed")
        event.body.string_value = "department.runtime.completed"
        attributes(event.attributes, fields)

        metrics = ExportMetricsServiceRequest()
        rm = metrics.resource_metrics.add()
        attributes(rm.resource.attributes, self.resource)
        sm = rm.scope_metrics.add()
        sm.scope.name = SCOPE
        counts = sm.metrics.add(name="department_runtime_requests_total", unit="{request}")
        counts.sum.aggregation_temporality = AGGREGATION_TEMPORALITY_DELTA
        counts.sum.is_monotonic = True
        count = counts.sum.data_points.add(start_time_unix_nano=self.start, time_unix_nano=end, as_int=1)
        duration = sm.metrics.add(name="department_runtime_duration_ms", unit="ms")
        duration.histogram.aggregation_temporality = AGGREGATION_TEMPORALITY_DELTA
        milliseconds = max(0, end - self.start) / 1_000_000
        bounds = [50, 100, 250, 500, 1000, 2500, 5000, 10000, 25000]
        buckets = [0] * (len(bounds) + 1)
        buckets[sum(bound < milliseconds for bound in bounds)] = 1
        elapsed = duration.histogram.data_points.add(start_time_unix_nano=self.start, time_unix_nano=end,
            count=1, sum=milliseconds, explicit_bounds=bounds, bucket_counts=buckets)
        for point in (count, elapsed):
            attributes(point.attributes, {"outcome": "success" if ok else "failure"})
        return [("logs", self.destination, logs.SerializeToString()), ("traces", {}, traces.SerializeToString()),
                ("metrics", {}, metrics.SerializeToString())]

    def finish(self, session, result):
        if session is None:
            return
        if not SLOTS.acquire(blocking=False):
            LOG.warning("otel_export result=QUEUE_FULL")
            return
        try:
            credentials = session.get_credentials().get_frozen_credentials()
            POOL.submit(export, self.region, credentials, self.messages(result, time.time_ns()))
        except Exception:
            SLOTS.release()
            LOG.warning("otel_export result=NOT_QUEUED")
