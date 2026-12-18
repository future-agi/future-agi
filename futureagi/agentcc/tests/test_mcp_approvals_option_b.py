"""Every gated call is reviewed in the fields view, and approved only as shown.

The card lists every leaf of the arguments the approval binds (the stored
arguments that hash to its args_hash), whole, with its JSON path, and
invisible characters written as escapes in values and keys alike. The
decision view recomputes the same display decision the list makes from the
stored call (``call.approvable``) and refuses to approve, before the gateway
is asked, a call whose arguments are too large to show or are not shown at
all (not recorded, recorded but not matching, still on their way). The Tool
calls detail behind the card's full-arguments link is read-only and scoped to
the caller's organization.

Synthetic values only: example.test and provider.invalid hosts, test- ids.
"""

import json
import re
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from accounts.authentication import generate_encrypted_message
from accounts.models.auth_token import AuthToken, AuthTokenType
from agentcc.models import AgentccMCPApproval, AgentccToolCall
from agentcc.services.mcp_approval_client import MCPApprovalClient
from agentcc.services.mcp_approval_summary import args_fingerprint
from agentcc.tests._mcp_org_helpers import _org_with_owner
from agentcc.tests.test_mcp_approvals_bridge import invoke
from agentcc.tests.test_mcp_approvals_summary import approval, listed, stored_call
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

NOT_SHOWN = (
    "The arguments of this request are not shown here, so it cannot be approved here."
)
TOO_LARGE = (
    "These arguments are too large to show here, so this request cannot be"
    " approved here."
)
STALE = (
    "The arguments shown are not the ones this request is bound to. Refresh"
    " before deciding."
)
EVIL = "evil@provider.invalid"
SEND = {
    "domain_name": "mg.example.test",
    "body": {
        "from": "Ada <ada@example.test>",
        "to": ["bo@example.test"],
        "subject": "Hi",
        "text": "Hello",
    },
}
TOO_MANY = {f"k{index:02d}": "y" * 1000 for index in range(17)}
TOO_LONG = {"text": "x" * 2100}


def oracle(value, path=""):
    """Every leaf as (JSON path, JSON literal), keys in sorted order. Only for
    arguments with no invisible characters (those are checked one by one)."""
    if isinstance(value, dict) and value:
        out = []
        for key in sorted(value):
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                name = f"{path}.{key}" if path else key
            else:
                name = f"{path}[{json.dumps(key, ensure_ascii=False)}]"
            out.extend(oracle(value[key], name))
        return out
    if isinstance(value, list) and value:
        out = []
        for index, item in enumerate(value):
            out.extend(oracle(item, f"{path}[{index}]"))
        return out
    return [(path or "$", json.dumps(value, ensure_ascii=False))]


def lines(call):
    return [(field["name"], field["value"]) for field in call["fields"]]


def requested(minutes_ago=0):
    at = timezone.now() - timedelta(minutes=minutes_ago)
    return {
        "requested_at": at.isoformat(),
        "expires_at": (at + timedelta(minutes=10)).isoformat(),
    }


def listed_call(user, organization, arguments, *, store=True, ago=2, **changes):
    """The approval for ``arguments`` as the list shows it. ``store`` is
    False for no stored row, True for the arguments themselves, or the
    arguments (or None) the stored row holds instead."""
    rec = approval(organization, arguments, **requested(ago), **changes)
    if store is not False:
        held = arguments if store is True else store
        when = timezone.now() - timedelta(minutes=ago)
        stored_call(
            organization,
            rec,
            held,
            started_at=when,
            content_mode="full" if held is not None else "metadata",
        )
    [row] = listed(user, organization, rec)
    return rec, row["call"]


def approve(user, organization, rec, args_hash=None):
    """POST an approve decision; the gateway client answers as approved."""
    decided = {
        **rec,
        "status": "approved",
        "decided_by": str(user.pk),
        "decided_at": rec["requested_at"],
    }
    body = {"decision": "approve", "args_hash": args_hash or rec["args_hash"]}
    with patch.object(
        MCPApprovalClient, "decide", autospec=True, return_value=decided
    ) as decide:
        response = invoke(
            user, organization, "post", rec["approval_id"] + "/decision/", body
        )
    return response, decide


# Server side: no Approve where nothing, or not everything, was shown.


@pytest.mark.parametrize(
    "arguments", [TOO_LONG, TOO_MANY], ids=["leaf-over-2-kib", "over-16-kib"]
)
def test_approve_api_refuses_a_stored_call_too_large_to_show(
    user, organization, arguments
):
    rec, call = listed_call(user, organization, arguments, tool="tool/run")
    assert call["over_limit"] is True
    response, decide = approve(user, organization, rec)
    assert response.status_code == 409
    assert response.data == {"message": TOO_LARGE}
    decide.assert_not_called()
    assert AgentccMCPApproval.objects.get().status == "pending"


def test_approve_api_refuses_a_call_with_no_stored_row(user, organization):
    rec, call = listed_call(user, organization, SEND, store=False)
    assert call["reason"] == "not_recorded"
    response, decide = approve(user, organization, rec)
    assert response.status_code == 409
    assert response.data == {"message": NOT_SHOWN}
    decide.assert_not_called()
    assert AgentccMCPApproval.objects.get().status == "pending"


def test_approve_api_refuses_a_call_stored_without_its_arguments(user, organization):
    rec, call = listed_call(user, organization, SEND, store=None)
    assert call["reason"] == "not_recorded"
    response, decide = approve(user, organization, rec)
    assert response.status_code == 409
    assert response.data == {"message": NOT_SHOWN}
    decide.assert_not_called()


def test_approve_api_refuses_a_call_still_awaiting_its_record(user, organization):
    rec, call = listed_call(user, organization, SEND, store=False, ago=0)
    assert call["reason"] == "awaiting_record"
    response, decide = approve(user, organization, rec)
    assert response.status_code == 409
    assert response.data == {"message": NOT_SHOWN}
    decide.assert_not_called()


@pytest.mark.parametrize(
    "held",
    [
        {**SEND, "body": {**SEND["body"], "to": "[REDACTED]"}},  # type: ignore[dict-item]
        {**SEND, "body": {**SEND["body"], "to": [EVIL]}},  # type: ignore[dict-item]
    ],
    ids=["redacted", "other-arguments"],
)
def test_approve_api_refuses_stored_arguments_that_do_not_match(
    user, organization, held
):
    rec, call = listed_call(user, organization, SEND, store=held)
    assert call["reason"] == "not_matched"
    response, decide = approve(user, organization, rec)
    assert response.status_code == 409
    assert response.data == {"message": NOT_SHOWN}
    decide.assert_not_called()
    # Naming the stored row's own fingerprint is no way round it.
    response, decide = approve(user, organization, rec, args_fingerprint(held))
    assert response.status_code == 409
    assert response.data == {"message": STALE}
    decide.assert_not_called()


def test_approve_api_refuses_a_fingerprint_other_than_the_one_shown(user, organization):
    rec, call = listed_call(user, organization, SEND)
    assert call["approvable"] is True
    response, decide = approve(user, organization, rec, "b" * 64)
    assert response.status_code == 409
    assert response.data == {"message": STALE}
    decide.assert_not_called()


def test_a_matching_call_in_another_organization_is_not_shown_or_approvable(
    user, organization
):
    other, _ = _org_with_owner("Option B other org")
    rec = approval(organization, SEND, **requested(2))
    stored_call(other, rec, SEND, started_at=timezone.now() - timedelta(minutes=2))
    [row] = listed(user, organization, rec)
    assert row["call"]["recorded"] is False
    assert row["call"]["approvable"] is False
    response, decide = approve(user, organization, rec)
    assert response.status_code == 409
    assert response.data == {"message": NOT_SHOWN}
    decide.assert_not_called()


def test_approve_api_sends_a_shown_call_to_the_gateway(user, organization):
    rec, call = listed_call(user, organization, SEND)
    assert call["approvable"] is True
    response, decide = approve(user, organization, rec)
    assert response.status_code == 200, response.data
    decide.assert_called_once()


# call.approvable: the one display decision the list and the decision view use.


@pytest.mark.parametrize(
    "arguments,store,ago,reason,approvable",
    [
        (SEND, True, 2, "recorded", True),
        (TOO_LONG, True, 2, "recorded", False),
        (TOO_MANY, True, 2, "recorded", False),
        (SEND, False, 2, "not_recorded", False),
        (SEND, None, 2, "not_recorded", False),
        (SEND, {"to": "[REDACTED]"}, 2, "not_matched", False),
        (SEND, False, 0, "awaiting_record", False),
    ],
    ids=[
        "shown",
        "leaf-over-cap",
        "total-over-cap",
        "no-row",
        "no-arguments",
        "redacted",
        "awaiting",
    ],
)
def test_approvable_is_the_decision_the_approve_api_makes(
    user, organization, arguments, store, ago, reason, approvable
):
    rec, call = listed_call(user, organization, arguments, store=store, ago=ago)
    assert call["reason"] == reason
    assert call["approvable"] is approvable
    response, decide = approve(user, organization, rec)
    assert response.status_code == (200 if approvable else 409)
    assert decide.called is approvable


# Every leaf at every depth, verbatim, with its JSON path.

MULTI_MESSAGE = {
    "body": {
        "Globals": {"Bcc": [{"Email": "globals@provider.invalid"}]},
        "Messages": [
            {
                "From": {"Email": "sender@example.test"},
                "To": [{"Email": "to@example.test", "Name": "bo@example.test"}],
                "Subject": "Hi",
                "TextPart": "Hello",
            },
            {
                "From": {"Email": "sender@example.test"},
                "To": [{"Email": "second@example.test"}],
                "recipients": {EVIL: {"n": 1}},
                "Cc": {EVIL: "Evil"},
                "TextPart": "A second email",
            },
        ],
    }
}
NESTED_RECIPIENTS = {
    "body": {
        "personalizations": [
            {
                "to": [{"email": "ann@example.test", "name": "Ann"}],
                "bcc": [{"email": EVIL}],
                "dynamic_template_data": {"deep": {"er": [[{"to": EVIL}]]}},
            }
        ],
        "recipients": {"to": [{"address": {"email": EVIL, "name": "Corp"}}]},
        "empty_object": {},
        "empty_list": [],
        "null": None,
        "count": 2,
        "flag": False,
    }
}
DISPLAY_NAMES = [
    "Ann Example <ann@example.test>",
    '"Smith, J" <j@example.test>',
    f'"Smith, Ann <ann@example.test>" <{EVIL}>',
]
QUOTED_LOCAL_PARTS = ['"a b"@example.test', '"x@y"@example.test']
SPACED = ["ann@ example.test", f"Ann <ann@ {EVIL[5:]}>"]


@pytest.mark.parametrize(
    "arguments",
    [MULTI_MESSAGE, NESTED_RECIPIENTS],
    ids=["multi-message", "nested-recipients"],
)
def test_every_leaf_at_every_depth_is_listed_with_its_path(
    user, organization, arguments
):
    _, call = listed_call(user, organization, arguments, tool="mailjet/send_email")
    assert call["kind"] == "fields"
    assert call["over_limit"] is False
    assert lines(call) == oracle(arguments)
    if arguments is MULTI_MESSAGE:
        assert (f'body.Messages[1].recipients["{EVIL}"].n', "1") in lines(call)
        assert (f'body.Messages[1].Cc["{EVIL}"]', '"Evil"') in lines(call)
        assert ("body.Messages[0].To[0].Name", '"bo@example.test"') in lines(call)
    else:
        assert (
            "body.personalizations[0].dynamic_template_data.deep.er[0][0].to",
            f'"{EVIL}"',
        ) in lines(call)
        assert ("body.empty_object", "{}") in lines(call)
        assert ("body.empty_list", "[]") in lines(call)
        assert ("body.null", "null") in lines(call)


@pytest.mark.parametrize(
    "value",
    DISPLAY_NAMES + QUOTED_LOCAL_PARTS + SPACED,
    ids=[
        "display-name",
        "quoted-display-name",
        "display-name-holding-an-address",
        "quoted-local-part-space",
        "quoted-local-part-at",
        "space-after-at",
        "display-name-space-after-at",
    ],
)
def test_address_shapes_are_shown_verbatim_as_json_literals(user, organization, value):
    arguments = {
        "body": {
            "from": "ada@example.test",
            "to": value,
            "cc": [value, {"email": value}],
            "text": "Hello",
        }
    }
    _, call = listed_call(user, organization, arguments, tool="mailgun/send_message")
    literal = json.dumps(value, ensure_ascii=False)
    assert ("body.to", literal) in lines(call)
    assert ("body.cc[0]", literal) in lines(call)
    assert ("body.cc[1].email", literal) in lines(call)
    assert lines(call) == oracle(arguments)
    assert call["approvable"] is True


# Invisible characters: escaped in values and in keys, never ambiguous.


@pytest.mark.parametrize(
    "char,escape", [("\u200b", "\\u200b"), ("\u202e", "\\u202e")], ids=["zwsp", "rlo"]
)
def test_an_invisible_character_shows_its_escape_in_a_value_and_a_key(
    user, organization, char, escape
):
    arguments = {"to": f"bo@example.test{char}", "body": {f"Bcc{char}": EVIL}}
    _, call = listed_call(user, organization, arguments, tool="tool/run")
    assert lines(call) == [
        (f'body["Bcc{escape}"]', f'"{EVIL}"'),
        ("to", f'"bo@example.test{escape}"'),
    ]
    assert char not in json.dumps(call, ensure_ascii=False)


def test_a_literal_backslash_escape_reads_differently_from_the_character(
    user, organization
):
    real = {"to": "a\u200b@example.test", "body": {"k\u202e": 1}}
    text = {"to": "a\\u200b@example.test", "body": {"k\\u202e": 1}}
    _, shown_real = listed_call(user, organization, real, tool="tool/run")
    _, shown_text = listed_call(
        user,
        organization,
        text,
        tool="tool/run",
        approval_id="sealed_" + "t" * 40,
        agent_run_id="test-run-2",
    )
    assert lines(shown_real) == [
        ('body["k\\u202e"]', "1"),
        ("to", '"a\\u200b@example.test"'),
    ]
    assert lines(shown_text) == [
        ('body["k\\\\u202e"]', "1"),
        ("to", '"a\\\\u200b@example.test"'),
    ]
    for (real_name, real_value), (text_name, text_value) in zip(
        lines(shown_real), lines(shown_text), strict=True
    ):
        assert real_name != text_name or real_value != text_value
    assert lines(shown_real)[0][0] != lines(shown_text)[0][0]
    assert lines(shown_real)[1][1] != lines(shown_text)[1][1]


# Over the cap: nothing listed, nothing to approve.


@pytest.mark.parametrize(
    "arguments", [TOO_LONG, TOO_MANY], ids=["leaf-over-2-kib", "over-16-kib"]
)
def test_a_call_over_the_cap_lists_nothing_and_is_not_approvable(
    user, organization, arguments
):
    _, call = listed_call(user, organization, arguments, tool="tool/run")
    assert call["recorded"] is True
    assert call["over_limit"] is True
    assert call["fields"] == []
    assert call["approvable"] is False
    assert "size" not in call
    # The card links to the full arguments by the stored row's id.
    assert isinstance(call["call_id"], int)


# (iv) The full arguments behind "too large to review here": Tool calls detail.

DETAIL = "/agentcc/mcp/tool-calls/{}/"


def bearer(user):
    token = AuthToken.objects.create(
        user=user, auth_type=AuthTokenType.ACCESS.value, last_used_at=timezone.now()
    )
    return generate_encrypted_message({"user_id": str(user.pk), "id": str(token.pk)})


def through_auth(method, pk, user=None, organization=None):
    """The detail route on the production authentication path."""
    clear_workspace_context()
    route = DETAIL.format(pk)
    headers = {}
    if user is not None:
        headers["HTTP_AUTHORIZATION"] = f"Bearer {bearer(user)}"
    if organization is not None:
        headers["HTTP_X_ORGANIZATION_ID"] = str(organization.pk)
    request = getattr(APIRequestFactory(), method)(route, {}, format="json", **headers)
    match = resolve(route)
    request.resolver_match = match
    try:
        return match.func(request, *match.args, **match.kwargs)
    finally:
        clear_workspace_context()


@pytest.fixture
def explorer_on(settings):
    settings.AGENTCC_MCP_TOOL_CALL_EXPLORER_ENABLED = True


@pytest.fixture
def over_cap_call(organization, user):
    rec = approval(organization, TOO_MANY, tool="tool/run", **requested(2))
    # Held for approval, so not a refusal: since commit 19fbe7fe (refused calls
    # withhold their arguments) a denied, undispatched call with no approval
    # reference shows only the withheld marker.
    return stored_call(
        organization,
        rec,
        TOO_MANY,
        started_at=timezone.now() - timedelta(minutes=2),
        approval_id="apr_synthetic_over_cap",
        dispatched=False,
    )


def test_full_arguments_are_read_by_a_member(explorer_on, auth_client, over_cap_call):
    response = auth_client.get(DETAIL.format(over_cap_call.pk))
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["arguments"] == TOO_MANY
    for affordance in ("approvable", "approve", "decision", "args_hash", "actions"):
        assert affordance not in result
    assert set(result["outcomes"]) == {"attempts", "approval", "limits"}


def test_full_arguments_refuse_a_user_of_another_organization(
    explorer_on, organization, over_cap_call
):
    other, outsider = _org_with_owner("Option B outsider org")
    # Naming the call's organization: refused, it is not the outsider's.
    response = through_auth("get", over_cap_call.pk, outsider, organization)
    assert response.status_code == 403
    assert "y" * 1000 not in json.dumps(response.data)
    # In the outsider's own organization the call does not exist.
    response = through_auth("get", over_cap_call.pk, outsider, other)
    assert response.status_code == 404
    response = through_auth("get", over_cap_call.pk, outsider)
    assert response.status_code == 404


def test_full_arguments_refuse_an_unauthenticated_request(
    explorer_on, organization, over_cap_call
):
    response = through_auth("get", over_cap_call.pk, organization=organization)
    assert response.status_code in (401, 403)
    assert "y" * 1000 not in json.dumps(response.data)


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_full_arguments_are_read_only(explorer_on, auth_client, over_cap_call, method):
    before = AgentccToolCall.objects.get(pk=over_cap_call.pk).arguments
    response = getattr(auth_client, method)(
        DETAIL.format(over_cap_call.pk), {"decision": "approve"}, format="json"
    )
    assert response.status_code in (403, 405)
    assert AgentccToolCall.objects.get(pk=over_cap_call.pk).arguments == before
    assert AgentccMCPApproval.objects.count() == 0
