"""Strongly consistent recent conversation history with per-turn TTL."""
import time

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

HISTORY_SECONDS = 7 * 86400
RECENT_TURNS = 6
META = "META"
SER = TypeSerializer()
DES = TypeDeserializer()


class HistoryMissing(ValueError):
    """The continuation is missing or outside its retention window."""


class HistoryConflict(ValueError):
    """Another request advanced the conversation before this turn committed."""


def encode(item):
    return {key: SER.serialize(value) for key, value in item.items()}


def decode(item):
    return {key: DES.deserialize(value) for key, value in item.items()}


def sort_key(created, version):
    return f"TURN#{created:016d}#{version:016d}"


def load(ddb, table, pk, new, deadline):
    if new:
        return None, []
    metadata = decode(ddb.get_item(
        TableName=table, Key=encode({"pk": pk, "sk": META}), ConsistentRead=True).get("Item", {}))
    now = int(time.time())
    if not metadata or metadata["expiresAt"] <= now:
        raise HistoryMissing("conversation not found")
    oldest_live = max(0, now - HISTORY_SECONDS + 1)
    upper = sort_key(int(metadata["createdAt"]), int(metadata["turnVersion"]))
    lower = sort_key(oldest_live, 0)
    if lower > upper:
        raise HistoryMissing("conversation expired during read")
    request = {
        "TableName": table, "ConsistentRead": True, "ScanIndexForward": False,
        "KeyConditionExpression": "pk = :partition AND sk BETWEEN :lower AND :upper",
        "ExpressionAttributeValues": encode({":partition": pk, ":lower": lower, ":upper": upper}),
        "Limit": RECENT_TURNS,
    }
    history = []
    while True:
        if time.time() >= deadline:
            raise TimeoutError("history read deadline")
        page = ddb.query(**request)
        now = int(time.time())
        if metadata["expiresAt"] <= now:
            raise HistoryMissing("conversation expired during read")
        history = [turn for turn in history if turn["expiresAt"] > now]
        for item in page["Items"]:
            turn = decode(item)
            if turn["expiresAt"] > now:
                history.append(turn)
        if len(history) >= RECENT_TURNS or not page.get("LastEvaluatedKey"):
            break
        request["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    if not history or int(history[0]["turnVersion"]) != int(metadata["turnVersion"]):
        raise RuntimeError("conversation metadata has no completed latest turn")
    return metadata, list(reversed(history[:RECENT_TURNS]))


def append(ddb, table, pk, previous, prompt, answer, deadline):
    now = int(time.time())
    if now >= deadline - 1:
        raise TimeoutError("history write deadline")
    if previous and previous["expiresAt"] <= now:
        raise HistoryMissing("conversation expired before write")
    if previous and previous["createdAt"] > now:
        raise RuntimeError("clock moved backwards")
    version = int(previous["turnVersion"]) + 1 if previous else 1
    common = {"pk": pk, "turnVersion": version, "createdAt": now, "expiresAt": now + HISTORY_SECONDS}
    latest = {"TableName": table, "Item": encode({**common, "sk": META}),
              "ConditionExpression": "attribute_not_exists(pk)"}
    if previous:
        latest.update(
            ConditionExpression="turnVersion = :expected AND expiresAt > :now",
            ExpressionAttributeValues=encode({":expected": previous["turnVersion"], ":now": now}))
    turn = {"TableName": table, "Item": encode({
        **common, "sk": sort_key(now, version), "prompt": prompt, "answer": answer,
    }), "ConditionExpression": "attribute_not_exists(pk)"}
    try:
        ddb.transact_write_items(TransactItems=[{"Put": latest}, {"Put": turn}])
    except ClientError as exc:
        if (exc.response["Error"]["Code"] == "TransactionCanceledException"
                and any(reason.get("Code") == "ConditionalCheckFailed"
                        for reason in exc.response.get("CancellationReasons", []))):
            raise HistoryConflict("conversation advanced") from exc
        raise
