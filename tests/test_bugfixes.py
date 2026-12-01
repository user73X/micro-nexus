from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nexus.config import Settings
from nexus.errors import ModuleMissing, NotFound
from nexus.kernel import Kernel
from nexus.registry import Caller


def _create_config_module(modules: Path, module_id: str = "bugfix-demo") -> Path:
    module = modules / module_id
    (module / "schemas").mkdir(parents=True)
    (module / "module.yaml").write_text(
        f"""manifest_version: 1
id: {module_id}
name: Bugfix Demo
version: 1.0.0
protocol: 1
runtime:
  type: exec
  command: ["python", "-m", "bugfix_demo"]
  cwd: .
  lifecycle: on_demand
  startup_timeout_ms: 10000
  call_timeout_ms: 5000
provides:
  - name: bugfix.echo
    input_schema: ./schemas/object.json
    output_schema: ./schemas/object.json
    timeout_ms: 5000
    idempotent: true
    side_effects: read
config:
  schema: ./schemas/config.json
""",
        encoding="utf-8",
    )
    (module / "schemas" / "object.json").write_text(
        '{"type":"object","additionalProperties":true}', encoding="utf-8"
    )
    (module / "schemas" / "config.json").write_text(
        '{"type":"object","properties":{"base_url":{"type":"string"}},"required":["base_url"],'
        '"additionalProperties":true}',
        encoding="utf-8",
    )
    package = module / "bugfix_demo"
    package.mkdir()
    (package / "__init__.py").write_text(
        """from nexus.sdk import Module, capability

class BugfixDemo(Module):
    @capability("bugfix.echo")
    def echo(self, data):
        return {"config": self.config}

if __name__ == "__main__":
    BugfixDemo().run()
""",
        encoding="utf-8",
    )
    (package / "__main__.py").write_text(
        "from . import BugfixDemo\nBugfixDemo().run()\n", encoding="utf-8"
    )
    return module


@pytest.mark.asyncio
async def test_module_config_persists_across_restart(settings: Settings) -> None:
    _create_config_module(settings.modules_dir)
    first = Kernel(settings)
    await first.start()
    try:
        await first.manager.scan()
        await first.manager.enable("bugfix-demo")
        await first.manager.publish("bugfix-demo", "bugfix.echo")
        await first.manager.set_config("bugfix-demo", {"base_url": "https://example.com"})
        assert await first.manager.get_config("bugfix-demo") == {"base_url": "https://example.com"}
    finally:
        await first.stop()

    second = Kernel(settings)
    await second.start()
    try:
        assert await second.manager.get_config("bugfix-demo") == {"base_url": "https://example.com"}
        assert (await second.registry.status("bugfix.echo"))["status"] == "active"
        result = await second.registry.invoke(
            "bugfix.echo", {}, caller=Caller("admin", "test"), timeout_ms=5000
        )
        assert result["config"] == {"base_url": "https://example.com"}
    finally:
        await second.stop()


@pytest.mark.asyncio
async def test_missing_module_pruned_on_startup(settings: Settings) -> None:
    module = _create_config_module(settings.modules_dir)
    first = Kernel(settings)
    await first.start()
    try:
        await first.manager.scan()
        await first.manager.enable("bugfix-demo")
        await first.manager.publish("bugfix-demo", "bugfix.echo")
        await first.manager.set_config("bugfix-demo", {"base_url": "https://example.com"})
    finally:
        await first.stop()

    backup = settings.modules_dir.parent / "bugfix-demo-moved"
    module.rename(backup)
    second = Kernel(settings)
    await second.start()
    try:
        with pytest.raises(NotFound):
            await second.manager.get_module("bugfix-demo")
        assert (await second.registry.status("bugfix.echo"))["status"] == "no_provider"
        row = await second.db.fetchone("SELECT * FROM modules WHERE id='bugfix-demo'")
        assert row is None
    finally:
        await second.stop()


@pytest.mark.asyncio
async def test_missing_module_marked_then_forgotten_without_restart(settings: Settings) -> None:
    module = _create_config_module(settings.modules_dir)
    kernel = Kernel(settings)
    await kernel.start()
    try:
        await kernel.manager.scan()
        await kernel.manager.enable("bugfix-demo")
        await kernel.manager.publish("bugfix-demo", "bugfix.echo")
        module.rename(settings.modules_dir.parent / "bugfix-demo-moved")
        result = await kernel.manager.scan()
        assert result["missing"] == ["bugfix-demo"]
        state = await kernel.manager.get_module("bugfix-demo")
        assert state["status"] == "missing"
        with pytest.raises(ModuleMissing):
            await kernel.manager.enable("bugfix-demo")
        await kernel.manager.forget("bugfix-demo")
        with pytest.raises(NotFound):
            await kernel.manager.get_module("bugfix-demo")
        assert (await kernel.registry.status("bugfix.echo"))["status"] == "no_provider"
    finally:
        await kernel.stop()


def test_missing_module_page_can_forget(client: TestClient, settings: Settings) -> None:
    module = _create_config_module(settings.modules_dir)
    login = client.post("/api/v1/auth/login", json={"password": "testpassword123"})
    assert login.status_code == 200
    headers = {"X-CSRF-Token": login.json()["csrf_token"]}
    client.post("/api/v1/modules/scan", headers=headers)
    client.post("/api/v1/modules/bugfix-demo/enable", headers=headers)
    client.post("/api/v1/modules/bugfix-demo/capabilities/bugfix.echo/publish", headers=headers)
    module.rename(settings.modules_dir.parent / "bugfix-demo-moved")
    client.post("/api/v1/modules/scan", headers=headers)

    page = client.get("/ui/modules/bugfix-demo")
    assert page.status_code == 200
    assert "从系统移除" in page.text
    response = client.post("/api/v1/modules/bugfix-demo/enable", headers=headers)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "module_missing"
    response = client.post(
        "/ui/modules/bugfix-demo/actions/forget",
        data={"csrf_token": login.json()["csrf_token"]},
        headers=headers,
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert client.get("/api/v1/modules/bugfix-demo", headers=headers).status_code == 404


def test_settings_password_change_ui(client: TestClient) -> None:
    login = client.post("/api/v1/auth/login", json={"password": "testpassword123"})
    assert login.status_code == 200
    csrf = login.json()["csrf_token"]
    page = client.get("/ui/settings")
    assert page.status_code == 200
    assert "修改密码" in page.text

    response = client.post(
        "/ui/settings/password",
        data={
            "csrf_token": csrf,
            "old_password": "testpassword123",
            "new_password": "newpassword12345",
            "confirm_password": "newpassword12345",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/ui/login?changed=1"
    assert client.post("/api/v1/auth/login", json={"password": "testpassword123"}).status_code == 401
    assert client.post("/api/v1/auth/login", json={"password": "newpassword12345"}).status_code == 200


def test_settings_password_change_rejects_short_or_mismatched(client: TestClient) -> None:
    login = client.post("/api/v1/auth/login", json={"password": "testpassword123"})
    csrf = login.json()["csrf_token"]
    response = client.post(
        "/ui/settings/password",
        data={
            "csrf_token": csrf,
            "old_password": "testpassword123",
            "new_password": "short",
            "confirm_password": "short",
        },
        headers={"X-CSRF-Token": csrf},
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "至少" in response.text or "12" in response.text
    response = client.post(
        "/ui/settings/password",
        data={
            "csrf_token": csrf,
            "old_password": "testpassword123",
            "new_password": "newpassword12345",
            "confirm_password": "different12345",
        },
        headers={"X-CSRF-Token": csrf},
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "不一致" in response.text
