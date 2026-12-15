"""The MCP fetch's address classes match the gateway's netguard table
(agentcc-gateway/internal/netguard/netguard.go): a metadata or otherwise
never-reachable address is not fetched, whatever the operator lists."""

import pytest

from agentcc.services import mcp_safe_fetch

PRIVATE_ALLOW_ENV = "AGENTCC_MCP_EGRESS_PRIVATE_ALLOW"


@pytest.mark.parametrize(
    "allow, url",
    [
        ("0.0.0.0/0", "http://240.0.0.1/mcp"),
        ("::/0", "http://[100::1]/mcp"),
        ("fc00::/7", "http://[fd00:ec2::1]/mcp"),
        ("fc00::/7", "http://[fd00:ec2::254]/latest/meta-data/"),
        ("fc00::/7", "http://[fd00:c1::a9fe:a9fe]/mcp"),
        ("::/0", "http://[64:ff9b:1::a9fe:a9fe]/mcp"),
        # SIIT-translated 169.254.169.254.
        ("::/0", "http://[::ffff:0:a9fe:a9fe]/mcp"),
    ],
)
def test_a_never_reachable_address_is_not_fetched_even_when_listed(
    monkeypatch, allow, url
):
    monkeypatch.setenv(PRIVATE_ALLOW_ENV, allow)

    with pytest.raises(mcp_safe_fetch.EgressRefused) as raised:
        mcp_safe_fetch.fetch(url)

    assert raised.value.reason == "forbidden"


@pytest.mark.parametrize(
    "address, expected",
    [
        ("240.0.0.1", mcp_safe_fetch.FORBIDDEN),
        ("100::1", mcp_safe_fetch.FORBIDDEN),
        ("fd00:ec2::1", mcp_safe_fetch.FORBIDDEN),
        ("fd00:c1::a9fe:a9fe", mcp_safe_fetch.FORBIDDEN),
        ("64:ff9b:1::a01:203", mcp_safe_fetch.FORBIDDEN),
        ("::ffff:0:a9fe:a9fe", mcp_safe_fetch.FORBIDDEN),
        ("fec0::1", mcp_safe_fetch.PRIVATE),
        ("fd12::5", mcp_safe_fetch.PRIVATE),
        ("::ffff:0:a00:5", mcp_safe_fetch.PRIVATE),
    ],
)
def test_address_classes_match_the_gateway_table(address, expected):
    assert mcp_safe_fetch.classify(address) == expected
