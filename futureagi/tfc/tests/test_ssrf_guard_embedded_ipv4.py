"""IPv6 forms that reach an IPv4 address are classified as that address."""

import pytest

from tfc.utils.ssrf_guard import IPClass, classify_ip


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        # NAT64 well-known prefix: the last 32 bits are the IPv4 address.
        ("64:ff9b::7f00:1", IPClass.NEVER),  # 127.0.0.1
        ("64:ff9b::a9fe:a9fe", IPClass.NEVER),  # 169.254.169.254
        ("64:ff9b::a00:5", IPClass.PRIVATE),  # 10.0.0.5
        ("64:ff9b::808:808", IPClass.PUBLIC),  # 8.8.8.8
        # NAT64 local-use prefix: the embedded address cannot be told.
        ("64:ff9b:1::a00:5", IPClass.NEVER),
        ("64:ff9b:1::a9fe:a9fe", IPClass.NEVER),
        # Deprecated IPv4-compatible form, whatever it embeds.
        ("::7f00:1", IPClass.NEVER),  # ::127.0.0.1
        ("::a9fe:a9fe", IPClass.NEVER),  # ::169.254.169.254
        ("::a00:5", IPClass.NEVER),  # ::10.0.0.5
        ("::808:808", IPClass.NEVER),  # ::8.8.8.8
        # IPv4-translated form (RFC 2765), whatever it embeds.
        ("::ffff:0:7f00:1", IPClass.NEVER),  # 127.0.0.1
        ("::ffff:0:808:808", IPClass.NEVER),  # 8.8.8.8
        # Elsewhere in ::/8.
        ("::1:0:0:1", IPClass.NEVER),
        # 6to4: bits 16-48 are the IPv4 address.
        ("2002:7f00:1::", IPClass.NEVER),  # 127.0.0.1
        ("2002:a9fe:a9fe::1", IPClass.NEVER),  # 169.254.169.254
        ("2002:c0a8:101::", IPClass.PRIVATE),  # 192.168.1.1
        ("2002:808:808::", IPClass.PUBLIC),  # 8.8.8.8
        # Teredo tunnels to an obfuscated IPv4 address.
        ("2001:0:4136:e378:8000:63bf:3fff:fdd2", IPClass.NEVER),
        # IPv4-mapped: the last 32 bits are the IPv4 address.
        ("::ffff:127.0.0.1", IPClass.NEVER),
        ("::ffff:169.254.169.254", IPClass.NEVER),
        ("::ffff:10.0.0.5", IPClass.PRIVATE),
        ("::ffff:8.8.8.8", IPClass.PUBLIC),
        # Ordinary addresses.
        ("2606:4700:4700::1111", IPClass.PUBLIC),
    ],
)
def test_embedded_ipv4_is_classified_as_the_ipv4_address(address, expected):
    assert classify_ip(address) is expected


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        # Metadata services over IPv6 inside fc00::/7 (AWS, GCE).
        ("fd00:ec2::254", IPClass.NEVER),
        ("fd00:ec2::23", IPClass.NEVER),
        ("fd00:ec2:ffff::1", IPClass.NEVER),
        ("fd00:c1::a9fe:a9fe", IPClass.NEVER),
        ("fd20:ce::254", IPClass.NEVER),
        # Their neighbours stay private.
        ("fd20:ce::253", IPClass.PRIVATE),
        ("fd00:ec3::1", IPClass.PRIVATE),
        ("fd00:c1::a9fe:a9fd", IPClass.PRIVATE),
        # OCI's legacy IPv4 metadata address; its neighbours stay private.
        ("192.0.0.192", IPClass.NEVER),
        ("192.0.0.191", IPClass.PRIVATE),
    ],
)
def test_ipv6_metadata_addresses_are_never_reachable(address, expected):
    assert classify_ip(address) is expected


# Each caller of classify_ip refuses these forms too.
EMBEDDED_LOOPBACK_AND_LINK_LOCAL = [
    "http://[64:ff9b::7f00:1]/",
    "http://[64:ff9b::a9fe:a9fe]/",
    "http://[64:ff9b:1::a9fe:a9fe]/",
    "http://[::7f00:1]/",
    "http://[::a9fe:a9fe]/",
    "http://[::ffff:a9fe:a9fe]/",
    "http://[2002:7f00:1::]/",
    "http://[2002:a9fe:a9fe::1]/",
    "http://[2001:0:4136:e378:8000:63bf:3fff:fdd2]/",
]


@pytest.mark.parametrize("url", EMBEDDED_LOOPBACK_AND_LINK_LOCAL)
def test_safe_fetch_refuses_embedded_forms(url):
    from tfc.utils.ssrf_guard import SsrfBlocked, safe_fetch

    with pytest.raises(SsrfBlocked):
        safe_fetch(url, timeout=2)


@pytest.mark.parametrize("url", EMBEDDED_LOOPBACK_AND_LINK_LOCAL)
def test_safe_fetch_refuses_embedded_forms_when_private_addresses_are_allowed(url):
    """Allowing private addresses never opens loopback, link-local or
    metadata, in any embedded form."""
    from tfc.utils.ssrf_guard import SsrfBlocked, safe_fetch

    with pytest.raises(SsrfBlocked):
        safe_fetch(url, timeout=2, allow_private=True)


@pytest.mark.parametrize(
    "address",
    ["64:ff9b:1::a00:5", "::a00:5", "::808:808", "::ffff:0:a00:5", "::", "::1"],
)
def test_forms_that_cannot_be_told_stay_refused_when_private_is_allowed(address):
    from tfc.utils.ssrf_guard import SsrfBlocked, _reject_unsafe_ip

    for allow_private in (False, True):
        with pytest.raises(SsrfBlocked):
            _reject_unsafe_ip(address, "host", allow_private)


@pytest.mark.parametrize("url", EMBEDDED_LOOPBACK_AND_LINK_LOCAL)
def test_agentcc_url_safety_refuses_embedded_forms(url):
    from agentcc.services.url_safety import ensure_public_http_url

    with pytest.raises(ValueError):
        ensure_public_http_url(url, "refused")


@pytest.mark.parametrize("url", EMBEDDED_LOOPBACK_AND_LINK_LOCAL)
def test_pinned_httpx_client_refuses_embedded_forms_without_connecting(
    url, monkeypatch
):
    import httpcore

    from tfc.utils.ssrf_guard import SsrfBlocked
    from tfc.utils.ssrf_httpx import check_outbound_url, pinned_client

    connected = []
    monkeypatch.setattr(
        httpcore.SyncBackend,
        "connect_tcp",
        lambda self, host, port, **kwargs: connected.append(host),
    )
    with pytest.raises(SsrfBlocked):
        check_outbound_url(url)
    with pinned_client() as client, pytest.raises(SsrfBlocked):
        client.get(url)
    assert connected == []


@pytest.mark.parametrize(
    "address", ["fd00:ec2::254", "fd00:ec2::23", "fd00:c1::a9fe:a9fe", "192.0.0.192"]
)
def test_ipv6_metadata_addresses_stay_refused_when_private_is_allowed(address):
    from tfc.utils.ssrf_guard import SsrfBlocked, _reject_unsafe_ip

    for allow_private in (False, True):
        with pytest.raises(SsrfBlocked):
            _reject_unsafe_ip(address, "host", allow_private)
