from __future__ import annotations

import json

import pytest

from nexus.errors import (
    CallTimeout,
    CapabilityConflict,
    CycleDetected,
    NoProvider,
    SchemaMismatch,
)
from nexus.kernel import Kernel
from nexus.registry import Caller
from tests.conftest import clone_module, enable_and_publish


@pytest.mark.asyncio
async def test_enable_and_invoke(kernel: Kernel) -> None:
    await kernel.manager.scan()
    await enable_and_publish(kernel, "demo-echo", ["demo.echo"])
    result = await kernel.registry.invoke(
        "demo.echo", {"value": "hello"}, caller=Caller("admin", "test"), timeout_ms=5000
    )
    assert result == {"echo": {"value": "hello"}}
    caps = await kernel.registry.list_capabilities(include_provider=True)
    echo = next(cap for cap in caps if cap["name"] == "demo.echo")
    assert echo["status"] == "active"
    assert echo["provider_module"] == "demo-echo"


@pytest.mark.asyncio
async def test_state_and_emit(kernel: Kernel) -> None:
    await kernel.manager.scan()
    await enable_and_publish(kernel, "demo-echo", ["demo.state", "demo.emit"])
    result = await kernel.registry.invoke(
        "demo.state", {"key": "x", "value": {"a": 1}}, caller=Caller("admin", "test"), timeout_ms=5000
    )
    assert result["version"] == 1
    result = await kernel.registry.invoke(
        "demo.state", {"key": "x"}, caller=Caller("admin", "test"), timeout_ms=5000
    )
    assert result["found"] is True
    assert result["value"] == {"a": 1}
    await kernel.registry.invoke(
        "demo.emit", {"type": "demo.test", "payload": {"n": 1}}, caller=Caller("admin", "test"), timeout_ms=5000
    )
    events = await kernel.events.list(type_="demo.test", limit=5)
    assert events
    assert events[0]["source"] == "demo-echo"


@pytest.mark.asyncio
async def test_nested_call_between_modules(kernel: Kernel) -> None:
    await kernel.manager.scan()
    await enable_and_publish(kernel, "demo-echo", ["demo.echo"])
    await enable_and_publish(kernel, "demo-client", ["demo.client.call"])
    result = await kernel.registry.invoke(
        "demo.client.call", {"input": {"x": 42}}, caller=Caller("admin", "test"), timeout_ms=10000
    )
    assert result == {"result": {"echo": {"x": 42}}}


@pytest.mark.asyncio
async def test_self_call_is_cycle(kernel: Kernel) -> None:
    await kernel.manager.scan()
    await enable_and_publish(kernel, "demo-echo", ["demo.call", "demo.echo"])
    with pytest.raises(CycleDetected):
        await kernel.registry.invoke(
            "demo.call",
            {"capability": "demo.echo", "input": {}},
            caller=Caller("admin", "test"),
            timeout_ms=5000,
        )


@pytest.mark.asyncio
async def test_timeout_kills_and_restarts(kernel: Kernel) -> None:
    await kernel.manager.scan()
    await enable_and_publish(kernel, "demo-echo", ["demo.sleep", "demo.echo"])
    with pytest.raises(CallTimeout):
        await kernel.registry.invoke(
            "demo.sleep", {"ms": 3000}, caller=Caller("admin", "test"), timeout_ms=1000
        )
    result = await kernel.registry.invoke(
        "demo.echo", {"after": "timeout"}, caller=Caller("admin", "test"), timeout_ms=5000
    )
    assert result == {"echo": {"after": "timeout"}}


@pytest.mark.asyncio
async def test_disable_makes_no_provider(kernel: Kernel) -> None:
    await kernel.manager.scan()
    await enable_and_publish(kernel, "demo-echo", ["demo.echo"])
    await kernel.manager.disable("demo-echo")
    with pytest.raises(NoProvider):
        await kernel.registry.invoke(
            "demo.echo", {}, caller=Caller("admin", "test"), timeout_ms=5000
        )
    status = await kernel.registry.status("demo.echo")
    assert status["status"] == "no_provider"


@pytest.mark.asyncio
async def test_duplicate_provider_conflict(kernel: Kernel) -> None:
    await kernel.manager.scan()
    await enable_and_publish(kernel, "demo-echo", ["demo.echo"])
    clone_module(kernel.settings.modules_dir, "demo-echo", "demo-echo-dup", module_id="demo-echo-dup")
    await kernel.manager.scan()
    await kernel.manager.enable("demo-echo-dup")
    with pytest.raises(CapabilityConflict):
        await kernel.manager.publish("demo-echo-dup", "demo.echo")


@pytest.mark.asyncio
async def test_schema_mismatch(kernel: Kernel) -> None:
    await kernel.manager.scan()
    await enable_and_publish(kernel, "demo-echo", ["demo.echo"])
    bad = clone_module(kernel.settings.modules_dir, "demo-echo", "demo-echo-bad", module_id="demo-echo-bad")
    schema_path = bad / "schemas" / "object.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    schema["required"] = ["must_have"]
    schema_path.write_text(json.dumps(schema), encoding="utf-8")
    await kernel.manager.scan()
    await kernel.manager.enable("demo-echo-bad")
    with pytest.raises(SchemaMismatch):
        await kernel.manager.publish("demo-echo-bad", "demo.echo")
