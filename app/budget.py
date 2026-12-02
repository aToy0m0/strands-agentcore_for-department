"""Monthly Bedrock inference budgets in integer nano USD."""
import hashlib
import re
from datetime import datetime, timezone
from decimal import Decimal

from botocore.exceptions import ClientError

from .contracts import canonical

NANO_USD = 1_000_000_000
EVENT_RETENTION_SECONDS = 180 * 86400
RATE_FIELDS = ("inputUsdPerMillion", "outputUsdPerMillion")


class BudgetExceeded(ValueError):
    """Recorded usage has reached the configured monthly limit."""


class UsageUnavailable(ValueError):
    """The model response did not include valid token usage."""


def decimal_amount(value, name, precision, scale):
    if not isinstance(value, str) or not re.fullmatch(rf"[0-9]{{1,9}}(?:\.[0-9]{{1,{precision}}})?", value):
        raise ValueError(f"{name} must be a positive decimal string with up to {precision} fractional digits")
    amount = int(Decimal(value) * scale)
    if amount <= 0:
        raise ValueError(f"{name} must be positive")
    return amount


def monthly_limit(value, name):
    return decimal_amount(value, name, 9, NANO_USD)


def settings(value):
    if type(value) is not dict or not set(RATE_FIELDS) <= set(value) <= {*RATE_FIELDS, "monthlyLimitUsd"}:
        raise ValueError("costControl requires inputUsdPerMillion and outputUsdPerMillion; monthlyLimitUsd is optional")
    amounts = {rate: decimal_amount(value[name], f"costControl.{name}", 3, 1000)
               for name, rate in zip(RATE_FIELDS, ("inputRate", "outputRate"))}
    if "monthlyLimitUsd" in value:
        amounts["limit"] = monthly_limit(value["monthlyLimitUsd"], "costControl.monthlyLimitUsd")
    return amounts


def month_key(now):
    return now.astimezone(timezone.utc).strftime("MONTH#%Y-%m")


def runtime_month_key(department, month):
    return f"RUNTIME#{department}#{month}"


def assert_can_invoke(ddb, table, month, limit):
    row = ddb.get_item(TableName=table, Key={"pk": {"S": month}}, ConsistentRead=True).get("Item")
    if row and int(row["spentNanoUsd"]["N"]) >= limit:
        raise BudgetExceeded("monthly model usage reached the configured limit")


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
