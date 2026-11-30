"""Security headers added to every response.

The Content-Security-Policy allows only the application's own scripts and
stylesheets: no inline scripts, inline event handlers or inline styles, no
framing and no form posts to other origins. Templates must therefore keep all
JavaScript in ``app/static/js`` and all styling in ``app/static/css``.
"""

from starlette.types import ASGIApp, Message, Receive, Scope, Send

CONTENT_SECURITY_POLICY = "; ".join(
    [
        "default-src 'none'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self' data:",
        "connect-src 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
        "base-uri 'none'",
    ]
)

SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
}


def security_header_items(content_type: str = "") -> list[tuple[bytes, bytes]]:
    items = [(name.lower().encode(), value.encode()) for name, value in SECURITY_HEADERS.items()]
    if content_type.startswith("text/html"):
        # Pages can show test results and settings; keep them out of shared caches and history.
        items.append((b"cache-control", b"no-store"))
    return items


class SecurityHeadersMiddleware:
    """Pure ASGI middleware (no buffering, so background tasks and streaming are unaffected)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {name.lower() for name, _ in headers}
                content_type = next((v.decode("latin-1") for n, v in headers if n.lower() == b"content-type"), "")
                headers.extend(item for item in security_header_items(content_type) if item[0] not in present)
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


_TOO_LARGE_PAGE = (
    b"<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>Request too large</title>"
    b"<link rel=\"stylesheet\" href=\"/static/css/style.css\"></head><body><main class=\"container\">"
    b"<div class=\"card empty-state\"><h1>413</h1><p class=\"muted\">The request is larger than this "
    b"application accepts. Specifications are limited by MAX_UPLOAD_SIZE_MB.</p>"
    b"<a class=\"btn btn-primary\" href=\"/\">Back to dashboard</a></div></main></body></html>"
)


class RequestSizeLimitMiddleware:
    """Refuse request bodies larger than ``max_bytes`` before anything parses them.

    Form and multipart parsing would otherwise spool an arbitrarily large body to
    memory or disk before the upload handler can apply its own size check. Bodies
    without a Content-Length (chunked uploads) are refused, since browsers always
    send one for forms.
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        length = headers.get(b"content-length")
        if length is None and headers.get(b"transfer-encoding"):
            await self._refuse(send, 411)
            return
        if length is not None and (not length.isdigit() or int(length) > self.max_bytes):
            await self._refuse(send, 413)
            return
        await self.app(scope, receive, send)

    async def _refuse(self, send: Send, status: int) -> None:
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"text/html; charset=utf-8"), (b"connection", b"close"),
                        (b"content-length", str(len(_TOO_LARGE_PAGE)).encode())],
        })
        await send({"type": "http.response.body", "body": _TOO_LARGE_PAGE})
