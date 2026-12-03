"""Shared wire formats and time budgets."""
import json
import re

ROUTE = "POST /v1/departments/{departmentId}/invoke"
JOB_ROUTE = "GET /v1/departments/{departmentId}/jobs/{jobId}"
PROOF_HEADER = "x-department-proof"
TOOL_NAME = "get_department_info"
INITIAL_TARGET = "department-info"
DEPARTMENT = re.compile(r"[a-z][a-z0-9]{0,15}")
SYSTEM = re.compile(r"[a-zA-Z0-9_-]{1,64}")
MAX_PROMPT = 32 * 1024
MAX_RESULT = 128 * 1024
INVOKE_TIMEOUT = 28
RUNTIME_BUDGET = 23
EXTERNAL_PROVIDERS = ("anthropic", "gemini", "openai")
PROVIDERS = ("bedrock", *EXTERNAL_PROVIDERS)


def canonical(value):
    # Signed fields are integer seconds, ASCII identifiers and an argument digest.
    return json.dumps(value, separators=(",", ":"), sort_keys=True,
                      ensure_ascii=True, allow_nan=False).encode("ascii")


def strict_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def reject_constant(_value):
        raise ValueError("non-finite JSON number")

    return json.loads(raw, object_pairs_hook=pairs, parse_constant=reject_constant)


def text_bytes(value):
    if not isinstance(value, str):
        raise ValueError("text must be a string")
    return value.encode("utf-8")
