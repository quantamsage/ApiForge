"""FastAPI application factory.

Run with:  uvicorn app.main:create_app --factory --reload
(apply migrations first:  alembic upgrade head)
"""

import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from app.core.config import Settings, get_settings
from app.core.database import create_db_engine, create_session_factory
from app.core.http_headers import RequestSizeLimitMiddleware, SecurityHeadersMiddleware, security_header_items
from app.routers import dashboard, projects, specifications, test_cases, test_runs
from app.services.ai_service import build_provider
from app.services.test_generator import mark_interrupted_jobs
from app.services.test_runner import mark_interrupted_runs
from app.web import render, templates

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"

_ERROR_MESSAGES = {
    400: "The request contained invalid parameters.",
    403: "This request was rejected.",
    404: "The page you were looking for could not be found.",
    405: "This action is not allowed here.",
    503: "This feature is not available right now.",
}


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    engine = create_db_engine(settings.database_url)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Generation jobs run in-process; any left running by a previous process are dead.
        with app.state.session_factory() as db:
            interrupted = mark_interrupted_jobs(db)
            interrupted_runs = mark_interrupted_runs(db)
        if interrupted:
            logger.warning("Marked %d interrupted test generation job(s) as failed.", interrupted)
        if interrupted_runs:
            logger.warning("Marked %d interrupted test run(s) as failed.", interrupted_runs)
        yield
        engine.dispose()

    app = FastAPI(title=settings.app_name, lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = create_session_factory(engine)
    # None when no API key is configured; the generation page then explains how to enable it.
    app.state.ai_provider = build_provider(settings)
    # Execution engine overrides (None = real DNS and network). Tests inject fakes here.
    app.state.dns_resolver = None
    app.state.http_transport = None

    session_secret = settings.secret_key.get_secret_value()
    if not session_secret:
        logger.warning("SECRET_KEY is not set; using a random key (sessions reset on restart).")
        session_secret = secrets.token_urlsafe(32)
    app.add_middleware(
        SessionMiddleware,
        secret_key=session_secret,
        session_cookie="apiforge_session",
        same_site="lax",
        https_only=settings.session_https_only,
    )
    # Uploads may use the whole MAX_UPLOAD_SIZE_MB; the margin covers multipart framing,
    # so files just over the limit still get the friendly message from the upload page.
    app.add_middleware(RequestSizeLimitMiddleware, max_bytes=settings.max_upload_size_bytes + 256 * 1024)
    # Added last, so it wraps everything else and sees every response.
    app.add_middleware(SecurityHeadersMiddleware)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    app.include_router(dashboard.router)
    app.include_router(projects.router)
    app.include_router(specifications.router)
    app.include_router(test_cases.router)
    app.include_router(test_runs.router)

    _register_error_handlers(app)
    return app


def _register_error_handlers(app: FastAPI) -> None:
    def error_page(request: Request, status_code: int, detail: object = None) -> HTMLResponse:
        message = str(detail) if status_code == 403 and detail else _ERROR_MESSAGES.get(status_code, "Something went wrong.")
        return render(request, "error.html", {"status_code": status_code, "message": message}, status_code=status_code)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, _exc: RequestValidationError) -> HTMLResponse:
        return error_page(request, 400)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> HTMLResponse:
        return error_page(request, exc.status_code, exc.detail)

    @app.exception_handler(Exception)
    async def server_error(request: Request, exc: Exception) -> HTMLResponse:
        # Runs outside the session middleware, so the page is rendered without
        # session data. Details go to the server log only, never to the browser.
        logger.error("Unhandled error on %s %s", request.method, request.url.path, exc_info=exc)
        response = templates.TemplateResponse(
            request,
            "error.html",
            {"status_code": 500, "message": "Something went wrong on our side. The error was logged; please try again.",
             "flashes": [], "csrf_token": ""},
            status_code=500,
        )
        # Responses from this handler bypass the middleware stack, so add the headers here.
        for name, value in security_header_items("text/html"):
            response.headers[name.decode()] = value.decode()
        return response
