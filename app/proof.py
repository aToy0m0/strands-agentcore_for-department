"""A short-lived proof for the one read-only tool."""
import base64
import hashlib
import hmac
import re
import time
import uuid

from .contracts import DEPARTMENT, canonical, strict_json

MAC_ALGORITHM = "HMAC_SHA_256"
TTL = 60
SKEW = 5
MAX_HEADER = 1000
GENERATION = re.compile(r"v[1-9][0-9]{0,3}")
NONCE = re.compile(r"[0-9a-f]{32}")


class Rejected(ValueError):
    """The request is invalid or unauthorized."""


def encode(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def decode(raw):
    if not isinstance(raw, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", raw):
        raise Rejected("invalid base64url")
    try:
        data = base64.b64decode(raw + "=" * (-len(raw) % 4), altchars=b"-_", validate=True)
    except ValueError as exc:
        raise Rejected("invalid base64url") from exc
    if encode(data) != raw:
        raise Rejected("noncanonical base64url")
    return data


def argument_digest(arguments):
    if type(arguments) is not dict or arguments:
        raise Rejected("tool takes no arguments")
    return hashlib.sha256(canonical(arguments)).hexdigest()


def make(kms, key, generation, department, gateway, tool, *, now=None):
    now = int(time.time()) if now is None else now
    data = {
        "v": 1, "generation": generation, "department": department, "gateway": gateway,
        "tool": tool, "operation": "tools/call", "arguments": argument_digest({}),
        "iat": now, "exp": now + TTL, "nonce": uuid.uuid4().hex,
    }
    raw = canonical(data)
    mac = kms.generate_mac(KeyId=key, Message=raw, MacAlgorithm=MAC_ALGORITHM)["Mac"]
    return f"{encode(raw)}.{encode(mac)}"


def verify(header, arguments, kms, keys, allowed, gateway, tool, *, now=None):
    now = int(time.time()) if now is None else now
    if not isinstance(header, str) or len(header) > MAX_HEADER or header.count(".") != 1:
        raise Rejected("missing or invalid proof")
    raw, mac = map(decode, header.split("."))
    if len(mac) != 32:
        raise Rejected("invalid MAC size")
    try:
        data = strict_json(raw.decode("ascii"))
        if type(data) is not dict or set(data) != {
            "v", "generation", "department", "gateway", "tool", "operation",
            "arguments", "iat", "exp", "nonce",
        }:
            raise Rejected("invalid proof fields")
        if (type(data["v"]) is not int or data["v"] != 1
                or type(data["iat"]) is not int or type(data["exp"]) is not int
                or not 0 < data["exp"] - data["iat"] <= TTL
                or data["iat"] > now + SKEW or data["exp"] + SKEW < now
                or not DEPARTMENT.fullmatch(data["department"])
                or not GENERATION.fullmatch(data["generation"])
                or not NONCE.fullmatch(data["nonce"])
                or data["gateway"] != gateway or data["tool"] != tool
                or data["operation"] != "tools/call"
                or not hmac.compare_digest(data["arguments"], argument_digest(arguments))
                or raw != canonical(data)):
            raise Rejected("invalid scope, timestamps or arguments")
    except (TypeError, ValueError) as exc:
        raise Rejected("malformed proof") from exc
    department = data["department"]
    key = keys.get(department, {}).get(data["generation"])
    if department not in allowed or not key:
        raise Rejected("department or key is not allowed")
    if not kms.verify_mac(KeyId=key, Message=raw, Mac=mac,
                          MacAlgorithm=MAC_ALGORITHM).get("MacValid"):
        raise Rejected("invalid MAC")
    return department, data["nonce"], data["exp"] + SKEW + 60
