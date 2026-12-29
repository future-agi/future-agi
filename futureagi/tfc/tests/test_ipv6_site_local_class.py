"""IPv6 site-local addresses (fec0::/10) are not public, and the IPv6
metadata addresses inside unique local space are never allowed."""

import pytest

from tfc.utils.ssrf_guard import IPClass, classify_ip


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("fec0::1", IPClass.PRIVATE),
        ("fed0:1234::5", IPClass.PRIVATE),
        ("feff:ffff::1", IPClass.PRIVATE),
        # Neighbouring ranges keep their classes.
        ("fe80::1", IPClass.NEVER),
        ("febf::1", IPClass.NEVER),  # top of link-local fe80::/10
        ("fc00::1", IPClass.PRIVATE),
        ("2606:4700:4700::1111", IPClass.PUBLIC),
        ("8.8.8.8", IPClass.PUBLIC),
    ],
)
def test_site_local_ipv6_is_private(address, expected):
    assert classify_ip(address) is expected


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        # Metadata services over IPv6 sit inside unique local fc00::/7.
        ("fd00:ec2::254", IPClass.NEVER),  # AWS IMDS
        ("fd20:ce::254", IPClass.NEVER),  # Compute Engine metadata server
        # Their neighbours stay private.
        ("fd20:ce::253", IPClass.PRIVATE),
        ("fd20:ce::255", IPClass.PRIVATE),
    ],
)
def test_ipv6_metadata_addresses_are_never_allowed(address, expected):
    assert classify_ip(address) is expected
