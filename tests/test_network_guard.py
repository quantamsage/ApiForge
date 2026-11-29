import pytest

from app.services.network_guard import AllowRule, NetworkPolicy, TargetBlockedError, blocked_reason

PUBLIC = "93.184.216.34"


def resolver_for(mapping: dict[str, list[str]]):
    def resolve(host: str, port: int) -> list[str]:
        if host not in mapping:
            raise OSError("no such host")
        return mapping[host]

    return resolve


def policy(hosts: list[str], mapping: dict[str, list[str]] | None = None, allow_private: bool = False) -> NetworkPolicy:
    return NetworkPolicy(hosts, allow_private=allow_private, resolver=resolver_for(mapping or {}))


# ------------------------------------------------------------------ IP rules


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.5",
        "172.16.3.4",
        "192.168.1.1",
        "100.64.0.1",  # CGNAT
        "::1",
        "fc00::1",
        "fd12:3456::1",
        "198.18.0.1",  # benchmarking, not global
        "203.0.113.7",  # documentation range
        "::ffff:127.0.0.1",  # IPv4-mapped loopback
        "::ffff:10.0.0.1",
        "64:ff9b::a00:1",  # NAT64 embedding 10.0.0.1
    ],
)
def test_private_addresses_blocked_by_default(address: str) -> None:
    assert blocked_reason(address, allow_private=False) is not None


@pytest.mark.parametrize(
    "address",
    [
        "169.254.169.254",
        "::ffff:169.254.169.254",
        "fd00:ec2::254",
        "169.254.170.2",
        "100.100.100.200",
        "169.254.10.10",  # other link-local
        "fe80::1",
        "0.0.0.0",
        "::",
        "224.0.0.1",
        "ff02::1",
        "240.0.0.1",  # reserved
    ],
)
def test_always_blocked_even_with_private_allowed(address: str) -> None:
    assert blocked_reason(address, allow_private=True) is not None


@pytest.mark.parametrize("address", ["127.0.0.1", "10.1.2.3", "192.168.0.10", "::1", "100.64.1.1"])
def test_private_allowed_when_enabled(address: str) -> None:
    assert blocked_reason(address, allow_private=True) is None


@pytest.mark.parametrize("address", [PUBLIC, "8.8.8.8", "2606:4700:4700::1111"])
def test_public_addresses_allowed(address: str) -> None:
    assert blocked_reason(address, allow_private=False) is None


def test_metadata_ip_in_6to4_is_blocked() -> None:
    # 2002:a9fe:a9fe:: embeds 169.254.169.254
    assert blocked_reason("2002:a9fe:a9fe::1", allow_private=True) is not None


# ------------------------------------------------------------------ allowlist


def test_empty_allowlist_blocks_everything() -> None:
    with pytest.raises(TargetBlockedError, match="ALLOWED_TARGET_HOSTS"):
        policy([], {"api.example.com": [PUBLIC]}).check_url("https://api.example.com/")


@pytest.mark.parametrize(
    ("rule", "url", "allowed"),
    [
        ("api.example.com", "https://api.example.com/v1", True),
        ("api.example.com", "https://API.Example.COM./v1", True),
        ("api.example.com", "https://evil.com/?x=api.example.com", False),
        ("api.example.com", "https://api.example.com.evil.com/", False),
        ("api.example.com", "https://api.example.com:8443/", False),  # non-default port needs an explicit rule
        ("api.example.com:8443", "https://api.example.com:8443/", True),
        ("api.example.com:*", "http://api.example.com:9000/", True),
        ("*.example.com", "https://a.example.com/", True),
        ("*.example.com", "https://x.y.example.com/", True),
        ("*.example.com", "https://example.com/", False),
        ("*.example.com", "https://badexample.com/", False),
    ],
)
def test_allowlist_matching(rule: str, url: str, allowed: bool) -> None:
    hosts = {"api.example.com": [PUBLIC], "evil.com": [PUBLIC], "api.example.com.evil.com": [PUBLIC],
             "a.example.com": [PUBLIC], "x.y.example.com": [PUBLIC], "example.com": [PUBLIC], "badexample.com": [PUBLIC]}
    p = policy([rule], hosts)
    if allowed:
        assert p.check_url(url).ip == PUBLIC
    else:
        with pytest.raises(TargetBlockedError):
            p.check_url(url)


@pytest.mark.parametrize(
    "url",
    ["ftp://api.example.com/", "file:///etc/passwd", "gopher://api.example.com/", "https://user:pw@api.example.com/", "https:///nohost", "http://api.example.com:99999/"],
)
def test_rejects_bad_urls(url: str) -> None:
    with pytest.raises(TargetBlockedError):
        policy(["api.example.com", "api.example.com:*"], {"api.example.com": [PUBLIC]}).check_url(url)


def test_allowed_host_resolving_to_private_address_is_blocked() -> None:
    p = policy(["internal.example.com"], {"internal.example.com": ["10.0.0.7"]})
    with pytest.raises(TargetBlockedError, match="blocked address"):
        p.check_url("https://internal.example.com/")


def test_any_bad_record_blocks_the_host() -> None:
    p = policy(["mixed.example.com"], {"mixed.example.com": [PUBLIC, "127.0.0.1"]})
    with pytest.raises(TargetBlockedError):
        p.check_url("https://mixed.example.com/")


def test_metadata_blocked_even_if_allowlisted_and_private_allowed() -> None:
    p = policy(["169.254.169.254", "metadata.example.com"], {"metadata.example.com": ["169.254.169.254"]}, allow_private=True)
    for url in ("http://169.254.169.254/latest/meta-data/", "http://metadata.example.com/"):
        with pytest.raises(TargetBlockedError, match="metadata"):
            p.check_url(url)


def test_ip_literal_rules() -> None:
    p = policy(["127.0.0.1:*", "[::1]:8080"], allow_private=True)
    assert p.check_url("http://127.0.0.1:5000/x").ip == "127.0.0.1"
    assert p.check_url("http://[::1]:8080/").ip == "::1"
    with pytest.raises(TargetBlockedError):
        policy(["127.0.0.1:*"]).check_url("http://127.0.0.1:5000/")  # private not allowed


def test_unresolvable_host() -> None:
    with pytest.raises(TargetBlockedError, match="Could not resolve"):
        policy(["ghost.example.com"], {}).check_url("https://ghost.example.com/")


def test_resolver_called_once_per_check() -> None:
    calls: list[str] = []

    def resolve(host: str, port: int) -> list[str]:
        calls.append(host)
        return [PUBLIC]

    NetworkPolicy(["api.example.com"], resolver=resolve).check_url("https://api.example.com/a")
    assert calls == ["api.example.com"]


def test_allow_rule_parsing() -> None:
    assert AllowRule.parse(" API.Example.com ") == AllowRule("api.example.com", None)
    assert AllowRule.parse("api.example.com:8080") == AllowRule("api.example.com", 8080)
    assert AllowRule.parse("*.example.com:*") == AllowRule("*.example.com", -1)
    assert AllowRule.parse("[::1]:9000") == AllowRule("::1", 9000)
    with pytest.raises(ValueError):
        AllowRule.parse("api.example.com:70000")


# ------------------------------------------------------------------ Phase 6 hardening


@pytest.mark.parametrize(
    "address",
    [
        "0.1.2.3",  # "this network": some stacks route it to the local host
        "0.0.0.0",
        "64:ff9b:1::a9fe:a9fe",  # local-use NAT64 (RFC 8215) embedding the metadata address
        "::ffff:169.254.169.254",
        "::a9fe:a9fe",  # IPv4-compatible form (deprecated ::/96)
    ],
)
def test_more_always_blocked_forms(address: str) -> None:
    assert blocked_reason(address, allow_private=False) is not None
    assert blocked_reason(address, allow_private=True) is not None


@pytest.mark.parametrize("address", ["fec0::1", "64:ff9b:1::a00:1", "64:ff9b:1::7f00:1"])
def test_site_local_and_local_nat64_are_private(address: str) -> None:
    assert blocked_reason(address, allow_private=False) is not None


@pytest.mark.parametrize(
    "host", ["2130706433", "0x7f000001", "0x7f.1", "0177.0.0.1", "127.1", "127.0.1", "017700000001"]
)
def test_non_standard_ipv4_notation_is_rejected(host: str) -> None:
    # Even with a wildcard rule and a resolver that would map the name to a public IP.
    p = policy(["*.example.com"], {host: [PUBLIC]})
    with pytest.raises(TargetBlockedError, match="not a standard IP address"):
        p.check_url(f"http://{host}/")
    with pytest.raises(ValueError):
        AllowRule.parse(host)


def test_ipv6_literal_forms_are_normalised_before_matching() -> None:
    p = policy(["[::1]:8000"], allow_private=True)
    assert p.check_url("http://[0:0:0:0:0:0:0:1]:8000/").ip == "::1"
    with pytest.raises(TargetBlockedError):
        p.check_url("http://[::ffff:127.0.0.1]:8000/")  # mapped form is a different host string
    with pytest.raises(TargetBlockedError, match="link-local"):
        policy(["[fe80::1]:*"], allow_private=True).check_url("http://[fe80::1]:80/")
    with pytest.raises(TargetBlockedError):  # zone ids never match an allowlist entry
        policy(["[fe80::1]:*"], allow_private=True).check_url("http://[fe80::1%25eth0]:80/")


@pytest.mark.parametrize("url", ["http://api.example.com:8080/", "http://api.example.com:443/", "https://api.example.com:80/"])
def test_non_default_ports_need_an_explicit_rule(url: str) -> None:
    with pytest.raises(TargetBlockedError, match="not in ALLOWED_TARGET_HOSTS"):
        policy(["api.example.com"], {"api.example.com": [PUBLIC]}).check_url(url)
