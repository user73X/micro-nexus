from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .auth import CSRF_COOKIE, SESSION_COOKIE
from .errors import Forbidden, InvalidInput, NexusError, NotFound
from .kernel import Kernel

router = APIRouter(prefix="/ui", include_in_schema=False)
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def _kernel(request: Request) -> Kernel:
    return request.app.state.kernel


def _redirect_login() -> RedirectResponse:
    return RedirectResponse(url="/ui/login", status_code=303)


async def _session(request: Request) -> dict[str, Any] | None:
    kernel = _kernel(request)
    assert kernel.auth is not None
    cookie = request.cookies.get(SESSION_COOKIE)
    if not cookie:
        return None
    return await kernel.auth.decode_session(cookie)


async def _require_session(request: Request) -> dict[str, Any] | RedirectResponse:
    session = await _session(request)
    if session is None:
        return _redirect_login()
    return session


async def _form(request: Request, session: dict[str, Any]) -> Any:
    form = await request.form()
    token = str(form.get("csrf_token", ""))
    expected = str(session.get("csrf", ""))
    if not token or token != expected:
        raise Forbidden("invalid CSRF token")
    return form


def _render(request: Request, template: str, context: dict[str, Any], *, session: dict[str, Any] | None = None, status_code: int = 200) -> HTMLResponse:
    payload = {
        "request": request,
        "session_user": session.get("sub") if session else None,
        "csrf": session.get("csrf") if session else "",
        "active": "",
    }
    payload.update(context)
    return HTMLResponse(
        content=templates.get_template(template).render(**payload),
        status_code=status_code,
    )


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request) -> HTMLResponse:
    message = "密码已修改，请使用新密码重新登录。" if request.query_params.get("changed") else None
    return _render(request, "login.html", {"error": None, "message": message})


@router.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request) -> HTMLResponse:
    kernel = _kernel(request)
    assert kernel.auth is not None
    form = await request.form()
    password = str(form.get("password", ""))
    if not await kernel.auth.verify_password(password):
        return _render(request, "login.html", {"error": "密码错误"}, status_code=401)
    session, csrf = await kernel.auth.create_session()
    response = RedirectResponse(url="/ui", status_code=303)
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
    await kernel.db.audit("admin", kernel.settings.admin_username, "ui.login", "admin")
    return response


@router.post("/logout")
async def logout(request: Request) -> RedirectResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    response = RedirectResponse(url="/ui/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")
    return response


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
async def overview(request: Request) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    kernel = _kernel(request)
    assert kernel.manager is not None
    modules = await kernel.manager.list_modules()
    assert kernel.registry is not None
    capabilities = await kernel.registry.list_capabilities(include_provider=True)
    jobs = await kernel.job_store.list(limit=12)
    assert kernel.events is not None
    events = await kernel.events.list(limit=12)
    warnings = [cap for cap in capabilities if cap["status"] in {"no_provider", "degraded"}]
    return _render(
        request,
        "overview.html",
        {
            "active": "overview",
            "modules": modules,
            "capabilities": capabilities,
            "jobs": jobs,
            "events": events,
            "warnings": warnings,
            "enabled_modules": sum(1 for m in modules if m["enabled"]),
        },
        session=session,
    )


# ------------------------------------------------------------------ modules
@router.get("/modules", response_class=HTMLResponse)
async def modules_page(request: Request) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    kernel = _kernel(request)
    assert kernel.manager is not None
    return _render(
        request,
        "modules.html",
        {"active": "modules", "modules": await kernel.manager.list_modules()},
        session=session,
    )


@router.post("/modules/scan")
async def modules_scan(request: Request) -> RedirectResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    await _form(request, session)
    kernel = _kernel(request)
    assert kernel.manager is not None
    await kernel.manager.scan()
    return RedirectResponse(url="/ui/modules", status_code=303)


@router.get("/modules/{module_id}", response_class=HTMLResponse)
async def module_detail(request: Request, module_id: str) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    kernel = _kernel(request)
    assert kernel.manager is not None
    module = await kernel.manager.get_module(module_id)
    logs = await kernel.db.fetchall("SELECT * FROM logs WHERE module_id=? ORDER BY id DESC LIMIT 80", (module_id,))
    manifest = {}
    try:
        manifest = json.loads(module.get("manifest_json") or "{}")
    except Exception:
        manifest = {}
    config = await kernel.manager.get_config(module_id)
    return _render(
        request,
        "module_detail.html",
        {
            "active": "modules",
            "module": module,
            "manifest": json.dumps(manifest, ensure_ascii=False, indent=2),
            "capabilities": module.get("declared_capabilities", []),
            "requirements": module.get("requirements", []),
            "missing_requirements": module.get("missing_requirements", []),
            "logs": [dict(row) for row in reversed(logs)],
            "config": json.dumps(config, ensure_ascii=False, indent=2),
        },
        session=session,
    )


@router.post("/modules/{module_id}/actions/{action}")
async def module_action(request: Request, module_id: str, action: str) -> RedirectResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    await _form(request, session)
    kernel = _kernel(request)
    assert kernel.manager is not None
    if action == "enable":
        await kernel.manager.enable(module_id)
    elif action == "disable":
        await kernel.manager.disable(module_id)
    elif action == "restart":
        await kernel.manager.restart(module_id)
    elif action == "forget":
        await kernel.manager.forget(module_id)
        return RedirectResponse(url="/ui/modules", status_code=303)
    else:
        raise NotFound(f"unknown action: {action}")
    return RedirectResponse(url=f"/ui/modules/{module_id}", status_code=303)


@router.post("/modules/{module_id}/capabilities/{capability_name}/publish")
async def module_capability_publish(request: Request, module_id: str, capability_name: str) -> RedirectResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    await _form(request, session)
    kernel = _kernel(request)
    assert kernel.manager is not None
    await kernel.manager.publish(module_id, capability_name)
    return RedirectResponse(url=f"/ui/modules/{module_id}", status_code=303)


@router.post("/modules/{module_id}/capabilities/{capability_name}/unpublish")
async def module_capability_unpublish(request: Request, module_id: str, capability_name: str) -> RedirectResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    await _form(request, session)
    kernel = _kernel(request)
    assert kernel.manager is not None
    await kernel.manager.unpublish(module_id, capability_name)
    return RedirectResponse(url=f"/ui/modules/{module_id}", status_code=303)


@router.post("/modules/{module_id}/config")
async def module_config(request: Request, module_id: str) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    form = await _form(request, session)
    kernel = _kernel(request)
    assert kernel.manager is not None
    try:
        config = json.loads(str(form.get("config", "{}")))
    except json.JSONDecodeError as exc:
        raise InvalidInput(f"config must be valid JSON: {exc}") from exc
    await kernel.manager.set_config(module_id, config)
    return RedirectResponse(url=f"/ui/modules/{module_id}", status_code=303)


# --------------------------------------------------------------- capabilities
@router.get("/capabilities", response_class=HTMLResponse)
async def capabilities_page(request: Request) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    kernel = _kernel(request)
    assert kernel.registry is not None
    return _render(
        request,
        "capabilities.html",
        {"active": "capabilities", "capabilities": await kernel.registry.list_capabilities(include_provider=True)},
        session=session,
    )


@router.get("/capabilities/{name}", response_class=HTMLResponse)
async def capability_detail(request: Request, name: str) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    kernel = _kernel(request)
    assert kernel.registry is not None
    assert kernel.capability_admin is not None
    capability = await kernel.registry.get_capability(name, include_provider=True)
    dependents = await kernel.capability_admin.dependents(name)
    return _render(
        request,
        "capability_detail.html",
        {
            "active": "capabilities",
            "capability": capability,
            "dependents": dependents,
            "input_schema": json.dumps(capability["input_schema"], ensure_ascii=False, indent=2),
            "output_schema": json.dumps(capability["output_schema"], ensure_ascii=False, indent=2),
            "result": None,
            "error": None,
        },
        session=session,
    )


@router.post("/capabilities/{name}/invoke", response_class=HTMLResponse)
async def capability_invoke(request: Request, name: str) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    form = await _form(request, session)
    kernel = _kernel(request)
    assert kernel.registry is not None
    assert kernel.capability_admin is not None
    capability = await kernel.registry.get_capability(name, include_provider=True)
    dependents = await kernel.capability_admin.dependents(name)
    result: Any = None
    error: Any = None
    try:
        input_data = json.loads(str(form.get("input", "{}")))
        result = await kernel.registry.invoke(
            name,
            input_data,
            caller=type("CallerView", (), {"type": "admin", "id": session.get("sub", "admin"), "trace_id": None})(),
            timeout_ms=30000,
        )
    except Exception as exc:
        error = exc.to_dict() if isinstance(exc, NexusError) else {"code": "error", "message": str(exc)}
    return _render(
        request,
        "capability_detail.html",
        {
            "active": "capabilities",
            "capability": capability,
            "dependents": dependents,
            "input_schema": json.dumps(capability["input_schema"], ensure_ascii=False, indent=2),
            "output_schema": json.dumps(capability["output_schema"], ensure_ascii=False, indent=2),
            "result": json.dumps(result, ensure_ascii=False, indent=2) if result is not None else None,
            "error": error,
            "test_input": str(form.get("input", "{}")),
        },
        session=session,
    )


@router.post("/capabilities/{name}/delete")
async def capability_delete(request: Request, name: str) -> RedirectResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    await _form(request, session)
    kernel = _kernel(request)
    assert kernel.capability_admin is not None
    await kernel.capability_admin.delete(name, actor=str(session.get("sub", "admin")))
    return RedirectResponse(url="/ui/capabilities", status_code=303)


# -------------------------------------------------------------------- rules
DEFAULT_RULE = """id: demo-rule
name: Demo rule
enabled: true
trigger:
  type: manual
actions:
  - type: call
    capability: demo.echo
    with:
      value: hello
    as: echo
"""


@router.get("/rules", response_class=HTMLResponse)
async def rules_page(request: Request) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    kernel = _kernel(request)
    assert kernel.rules is not None
    return _render(
        request,
        "rules.html",
        {"active": "rules", "rules": await kernel.rules.list()},
        session=session,
    )


@router.get("/rules/new", response_class=HTMLResponse)
async def rule_new(request: Request) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    return _render(
        request,
        "rule_edit.html",
        {"active": "rules", "rule": None, "yaml": DEFAULT_RULE, "warnings": [], "error": None},
        session=session,
    )


@router.get("/rules/{rule_id}", response_class=HTMLResponse)
async def rule_edit(request: Request, rule_id: str) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    kernel = _kernel(request)
    assert kernel.rules is not None
    rule = await kernel.rules.get(rule_id)
    return _render(
        request,
        "rule_edit.html",
        {"active": "rules", "rule": rule, "yaml": rule["yaml_source"], "warnings": [], "error": None},
        session=session,
    )


@router.post("/rules/new", response_class=HTMLResponse)
async def rule_create(request: Request) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    form = await _form(request, session)
    kernel = _kernel(request)
    assert kernel.rules is not None
    yaml_text = str(form.get("yaml", ""))
    try:
        await kernel.rules.create(yaml_text, actor=str(session.get("sub", "admin")))
        return RedirectResponse(url="/ui/rules", status_code=303)
    except NexusError as exc:
        return _render(
            request,
            "rule_edit.html",
            {"active": "rules", "rule": None, "yaml": yaml_text, "warnings": [], "error": exc.to_dict()},
            session=session,
            status_code=exc.http_status,
        )


@router.post("/rules/{rule_id}", response_class=HTMLResponse)
async def rule_update(request: Request, rule_id: str) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    form = await _form(request, session)
    kernel = _kernel(request)
    assert kernel.rules is not None
    yaml_text = str(form.get("yaml", ""))
    try:
        await kernel.rules.update(rule_id, yaml_text, actor=str(session.get("sub", "admin")))
        return RedirectResponse(url="/ui/rules", status_code=303)
    except NexusError as exc:
        return _render(
            request,
            "rule_edit.html",
            {"active": "rules", "rule": {"id": rule_id}, "yaml": yaml_text, "warnings": [], "error": exc.to_dict()},
            session=session,
            status_code=exc.http_status,
        )


@router.post("/rules/{rule_id}/{action}")
async def rule_action(request: Request, rule_id: str, action: str) -> RedirectResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    await _form(request, session)
    kernel = _kernel(request)
    assert kernel.rules is not None and kernel.scheduler is not None
    if action == "enable":
        await kernel.rules.set_enabled(rule_id, True, actor=str(session.get("sub", "admin")))
    elif action == "disable":
        await kernel.rules.set_enabled(rule_id, False, actor=str(session.get("sub", "admin")))
    elif action == "delete":
        await kernel.rules.delete(rule_id, actor=str(session.get("sub", "admin")))
    elif action == "run":
        await kernel.scheduler.manual_run(rule_id)
    else:
        raise NotFound(f"unknown action: {action}")
    return RedirectResponse(url="/ui/rules", status_code=303)


# --------------------------------------------------------------------- jobs
@router.get("/jobs", response_class=HTMLResponse)
async def jobs_page(request: Request) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    kernel = _kernel(request)
    return _render(
        request,
        "jobs.html",
        {"active": "jobs", "jobs": await kernel.job_store.list(limit=200)},
        session=session,
    )


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
async def job_detail(request: Request, job_id: str) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    kernel = _kernel(request)
    job = await kernel.job_store.get(job_id)
    if job is None:
        raise NotFound(f"job not found: {job_id}")
    job["steps"] = await kernel.job_store.get_steps(job_id)
    logs = await kernel.job_store.list_logs(job_id)
    return _render(
        request,
        "job_detail.html",
        {"active": "jobs", "job": job, "logs": logs},
        session=session,
    )


@router.post("/jobs/{job_id}/{action}")
async def job_action(request: Request, job_id: str, action: str) -> RedirectResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    await _form(request, session)
    kernel = _kernel(request)
    assert kernel.scheduler is not None
    if action == "cancel":
        await kernel.scheduler.cancel_job(job_id)
    elif action == "retry":
        await kernel.scheduler.retry_job(job_id)
    else:
        raise NotFound(f"unknown action: {action}")
    return RedirectResponse(url=f"/ui/jobs/{job_id}", status_code=303)


# -------------------------------------------------------------------- events
@router.get("/events", response_class=HTMLResponse)
async def events_page(request: Request) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    kernel = _kernel(request)
    assert kernel.events is not None
    return _render(
        request,
        "events.html",
        {"active": "events", "events": await kernel.events.list(limit=200)},
        session=session,
    )


# --------------------------------------------------------------------- state
@router.get("/state", response_class=HTMLResponse)
async def state_page(request: Request) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    kernel = _kernel(request)
    return _render(
        request,
        "state.html",
        {"active": "state", "rows": await kernel.module_state.list(limit=500)},
        session=session,
    )


@router.get("/logs", response_class=HTMLResponse)
async def logs_page(request: Request) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    kernel = _kernel(request)
    rows = await kernel.db.fetchall("SELECT * FROM logs ORDER BY id DESC LIMIT 300")
    return _render(
        request,
        "logs.html",
        {"active": "logs", "logs": [dict(row) for row in reversed(rows)]},
        session=session,
    )


# -------------------------------------------------------------------- tokens
@router.get("/tokens", response_class=HTMLResponse)
async def tokens_page(request: Request, new_token: str | None = None) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    kernel = _kernel(request)
    rows = await kernel.token_store.list()
    tokens = []
    for row in rows:
        item = dict(row)
        item.pop("token_hash", None)
        tokens.append(item)
    return _render(
        request,
        "tokens.html",
        {"active": "tokens", "tokens": tokens, "new_token": new_token},
        session=session,
    )


@router.post("/tokens", response_class=HTMLResponse)
async def token_create(request: Request) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    form = await _form(request, session)
    kernel = _kernel(request)
    assert kernel.auth is not None
    name = str(form.get("name", "")).strip() or "token"
    scopes = [part.strip() for part in str(form.get("scopes", "")).split(",") if part.strip()]
    raw, record = await kernel.auth.create_token(name, scopes)
    await kernel.db.audit("admin", kernel.settings.admin_username, "token.create", record["id"])
    return RedirectResponse(url=f"/ui/tokens?new_token={raw}", status_code=303)


@router.post("/tokens/{token_id}/revoke")
async def token_revoke(request: Request, token_id: str) -> RedirectResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    await _form(request, session)
    kernel = _kernel(request)
    await kernel.token_store.revoke(token_id)
    return RedirectResponse(url="/ui/tokens", status_code=303)


# ------------------------------------------------------------------ settings
@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    kernel = _kernel(request)
    return _render(
        request,
        "settings.html",
        {"active": "settings", "settings": kernel.settings, "error": None},
        session=session,
    )


@router.post("/settings/password", response_class=HTMLResponse)
async def settings_password(request: Request) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    form = await _form(request, session)
    kernel = _kernel(request)
    old_password = str(form.get("old_password", ""))
    new_password = str(form.get("new_password", ""))
    confirm_password = str(form.get("confirm_password", ""))
    if new_password != confirm_password:
        return _render(
            request,
            "settings.html",
            {"active": "settings", "settings": kernel.settings, "error": "两次输入的新密码不一致"},
            session=session,
            status_code=400,
        )
    try:
        assert kernel.auth is not None
        await kernel.auth.change_password(old_password, new_password)
    except NexusError as exc:
        return _render(
            request,
            "settings.html",
            {"active": "settings", "settings": kernel.settings, "error": exc.message},
            session=session,
            status_code=400,
        )
    await kernel.db.audit("admin", kernel.settings.admin_username, "auth.password", "admin")
    response = RedirectResponse(url="/ui/login?changed=1", status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")
    return response


@router.post("/settings", response_class=HTMLResponse)
async def settings_update(request: Request) -> HTMLResponse:
    session = await _require_session(request)
    if isinstance(session, RedirectResponse):
        return session
    form = await _form(request, session)
    kernel = _kernel(request)
    timezone = str(form.get("timezone", "")).strip()
    if timezone:
        from zoneinfo import ZoneInfo

        ZoneInfo(timezone)
        kernel.settings.timezone = timezone
    return RedirectResponse(url="/ui/settings", status_code=303)
