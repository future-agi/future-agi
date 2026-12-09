"""A call over the gateway's stored-content cap is too large to show.

The gateway keeps a call's arguments only up to 16384 raw bytes; anything
larger is stored as its meter's wrapper, {"truncated": true,
"original_bytes": n, "prefix": "<the start of it>"} (meter/content.go). The
arguments the approval binds were never stored, so the card says they are
too large to show, has nothing to link to and cannot be approved.

Synthetic values only.
"""

import json

import pytest

from agentcc.models import AgentccMCPApproval
from agentcc.tests.test_mcp_approvals_option_b import (
    TOO_LARGE,
    approve,
    listed_call,
)

pytestmark = pytest.mark.django_db

MAX_CONTENT_BYTES = 16 << 10
LARGE = {"text": "y" * 17000}


def plain(value):
    """Go's marshalPlain: json.Marshal without HTML escaping."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def wrapper(arguments):
    """What meter.Content stores for arguments over MaxContentBytes."""
    raw = plain(arguments).encode()
    assert len(raw) > MAX_CONTENT_BYTES
    n = MAX_CONTENT_BYTES
    while True:
        stored = {
            "truncated": True,
            "original_bytes": len(raw),
            "prefix": raw[:n].decode(),
        }
        size = len(plain(stored).encode())
        if size <= MAX_CONTENT_BYTES:
            return stored
        n -= size - MAX_CONTENT_BYTES


def test_a_call_stored_as_the_truncated_wrapper_is_too_large_to_show(
    user, organization
):
    rec, call = listed_call(
        user, organization, LARGE, store=wrapper(LARGE), tool="tool/run"
    )
    assert call == {
        "recorded": True,
        "reason": "too_large",
        "kind": "fields",
        "args_hash": rec["args_hash"],
        "over_limit": True,
        "fields": [],
        "approvable": False,
    }
    # The full arguments were never stored: nothing to link to.
    assert "call_id" not in call


def test_approve_api_refuses_a_call_stored_as_the_truncated_wrapper(user, organization):
    rec, _ = listed_call(
        user, organization, LARGE, store=wrapper(LARGE), tool="tool/run"
    )
    response, decide = approve(user, organization, rec)
    assert response.status_code == 409
    assert response.data == {"message": TOO_LARGE}
    decide.assert_not_called()
    assert AgentccMCPApproval.objects.get().status == "pending"


@pytest.mark.parametrize(
    "held",
    [
        {"truncated": False, "original_bytes": 17012, "prefix": "{"},
        {"truncated": True, "original_bytes": 17012, "prefix": "{", "x": 1},
        {"truncated": True, "original_bytes": 17012},
        {"truncated": 1, "original_bytes": 17012, "prefix": "{"},
    ],
    ids=["not-truncated", "extra-key", "no-prefix", "truncated-not-true"],
)
def test_arguments_only_resembling_the_wrapper_do_not_match(user, organization, held):
    rec, call = listed_call(user, organization, LARGE, store=held, tool="tool/run")
    assert call == {"recorded": False, "reason": "not_matched", "approvable": False}
