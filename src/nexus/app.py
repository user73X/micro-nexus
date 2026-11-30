from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .api import router as api_router
from .config import Settings, load_settings
from .errors import NexusError
from .kernel import Kernel

logger = logging.getLogger("nexus.app")

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    settings.ensure_dirs()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    kernel = Kernel(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await kernel.start()
        try:
            yield
        finally:
            await kernel.stop()

    app = FastAPI(title="micro-nexus", version="0.1.0", lifespan=lifespan)
    app.state.kernel = kernel
    app.state.templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(api_router)

    from .ui import router as ui_router

    app.include_router(ui_router)

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        ok = kernel.ready and kernel.db.conn is not None
        return JSONResponse(status_code=200 if ok else 503, content={"ready": ok})

    @app.get("/metrics")
    async def metrics() -> HTMLResponse:
        if not settings.metrics_enabled:
            return HTMLResponse(status_code=404, content="metrics disabled\n")
        modules = await kernel.db.fetchall("SELECT status, COUNT(*) AS n FROM modules GROUP BY status")
        jobs = await kernel.db.fetchall("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")
        calls = await kernel.scalar("SELECT COUNT(*) FROM capability_calls") if kernel.db.conn else 0
        events = await kernel.scalar("SELECT COUNT(*) FROM events") if kernel.db.conn else 0
        lines = ["# HELP nexus_up Hub process is up", "# TYPE nexus_up gauge", "nexus_up 1"]
        for row in modules:
            lines.append(f'nexus_modules{{status="{row["status"]}"}} {row["n"]}')
        for row in jobs:
            lines.append(f'nexus_jobs{{status="{row["status"]}"}} {row["n"]}')
        lines.append(f"nexus_capability_calls_total {calls}")
        lines.append(f"nexus_events_total {events}")
        from fastapi.responses import PlainTextResponse

        return PlainTextResponse("\n".join(lines) + "\n")

    @app.get("/")
    async def root() -> RedirectResponse:
        return RedirectResponse(url="/ui")

    @app.exception_handler(NexusError)
    async def nexus_error_handler(request: Request, exc: NexusError) -> JSONResponse | HTMLResponse:
        if request.url.path.startswith("/api/"):
            return JSONResponse(status_code=exc.http_status, content={"error": exc.to_dict()})
        template = app.state.templates.get_template("error.html")
        html = template.render(request=request, error=exc.to_dict(), status_code=exc.http_status)
        return HTMLResponse(content=html, status_code=exc.http_status)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "invalid_request",
                    "message": "request validation failed",
                    "retryable": False,
                    "details": {"errors": exc.errors()},
                }
            },
        )

    @app.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("unhandled application error")
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": "internal_error",
                    "message": "internal server error",
                    "retryable": False,
                    "details": {},
                }
            },
        )

    return app
