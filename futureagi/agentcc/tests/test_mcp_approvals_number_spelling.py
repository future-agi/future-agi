"""A call's numbers are approvable as the console reads them back.

The console reads a held call's arguments from its stored tool-call row:
the gateway's record is parsed by the log webhook (Python json: an integer as
an int, any other number as a float), stored in a Postgres jsonb column and
parsed again when read. So 10.50 reads back as 10.5, 1e2 as 100.0 and -0 as
0. The gateway's canonical arguments (CanonicalApprovalBytes) spell each
number the way the console reads it back whenever that spelling is exactly
the same value, so such a call matches its fingerprint and can be approved;
a number the console would read as another value keeps its own spelling
there, so its call never matches and can only be denied.

The cases are shared with the gateway's tests
(api_contracts/gateway/mcp-approval-number-cases.json): the same arguments,
canonical bytes and args_hash on both sides.

Synthetic values only.
"""

import io
import json
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import pytest
from django.db import DatabaseError, transaction
from django.utils import timezone

from agentcc.services.mcp_approval_summary import args_fingerprint
from agentcc.services.mcp_tool_call_ingestion import _content
from agentcc.tests.test_mcp_approvals_option_b import (
    NOT_SHOWN,
    approve,
    lines,
    oracle,
    requested,
)
from agentcc.tests.test_mcp_approvals_summary import approval, listed, stored_call
from agentcc.views.webhook import GatewayWebhookView

pytestmark = pytest.mark.django_db

CASES = json.loads(
    (
        Path(__file__).resolve().parents[3]
        / "api_contracts"
        / "gateway"
        / "mcp-approval-number-cases.json"
    ).read_text()
)["cases"]


def as_delivered(arguments):
    """The arguments as the log webhook's parser and ingestion keep them."""
    [parser] = [cls() for cls in GatewayWebhookView.parser_classes][:1]
    body = f'{{"logs":[{{"arguments":{arguments}}}]}}'.encode()
    data = parser.parse(io.BytesIO(body), "application/json", {})
    return _content(data["logs"][0]["arguments"])  # type: ignore[index]


def listed_number_call(user, organization, case):
    rec = approval(organization, {}, args_hash=case["args_hash"], **requested(2))
    try:
        with transaction.atomic():
            stored_call(
                organization,
                rec,
                as_delivered(case["arguments"]),
                started_at=timezone.now() - timedelta(minutes=2),
            )
    except (DatabaseError, ValueError):
        pass  # A value jsonb refuses (1e400 is Infinity): nothing is stored.
    [row] = listed(user, organization, rec)
    return rec, row["call"]


def test_the_shared_cases_hash_their_canonical_bytes():
    assert CASES
    for case in CASES:
        assert sha256(case["canonical"].encode()).hexdigest() == case["args_hash"]


@pytest.mark.parametrize(
    "case", [c for c in CASES if c["approvable"]], ids=lambda c: c["name"]
)
def test_a_respelled_number_is_shown_as_sent_and_approvable(user, organization, case):
    rec, call = listed_number_call(user, organization, case)
    assert call["reason"] == "recorded"
    assert call["args_hash"] == case["args_hash"]
    assert call["approvable"] is True
    # What is shown is the canonical bytes the gateway sends, leaf by leaf.
    assert lines(call) == oracle(json.loads(case["canonical"]))
    assert args_fingerprint(json.loads(case["canonical"])) == case["args_hash"]
    response, decide = approve(user, organization, rec)
    assert response.status_code == 200, response.data
    decide.assert_called_once()


@pytest.mark.parametrize(
    "case", [c for c in CASES if not c["approvable"]], ids=lambda c: c["name"]
)
def test_a_number_read_back_as_another_value_can_only_be_denied(
    user, organization, case
):
    rec, call = listed_number_call(user, organization, case)
    assert call["approvable"] is False
    assert call["reason"] in ("not_matched", "not_recorded")
    response, decide = approve(user, organization, rec)
    assert response.status_code == 409
    assert response.data == {"message": NOT_SHOWN}
    decide.assert_not_called()
