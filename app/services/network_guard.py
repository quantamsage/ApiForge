"""Decide whether the execution engine may connect to a URL (SSRF protection).

Every request the engine sends - including each redirect hop - goes through
:meth:`NetworkPolicy.check_url`, which:

1. accepts only ``http``/``https`` URLs without embedded credentials;
2. requires the host to match the ``ALLOWED_TARGET_HOSTS`` allowlist (exact
   names, ``*.example.com`` wildcards, optional ``:port`` / ``:*`` suffix);
3. resolves the host *once* and checks every resolved address against the IP
   rules below;
4. returns a :class:`ResolvedTarget` holding the validated IP address.

The caller must then connect to exactly that IP (see ``http_client``), so a DNS
answer that changes between the check and the connection (DNS rebinding) cannot
redirect the request to a forbidden address.

IP rules: cloud metadata addresses, unspecified, multicast, reserved and
link-local addresses are always blocked. Loopback, private (RFC 1918 / ULA),
carrier-grade NAT and other non-global addresses are blocked unless
``ALLOW_PRIVATE_NETWORK_TARGETS`` is enabled (for testing your own local API).
"""

import ipaddress
import re
import socket
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

DEFAULT_PORTS = {"http": 80, "https": 443}

# Cloud instance metadata endpoints. Blocked even when private targets are allowed.
METADATA_ADDRESSES = frozenset(
    ipaddress.ip_address(a)
    for a in (
        "169.254.169.254",  # AWS, GCP, Azure, OpenStack, DigitalOcean...
        "169.254.170.2",  # AWS ECS task metadata
        "169.254.169.123",  # AWS time sync
        "100.100.100.200",  # Alibaba Cloud
        "192.0.0.192",  # Oracle Cloud (legacy)
        "fd00:ec2::254",  # AWS IPv6 metadata
        "fd00:ec2::23",
    )
)
_CGNAT = ipaddress.ip_network("100.64.0.0/10")
# "This network" (0.0.0.0/8): some systems route 0.x.x.x to the local host.
_THIS_NETWORK = ipaddress.ip_network("0.0.0.0/8")
# NAT64 prefixes embed an IPv4 address in the last 32 bits (RFC 6052 and RFC 8215).
_NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))
# Deprecated IPv6 site-local range; Python does not count it as private.
_SITE_LOCAL = ipaddress.ip_network("fec0::/10")
# Shorthand, octal, hex or integer IPv4 forms (127.1, 0177.0.0.1, 0x7f.1, 2130706433).
# Resolvers interpret these inconsistently, so they are rejected instead of guessed at.
_NUMERIC_HOST_RE = re.compile(r"^(?:0x[0-9a-f]*|[0-9]+)(?:\.(?:0x[0-9a-f]*|[0-9]+)){0,3}$")

Resolver = Callable[[str, int], list[str]]


class TargetBlockedError(Exception):
    """The URL may not be contacted. The message is safe to show and store."""


@dataclass(frozen=True)
class AllowRule:
    host: str  # exact host, or "*.suffix"
    port: int | None  # None = default port of the scheme; -1 = any port

    @classmethod
    def parse(cls, entry: str) -> "AllowRule":
        entry = entry.strip().lower().rstrip(".")
        port: int | None = None
        if entry.startswith("["):  # [IPv6]:port
            host, _, rest = entry[1:].partition("]")
            if rest.startswith(":"):
                port = -1 if rest[1:] == "*" else int(rest[1:])
        elif entry.count(":") == 1:
            host, raw_port = entry.split(":")
            port = -1 if raw_port == "*" else int(raw_port)
        else:
            host = entry
        if port is not None and port != -1 and not 1 <= port <= 65535:
            raise ValueError(f"Invalid port in allowed host {entry!r}.")
        if not host or host in ("*", "*.") or "/" in host or " " in host:
            raise ValueError(f"Invalid allowed host {entry!r}.")
        return cls(host=normalize_host(host), port=port)

    def matches(self, host: str, port: int, scheme: str) -> bool:
        if self.host.startswith("*."):
            suffix = self.host[1:]  # ".example.com"
            host_ok = host.endswith(suffix) and len(host) > len(suffix)
        else:
            host_ok = host == self.host
        if not host_ok:
            return False
        if self.port == -1:
            return True
        if self.port is None:
            return port == DEFAULT_PORTS[scheme]
        return port == self.port


@dataclass(frozen=True)
class ResolvedTarget:
    scheme: str
    host: str  # normalized host name (or IP literal) as written in the URL
    port: int
    ip: str  # the validated address the connection must use

    @property
    def default_port(self) -> bool:
        return self.port == DEFAULT_PORTS[self.scheme]


def normalize_host(host: str) -> str:
    host = host.strip().lower().rstrip(".")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    if _NUMERIC_HOST_RE.fullmatch(host):
        raise ValueError(f"{host!r} is not a standard IP address; write IPv4 addresses as four decimal numbers.")
    if host.startswith("*."):
        return "*." + _idna(host[2:])
    return _idna(host)


def _idna(host: str) -> str:
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError(f"Invalid host name {host!r}.") from exc


def system_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in infos))


def blocked_reason(address: str, allow_private: bool) -> str | None:
    """Why ``address`` may not be contacted, or None if it is allowed."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])  # drop IPv6 zone id
    except ValueError:
        return f"{address!r} is not a valid IP address."

    # Look through IPv6 forms that embed an IPv4 address.
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif any(ip in net for net in _NAT64):
            ip = ipaddress.IPv4Address(ip.packed[-4:])
        elif ip.sixtofour is not None:
            ip = ip.sixtofour
        elif ip.teredo is not None:
            ip = ip.teredo[1]

    if ip in METADATA_ADDRESSES:
        return "cloud metadata addresses are never allowed"
    if ip.is_unspecified or (isinstance(ip, ipaddress.IPv4Address) and ip in _THIS_NETWORK):
        return "the unspecified address is not allowed"
    if ip.is_multicast:
        return "multicast addresses are not allowed"
    if ip.is_link_local:
        return "link-local addresses are not allowed"
    # Checked before is_reserved: Python counts ::1 as part of the reserved ::/8 block.
    if ip.is_loopback:
        if allow_private:
            return None
        return "loopback addresses are blocked (set ALLOW_PRIVATE_NETWORK_TARGETS=true to test a local API)"
    if ip.is_reserved:
        return "reserved addresses are not allowed"
    if allow_private:
        return None
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT:
        return "carrier-grade NAT addresses are blocked"
    if ip.is_private or not ip.is_global or (isinstance(ip, ipaddress.IPv6Address) and ip in _SITE_LOCAL):
        return "private and non-public addresses are blocked (set ALLOW_PRIVATE_NETWORK_TARGETS=true to allow them)"
    return None


class NetworkPolicy:
    def __init__(
        self,
        allowed_hosts: list[str],
        allow_private: bool = False,
        resolver: Resolver | None = None,
    ) -> None:
        self.rules = [AllowRule.parse(h) for h in allowed_hosts if h.strip()]
        self.allow_private = allow_private
        self.resolver = resolver or system_resolver

    @property
    def configured(self) -> bool:
        return bool(self.rules)

    def host_allowed(self, scheme: str, host: str, port: int) -> bool:
        return any(rule.matches(host, port, scheme) for rule in self.rules)

    def check_url(self, url: str) -> ResolvedTarget:
        """Validate ``url`` and resolve it to one permitted IP address."""
        if not self.rules:
            raise TargetBlockedError(
                "No test targets are allowed. Set ALLOWED_TARGET_HOSTS to the API hosts you are authorized to test."
            )
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError as exc:
            raise TargetBlockedError("The target URL is not valid.") from exc
        scheme = parts.scheme.lower()
        if scheme not in DEFAULT_PORTS:
            raise TargetBlockedError(f"Only http and https targets are allowed (got {scheme or 'none'!r}).")
        if parts.username is not None or parts.password is not None:
            raise TargetBlockedError("Target URLs must not contain credentials.")
        if not parts.hostname:
            raise TargetBlockedError("The target URL has no host.")
        try:
            host = normalize_host(parts.hostname)
        except ValueError as exc:
            raise TargetBlockedError(str(exc)) from exc
        port = port or DEFAULT_PORTS[scheme]

        if not self.host_allowed(scheme, host, port):
            shown = host if port == DEFAULT_PORTS[scheme] else f"{host}:{port}"
            raise TargetBlockedError(f"{shown} is not in ALLOWED_TARGET_HOSTS.")

        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        if literal is not None:
            addresses = [str(literal)]
        else:
            try:
                addresses = self.resolver(host, port)
            except (OSError, UnicodeError) as exc:
                raise TargetBlockedError(f"Could not resolve {host}.") from exc
            if not addresses:
                raise TargetBlockedError(f"Could not resolve {host}.")

        # Every answer must be acceptable: a mix of public and private records is
        # treated as hostile rather than picking the "good" one.
        for address in addresses:
            reason = blocked_reason(address, self.allow_private)
            if reason:
                raise TargetBlockedError(f"{host} resolves to a blocked address: {reason}.")
        return ResolvedTarget(scheme=scheme, host=host, port=port, ip=addresses[0].split("%", 1)[0])
