"""IPv6 special-purpose ranges classify consistently with the gateway."""

import pytest

from tfc.utils.ssrf_guard import IPClass, SsrfBlocked, _reject_unsafe_ip, classify_ip


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        # Teredo (2001::/32): never reachable.
        ("2001::", IPClass.NEVER),
        ("2001:0:4136:e378:8000:63bf:3fff:fdd2", IPClass.NEVER),
        ("2001:0:ffff:ffff:ffff:ffff:ffff:ffff", IPClass.NEVER),
        # 6to4 (2002::/16): classified by the embedded IPv4 address.
        ("2002::", IPClass.NEVER),
        ("2002:7f00:1::", IPClass.NEVER),
        ("2002:a9fe:a9fe::1", IPClass.NEVER),
        ("2002:6464:64c8::", IPClass.NEVER),
        ("2002:a83f:8110::", IPClass.NEVER),
        ("2002:c0a8:101::", IPClass.PRIVATE),
        ("2002:a01:203::", IPClass.PRIVATE),
        ("2002:808:808::", IPClass.PUBLIC),
        # fe00::/9 and IPv6 documentation ranges (2001:db8::/32, 3fff::/20).
        ("fe00::", IPClass.PRIVATE),
        ("fe00::1", IPClass.PRIVATE),
        ("fe7f:ffff:ffff:ffff:ffff:ffff:ffff:ffff", IPClass.PRIVATE),
        ("2001:db8::", IPClass.PRIVATE),
        ("2001:db8::1", IPClass.PRIVATE),
        ("2001:db8:ffff:ffff:ffff:ffff:ffff:ffff", IPClass.PRIVATE),
        ("3fff::", IPClass.PRIVATE),
        ("3fff::1", IPClass.PRIVATE),
        ("3fff:fff:ffff:ffff:ffff:ffff:ffff:ffff", IPClass.PRIVATE),
        # Adjacent public IPv6 boundaries stay public.
        ("2001:db7::1", IPClass.PUBLIC),
        ("2001:db9::1", IPClass.PUBLIC),
        ("3ffe::1", IPClass.PUBLIC),
        ("3fff:1000::1", IPClass.PUBLIC),
    ],
)
def test_ipv6_special_ranges_classify_consistently(address, expected):
    assert classify_ip(address) is expected


@pytest.mark.parametrize(
    "address",
    [
        "fe00::1",
        "fe7f:ffff:ffff:ffff:ffff:ffff:ffff:ffff",
        "2001:db8::1",
        "3fff::1",
        "3fff:fff:ffff:ffff:ffff:ffff:ffff:ffff",
    ],
)
def test_ipv6_special_private_ranges_blocked_by_default(address):
    with pytest.raises(SsrfBlocked):
        _reject_unsafe_ip(address, "host", allow_private=False)
    _reject_unsafe_ip(address, "host", allow_private=True)


@pytest.mark.parametrize(
    "address",
    [
        "2001::",
        "2001:0:4136:e378:8000:63bf:3fff:fdd2",
        "2002::",
        "2002:7f00:1::",
        "2002:a9fe:a9fe::1",
        "::7f00:1",
        "::808:808",
        "::ffff:0:7f00:1",
        "::ffff:0:808:808",
        "64:ff9b:1::a01:203",
    ],
)
def test_ipv6_never_ranges_stay_blocked_when_private_is_allowed(address):
    for allow_private in (False, True):
        with pytest.raises(SsrfBlocked):
            _reject_unsafe_ip(address, "host", allow_private=allow_private)
