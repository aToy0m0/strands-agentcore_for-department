"""Set retention whether AgentCore has already created its log group or not."""
import json
import logging
import re
import urllib.request

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

NAME = re.compile(r"/aws/bedrock-agentcore/runtimes/[A-Za-z][A-Za-z0-9_-]+-DEFAULT")


def handler(event, _context):
    props = event["ResourceProperties"]
    name = props["LogGroupName"]
    physical = event.get("PhysicalResourceId", name)
    status = "SUCCESS"
    reason = "Runtime log retention reconciled"
    try:
        if event["RequestType"] != "Delete":
            if not NAME.fullmatch(name):
                raise ValueError("unexpected runtime log group name")
            logs = boto3.client("logs", config=Config(connect_timeout=2, read_timeout=4,
                                                       retries={"total_max_attempts": 1}))
            try:
                logs.create_log_group(logGroupName=name)
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "ResourceAlreadyExistsException":
                    raise
            logs.put_retention_policy(logGroupName=name, retentionInDays=180)
            physical = name
    except Exception:
        logging.error("Runtime log retention failed")
        status, reason = "FAILED", "Runtime log retention failed"
    body = json.dumps({
        "Status": status, "Reason": reason, "PhysicalResourceId": physical,
        "StackId": event["StackId"], "RequestId": event["RequestId"],
        "LogicalResourceId": event["LogicalResourceId"], "NoEcho": False, "Data": {},
    }).encode("utf-8")
    with urllib.request.urlopen(urllib.request.Request(
        event["ResponseURL"], data=body, method="PUT", headers={"Content-Type": ""}), timeout=5):
        pass
