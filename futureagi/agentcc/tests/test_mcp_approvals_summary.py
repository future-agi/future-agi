"""The approval list names what each request asks for, from the stored call.

Synthetic values only: example.test hosts and test- ids.
"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models import Organization
from agentcc.models import AgentccAPIKey, AgentccToolCall
from agentcc.services.gateway_client import GatewayClient
from agentcc.services.mcp_approval_summary import args_fingerprint
from agentcc.tests.test_mcp_approvals_bridge import invoke, record

pytestmark = pytest.mark.django_db

SEND = {
    "domain_name": "mg.example.test",
    "body": {
        "from": "Ada <ada@example.test>",
        "to": ["Bo <bo@example.test>", "cy@example.test"],
        "subject": "Quarterly numbers",
        "text": "Hello Bo,\nthe numbers are attached.",
        "o:testmode": "yes",
    },
}


def approval(organization, arguments, **changes):
    values = {
        "tool": "mailgun/send_message",
        "virtual_server_id": "mailgun",
        "agent_run_id": "test-run-1",
        "principal": {"kind": "key", "key_id": "test-key-1"},
        "args_hash": args_fingerprint(arguments),
    }
    values.update(changes)
    return record(organization, **values)


def stored_call(organization, rec, arguments, **changes):
    values = {
        "organization": organization,
        "event_id": f"test-call-{AgentccToolCall.objects.count() + 1}",
        "tool_call_id": "test-call",
        "started_at": timezone.now() - timedelta(seconds=1),
        "api_key_id": rec["principal"].get("key_id", ""),
        "principal_kind": rec["principal"]["kind"],
        "virtual_server_id": rec["virtual_server_id"],
        "server_id": rec["tool"].split("/")[0],
        "tool": rec["tool"].replace("/", "__"),
        "upstream_tool": rec["tool"].split("/")[1],
        "agent_run_id": rec.get("agent_run_id", ""),
        "agent_id": "test-mail-agent",
        "outcome": "denied",
        "error_code": "approval_required",
        "content_mode": "full",
        "arguments": arguments,
        **changes,
    }
    return AgentccToolCall.objects.create(**values)


def listed(user, organization, *rows):
    with patch.object(
        GatewayClient,
        "_request",
        return_value={"next_cursor": "", "approvals": list(rows)},
    ):
        response = invoke(user, organization)
    assert response.status_code == 200
    return response.data["result"]


def test_fingerprint_matches_the_gateway_canonical_form():
    # The hash Go's CanonicalApprovalArgs gives these arguments: sorted keys,
    # no spaces, <, > and & escaped, numbers as sent.
    arguments = {
        "domain_name": "mg.example.test",
        "body": {
            "to": ["Bo <bo@example.test>"],
            "from": "Ada & Co <ada@example.test>",
            "subject": "Héllo   line",
            "text": '<script>alert(1)</script>\nHi\t"there"',
            "o:testmode": True,
            "n": 3,
            "f": 1.5,
            "z": None,
        },
    }
    assert (
        args_fingerprint(arguments)
        == "631721443e4f5a3012e676afb3e382f708f290b7c4336b3be7e2b770a51ae50d"
    )


def test_email_summary_joins_the_stored_call_and_names_the_requester(
    user, organization
):
    AgentccAPIKey.objects.create(
        gateway_key_id="test-key-1",
        name="Mail agent key",
        organization=organization,
        user=user,
    )
    rec = approval(organization, SEND)
    stored = stored_call(organization, rec, SEND)
    [row] = listed(user, organization, rec)
    # Every leaf of the arguments the fingerprint binds, as JSON literals.
    assert row["call"] == {
        "recorded": True,
        "reason": "recorded",
        "call_id": stored.pk,
        "kind": "fields",
        "args_hash": rec["args_hash"],
        "over_limit": False,
        "approvable": True,
        "size": row["call"]["size"],
        "fields": [
            {
                "name": "body.from",
                "value": '"Ada <ada@example.test>"',
                "type": "string",
            },
            {"name": 'body["o:testmode"]', "value": '"yes"', "type": "string"},
            {"name": "body.subject", "value": '"Quarterly numbers"', "type": "string"},
            {
                "name": "body.text",
                "value": '"Hello Bo,\\nthe numbers are attached."',
                "type": "string",
            },
            {"name": "body.to[0]", "value": '"Bo <bo@example.test>"', "type": "string"},
            {"name": "body.to[1]", "value": '"cy@example.test"', "type": "string"},
            {"name": "domain_name", "value": '"mg.example.test"', "type": "string"},
        ],
    }
    assert row["call"]["size"] == sum(
        len(field["name"].encode()) + len(field["value"].encode())
        for field in row["call"]["fields"]
    )
    assert row["requested_by"] == {
        "key_name": "Mail agent key",
        "key_owner": "Test User",
        "agent_name": "test-mail-agent",
    }


def test_other_tools_list_their_arguments_as_name_value_text(user, organization):
    arguments = {"body": {"email": "bo@example.test", "tag": "walk"}, "dry": False}
    rec = approval(organization, arguments, tool="activecampaign/create_contact")
    stored_call(organization, rec, arguments)
    [row] = listed(user, organization, rec)
    assert row["call"]["kind"] == "fields"
    # In the canonical (sorted) key order, whatever order jsonb keeps.
    assert row["call"]["fields"] == [
        {"name": "body.email", "value": '"bo@example.test"', "type": "string"},
        {"name": "body.tag", "value": '"walk"', "type": "string"},
        {"name": "dry", "value": "false", "type": "boolean"},
    ]


def test_long_values_are_shown_whole(user, organization):
    arguments = {
        "body": {
            "to": "bo@example.test",
            "subject": "s" * 400,
            "text": "word " * 300,
        }
    }
    arguments["many"] = {f"k{i}": i for i in range(12)}  # type: ignore[misc]
    rec = approval(organization, arguments)
    stored_call(organization, rec, arguments)
    [row] = listed(user, organization, rec)
    fields = {field["name"]: field["value"] for field in row["call"]["fields"]}
    assert fields["body.text"] == '"' + "word " * 300 + '"'
    assert fields["body.subject"] == '"' + "s" * 400 + '"'
    # Every one of the twelve nested values, none counted as hidden.
    assert {name: fields[name] for name in fields if name.startswith("many.")} == {
        f"many.k{i}": str(i) for i in range(12)
    }
    assert "…" not in str(row["call"])


def test_markup_in_a_body_comes_back_as_plain_text(user, organization):
    body = '<script>alert("x")</script><b>Hi</b> & bye'
    arguments = {"body": {"to": "bo@example.test", "subject": "<i>S</i>", "text": body}}
    rec = approval(organization, arguments)
    stored_call(organization, rec, arguments)
    [row] = listed(user, organization, rec)
    # The same characters, as a JSON literal: neither escaped as HTML nor
    # interpreted.
    fields = {field["name"]: field["value"] for field in row["call"]["fields"]}
    assert fields["body.text"] == '"<script>alert(\\"x\\")</script><b>Hi</b> & bye"'
    assert fields["body.subject"] == '"<i>S</i>"'
    assert all(isinstance(value, str) for value in row["requested_by"].values())


def test_no_stored_arguments_says_so_and_invents_nothing(user, organization):
    rec = approval(organization, SEND)
    # A new request's call may still be on its way from the gateway.
    [row] = listed(user, organization, rec)
    assert row["call"] == {
        "recorded": False,
        "reason": "awaiting_record",
        "approvable": False,
    }

    stored_call(organization, rec, None, content_mode="metadata")
    [row] = listed(user, organization, rec)
    assert row["call"] == {
        "recorded": False,
        "reason": "not_recorded",
        "approvable": False,
    }


def test_arguments_that_do_not_hash_to_the_fingerprint_are_not_shown(
    user, organization
):
    rec = approval(organization, SEND)
    redacted = {**SEND, "body": {**SEND["body"], "to": ["[REDACTED]"]}}  # type: ignore[dict-item]
    stored_call(organization, rec, redacted)
    [row] = listed(user, organization, rec)
    assert row["call"] == {
        "recorded": False,
        "reason": "not_matched",
        "approvable": False,
    }


def test_another_organizations_call_is_never_joined(user, organization):
    other = Organization.objects.create(name="Other test org")
    rec = approval(organization, SEND)
    stored_call(other, rec, SEND)
    [row] = listed(user, organization, rec)
    assert row["call"] == {
        "recorded": False,
        "reason": "awaiting_record",
        "approvable": False,
    }


def test_decided_by_names_the_person_and_not_a_former_member(user, organization):
    decided = timezone.now().isoformat()
    rec = approval(
        organization,
        SEND,
        status="denied",
        decided_by=str(user.pk),
        decided_at=decided,
    )
    [row] = listed(user, organization, rec)
    assert row["decided_by_name"] == "Test User"

    user.name = ""
    user.save(update_fields=["name"])
    [row] = listed(user, organization, rec)
    assert row["decided_by_name"] == user.email

    # A decider who is no longer a member (or was deleted) is not named; the
    # console says "Former member".
    other = approval(
        organization,
        {"x": 1},
        approval_id="sealed_" + "b" * 300,
        status="denied",
        decided_by="00000000-0000-4000-8000-000000000000",
        decided_at=decided,
    )
    rows = {row["approval_id"]: row for row in listed(user, organization, other)}
    assert "decided_by_name" not in rows[other["approval_id"]]


def test_used_approval_links_the_retried_call_and_its_message_id(user, organization):
    decided = timezone.now() - timedelta(seconds=30)
    rec = approval(
        organization,
        SEND,
        status="used",
        decided_by=str(user.pk),
        decided_at=decided.isoformat(),
        requested_at=(decided - timedelta(seconds=30)).isoformat(),
    )
    stored_call(organization, rec, SEND, started_at=decided - timedelta(seconds=31))
    sent = stored_call(
        organization,
        rec,
        SEND,
        outcome="success",
        error_code="",
        started_at=decided + timedelta(seconds=5),
        result={
            "content": [
                {
                    "type": "text",
                    "text": '{"id": "<test-1@mg.example.test>", "message": "Queued. Thank you."}',
                }
            ]
        },
    )
    [row] = listed(user, organization, rec)
    assert row["used_call"] == {
        "call_id": sent.pk,
        "outcome": "success",
        "recorded": True,
        "message_id": "<test-1@mg.example.test>",
        "summary": "Queued. Thank you.",
    }


def test_used_call_without_stored_content_says_the_result_was_not_recorded(
    user, organization
):
    decided = timezone.now() - timedelta(seconds=30)
    rec = approval(
        organization,
        SEND,
        status="used",
        decided_by=str(user.pk),
        decided_at=decided.isoformat(),
    )
    sent = stored_call(
        organization,
        rec,
        SEND,
        outcome="success",
        error_code="",
        started_at=decided + timedelta(seconds=5),
    )
    [row] = listed(user, organization, rec)
    assert row["used_call"] == {
        "call_id": sent.pk,
        "outcome": "success",
        "recorded": False,
    }
