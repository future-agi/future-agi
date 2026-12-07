"""The backend classifies every address in the shared list as the LLM gateway does.

agentcc-gateway/internal/netguard/testdata/address_classes.json is read by
both this test and the gateway's netguard tests, so an address added there is
checked on both sides.
"""

import json
from pathlib import Path

import pytest

from tfc.utils.ssrf_guard import IPClass, classify_ip

_ROOT = Path(__file__).resolve().parents[3]
_GATEWAY = _ROOT / "agentcc-gateway"
_SHARED = _GATEWAY / "internal" / "netguard" / "testdata" / "address_classes.json"

if not _GATEWAY.is_dir():
    pytest.skip(
        "the gateway sources are not next to the backend here",
        allow_module_level=True,
    )

_CASES = json.loads(_SHARED.read_text(encoding="utf-8"))
_CLASSES = {
    "public": IPClass.PUBLIC,
    "private": IPClass.PRIVATE,
    "never": IPClass.NEVER,
}


def test_the_shared_list_is_not_empty():
    assert _CASES


@pytest.mark.parametrize(
    ("address", "expected"),
    [(case["address"], case["class"]) for case in _CASES],
)
def test_backend_classifies_like_the_gateway(address, expected):
    assert classify_ip(address) is _CLASSES[expected]
