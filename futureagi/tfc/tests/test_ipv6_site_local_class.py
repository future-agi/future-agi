"""IPv6 site-local addresses (fec0::/10) are not public."""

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
