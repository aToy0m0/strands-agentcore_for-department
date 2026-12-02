"""Monthly Bedrock inference budgets in integer nano USD."""
import hashlib
import re
from datetime import datetime, timezone
from decimal import Decimal

from botocore.exceptions import ClientError

from .contracts import canonical

GLOBAL_LIMIT_KEY = "LIMIT#GLOBAL"
EVENT_RETENTION_SECONDS = 180 * 86400
RATE_FIELDS = ("inputUsdPerMillion", "outputUsdPerMillion")


class BudgetExceeded(ValueError):
    """Recorded usage has reached the configured monthly limit."""


class UsageUnavailable(ValueError):
    """The model response did not include valid token usage."""


def token_rate(value, name):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,3})?", value):
        raise ValueError(f"{name} must be a positive decimal string with up to 3 fractional digits")
    amount = int(Decimal(value) * 1000)
    if amount <= 0:
        raise ValueError(f"{name} must be positive")
    return amount


def settings(value):
    if type(value) is dict and "monthlyLimitUsd" in value:
        raise ValueError("move costControl.monthlyLimitUsd to the BudgetLedger LIMIT#GLOBAL row before deployment")
    if type(value) is not dict or set(value) != set(RATE_FIELDS):
        raise ValueError("costControl requires inputUsdPerMillion and outputUsdPerMillion")
    return {rate: token_rate(value[name], f"costControl.{name}")
            for name, rate in zip(RATE_FIELDS, ("inputRate", "outputRate"))}


def month_key(now):
    return now.astimezone(timezone.utc).strftime("MONTH#%Y-%m")


def runtime_month_key(department, month):
    return f"RUNTIME#{department}#{month}"


def runtime_limit_key(department):
    return f"LIMIT#RUNTIME#{department}"


class InvalidBudgetLimit(ValueError):
    """A limit item must contain a non-negative integer number of nano USD."""


def read_row(ddb, table, key):
    return ddb.get_item(TableName=table, Key={"pk": {"S": key}}, ConsistentRead=True).get("Item")


def assert_can_invoke(ddb, table, month, department):
    for limit_key, usage_key in ((GLOBAL_LIMIT_KEY, month),
                                 (runtime_limit_key(department), runtime_month_key(department, month))):
        limit_row = read_row(ddb, table, limit_key)
        if limit_row is None:
            continue
        raw = limit_row.get("limitNanoUsd", {}).get("N")
        if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,18}", raw):
            raise InvalidBudgetLimit(limit_key)
        limit = int(raw)
        if limit == 0:
            raise BudgetExceeded(limit_key)
        usage_row = read_row(ddb, table, usage_key)
        spent = int(usage_row["spentNanoUsd"]["N"]) if usage_row is not None else 0
        if spent >= limit:
            raise BudgetExceeded(limit_key)


def record_usage(ddb, table, month, department, session_id, request_id,
                 model_id, usage, rates, now):
    if not isinstance(usage, dict):
        raise UsageUnavailable("missing model usage")
    tokens = [usage.get(name) for name in ("inputTokens", "outputTokens")]
    if any(type(count) is not int or count < 0 for count in tokens):
        raise UsageUnavailable("invalid token usage")
    cost = tokens[0] * rates["inputRate"] + tokens[1] * rates["outputRate"]
    identity = hashlib.sha256(canonical(request_id)).hexdigest()
    event_key = {"pk": {"S": f"USAGE#{department}#{session_id}#{identity}"}}
    event = {**event_key, "month": {"S": month}, "model": {"S": model_id},
             "inputTokens": {"N": str(tokens[0])}, "outputTokens": {"N": str(tokens[1])},
             "inputRateNanoUsd": {"N": str(rates["inputRate"])},
             "outputRateNanoUsd": {"N": str(rates["outputRate"])},
             "costNanoUsd": {"N": str(cost)}}
    try:
        ddb.transact_write_items(TransactItems=[
            {"Put": {"TableName": table,
                     "Item": {**event, "expiresAt": {"N": str(int(now.timestamp()) + EVENT_RETENTION_SECONDS)}},
                     "ConditionExpression": "attribute_not_exists(pk)"}},
            *[{"Update": {"TableName": table, "Key": {"pk": {"S": key}},
                          "UpdateExpression": "ADD spentNanoUsd :cost",
                          "ExpressionAttributeValues": {":cost": {"N": str(cost)}}}}
              for key in (month, runtime_month_key(department, month))],
        ])
    except ClientError as exc:
        reasons = exc.response.get("CancellationReasons", [])
        if (exc.response["Error"]["Code"] != "TransactionCanceledException" or not reasons
                or reasons[0].get("Code") != "ConditionalCheckFailed"):
            raise
        stored = ddb.get_item(TableName=table, Key=event_key, ConsistentRead=True).get("Item", {})
        if any(stored.get(name) != value for name, value in event.items()):
            raise
