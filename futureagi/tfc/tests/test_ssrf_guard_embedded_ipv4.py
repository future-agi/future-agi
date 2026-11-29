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
        # NAT64 local-use prefix: never treated as public.
        ("64:ff9b:1::a00:5", IPClass.PRIVATE),
        # 6to4: bits 16-48 are the IPv4 address.
        ("2002:7f00:1::", IPClass.NEVER),  # 127.0.0.1
        ("2002:a9fe:a9fe::1", IPClass.NEVER),  # 169.254.169.254
        ("2002:c0a8:101::", IPClass.PRIVATE),  # 192.168.1.1
        ("2002:808:808::", IPClass.PUBLIC),  # 8.8.8.8
        # Teredo tunnels to an obfuscated IPv4 address.
        ("2001:0:4136:e378:8000:63bf:3fff:fdd2", IPClass.NEVER),
        # Unchanged: IPv4-mapped and ordinary addresses.
        ("::ffff:127.0.0.1", IPClass.NEVER),
        ("2606:4700:4700::1111", IPClass.PUBLIC),
    ],
)
def test_embedded_ipv4_is_classified_as_the_ipv4_address(address, expected):
    assert classify_ip(address) is expected
