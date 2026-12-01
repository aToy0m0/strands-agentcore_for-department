"""Set retention whether AgentCore has already created its log group or not."""
import json
import logging
import re
import urllib.request

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

NAME = re.compile(r"/aws/bedrock-agentcore/runtimes/[A-Za-z][A-Za-z0-9_-]+-DEFAULT")
OWNER = "DepartmentAgentStack"


def group_arn(props, name):
    return props["LogArnPrefix"] + name.removeprefix("/aws/bedrock-agentcore/runtimes/")


def cleanup(logs, props, owner):
    pages = logs.get_paginator("describe_log_groups")
    for page in pages.paginate(logGroupNamePrefix=props["LogGroupPrefix"]):
        for group in page["logGroups"]:
            name = group["logGroupName"]
            if not NAME.fullmatch(name):
                continue
            try:
                tags = logs.list_tags_for_resource(resourceArn=group_arn(props, name)).get("tags", {})
                if tags.get(OWNER) == owner:
                    logs.delete_log_group(logGroupName=name)
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "ResourceNotFoundException":
                    raise


def handler(event, _context):
    props = event["ResourceProperties"]
    is_cleanup = props.get("Mode") == "cleanup"
    initial = "runtime-log-cleanup" if is_cleanup else props["LogGroupName"]
    physical = event.get("PhysicalResourceId", initial)
    status = "SUCCESS"
    reason = "Runtime log retention reconciled"
    try:
        if is_cleanup and event["RequestType"] == "Delete":
            logs = boto3.client("logs", config=Config(connect_timeout=2, read_timeout=4,
                                                       retries={"total_max_attempts": 1}))
            cleanup(logs, props, event["StackId"])
        elif not is_cleanup and event["RequestType"] != "Delete":
            name = props["LogGroupName"]
            if not NAME.fullmatch(name):
                raise ValueError("unexpected runtime log group name")
            logs = boto3.client("logs", config=Config(connect_timeout=2, read_timeout=4,
                                                       retries={"total_max_attempts": 1}))
            try:
                logs.create_log_group(logGroupName=name)
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "ResourceAlreadyExistsException":
                    raise
            arn = group_arn(props, name)
            tags = logs.list_tags_for_resource(resourceArn=arn).get("tags", {})
            if OWNER in tags and tags[OWNER] != event["StackId"]:
                raise ValueError("log group belongs to a different stack")
            logs.tag_resource(resourceArn=arn, tags={OWNER: event["StackId"]})
            logs.put_retention_policy(logGroupName=name, retentionInDays=180)
            physical = name
    except Exception:
        logging.error("Runtime log management failed for request type %s", event["RequestType"])
        status, reason = "FAILED", "Runtime log management failed"
    body = json.dumps({
        "Status": status, "Reason": reason, "PhysicalResourceId": physical,
        "StackId": event["StackId"], "RequestId": event["RequestId"],
        "LogicalResourceId": event["LogicalResourceId"], "NoEcho": False, "Data": {},
    }).encode("utf-8")
    with urllib.request.urlopen(urllib.request.Request(
        event["ResponseURL"], data=body, method="PUT", headers={"Content-Type": ""}), timeout=5):
        pass
