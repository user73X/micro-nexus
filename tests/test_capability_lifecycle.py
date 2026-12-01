from __future__ import annotations

import pytest

from nexus.errors import (
    CapabilityConflict,
    CapabilityHasProvider,
    CapabilityInUse,
    CapabilityNotFound,
    UndeclaredDependency,
)
from nexus.kernel import Kernel
from nexus.registry import Caller
from tests.conftest import clone_module, enable_and_publish


@pytest.mark.asyncio
async def test_enable_does_not_publish_and_publish_is_selective(kernel: Kernel) -> None:
    await kernel.manager.scan()
    module = await kernel.manager.enable("demo-echo")
    assert module["published_capabilities"] == []
    assert all(cap["status"] == "not_registered" for cap in module["declared_capabilities"])
    assert await kernel.registry.list_capabilities() == []
    with pytest.raises(CapabilityNotFound):
        await kernel.registry.invoke("demo.echo", {}, caller=Caller("admin", "test"), timeout_ms=5000)
    await kernel.manager.publish("demo-echo", "demo.echo")
    module = await kernel.manager.get_module("demo-echo")
    assert module["published_capabilities"] == ["demo.echo"]
    assert next(cap for cap in module["declared_capabilities"] if cap["name"] == "demo.echo")["status"] == "published"
    with pytest.raises(CapabilityNotFound):
        await kernel.registry.invoke("demo.sleep", {"ms": 1}, caller=Caller("admin", "test"), timeout_ms=5000)


@pytest.mark.asyncio
async def test_provider_swap_and_unpublish(kernel: Kernel) -> None:
    await kernel.manager.scan()
    await enable_and_publish(kernel, "demo-echo", ["demo.echo"])
    clone_module(kernel.settings.modules_dir, "demo-echo", "demo-echo-dup", module_id="demo-echo-dup")
    await kernel.manager.scan()
    await kernel.manager.enable("demo-echo-dup")
    with pytest.raises(CapabilityConflict):
        await kernel.manager.publish("demo-echo-dup", "demo.echo")
    await kernel.manager.unpublish("demo-echo", "demo.echo")
    capability = await kernel.registry.status("demo.echo")
    assert capability["status"] == "no_provider"
    await kernel.manager.publish("demo-echo-dup", "demo.echo")
    result = await kernel.registry.invoke("demo.echo", {"x": 1}, caller=Caller("admin", "test"), timeout_ms=5000)
    assert result == {"echo": {"x": 1}}
    assert (await kernel.registry.status("demo.echo"))["status"] == "active"


@pytest.mark.asyncio
async def test_delete_blocked_by_enabled_requirement_and_allowed_after_disable(kernel: Kernel) -> None:
    await kernel.manager.scan()
    await enable_and_publish(kernel, "demo-echo", ["demo.echo"])
    await kernel.manager.enable("demo-client")
    await kernel.manager.unpublish("demo-echo", "demo.echo")
    with pytest.raises(CapabilityInUse):
        await kernel.capability_admin.delete("demo.echo")
    await kernel.manager.disable("demo-client")
    result = await kernel.capability_admin.delete("demo.echo")
    assert result["deleted"] is True
    assert any(item["module_id"] == "demo-client" for item in result["warnings"]["disabled_modules"])
    with pytest.raises(CapabilityNotFound):
        await kernel.registry.get_capability("demo.echo")
    # A module that still declares the capability can recreate the definition.
    await kernel.manager.publish("demo-echo", "demo.echo")
    assert (await kernel.registry.status("demo.echo"))["status"] == "active"


@pytest.mark.asyncio
async def test_delete_blocked_by_enabled_rule(kernel: Kernel) -> None:
    await kernel.manager.scan()
    await enable_and_publish(kernel, "demo-echo", ["demo.echo"])
    yaml = """id: ref-demo
name: Ref demo
trigger:
  type: manual
actions:
  - type: call
    capability: demo.echo
    with: {}
    as: echo
"""
    await kernel.rules.create(yaml)
    await kernel.manager.unpublish("demo-echo", "demo.echo")
    with pytest.raises(CapabilityInUse):
        await kernel.capability_admin.delete("demo.echo")
    await kernel.rules.set_enabled("ref-demo", False)
    result = await kernel.capability_admin.delete("demo.echo")
    assert result["deleted"] is True
    assert result["warnings"]["disabled_rules"]
    from nexus.errors import RuleInvalid

    with pytest.raises(RuleInvalid):
        await kernel.rules.set_enabled("ref-demo", True)


@pytest.mark.asyncio
async def test_call_to_undeclared_capability_is_rejected(kernel: Kernel) -> None:
    await kernel.manager.scan()
    await enable_and_publish(kernel, "demo-echo", ["demo.echo"])
    await enable_and_publish(kernel, "demo-client", ["demo.client.call"])
    await kernel.requirements.set_for_module("demo-client", [])
    with pytest.raises(UndeclaredDependency):
        await kernel.registry.invoke(
            "demo.echo", {}, caller=Caller("module", "demo-client"), timeout_ms=5000
        )


@pytest.mark.asyncio
async def test_missing_requirement_degrades_and_recovers(kernel: Kernel) -> None:
    await kernel.manager.scan()
    module = await kernel.manager.enable("demo-client")
    assert module["status"] == "degraded"
    assert module["missing_requirements"] == ["demo.echo"]
    await enable_and_publish(kernel, "demo-echo", ["demo.echo"])
    module = await kernel.manager.get_module("demo-client")
    assert module["status"] == "ready"
    assert module["missing_requirements"] == []
    await kernel.manager.disable("demo-echo")
    module = await kernel.manager.get_module("demo-client")
    assert module["status"] == "degraded"
    assert module["missing_requirements"] == ["demo.echo"]


@pytest.mark.asyncio
async def test_selection_and_restart_semantics(kernel: Kernel) -> None:
    await enable_and_publish(kernel, "demo-echo", ["demo.echo"])
    module = await kernel.manager.restart("demo-echo")
    assert module["status"] == "ready"
    assert (await kernel.registry.status("demo.echo"))["status"] == "active"
    assert await kernel.selections.exists("demo-echo", "demo.echo") is True
    await kernel.manager.disable("demo-echo")
    assert (await kernel.registry.status("demo.echo"))["status"] == "no_provider"
    assert await kernel.selections.exists("demo-echo", "demo.echo") is True
    module = await kernel.manager.enable("demo-echo")
    assert module["published_capabilities"] == []
    assert module["declared_capabilities"]
    assert next(cap for cap in module["declared_capabilities"] if cap["name"] == "demo.echo")["selected"] is True


@pytest.mark.asyncio
async def test_delete_with_provider_is_rejected(kernel: Kernel) -> None:
    await enable_and_publish(kernel, "demo-echo", ["demo.echo"])
    with pytest.raises(CapabilityHasProvider):
        await kernel.capability_admin.delete("demo.echo")
