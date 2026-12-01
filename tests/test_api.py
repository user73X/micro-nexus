from __future__ import annotations

import time

from fastapi.testclient import TestClient

from tests.conftest import api_enable_and_publish, login


def test_login_and_csrf(client: TestClient) -> None:
    response = client.post("/api/v1/auth/login", json={"password": "wrong"})
    assert response.status_code == 401
    headers = login(client)
    response = client.post("/api/v1/modules/scan")
    assert response.status_code == 403
    response = client.post("/api/v1/modules/scan", headers=headers)
    assert response.status_code == 200
    assert "demo-echo" in response.json()["found"]


def test_module_enable_and_capability_invoke(client: TestClient) -> None:
    headers = login(client)
    client.post("/api/v1/modules/scan", headers=headers)
    api_enable_and_publish(client, headers, "demo-echo", ["demo.echo"])
    response = client.post(
        "/api/v1/capabilities/demo.echo/invoke",
        json={"input": {"value": "hi"}},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["output"] == {"echo": {"value": "hi"}}
    response = client.get("/api/v1/capabilities/demo.echo")
    assert response.status_code == 200
    assert response.json()["status"] == "active"


def test_no_provider_and_timeout(client: TestClient) -> None:
    headers = login(client)
    client.post("/api/v1/modules/scan", headers=headers)
    api_enable_and_publish(client, headers, "demo-echo", ["demo.sleep", "demo.echo"])
    response = client.post(
        "/api/v1/capabilities/demo.sleep/invoke",
        json={"input": {"ms": 3000}, "timeout_ms": 1000},
        headers=headers,
    )
    assert response.status_code == 504
    assert response.json()["error"]["code"] == "timeout"
    response = client.post(
        "/api/v1/capabilities/demo.echo/invoke", json={"input": {"ok": 1}}, headers=headers
    )
    assert response.status_code == 200
    client.post("/api/v1/modules/demo-echo/disable", headers=headers)
    response = client.post(
        "/api/v1/capabilities/demo.echo/invoke", json={"input": {}}, headers=headers
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "no_provider"


def test_tokens_and_ingress(client: TestClient) -> None:
    headers = login(client)
    client.post("/api/v1/modules/scan", headers=headers)
    api_enable_and_publish(client, headers, "demo-echo", ["demo.echo"])
    response = client.post(
        "/api/v1/tokens",
        json={
            "name": "gateway",
            "scopes": ["capability:call:demo.echo", "event:ingress:gateway"],
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    raw = response.json()["token"]
    token_headers = {"Authorization": f"Bearer {raw}"}
    response = client.post(
        "/api/v1/capabilities/demo.echo/invoke",
        json={"input": {"via": "token"}},
        headers=token_headers,
    )
    assert response.status_code == 200
    response = client.post(
        "/api/v1/ingress/gateway",
        json={"type": "gateway.event", "payload": {"n": 1}},
        headers=token_headers,
    )
    assert response.status_code == 202
    assert response.json()["event_id"].startswith("evt_")
    response = client.post(
        "/api/v1/ingress/other",
        json={"type": "gateway.event", "payload": {}},
        headers=token_headers,
    )
    assert response.status_code == 403


def test_rules_api_and_manual_run(client: TestClient) -> None:
    headers = login(client)
    client.post("/api/v1/modules/scan", headers=headers)
    api_enable_and_publish(client, headers, "demo-echo", ["demo.echo"])
    yaml = """id: api-demo
name: API demo
trigger:
  type: manual
actions:
  - type: call
    capability: demo.echo
    with:
      value: "${ trigger.input.value }"
    as: echo
"""
    response = client.post("/api/v1/rules", json={"yaml": yaml}, headers=headers)
    assert response.status_code == 200, response.text
    response = client.post(
        "/api/v1/rules/api-demo/run", json={"input": {"value": "from-api"}}, headers=headers
    )
    assert response.status_code == 200, response.text
    job_id = response.json()["id"]
    deadline = time.time() + 5
    job = None
    while time.time() < deadline:
        job = client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()
        if job["status"] in {"succeeded", "failed", "cancelled"}:
            break
        time.sleep(0.1)
    assert job is not None
    assert job["status"] == "succeeded", job


def test_ui_pages(client: TestClient) -> None:
    headers = login(client)
    client.post("/api/v1/modules/scan", headers=headers)
    api_enable_and_publish(client, headers, "demo-echo", ["demo.echo"])
    for path in (
        "/ui",
        "/ui/modules",
        "/ui/modules/demo-echo",
        "/ui/capabilities",
        "/ui/capabilities/demo.echo",
        "/ui/rules",
        "/ui/jobs",
        "/ui/events",
        "/ui/state",
        "/ui/logs",
        "/ui/tokens",
        "/ui/settings",
    ):
        response = client.get(path)
        assert response.status_code == 200, (path, response.text[:200])


def test_event_stream_route(client: TestClient) -> None:
    login(client)
    with client.stream("GET", "/api/v1/events/stream") as response:
        assert response.status_code == 200
        assert "text/event-stream" in response.headers.get("content-type", "")


def test_v2_publish_dependency_and_delete_api(client: TestClient) -> None:
    headers = login(client)
    client.post("/api/v1/modules/scan", headers=headers)
    response = client.post("/api/v1/modules/demo-echo/enable", headers=headers)
    assert response.status_code == 200
    response = client.get("/api/v1/capabilities")
    assert "demo.echo" not in [item["name"] for item in response.json()]
    response = client.post(
        "/api/v1/modules/demo-echo/capabilities/demo.echo/publish", headers=headers
    )
    assert response.status_code == 200, response.text
    module = client.get("/api/v1/modules/demo-echo").json()
    assert module["published_capabilities"] == ["demo.echo"]
    response = client.post("/api/v1/modules/demo-client/enable", headers=headers)
    assert response.status_code == 200, response.text
    response = client.post(
        "/api/v1/modules/demo-echo/capabilities/demo.echo/unpublish", headers=headers
    )
    assert response.status_code == 200, response.text
    dependents = client.get("/api/v1/capabilities/demo.echo/dependents", headers=headers).json()
    assert dependents["can_delete"] is False
    response = client.delete("/api/v1/capabilities/demo.echo", headers=headers)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "capability_in_use"
    client.post("/api/v1/modules/demo-client/disable", headers=headers)
    response = client.delete("/api/v1/capabilities/demo.echo", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["deleted"] is True
    assert client.get("/api/v1/capabilities/demo.echo", headers=headers).status_code == 404
    response = client.post(
        "/api/v1/modules/demo-echo/capabilities/demo.echo/publish", headers=headers
    )
    assert response.status_code == 200, response.text
    assert client.get("/api/v1/capabilities/demo.echo", headers=headers).status_code == 200

