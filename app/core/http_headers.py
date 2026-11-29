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
