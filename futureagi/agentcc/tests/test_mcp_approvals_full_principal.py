"""An approve is checked against the pending call of the approval's whole principal.

The decision view recomputes the display decision from the approval's audit
row before an approve reaches the gateway. The audit row records the whole
principal the gateway named (its kind, key, user and OAuth client), and the
stored call whose arguments make the approval approvable must have been made
by that same principal: another user's call with the same key and the same
arguments, another OAuth client's call, or a call of another principal kind
never makes it approvable. An audit row with no recorded principal is refused
until a refresh records it; a recorded principal never changes.

Synthetic values only: example.test hosts, test- ids.
"""

from datetime import timedelta

import pytest
from django.utils import timezone

from agentcc.models import AgentccMCPApproval
from agentcc.services.mcp_approval_audit import project_approval
from agentcc.tests.test_mcp_approvals_option_b import (
    NOT_SHOWN,
    SEND,
    STALE,
    approve,
    requested,
)
from agentcc.tests.test_mcp_approvals_summary import approval, listed, stored_call

pytestmark = pytest.mark.django_db

KEY = "test-key-shared"
USER_A = {"kind": "key", "key_id": KEY, "user_id": "test-user-a"}
CLIENT_A = {
    "kind": "oauth",
    "key_id": KEY,
    "user_id": "test-user-a",
    "client_id": "https://client-a.example.test/",
}


def pending_with_call(user, organization, principal, call_principal):
    """The approval of ``principal`` for SEND as the console lists it, with
    one stored call of SEND (the same arguments, so the same fingerprint)
    made by ``call_principal``."""
    rec = approval(organization, SEND, principal=principal, **requested(2))
    stored_call(
        organization,
        rec,
        SEND,
        started_at=timezone.now() - timedelta(minutes=2),
        principal_kind=call_principal["kind"],
        api_key_id=call_principal.get("key_id", ""),
        user_id=call_principal.get("user_id", ""),
        client_id=call_principal.get("client_id", ""),
    )
    [row] = listed(user, organization, rec)
    return rec, row["call"]


@pytest.mark.parametrize(
    "principal,other",
    [
        (USER_A, {**USER_A, "user_id": "test-user-b"}),
        (CLIENT_A, {**CLIENT_A, "client_id": "https://client-b.example.test/"}),
        (USER_A, {**USER_A, "kind": "runtime"}),
    ],
    ids=["other-user-same-key", "other-oauth-client", "other-principal-kind"],
)
def test_approve_refuses_when_only_another_principals_call_matches(
    user, organization, principal, other
):
    rec, call = pending_with_call(user, organization, principal, other)
    # The list does not show another principal's call as this approval's.
    assert call["approvable"] is False
    response, decide = approve(user, organization, rec)
    assert response.status_code == 409
    assert response.data == {"message": NOT_SHOWN}
    decide.assert_not_called()
    assert AgentccMCPApproval.objects.get().status == "pending"


@pytest.mark.parametrize("principal", [USER_A, CLIENT_A], ids=["user", "oauth"])
def test_approve_goes_through_for_the_principals_own_call(
    user, organization, principal
):
    rec, call = pending_with_call(user, organization, principal, principal)
    assert call["approvable"] is True
    response, decide = approve(user, organization, rec)
    assert response.status_code == 200
    decide.assert_called_once()


def test_audit_row_records_the_whole_principal(user, organization):
    rec, _ = pending_with_call(user, organization, CLIENT_A, CLIENT_A)
    audit = AgentccMCPApproval.objects.get()
    assert (
        audit.principal_kind,
        audit.api_key_id,
        audit.user_id,
        audit.client_id,
    ) == ("oauth", KEY, "test-user-a", "https://client-a.example.test/")


def test_audit_row_without_a_recorded_principal_is_refused_until_refreshed(
    user, organization
):
    rec, call = pending_with_call(user, organization, USER_A, USER_A)
    assert call["approvable"] is True
    # A row projected before the whole principal was recorded keeps its key only.
    AgentccMCPApproval.objects.update(principal_kind="", user_id="", client_id="")
    response, decide = approve(user, organization, rec)
    assert response.status_code == 409
    assert response.data == {"message": STALE}
    decide.assert_not_called()
    # A refresh records the principal once; the approve then goes through.
    listed(user, organization, rec)
    audit = AgentccMCPApproval.objects.get()
    assert (audit.principal_kind, audit.user_id) == ("key", "test-user-a")
    response, decide = approve(user, organization, rec)
    assert response.status_code == 200
    decide.assert_called_once()


@pytest.mark.parametrize(
    "changed",
    [
        {**USER_A, "user_id": "test-user-b"},
        {**USER_A, "kind": "runtime"},
        {**CLIENT_A, "client_id": "https://client-b.example.test/"},
    ],
    ids=["user", "kind", "client"],
)
def test_a_recorded_principal_never_changes(user, organization, changed):
    first = USER_A if changed["kind"] != "oauth" else CLIENT_A
    rec = approval(organization, SEND, principal=first, **requested(2))
    project_approval(organization, rec)
    with pytest.raises(ValueError, match="Approval binding changed"):
        project_approval(organization, {**rec, "principal": changed})
