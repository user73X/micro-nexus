"""Python SDK for micro-nexus modules.

A module subclasses :class:`Module`, decorates handlers with
:func:`capability`, and calls ``run()`` from its entry point:

    from nexus.sdk import Module, capability

    class Echo(Module):
        @capability("demo.echo")
        def echo(self, data):
            return {"echo": data}

    if __name__ == "__main__":
        Echo().run()
"""

from __future__ import annotations

import os
import queue
import sys
import threading
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

from nexus.protocol import (
    E_PROVIDER_ERROR,
    M_CALL,
    M_CAPABILITIES_LIST,
    M_EMIT,
    M_INIT,
    M_INVOKE,
    M_PING,
    M_PROGRESS,
    M_SHUTDOWN,
    M_STATE_DELETE,
    M_STATE_GET,
    M_STATE_SET,
    PROTOCOL_VERSION,
    ProtocolError,
    decode_line,
    encode_line,
    notification,
    request,
    response_error,
    response_ok,
)

Handler = Callable[["Module", dict[str, Any]], Any]


class ModuleCallError(RuntimeError):
    def __init__(self, code: str, message: str, *, retryable: bool = False, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = details or {}


class capability:
    """Mark a method as a capability handler."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __call__(self, func: Handler) -> Handler:
        setattr(func, "__nexus_capability__", self.name)
        return func


class Module:
    def __init__(self, *, version: str = "0.0.0") -> None:
        self.version = version
        self.module_id: str = ""
        self.config: dict[str, Any] = {}
        self.secrets: dict[str, str] = {}
        self.data_dir: Path = Path(".")
        self.timezone: str = "Asia/Shanghai"
        self._handlers: dict[str, Handler] = {}
        self._pending: dict[str, queue.Queue] = {}
        self._pending_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        self._counter = 0
        self._stop = False
        for attr in dir(self):
            value = getattr(self, attr)
            cap_name = getattr(value, "__nexus_capability__", None)
            if cap_name:
                self._handlers[str(cap_name)] = value

    # ------------------------------------------------------------------ IO
    def _next_id(self) -> str:
        self._counter += 1
        return f"mod-{self._counter}"

    def _send(self, message: dict[str, Any]) -> None:
        data = encode_line(message).encode("utf-8")
        with self._write_lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    def _reader(self) -> None:
        while True:
            line = sys.stdin.buffer.readline()
            if not line:
                self._stop = True
                self._inbox.put({"type": "eof"})
                return
            try:
                message = decode_line(line)
            except ProtocolError as exc:
                self._log(f"protocol error: {exc}")
                self._stop = True
                self._inbox.put({"type": "eof"})
                return
            if message.get("type") == "response":
                message_id = str(message.get("id"))
                with self._pending_lock:
                    pending = self._pending.pop(message_id, None)
                if pending is not None:
                    pending.put(message)
            else:
                self._inbox.put(message)

    def _request(self, method: str, params: dict[str, Any], timeout_ms: int = 30_000) -> Any:
        message_id = self._next_id()
        waiter: queue.Queue = queue.Queue(maxsize=1)
        with self._pending_lock:
            self._pending[message_id] = waiter
        self._send(request(message_id, method, params))
        try:
            message = waiter.get(timeout=timeout_ms / 1000)
        except queue.Empty:
            with self._pending_lock:
                self._pending.pop(message_id, None)
            raise ModuleCallError("timeout", f"request timed out: {method}") from None
        if message.get("ok"):
            return message.get("result")
        err = message.get("error") or {}
        raise ModuleCallError(
            str(err.get("code", E_PROVIDER_ERROR)),
            str(err.get("message", "module request failed")),
            retryable=bool(err.get("retryable", False)),
            details=dict(err.get("details") or {}),
        )

    def _log(self, message: str) -> None:
        print(message, file=sys.stderr, flush=True)

    # ------------------------------------------------------------ public API
    def call(self, capability_name: str, input_data: Any, *, timeout_ms: int = 30_000) -> Any:
        return self._request(M_CALL, {"capability": capability_name, "input": input_data, "timeout_ms": timeout_ms}, timeout_ms=timeout_ms + 1000)

    def emit(self, event_type: str, payload: dict[str, Any], *, occurred_at: str | None = None, trace_id: str | None = None) -> None:
        self._send(
            notification(
                M_EMIT,
                {
                    "event": {
                        "type": event_type,
                        "payload": payload,
                        "occurred_at": occurred_at,
                        "trace_id": trace_id,
                    }
                },
            )
        )

    def state_set(self, key: str, value: Any, *, namespace: str = "default", ttl_seconds: int | None = None) -> int:
        result = self._request(
            M_STATE_SET,
            {"namespace": namespace, "key": key, "value": value, "ttl_seconds": ttl_seconds},
        )
        return int(result.get("version", 1))

    def state_get(self, key: str, *, namespace: str = "default") -> dict[str, Any]:
        return self._request(M_STATE_GET, {"namespace": namespace, "key": key})

    def state_delete(self, key: str, *, namespace: str = "default") -> bool:
        result = self._request(M_STATE_DELETE, {"namespace": namespace, "key": key})
        return bool(result.get("deleted"))

    def capabilities_list(self) -> list[dict[str, Any]]:
        result = self._request(M_CAPABILITIES_LIST, {})
        return list(result.get("items", []))

    def progress(self, percent: float | None = None, message: str = "") -> None:
        self._send(notification(M_PROGRESS, {"percent": percent, "message": message}))

    # --------------------------------------------------------------- dispatch
    def _handle_invoke(self, message: dict[str, Any]) -> None:
        message_id = str(message.get("id"))
        params = message.get("params") or {}
        capability_name = params.get("capability")
        handler = self._handlers.get(str(capability_name))
        if handler is None:
            self._send(response_error(message_id, "capability_not_found", f"handler not found: {capability_name}"))
            return
        try:
            output = handler(params.get("input"))
            self._send(response_ok(message_id, output))
        except ModuleCallError as exc:
            self._send(response_error(message_id, exc.code, exc.message, retryable=exc.retryable, details=exc.details))
        except Exception as exc:
            self._log(traceback.format_exc())
            self._send(response_error(message_id, E_PROVIDER_ERROR, f"{type(exc).__name__}: {exc}"))

    def _handle_init(self, message: dict[str, Any]) -> None:
        message_id = str(message.get("id"))
        params = message.get("params") or {}
        self.module_id = str(params.get("module_id", ""))
        self.config = dict(params.get("config") or {})
        self.secrets = dict(params.get("secrets") or {})
        self.timezone = str(params.get("timezone", "Asia/Shanghai"))
        data_dir = params.get("data_dir")
        if data_dir:
            self.data_dir = Path(str(data_dir))
            self.data_dir.mkdir(parents=True, exist_ok=True)
        self._send(
            response_ok(
                message_id,
                {
                    "protocol": PROTOCOL_VERSION,
                    "module_id": self.module_id,
                    "version": self.version,
                    "capabilities": sorted(self._handlers),
                },
            )
        )

    def run(self) -> None:
        reader = threading.Thread(target=self._reader, name="nexus-sdk-reader", daemon=True)
        reader.start()
        while not self._stop:
            message = self._inbox.get()
            if message.get("type") == "eof":
                break
            if message.get("type") == "notification":
                method = message.get("method")
                if method == "cancel":
                    # Cooperative cancellation is advisory in v1; the hub kills
                    # the process if the handler ignores it.
                    continue
                continue
            if message.get("type") != "request":
                continue
            method = message.get("method")
            if method == M_INIT:
                self._handle_init(message)
            elif method == M_INVOKE:
                self._handle_invoke(message)
            elif method == M_PING:
                self._send(response_ok(str(message.get("id")), {}))
            elif method == M_SHUTDOWN:
                self._send(response_ok(str(message.get("id")), {}))
                self._stop = True
            else:
                self._send(response_error(str(message.get("id")), E_PROVIDER_ERROR, f"unknown method: {method}"))
        time.sleep(0)
        os._exit(0)


def run(module: Module) -> None:
    module.run()
