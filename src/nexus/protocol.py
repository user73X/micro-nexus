"""Wire protocol shared by the hub and the Python module SDK.

The protocol is UTF-8 JSON Lines over stdin/stdout.  Messages are small
objects with a version, a type (request/response/notification), an id,
a method and params or a result/error.
"""

from __future__ import annotations

import json
from typing import Any

PROTOCOL_VERSION = 1
MAX_LINE_BYTES = 1_048_576

# Hub -> module
M_INIT = "init"
M_INVOKE = "invoke"
M_CANCEL = "cancel"
M_PING = "ping"
M_SHUTDOWN = "shutdown"

# Module -> hub
M_CALL = "call"
M_EMIT = "emit"
M_STATE_SET = "state.set"
M_STATE_GET = "state.get"
M_STATE_DELETE = "state.delete"
M_CAPABILITIES_LIST = "capabilities.list"
M_PROGRESS = "progress"

# Invocation errors
E_CAPABILITY_NOT_FOUND = "capability_not_found"
E_NO_PROVIDER = "no_provider"
E_PROVIDER_UNAVAILABLE = "provider_unavailable"
E_INVALID_INPUT = "invalid_input"
E_INVALID_OUTPUT = "invalid_output"
E_TIMEOUT = "timeout"
E_CANCELLED = "cancelled"
E_PROVIDER_ERROR = "provider_error"
E_DEPTH_EXCEEDED = "depth_exceeded"
E_CYCLE_DETECTED = "cycle_detected"
E_STATE_INVALID_KEY = "state_invalid_key"
E_STATE_QUOTA_EXCEEDED = "state_quota_exceeded"
E_STORAGE_FULL = "storage_full"
E_STATE_NOT_FOUND = "state_not_found"

# Init / lifecycle errors
E_PROTOCOL_MISMATCH = "protocol_mismatch"
E_CAPABILITY_MISMATCH = "capability_mismatch"
E_CONFIG_INVALID = "config_invalid"
E_SECRET_MISSING = "secret_missing"
E_STARTUP_FAILED = "startup_failed"


class ProtocolError(Exception):
    pass


def request(message_id: str, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"v": PROTOCOL_VERSION, "type": "request", "id": message_id, "method": method, "params": params or {}}


def response_ok(message_id: str, result: Any) -> dict[str, Any]:
    return {"v": PROTOCOL_VERSION, "type": "response", "id": message_id, "ok": True, "result": result}


def response_error(
    message_id: str,
    code: str,
    message: str,
    *,
    retryable: bool = False,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "v": PROTOCOL_VERSION,
        "type": "response",
        "id": message_id,
        "ok": False,
        "error": {"code": code, "message": message, "retryable": retryable, "details": details or {}},
    }


def notification(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"v": PROTOCOL_VERSION, "type": "notification", "method": method, "params": params or {}}


def encode_line(message: dict[str, Any]) -> str:
    return json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"


def decode_line(line: str | bytes) -> dict[str, Any]:
    if isinstance(line, bytes):
        line = line.decode("utf-8")
    if not line.strip():
        raise ProtocolError("empty line")
    try:
        message = json.loads(line)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"invalid json: {exc}") from exc
    if not isinstance(message, dict):
        raise ProtocolError("message must be an object")
    if message.get("v") != PROTOCOL_VERSION:
        raise ProtocolError(f"unsupported protocol version: {message.get('v')!r}")
    if message.get("type") not in {"request", "response", "notification"}:
        raise ProtocolError(f"invalid message type: {message.get('type')!r}")
    return message


def error_from_message(message: dict[str, Any]) -> tuple[str, str, bool, dict[str, Any]]:
    err = message.get("error") or {}
    return (
        str(err.get("code", E_PROVIDER_ERROR)),
        str(err.get("message", "provider error")),
        bool(err.get("retryable", False)),
        dict(err.get("details") or {}),
    )
