from __future__ import annotations

from typing import Any

from nexus.sdk import Module, capability


class DemoClient(Module):
    @capability("demo.client.call")
    def call_echo(self, data: dict[str, Any]) -> dict[str, Any]:
        result = self.call("demo.echo", data.get("input") or {}, timeout_ms=5000)
        return {"result": result}


if __name__ == "__main__":
    DemoClient().run()
