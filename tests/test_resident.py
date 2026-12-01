from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from nexus.kernel import Kernel
from nexus.registry import Caller
from tests.conftest import enable_and_publish


def _create_resident_module(modules: Path) -> None:
    module = modules / "resident-demo"
    (module / "schemas").mkdir(parents=True)
    (module / "schemas" / "object.json").write_text('{"type":"object","additionalProperties":true}', encoding="utf-8")
    (module / "module.yaml").write_text(
        """manifest_version: 1
id: resident-demo
name: Resident Demo
version: 1.0.0
protocol: 1
runtime:
  type: exec
  command: ["python", "-m", "resident_demo"]
  lifecycle: resident
  startup_timeout_ms: 10000
  call_timeout_ms: 5000
  restart:
    max_attempts: 3
    window_ms: 60000
    backoff_ms: [1000]
  health:
    interval_ms: 1000
    failures: 3
provides:
  - name: demo.resident.ping
    input_schema: ./schemas/object.json
    output_schema: ./schemas/object.json
    idempotent: true
    side_effects: read
""",
        encoding="utf-8",
    )
    package = module / "resident_demo"
    package.mkdir()
    (package / "__init__.py").write_text(
        """import os
from nexus.sdk import Module, capability

class ResidentDemo(Module):
    @capability("demo.resident.ping")
    def ping(self, data):
        return {"pid": os.getpid(), "resident": True}

if __name__ == "__main__":
    ResidentDemo().run()
""",
        encoding="utf-8",
    )
    (package / "__main__.py").write_text("from . import ResidentDemo\nResidentDemo().run()\n", encoding="utf-8")


@pytest.mark.asyncio
async def test_resident_lifecycle(kernel: Kernel) -> None:
    _create_resident_module(kernel.settings.modules_dir)
    await kernel.manager.scan()
    await enable_and_publish(kernel, "resident-demo", ["demo.resident.ping"])
    status = await kernel.runtime.module_status("resident-demo")
    assert status is not None
    assert status["status"] == "ready"
    assert status["pid"]
    result = await kernel.registry.invoke(
        "demo.resident.ping", {}, caller=Caller("admin", "test"), timeout_ms=5000
    )
    assert result["resident"] is True
    await asyncio.sleep(1.3)
    status = await kernel.runtime.module_status("resident-demo")
    assert status is not None
    assert status["status"] == "ready"
    await kernel.manager.disable("resident-demo")
    status = await kernel.runtime.module_status("resident-demo")
    assert status is not None
    assert status["status"] == "stopped"
