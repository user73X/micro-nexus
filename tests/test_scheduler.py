from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from nexus.kernel import Kernel
from tests.conftest import enable_and_publish


async def _wait_for_job(kernel: Kernel, rule_id: str, timeout: float = 5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        jobs = await kernel.job_store.list(rule_id=rule_id, limit=5)
        finished = [job for job in jobs if job["status"] in {"succeeded", "failed", "cancelled"}]
        if finished:
            return finished[0]
        await asyncio.sleep(0.1)
    return None


@pytest.mark.asyncio
async def test_event_rule(kernel: Kernel) -> None:
    await kernel.manager.scan()
    await enable_and_publish(kernel, "demo-echo", ["demo.echo"])
    yaml = """id: event-demo
name: Event demo
trigger:
  type: event
  source: demo-echo
  event_type: demo.test
actions:
  - type: call
    capability: demo.echo
    with:
      value: "${ event.payload.n }"
    as: echo
"""
    await kernel.rules.create(yaml)
    await kernel.events.emit(source="demo-echo", type_="demo.test", payload={"n": 7})
    job = await _wait_for_job(kernel, "event-demo")
    assert job is not None
    assert job["status"] == "succeeded", job
    steps = await kernel.job_store.get_steps(job["id"])
    assert steps
    assert json.loads(steps[0]["output_json"]) == {"echo": {"value": 7}}


@pytest.mark.asyncio
async def test_interval_rule(kernel: Kernel) -> None:
    await kernel.manager.scan()
    await enable_and_publish(kernel, "demo-echo", ["demo.echo"])
    yaml = """id: interval-demo
name: Interval demo
trigger:
  type: interval
  every: 1s
actions:
  - type: call
    capability: demo.echo
    with:
      value: tick
    as: echo
"""
    await kernel.rules.create(yaml)
    job = await _wait_for_job(kernel, "interval-demo", timeout=6.0)
    assert job is not None
    assert job["status"] == "succeeded", job
    await kernel.rules.set_enabled("interval-demo", False)


@pytest.mark.asyncio
async def test_rule_validation_rejects_bad_expression(kernel: Kernel) -> None:
    from nexus.errors import RuleInvalid

    yaml = """id: bad-rule
name: Bad
trigger:
  type: manual
when: "${ nope.value }"
actions:
  - type: log
    message: hello
"""
    with pytest.raises(RuleInvalid):
        await kernel.rules.create(yaml)


@pytest.mark.asyncio
async def test_rule_config_and_secret_are_injected(kernel: Kernel, tmp_path: Path) -> None:
    modules = kernel.settings.modules_dir
    module = modules / "secret-demo"
    (module / "schemas").mkdir(parents=True)
    (module / "schemas" / "object.json").write_text('{"type":"object","additionalProperties":true}', encoding="utf-8")
    (module / "module.yaml").write_text(
        """manifest_version: 1
id: secret-demo
name: Secret Demo
version: 1.0.0
protocol: 1
runtime:
  type: exec
  command: ["python", "-m", "secret_demo"]
  lifecycle: on_demand
  idle_timeout_ms: 5000
  startup_timeout_ms: 10000
  call_timeout_ms: 5000
provides:
  - name: demo.secret
    input_schema: ./schemas/object.json
    output_schema: ./schemas/object.json
    idempotent: true
    side_effects: read
secrets:
  - name: TOKEN
    required: true
""",
        encoding="utf-8",
    )
    package = module / "secret_demo"
    package.mkdir()
    (package / "__init__.py").write_text(
        """from nexus.sdk import Module, capability

class SecretDemo(Module):
    @capability("demo.secret")
    def secret(self, data):
        return {"token": self.secrets.get("TOKEN"), "config": self.config}

if __name__ == "__main__":
    SecretDemo().run()
""",
        encoding="utf-8",
    )
    (package / "__main__.py").write_text("from . import SecretDemo\nSecretDemo().run()\n", encoding="utf-8")
    await kernel.manager.scan()
    await kernel.db.execute(
        "INSERT INTO module_secrets(module_id, name, ciphertext, updated_at_ms) VALUES(?, ?, ?, ?)",
        ("secret-demo", "TOKEN", kernel.secret_box.encrypt("s3cr3t"), 0),
    )
    await enable_and_publish(kernel, "secret-demo", ["demo.secret"])
    from nexus.registry import Caller

    result = await kernel.registry.invoke("demo.secret", {}, caller=Caller("admin", "test"), timeout_ms=5000)
    assert result["token"] == "s3cr3t"
