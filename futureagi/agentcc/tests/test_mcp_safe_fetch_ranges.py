"""The MCP fetch classifies addresses as the gateway does.

``agentcc-gateway/internal/netguard/testdata/address_classes.json`` is read by the
gateway's netguard tests too, so an address added there is checked on both sides.
"""

import json
from pathlib import Path

import pytest

from agentcc.services import mcp_safe_fetch

PRIVATE_ALLOW_ENV = "AGENTCC_MCP_EGRESS_PRIVATE_ALLOW"
_GATEWAY = Path(__file__).resolve().parents[3] / "agentcc-gateway"
_SHARED = _GATEWAY / "internal" / "netguard" / "testdata" / "address_classes.json"
_CLASSES = {
    mcp_safe_fetch.PUBLIC: "public",
    mcp_safe_fetch.PRIVATE: "private",
    mcp_safe_fetch.LOOPBACK: "never",
    mcp_safe_fetch.FORBIDDEN: "never",
}


@pytest.mark.skipif(
    not _GATEWAY.is_dir(),
    reason="the gateway sources are not next to the backend here",
)
def test_address_classes_match_the_shared_gateway_list():
    cases = json.loads(_SHARED.read_text(encoding="utf-8"))
    assert cases

    found = {
        case["address"]: _CLASSES[mcp_safe_fetch.classify(case["address"])]
        for case in cases
    }

    assert found == {case["address"]: case["class"] for case in cases}


@pytest.mark.parametrize(
    "address, expected",
    [
        ("240.0.0.1", mcp_safe_fetch.FORBIDDEN),
        ("192.0.0.192", mcp_safe_fetch.FORBIDDEN),
        ("100::1", mcp_safe_fetch.FORBIDDEN),
        ("fd00:ec2::1", mcp_safe_fetch.FORBIDDEN),
        ("fd00:c1::a9fe:a9fe", mcp_safe_fetch.FORBIDDEN),
        ("64:ff9b::a9fe:a9fe", mcp_safe_fetch.FORBIDDEN),
        # The operator can list a loopback address, so it is not forbidden.
        ("::1", mcp_safe_fetch.LOOPBACK),
        ("fd12::5", mcp_safe_fetch.PRIVATE),
    ],
)
def test_address_class(address, expected):
    assert mcp_safe_fetch.classify(address) == expected


@pytest.mark.parametrize(
    "allow, url",
    [
        ("0.0.0.0/0", "http://240.0.0.1/mcp"),
        ("::/0", "http://[100::1]/mcp"),
        ("fc00::/7", "http://[fd00:ec2::1]/mcp"),
        ("fc00::/7", "http://[fd00:c1::a9fe:a9fe]/mcp"),
        ("::/0", "http://[64:ff9b:1::a01:203]/mcp"),
        ("::/0", "http://[::ffff:0:a01:203]/mcp"),
    ],
)
def test_a_never_reachable_address_is_not_fetched_even_when_listed(
    monkeypatch, allow, url
):
    monkeypatch.setenv(PRIVATE_ALLOW_ENV, allow)

    with pytest.raises(mcp_safe_fetch.EgressRefused) as raised:
        mcp_safe_fetch.fetch(url)

    assert raised.value.reason == "forbidden"
