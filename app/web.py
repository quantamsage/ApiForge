"""Template rendering, flash messages and CSRF protection for HTML forms."""

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.core.security import csrf_tokens_match, new_csrf_token
from app.services.explorer import schema_label

TEMPLATES_DIR = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=TEMPLATES_DIR)

_FLASH_KEY = "_flash"
_CSRF_KEY = "_csrf"


def _format_datetime(value: datetime | None) -> str:
    # SQLite returns naive datetimes; they are stored in UTC.
    return value.strftime("%d %b %Y, %H:%M UTC") if value else "—"


def _format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    return f"{seconds * 1000:.0f} ms" if seconds < 1 else f"{seconds:.2f} s"


def _pretty_json(value: Any) -> str:
    # Returned as plain text: Jinja autoescaping keeps document content inert.
    return json.dumps(value, indent=2, ensure_ascii=False, sort_keys=False)


templates.env.filters["datetime"] = _format_datetime
templates.env.filters["duration"] = _format_duration
templates.env.filters["pretty_json"] = _pretty_json
templates.env.filters["schema_label"] = schema_label


def flash(request: Request, message: str, category: str = "info") -> None:
    messages = request.session.get(_FLASH_KEY, [])
    messages.append({"message": message, "category": category})
    request.session[_FLASH_KEY] = messages


def csrf_token(request: Request) -> str:
    token = request.session.get(_CSRF_KEY)
    if not token:
        token = new_csrf_token()
        request.session[_CSRF_KEY] = token
    return token


async def verify_csrf(request: Request) -> None:
    """Dependency for state-changing POST routes: the form must echo the session's CSRF token."""
    form = await request.form()
    provided = form.get("csrf_token")
    if not csrf_tokens_match(request.session.get(_CSRF_KEY), provided if isinstance(provided, str) else None):
        raise HTTPException(status_code=403, detail="Invalid or missing CSRF token. Reload the page and try again.")


def render(
    request: Request,
    template: str,
    context: dict[str, Any] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    ctx: dict[str, Any] = {
        "flashes": request.session.pop(_FLASH_KEY, []),
        "csrf_token": csrf_token(request),
    }
    ctx.update(context or {})
    return templates.TemplateResponse(request, template, ctx, status_code=status_code)


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)
