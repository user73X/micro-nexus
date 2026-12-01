from __future__ import annotations

import time
from typing import Any

from nexus.sdk import Module, capability


class DemoEcho(Module):
    @capability("demo.echo")
    def echo(self, data: dict[str, Any]) -> dict[str, Any]:
        return {"echo": data}

    @capability("demo.sleep")
    def sleep(self, data: dict[str, Any]) -> dict[str, Any]:
        ms = int(data.get("ms", 0))
        time.sleep(ms / 1000)
        return {"slept": ms}

    @capability("demo.fail")
    def fail(self, data: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("intentional demo failure")

    @capability("demo.call")
    def call_capability(self, data: dict[str, Any]) -> dict[str, Any]:
        result = self.call(str(data["capability"]), data.get("input"), timeout_ms=int(data.get("timeout_ms", 10000)))
        return {"result": result}

    @capability("demo.emit")
    def emit_event(self, data: dict[str, Any]) -> dict[str, Any]:
        self.emit(str(data.get("type", "demo.event")), data.get("payload") or {})
        return {"emitted": True}

    @capability("demo.state")
    def state(self, data: dict[str, Any]) -> dict[str, Any]:
        key = str(data.get("key", "demo"))
        if "value" in data:
            version = self.state_set(key, data["value"])
            return {"version": version, "value": data["value"]}
        return self.state_get(key)


if __name__ == "__main__":
    DemoEcho().run()
