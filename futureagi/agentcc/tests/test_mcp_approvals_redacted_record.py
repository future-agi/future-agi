"""A call recorded through the org's redactor can only be denied.

With a redactor on, the gateway's meter stores an approval-gated call's
arguments with every string it matches redacted (meter/content.go), so the
stored arguments no longer hash to the approval's args_hash. The console
never shows arguments that do not hash to the fingerprint: it says they do
not match, Approve is refused before the gateway is asked, and the request
can only be denied.

Synthetic values only.
"""

import pytest

from agentcc.models import AgentccMCPApproval
from agentcc.tests.test_mcp_approvals_option_b import (
    NOT_SHOWN,
    SEND,
    approve,
    listed_call,
)

pytestmark = pytest.mark.django_db

# SEND as the meter stores it under a pattern redactor for addresses, and
# under a full redactor.
PATTERNS = {
    "domain_name": "mg.example.test",
    "body": {
        "from": "Ada <[REDACTED:email]>",
        "to": ["[REDACTED:email]"],
        "subject": "Hi",
        "text": "Hello",
    },
}
FULL = {
    "domain_name": "[REDACTED]",
    "body": {
        "from": "[REDACTED]",
        "to": ["[REDACTED]"],
        "subject": "[REDACTED]",
        "text": "[REDACTED]",
    },
}


@pytest.mark.parametrize("stored", [PATTERNS, FULL], ids=["patterns", "full"])
def test_a_redacted_stored_call_is_not_shown_and_can_only_be_denied(
    user, organization, stored
):
    rec, call = listed_call(user, organization, SEND, store=stored)
    assert call == {"recorded": False, "reason": "not_matched", "approvable": False}
    response, decide = approve(user, organization, rec)
    assert response.status_code == 409
    assert response.data == {"message": NOT_SHOWN}
    decide.assert_not_called()
    assert AgentccMCPApproval.objects.get().status == "pending"


def test_a_redactor_that_changed_nothing_leaves_the_call_approvable(user, organization):
    rec, call = listed_call(user, organization, SEND, store=dict(SEND))
    assert call["reason"] == "recorded"
    assert call["approvable"] is True
