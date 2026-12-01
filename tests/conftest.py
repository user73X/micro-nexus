from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import pytest_asyncio
import yaml
from fastapi.testclient import TestClient

from nexus.app import create_app
from nexus.config import Settings
from nexus.kernel import Kernel

ROOT = Path(__file__).resolve().parents[1]
SOURCE_MODULES = ROOT / "tests" / "fixtures" / "modules"


async def enable_and_publish(kernel: Kernel, module_id: str, capabilities: list[str] | None = None) -> dict:
    await kernel.manager.enable(module_id)
    if capabilities is None:
        capabilities = [cap.decl.name for cap in kernel.manager.loaded[module_id].capabilities]
    for name in capabilities:
        await kernel.manager.publish(module_id, name)
    return await kernel.manager.get_module(module_id)


def api_enable_and_publish(
    client: TestClient, headers: dict[str, str], module_id: str, capabilities: list[str]
) -> None:
    response = client.post(f"/api/v1/modules/{module_id}/enable", headers=headers)
    assert response.status_code == 200, response.text
    for name in capabilities:
        response = client.post(
            f"/api/v1/modules/{module_id}/capabilities/{name}/publish", headers=headers
        )
        assert response.status_code == 200, response.text


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        modules_dir=tmp_path / "modules",
        admin_password="testpassword123",
        log_level="WARNING",
    )


@pytest.fixture
def modules_root(settings: Settings) -> Path:
    modules = settings.modules_dir
    modules.mkdir(parents=True, exist_ok=True)
    for name in ("demo-echo", "demo-client"):
        source = SOURCE_MODULES / name
        if source.exists():
            shutil.copytree(source, modules / name)
    return modules


def clone_module(modules: Path, source: str, target: str, *, module_id: str) -> Path:
    destination = modules / target
    shutil.copytree(modules / source, destination)
    manifest_path = destination / "module.yaml"
    data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    data["id"] = module_id
    data["name"] = f"{data['name']} {module_id}"
    manifest_path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return destination


@pytest_asyncio.fixture
async def kernel(settings: Settings, modules_root: Path) -> Kernel:
    instance = Kernel(settings)
    await instance.start()
    try:
        yield instance
    finally:
        await instance.stop()


@pytest.fixture
def client(settings: Settings, modules_root: Path):
    app = create_app(settings)
    with TestClient(app) as test_client:
        yield test_client


def login(client: TestClient) -> dict[str, str]:
    response = client.post("/api/v1/auth/login", json={"password": "testpassword123"})
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.json()["csrf_token"]}
