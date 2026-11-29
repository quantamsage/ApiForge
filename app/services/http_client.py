"""HTTP client for the execution engine with SSRF protections built in.

For every hop (the first request and each redirect) the client:

1. validates the URL with :class:`NetworkPolicy` (allowlist + IP rules) and gets
   back the single IP address it approved;
2. connects to *that IP* - the URL's host is replaced by the address, the
   original name is sent in the ``Host`` header and used for TLS SNI and
   certificate verification - so a second DNS lookup can never send the request
   somewhere else (DNS rebinding);
3. streams the response with a byte cap and an overall deadline.

Redirects are never followed by HTTPX itself. They are followed here, up to a
hop limit, re-validating each location. Credentials are only re-sent to the
same origin (scheme, host and port) as the original request.

Proxies from the environment are ignored (``trust_env=False``), and connections
are not kept alive, so a pooled connection is never reused for another host.
"""

import logging
import time
from dataclasses import dataclass, field
from urllib.parse import urljoin

import httpx

from app.services.network_guard import NetworkPolicy, ResolvedTarget, TargetBlockedError
from app.services.request_builder import PreparedRequest
from app.services.response_validator import CapturedResponse

REDIRECT_STATUSES = {301, 302, 303, 307, 308}

# HTTPX logs every request line (including the query string, which may carry an
# API key) at INFO, and httpcore logs connection details at DEBUG. Neither may
# reach application logs.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)


class ResponseTooLargeError(Exception):
    pass


class TooManyRedirectsError(Exception):
    pass


class DeadlineExceededError(Exception):
    pass


@dataclass
class Hop:
    method: str
    url: str
    ip: str
    status_code: int | None = None
    location: str | None = None


@dataclass
class SendResult:
    response: CapturedResponse
    hops: list[Hop] = field(default_factory=list)
    elapsed: float = 0.0


@dataclass(frozen=True)
class ClientLimits:
    timeout_seconds: float
    max_response_bytes: int
    max_redirects: int = 5

    @property
    def deadline_seconds(self) -> float:
        # Per-operation timeouts bound each read; this bounds the whole exchange
        # (e.g. a server trickling bytes just under the read timeout).
        return self.timeout_seconds * 3


def _origin(target: ResolvedTarget) -> tuple[str, str, int]:
    return target.scheme, target.host, target.port


class SafeHttpClient:
    def __init__(
        self, policy: NetworkPolicy, limits: ClientLimits, transport: httpx.BaseTransport | None = None
    ) -> None:
        self.policy = policy
        self.limits = limits
        self._client = httpx.Client(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            verify=True,
            timeout=httpx.Timeout(limits.timeout_seconds),
            limits=httpx.Limits(max_keepalive_connections=0),
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "SafeHttpClient":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def send(self, prepared: PreparedRequest, follow_redirects: bool = True) -> SendResult:
        started = time.monotonic()
        deadline = started + self.limits.deadline_seconds
        method, url, headers, body = prepared.method, prepared.url, list(prepared.headers), prepared.body
        hops: list[Hop] = []
        first_origin: tuple[str, str, int] | None = None

        while True:
            target = self.policy.check_url(url)
            if first_origin is None:
                first_origin = _origin(target)
            elif _origin(target) != first_origin:
                # Never forward credentials to a different origin.
                headers = [(n, v) for n, v in headers if n.lower() not in prepared.secret_header_names]

            hop = Hop(method=method, url=url, ip=target.ip)
            hops.append(hop)
            response = self._send_pinned(method, url, headers, body, target, deadline)
            hop.status_code = response.status_code

            location = response.header("location")
            if not (follow_redirects and response.status_code in REDIRECT_STATUSES and location):
                return SendResult(response=response, hops=hops, elapsed=time.monotonic() - started)

            hop.location = location
            if len(hops) > self.limits.max_redirects:
                raise TooManyRedirectsError(f"More than {self.limits.max_redirects} redirects.")
            url = urljoin(url, location)
            if response.status_code == 303 or (response.status_code in (301, 302) and method == "POST"):
                method, body = ("GET" if method != "HEAD" else "HEAD"), None
                headers = [(n, v) for n, v in headers if n.lower() not in ("content-type", "content-length")]

    def _send_pinned(
        self,
        method: str,
        url: str,
        headers: list[tuple[str, str]],
        body: bytes | None,
        target: ResolvedTarget,
        deadline: float,
    ) -> CapturedResponse:
        pinned = httpx.URL(url).copy_with(host=target.ip)
        host_header = target.host if target.default_port else f"{target.host}:{target.port}"
        if ":" in target.host and not target.default_port:  # IPv6 literal
            host_header = f"[{target.host}]:{target.port}"
        elif ":" in target.host:
            host_header = f"[{target.host}]"
        request_headers = [(n, v) for n, v in headers if n.lower() != "host"] + [("Host", host_header)]

        extensions: dict[str, object] = {}
        if target.scheme == "https" and target.host != target.ip:
            extensions["sni_hostname"] = target.host  # SNI + certificate check use the real name

        request = self._client.build_request(method, pinned, headers=request_headers, content=body, extensions=extensions)
        response = self._client.send(request, stream=True)
        try:
            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > self.limits.max_response_bytes:
                raise ResponseTooLargeError(self._too_large_message())
            chunks: list[bytes] = []
            size = 0
            if method != "HEAD":
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > self.limits.max_response_bytes:
                        raise ResponseTooLargeError(self._too_large_message())
                    if time.monotonic() > deadline:
                        raise DeadlineExceededError(
                            f"The response took longer than {self.limits.deadline_seconds:g} seconds."
                        )
                    chunks.append(chunk)
            return CapturedResponse(
                status_code=response.status_code,
                headers=list(response.headers.multi_items()),
                body=b"".join(chunks),
            )
        finally:
            response.close()

    def _too_large_message(self) -> str:
        return f"The response is larger than the {self.limits.max_response_bytes:,}-byte limit."


__all__ = [
    "ClientLimits",
    "DeadlineExceededError",
    "Hop",
    "ResponseTooLargeError",
    "SafeHttpClient",
    "SendResult",
    "TargetBlockedError",
    "TooManyRedirectsError",
]
