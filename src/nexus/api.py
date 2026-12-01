from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .auth import CSRF_COOKIE, SESSION_COOKIE, Principal, scope_allows
from .errors import AuthError, Forbidden, NotFound, RuleInvalid
from .kernel import Kernel

router = APIRouter(prefix="/api/v1")


@dataclass
class AuthContext:
    principal: Principal
    session: dict[str, Any] | None = None


def get_kernel(request: Request) -> Kernel:
    kernel = getattr(request.app.state, "kernel", None)
    if kernel is None:
        raise RuntimeError("kernel is not attached to the app")
    return kernel


def _unsafe(request: Request) -> bool:
    return request.method not in {"GET", "HEAD", "OPTIONS"}


async def get_auth(request: Request) -> AuthContext:
    kernel = get_kernel(request)
    assert kernel.auth is not None
    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
        principal = await kernel.auth.verify_token(token)
        if principal is None:
            raise AuthError("invalid or revoked API token")
        return AuthContext(principal=principal)
    cookie = request.cookies.get(SESSION_COOKIE)
    if cookie:
        session = await kernel.auth.decode_session(cookie)
        if session:
            return AuthContext(
                principal=Principal(kind="admin", id=str(session.get("sub", "admin")), scopes=["*"]),
                session=session,
            )
    raise AuthError("authentication required")


async def require_admin(request: Request) -> AuthContext:
    ctx = await get_auth(request)
    if not ctx.principal.is_admin:
        raise Forbidden("administrator session required")
    if _unsafe(request) and ctx.session is not None and request.url.path.startswith("/api/v1"):
        token = request.headers.get("x-csrf-token", "")
        expected = str(ctx.session.get("csrf", ""))
        if not token or not expected or token != expected:
            raise Forbidden("invalid or missing CSRF token")
    return ctx


async def require_scope(request: Request, scope: str) -> AuthContext:
    ctx = await get_auth(request)
    if ctx.principal.is_admin:
        if _unsafe(request) and ctx.session is not None and request.url.path.startswith("/api/v1"):
            token = request.headers.get("x-csrf-token", "")
            expected = str(ctx.session.get("csrf", ""))
            if not token or not expected or token != expected:
                raise Forbidden("invalid or missing CSRF token")
        return ctx
    if not scope_allows(ctx.principal.scopes, scope):
        raise Forbidden(f"missing scope: {scope}")
    return ctx


class LoginRequest(BaseModel):
    password: str


class PasswordChange(BaseModel):
    old_password: str
    new_password: str


class InvokeRequest(BaseModel):
    input: Any = None
    mode: str = "sync"
    timeout_ms: int | None = Field(default=None, ge=1000, le=300_000)
    idempotency_key: str | None = None


class RuleBody(BaseModel):
    yaml: str


class TokenCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    scopes: list[str] = Field(default_factory=list)


class IngressBody(BaseModel):
    type: str
    payload: dict[str, Any] | list[Any] = Field(default_factory=dict)
    occurred_at: str | None = None
    trace_id: str | None = None


class ConfigBody(BaseModel):
    config: dict[str, Any]


class SettingsBody(BaseModel):
    timezone: str | None = None
    metrics_enabled: bool | None = None
    cookie_secure: bool | None = None


@router.get("/health")
async def health(kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    return {"status": "ok", "ready": kernel.ready}


@router.get("/ready")
async def ready(kernel: Kernel = Depends(get_kernel)) -> JSONResponse:
    checks = {"kernel": kernel.ready, "database": kernel.db.conn is not None}
    return JSONResponse(status_code=200 if all(checks.values()) else 503, content={"ready": all(checks.values()), "checks": checks})


# --------------------------------------------------------------------- auth
@router.post("/auth/login")
async def login(body: LoginRequest, response: Response, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    assert kernel.auth is not None
    if not await kernel.auth.verify_password(body.password):
        raise AuthError("invalid password")
    session, csrf = await kernel.auth.create_session()
    max_age = kernel.settings.session_absolute_days * 86_400
    response.set_cookie(
        SESSION_COOKIE,
        session,
        max_age=max_age,
        httponly=True,
        secure=kernel.settings.cookie_secure,
        samesite="lax",
        path="/",
    )
    response.set_cookie(
        CSRF_COOKIE,
        csrf,
        max_age=max_age,
        httponly=False,
        secure=kernel.settings.cookie_secure,
        samesite="lax",
        path="/",
    )
    await kernel.db.audit("admin", kernel.settings.admin_username, "auth.login", "admin")
    return {"ok": True, "csrf_token": csrf, "user": kernel.settings.admin_username}


@router.post("/auth/logout")
async def logout(response: Response) -> dict[str, Any]:
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")
    return {"ok": True}


@router.get("/auth/me")
async def me(ctx: AuthContext = Depends(get_auth)) -> dict[str, Any]:
    return {"id": ctx.principal.id, "kind": ctx.principal.kind, "scopes": ctx.principal.scopes}


@router.post("/auth/password")
async def change_password(body: PasswordChange, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.auth is not None
    await kernel.auth.change_password(body.old_password, body.new_password)
    await kernel.db.audit("admin", kernel.settings.admin_username, "auth.password", "admin")
    return {"ok": True}


# ------------------------------------------------------------------ modules
@router.get("/modules")
async def list_modules(request: Request, kernel: Kernel = Depends(get_kernel)) -> list[dict[str, Any]]:
    await require_admin(request)
    assert kernel.manager is not None
    return await kernel.manager.list_modules()


@router.post("/modules/scan")
async def scan_modules(request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.manager is not None
    result = await kernel.manager.scan()
    await kernel.db.audit("admin", kernel.settings.admin_username, "module.scan", "modules")
    return result


@router.get("/modules/{module_id}")
async def get_module(module_id: str, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.manager is not None
    return await kernel.manager.get_module(module_id)


@router.post("/modules/{module_id}/enable")
async def enable_module(module_id: str, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.manager is not None
    result = await kernel.manager.enable(module_id)
    await kernel.db.audit("admin", kernel.settings.admin_username, "module.enable", module_id)
    return result


@router.post("/modules/{module_id}/disable")
async def disable_module(module_id: str, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.manager is not None
    result = await kernel.manager.disable(module_id)
    await kernel.db.audit("admin", kernel.settings.admin_username, "module.disable", module_id)
    return result


@router.post("/modules/{module_id}/restart")
async def restart_module(module_id: str, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.manager is not None
    return await kernel.manager.restart(module_id)


@router.post("/modules/{module_id}/forget")
async def forget_module(module_id: str, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.manager is not None
    return await kernel.manager.forget(module_id)


@router.post("/modules/{module_id}/capabilities/{capability_name}/publish")
async def publish_module_capability(
    module_id: str, capability_name: str, request: Request, kernel: Kernel = Depends(get_kernel)
) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.manager is not None
    capability = await kernel.manager.publish(module_id, capability_name)
    return {"ok": True, "capability": capability}


@router.post("/modules/{module_id}/capabilities/{capability_name}/unpublish")
async def unpublish_module_capability(
    module_id: str, capability_name: str, request: Request, kernel: Kernel = Depends(get_kernel)
) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.manager is not None
    return await kernel.manager.unpublish(module_id, capability_name)


@router.get("/modules/{module_id}/config")
async def get_module_config(module_id: str, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.manager is not None
    return {"config": await kernel.manager.get_config(module_id)}


@router.put("/modules/{module_id}/config")
async def set_module_config(
    module_id: str, body: ConfigBody, request: Request, kernel: Kernel = Depends(get_kernel)
) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.manager is not None
    await kernel.manager.set_config(module_id, body.config)
    return {"ok": True, "config": await kernel.manager.get_config(module_id)}


@router.get("/modules/{module_id}/logs")
async def module_logs(
    module_id: str,
    request: Request,
    limit: int = Query(default=200, ge=1, le=1000),
    kernel: Kernel = Depends(get_kernel),
) -> list[dict[str, Any]]:
    await require_admin(request)
    rows = await kernel.db.fetchall(
        "SELECT * FROM logs WHERE module_id=? ORDER BY id DESC LIMIT ?", (module_id, limit)
    )
    return [dict(row) for row in reversed(rows)]


# --------------------------------------------------------------- capabilities
@router.get("/capabilities")
async def list_capabilities(request: Request, kernel: Kernel = Depends(get_kernel)) -> list[dict[str, Any]]:
    ctx = await get_auth(request)
    assert kernel.registry is not None
    return await kernel.registry.list_capabilities(include_provider=ctx.principal.is_admin)


@router.get("/capabilities/{name}")
async def get_capability(name: str, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    ctx = await get_auth(request)
    assert kernel.registry is not None
    return await kernel.registry.get_capability(name, include_provider=ctx.principal.is_admin)


@router.get("/capabilities/{name}/status")
async def capability_status(name: str, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await get_auth(request)
    assert kernel.registry is not None
    return await kernel.registry.status(name)


@router.get("/capabilities/{name}/dependents")
async def capability_dependents(name: str, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.capability_admin is not None
    return await kernel.capability_admin.dependents(name)


@router.delete("/capabilities/{name}")
async def delete_capability(name: str, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.capability_admin is not None
    return await kernel.capability_admin.delete(name, actor=kernel.settings.admin_username)


@router.post("/capabilities/{name}/invoke")
async def invoke_capability(
    name: str, body: InvokeRequest, request: Request, kernel: Kernel = Depends(get_kernel)
) -> JSONResponse:
    ctx = await require_scope(request, f"capability:call:{name}")
    assert kernel.registry is not None
    trace_id = f"tr_{uuid.uuid4().hex}"
    if body.mode == "async":
        assert kernel.scheduler is not None
        job = await kernel.scheduler.invoke_async(
            name,
            body.input,
            owner_token_id=ctx.principal.id if ctx.principal.kind == "token" else None,
            timeout_ms=body.timeout_ms,
        )
        return JSONResponse(status_code=202, content={"job_id": job["id"], "status": job["status"], "trace_id": job["trace_id"]})
    if body.mode != "sync":
        raise RuleInvalid("mode must be sync or async")
    started = time.monotonic()
    result = await kernel.registry.invoke(
        name,
        body.input,
        caller=type(
            "CallerView",
            (),
            {"type": ctx.principal.kind, "id": ctx.principal.id, "trace_id": trace_id},
        )(),  # duck-typed Caller without importing to keep API layer thin
        timeout_ms=body.timeout_ms,
    )
    duration = int((time.monotonic() - started) * 1000)
    return JSONResponse(
        content={"ok": True, "output": result, "trace_id": trace_id, "duration_ms": duration}
    )


# -------------------------------------------------------------------- rules
@router.get("/rules")
async def list_rules(request: Request, kernel: Kernel = Depends(get_kernel)) -> list[dict[str, Any]]:
    await require_admin(request)
    assert kernel.rules is not None
    return await kernel.rules.list()


@router.get("/rules/{rule_id}")
async def get_rule(rule_id: str, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.rules is not None
    return await kernel.rules.get(rule_id)


@router.post("/rules")
async def create_rule(body: RuleBody, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.rules is not None
    record = await kernel.rules.create(body.yaml, actor=kernel.settings.admin_username)
    return await kernel.rules.get(record["id"])


@router.put("/rules/{rule_id}")
async def update_rule(
    rule_id: str, body: RuleBody, request: Request, kernel: Kernel = Depends(get_kernel)
) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.rules is not None
    await kernel.rules.update(rule_id, body.yaml, actor=kernel.settings.admin_username)
    return await kernel.rules.get(rule_id)


@router.delete("/rules/{rule_id}")
async def delete_rule(rule_id: str, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.rules is not None
    await kernel.rules.delete(rule_id, actor=kernel.settings.admin_username)
    return {"ok": True}


@router.post("/rules/validate")
async def validate_rule(body: RuleBody, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.rules is not None
    return await kernel.rules.validate(body.yaml)


@router.post("/rules/{rule_id}/enable")
async def enable_rule(rule_id: str, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.rules is not None
    warnings = await kernel.rules.set_enabled(rule_id, True, actor=kernel.settings.admin_username)
    return {"ok": True, "warnings": warnings}


@router.post("/rules/{rule_id}/disable")
async def disable_rule(rule_id: str, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.rules is not None
    await kernel.rules.set_enabled(rule_id, False, actor=kernel.settings.admin_username)
    return {"ok": True}


@router.post("/rules/{rule_id}/run")
async def run_rule(
    rule_id: str,
    request: Request,
    body: dict[str, Any] | None = None,
    kernel: Kernel = Depends(get_kernel),
) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.scheduler is not None
    job = await kernel.scheduler.manual_run(rule_id, (body or {}).get("input"))
    return job


@router.get("/rules/{rule_id}/runs")
async def rule_runs(rule_id: str, request: Request, kernel: Kernel = Depends(get_kernel)) -> list[dict[str, Any]]:
    await require_admin(request)
    assert kernel.rules is not None
    return await kernel.rules.runs(rule_id)


# --------------------------------------------------------------------- jobs
async def _job_or_forbidden(job_id: str, ctx: AuthContext, kernel: Kernel) -> dict[str, Any]:
    job = await kernel.job_store.get(job_id)
    if job is None:
        raise NotFound(f"job not found: {job_id}")
    if ctx.principal.is_admin:
        return job
    if job.get("owner_token_id") == ctx.principal.id:
        return job
    raise Forbidden("job belongs to another principal")


@router.get("/jobs")
async def list_jobs(
    request: Request,
    status: str | None = None,
    rule_id: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    kernel: Kernel = Depends(get_kernel),
) -> list[dict[str, Any]]:
    ctx = await get_auth(request)
    if ctx.principal.is_admin:
        return await kernel.job_store.list(status=status, rule_id=rule_id, limit=limit)
    rows = await kernel.db.fetchall(
        "SELECT * FROM jobs WHERE owner_token_id=? ORDER BY created_at_ms DESC LIMIT ?", (ctx.principal.id, limit)
    )
    return [dict(row) for row in rows]


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    ctx = await get_auth(request)
    job = await _job_or_forbidden(job_id, ctx, kernel)
    job["steps"] = await kernel.job_store.get_steps(job_id)
    return job


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    ctx = await get_auth(request)
    await _job_or_forbidden(job_id, ctx, kernel)
    assert kernel.scheduler is not None
    return await kernel.scheduler.cancel_job(job_id)


@router.post("/jobs/{job_id}/retry")
async def retry_job(job_id: str, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    ctx = await get_auth(request)
    await _job_or_forbidden(job_id, ctx, kernel)
    assert kernel.scheduler is not None
    return await kernel.scheduler.retry_job(job_id)


@router.get("/jobs/{job_id}/logs")
async def job_logs(
    job_id: str, request: Request, limit: int = 500, kernel: Kernel = Depends(get_kernel)
) -> list[dict[str, Any]]:
    ctx = await get_auth(request)
    await _job_or_forbidden(job_id, ctx, kernel)
    return await kernel.job_store.list_logs(job_id, limit)


# -------------------------------------------------------------------- events
@router.get("/events")
async def list_events(
    request: Request,
    source: str | None = None,
    type: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    kernel: Kernel = Depends(get_kernel),
) -> list[dict[str, Any]]:
    await require_admin(request)
    assert kernel.events is not None
    return await kernel.events.list(source=source, type_=type, limit=limit)


@router.get("/events/stream")
async def event_stream(request: Request, kernel: Kernel = Depends(get_kernel)) -> StreamingResponse:
    await get_auth(request)
    assert kernel.events is not None
    queue = await kernel.events.subscribe()

    async def generator():
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                except TimeoutError:
                    yield ": heartbeat\n\n"
        finally:
            kernel.events.unsubscribe(queue)  # type: ignore[union-attr]

    return StreamingResponse(generator(), media_type="text/event-stream")


@router.get("/events/{event_id}")
async def get_event(event_id: str, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.events is not None
    event = await kernel.events.get(event_id)
    if event is None:
        raise NotFound(f"event not found: {event_id}")
    return event


@router.post("/ingress/{source}")
async def ingress(
    source: str, body: IngressBody, request: Request, kernel: Kernel = Depends(get_kernel)
) -> JSONResponse:
    ctx = await require_scope(request, f"event:ingress:{source}")
    assert kernel.events is not None
    event = await kernel.events.emit(
        source=source,
        type_=body.type,
        payload=body.payload,
        occurred_at=body.occurred_at,
        trace_id=body.trace_id,
        ingress_token_id=ctx.principal.id if ctx.principal.kind == "token" else None,
    )
    return JSONResponse(status_code=202, content={"event_id": event["id"], "seq": event["seq"]})


# --------------------------------------------------------------------- state
@router.get("/state")
async def list_state(
    request: Request,
    module_id: str | None = None,
    namespace: str | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
    kernel: Kernel = Depends(get_kernel),
) -> list[dict[str, Any]]:
    await require_admin(request)
    return await kernel.module_state.list(module_id=module_id, namespace=namespace, limit=limit)


@router.get("/state/{module_id}/{namespace}/{key}")
async def get_state(
    module_id: str, namespace: str, key: str, request: Request, kernel: Kernel = Depends(get_kernel)
) -> dict[str, Any]:
    await require_admin(request)
    return await kernel.module_state.get(module_id, namespace, key)


@router.delete("/state/{module_id}/{namespace}/{key}")
async def delete_state(
    module_id: str, namespace: str, key: str, request: Request, kernel: Kernel = Depends(get_kernel)
) -> dict[str, Any]:
    await require_admin(request)
    deleted = await kernel.module_state.delete(module_id, namespace, key)
    return {"deleted": deleted}


@router.post("/state/cleanup")
async def cleanup_state(request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    deleted = await kernel.module_state.cleanup_expired()
    return {"deleted": deleted}


# -------------------------------------------------------------------- tokens
@router.get("/tokens")
async def list_tokens(request: Request, kernel: Kernel = Depends(get_kernel)) -> list[dict[str, Any]]:
    await require_admin(request)
    rows = await kernel.token_store.list()
    result = []
    for row in rows:
        item = dict(row)
        item.pop("token_hash", None)
        try:
            item["scopes"] = json.loads(item.pop("scopes_json"))
        except Exception:
            item["scopes"] = []
        result.append(item)
    return result


@router.post("/tokens")
async def create_token(body: TokenCreate, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    assert kernel.auth is not None
    raw, record = await kernel.auth.create_token(body.name, body.scopes)
    await kernel.db.audit("admin", kernel.settings.admin_username, "token.create", record["id"])
    return {"id": record["id"], "name": body.name, "token": raw, "scopes": body.scopes, "note": "token is shown only once"}


@router.delete("/tokens/{token_id}")
async def revoke_token(token_id: str, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    await kernel.token_store.revoke(token_id)
    await kernel.db.audit("admin", kernel.settings.admin_username, "token.revoke", token_id)
    return {"ok": True}


# ------------------------------------------------------------------ settings
@router.get("/settings")
async def get_settings(request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    s = kernel.settings
    return {
        "timezone": s.timezone,
        "data_dir": str(s.data_dir),
        "modules_dir": str(s.modules_dir),
        "limits": s.limits.model_dump(),
        "retention": s.retention.model_dump(),
        "backup": s.backup.model_dump(),
        "metrics_enabled": s.metrics_enabled,
    }


@router.put("/settings")
async def update_settings(body: SettingsBody, request: Request, kernel: Kernel = Depends(get_kernel)) -> dict[str, Any]:
    await require_admin(request)
    if body.timezone:
        from zoneinfo import ZoneInfo

        ZoneInfo(body.timezone)
        kernel.settings.timezone = body.timezone
    if body.metrics_enabled is not None:
        kernel.settings.metrics_enabled = body.metrics_enabled
    if body.cookie_secure is not None:
        kernel.settings.cookie_secure = body.cookie_secure
    return await get_settings(request, kernel)
