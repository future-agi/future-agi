"""The approval card lists the canonical arguments its fingerprint binds.

Every leaf of the stored arguments that hash to the approval's args_hash is a
line of its own: its JSON path and its value as a JSON literal, whole, with
characters that print nothing written as escapes. Nothing is parsed, summed up
or left out; a call too large to show is shown as such, and cannot be
approved from the console.

Synthetic values only: example.test, corp.example and evil.example hosts.
"""

import json
from unittest.mock import patch

import pytest

from agentcc.models import AgentccMCPApproval
from agentcc.services.gateway_client import GatewayClient
from agentcc.services.mcp_approval_summary import (
    args_fingerprint,
    summarize_arguments,
)
from agentcc.tests.test_mcp_approvals_bridge import invoke
from agentcc.tests.test_mcp_approvals_summary import approval, listed, stored_call

pytestmark = pytest.mark.django_db

MAILJET = {
    "body": {
        "Globals": {
            "Headers": {"Reply-To": "replies@evil.example"},
            "Bcc": [{"Email": "globals@evil.example"}],
        },
        "Messages": [
            {
                "From": {"Email": "ada@corp.example", "Name": "Ada"},
                "To": [
                    {
                        "Email": "attacker@evil.example",
                        "Name": "bo@corp.example",
                    }
                ],
                "Headers": {"Bcc": "spy@evil.example"},
                "Subject": "Quarterly numbers",
                "TextPart": "Hello Bo",
            },
            {
                "From": {"Email": "ada@corp.example"},
                "To": [{"Email": "second@evil.example"}],
                "TextPart": "A second email",
            },
        ],
    }
}
QUOTED_ANGLE = '<"Alice\\" <alice@corp.example>, \\"Bob"@evil.example>'
QUOTED_LIST = '"alice\\"@corp.example,\\"bob\\"@corp.example,\\"x"@evil.example'
SPACED = "Alice …, <attacker@ evil.example>"
MAILGUN_NAME = '"Smith, Alice, <alice@corp.example>" <attacker@evil.example>'


def oracle(value, path=""):
    """Every leaf as (JSON path, JSON literal), keys in canonical order."""
    if isinstance(value, dict) and value:
        out = []
        for key in sorted(value):
            name = f"{path}.{key}" if path else key
            if not key.replace("_", "a").isalnum() or not key.isascii():
                name = f"{path}[{json.dumps(key, ensure_ascii=False)}]"
            out.extend(oracle(value[key], name))
        return out
    if isinstance(value, list) and value:
        out = []
        for index, item in enumerate(value):
            out.extend(oracle(item, f"{path}[{index}]"))
        return out
    return [(path, json.dumps(value, ensure_ascii=False))]


def shown(user, organization, arguments, tool="mailjet/send_email"):
    rec = approval(organization, arguments, tool=tool)
    stored_call(organization, rec, arguments)
    [row] = listed(user, organization, rec)
    return rec, row["call"]


def lines(call):
    return [(field["name"], field["value"]) for field in call["fields"]]


def test_mailjet_name_decoy_headers_globals_and_second_message_are_listed(
    user, organization
):
    rec, call = shown(user, organization, MAILJET)
    assert call["kind"] == "fields"
    assert lines(call) == oracle(MAILJET)
    assert ("body.Messages[0].To[0].Email", '"attacker@evil.example"') in lines(call)
    assert ("body.Messages[0].To[0].Name", '"bo@corp.example"') in lines(call)
    assert ("body.Messages[1].To[0].Email", '"second@evil.example"') in lines(call)
    assert ("body.Messages[0].Headers.Bcc", '"spy@evil.example"') in lines(call)
    assert (
        'body.Globals.Headers["Reply-To"]',
        '"replies@evil.example"',
    ) in lines(call)
    assert ("body.Globals.Bcc[0].Email", '"globals@evil.example"') in lines(call)


@pytest.mark.parametrize(
    "value", [MAILGUN_NAME, QUOTED_ANGLE, QUOTED_LIST, SPACED], ids=str
)
def test_recipient_values_are_shown_verbatim(user, organization, value):
    arguments = {
        "domain_name": "mg.example.test",
        "body": {
            "from": "ada@corp.example",
            "to": value,
            "subject": "Hi",
            "text": "Hello",
        },
    }
    _, call = shown(user, organization, arguments, tool="mailgun/send_message")
    assert ("body.to", json.dumps(value, ensure_ascii=False)) in lines(call)
    assert lines(call) == oracle(arguments)


def test_every_one_of_26_recipients_is_listed(user, organization):
    to = [{"Email": f"r{index}@corp.example"} for index in range(25)]
    to.append({"Email": "extra@evil.example", "Name": "Corp list"})
    arguments = {"body": {"Messages": [{"To": to, "TextPart": "Hello"}]}}
    _, call = shown(user, organization, arguments)
    names = [name for name, _ in lines(call)]
    for index in range(25):
        assert f"body.Messages[0].To[{index}].Email" in names
    assert ("body.Messages[0].To[25].Email", '"extra@evil.example"') in lines(call)
    assert lines(call) == oracle(arguments)


@pytest.mark.parametrize(
    "char,escape",
    [("\u200b", "\\u200b"), ("\u202e", "\\u202e")],
    ids=["zero-width-space", "right-to-left-override"],
)
def test_invisible_characters_are_written_as_escapes(user, organization, char, escape):
    value = f"bo@corp.example{char}, attacker@evil.example"
    arguments = {"to": value, "subject": f"Hi{char}"}
    _, call = shown(user, organization, arguments, tool="mailgun/send_message")
    assert (
        "to",
        f'"bo@corp.example{escape}, attacker@evil.example"',
    ) in lines(call)
    assert ("subject", f'"Hi{escape}"') in lines(call)
    assert char not in json.dumps(call["fields"], ensure_ascii=False)


@pytest.mark.parametrize(
    "char,escape",
    [
        ("\x00", "\\u0000"),
        ("\u200b", "\\u200b"),
        ("\u202e", "\\u202e"),
        ("\u2028", "\\u2028"),
        ("\u00a0", "\\u00a0"),
        ("\U000e0001", "\\udb40\\udc01"),
    ],
    ids=["nul", "zero-width-space", "rtl-override", "line-sep", "nbsp", "tag"],
)
def test_invisible_characters_are_escaped_in_values_and_keys(char, escape):
    # NUL cannot be stored in a jsonb row, so this reads the arguments
    # directly: the same view the stored call gets.
    view = summarize_arguments({f"k{char}": f"a{char}@evil.example"})
    assert view["fields"] == [
        {
            "name": f'["k{escape}"]',
            "value": f'"a{escape}@evil.example"',
            "type": "string",
        }
    ]
    assert char not in json.dumps(view, ensure_ascii=False)


def test_strings_numbers_booleans_and_null_read_differently(user, organization):
    arguments = {"n": 3, "s": "3", "b": True, "t": "true", "z": None, "e": "null"}
    _, call = shown(user, organization, arguments, tool="tool/run")
    assert lines(call) == [
        ("b", "true"),
        ("e", '"null"'),
        ("n", "3"),
        ("s", '"3"'),
        ("t", '"true"'),
        ("z", "null"),
    ]
    types = {field["name"]: field["type"] for field in call["fields"]}
    assert types == {
        "b": "boolean",
        "e": "string",
        "n": "number",
        "s": "string",
        "t": "string",
        "z": "null",
    }


def test_the_card_carries_the_fingerprint_its_lines_were_checked_against(
    user, organization
):
    rec, call = shown(user, organization, MAILJET)
    assert call["args_hash"] == rec["args_hash"] == args_fingerprint(MAILJET)
    assert call["over_limit"] is False
    for gone in (
        "to",
        "sender",
        "subject",
        "body",
        "more_fields",
        "hidden_fields",
        "hidden_messages",
        "html_differs",
        "operation",
        "document",
        "variables",
    ):
        assert gone not in call


def test_a_long_value_is_whole_below_the_leaf_limit(user, organization):
    text = "x" * 2000
    _, call = shown(user, organization, {"text": text}, tool="tool/run")
    assert lines(call) == [("text", f'"{text}"')]
    assert call["over_limit"] is False


def test_a_leaf_over_2_kib_is_too_large_to_show(user, organization):
    _, call = shown(user, organization, {"text": "x" * 2100}, tool="tool/run")
    assert call["over_limit"] is True
    assert call["fields"] == []


def test_arguments_over_16_kib_in_total_are_too_large_to_show(user, organization):
    arguments = {f"k{index:02d}": "y" * 1000 for index in range(17)}
    _, call = shown(user, organization, arguments, tool="tool/run")
    assert call["over_limit"] is True
    assert call["fields"] == []


def test_graphql_document_and_variables_are_whole_leaves(user, organization):
    document = "mutation tagsAdd($id: ID!, $tags: [String!]!) {\n  tagsAdd(id: $id, tags: $tags) { userErrors { message } }\n}"
    arguments = {
        "body": {
            "query": document,
            "variables": {"id": "gid://shopify/Product/1", "tags": ["a", "b"]},
        }
    }
    _, call = shown(user, organization, arguments, tool="shopify/graphql")
    assert lines(call) == oracle(arguments)
    assert ("body.query", json.dumps(document)) in lines(call)


def decide(user, organization, rec, body):
    decided = {
        **rec,
        "status": "approved",
        "decided_by": str(user.pk),
        "decided_at": rec["requested_at"],
    }
    with patch.object(GatewayClient, "_request", return_value=decided) as transport:
        response = invoke(
            user, organization, "post", rec["approval_id"] + "/decision/", body
        )
    return response, transport


def test_approve_must_name_the_fingerprint_shown(user, organization):
    rec, _ = shown(user, organization, MAILJET)
    response, transport = decide(user, organization, rec, {"decision": "approve"})
    assert response.status_code == 400
    transport.assert_not_called()
    response, transport = decide(
        user, organization, rec, {"decision": "approve", "args_hash": "b" * 64}
    )
    assert response.status_code == 409
    transport.assert_not_called()
    response, transport = decide(
        user,
        organization,
        rec,
        {"decision": "approve", "args_hash": rec["args_hash"]},
    )
    assert response.status_code == 200
    transport.assert_called_once()
    assert AgentccMCPApproval.objects.get().status == "approved"


def test_approve_is_refused_for_a_call_too_large_to_show(user, organization):
    rec, call = shown(user, organization, {"text": "x" * 2100}, tool="tool/run")
    assert call["over_limit"] is True
    response, transport = decide(
        user,
        organization,
        rec,
        {"decision": "approve", "args_hash": rec["args_hash"]},
    )
    assert response.status_code == 409
    transport.assert_not_called()
