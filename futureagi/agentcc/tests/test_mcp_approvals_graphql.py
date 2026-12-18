"""Approval-gated GraphQL calls (Shopify's mutation) show what they would run:
the whole document and every variable, each a line of the fields view. A
request whose call has not reached the console yet says so instead of
saying its arguments were not recorded.

Synthetic values only: example.test hosts and test- ids.
"""

import json
from datetime import timedelta

import pytest
from django.utils import timezone

from agentcc.services.mcp_approval_summary import (
    args_fingerprint,
    summarize_arguments,
)
from agentcc.tests.test_mcp_approvals_summary import approval, listed, stored_call

pytestmark = pytest.mark.django_db

MUTATION = (
    "mutation tagsAdd($id: ID!, $tags: [String!]!) {\n"
    "  tagsAdd(id: $id, tags: $tags) { node { id } userErrors { field message } }\n"
    "}"
)
SHOPIFY = {
    "body": {
        "query": MUTATION,
        "variables": {
            "id": "gid://shopify/Product/1001",
            "tags": ["walk-r4", "<b>&é</b>"],
            "price": 1.5,
            "n": 1000,
        },
    }
}
TOOL = "shopify/shopify_graphql_mutation"


def test_the_gateway_fingerprint_of_a_shopify_mutation_matches():
    # The ArgsHash the gateway's CanonicalApprovalArgs gave these arguments
    # on a recorded shopify_graphql_mutation call (content mode full): the
    # stored arguments hash to it, so the card can show them.
    assert (
        args_fingerprint(SHOPIFY)
        == "2b69b251db2ad659b35f9251c7f73ad623415c3d9f373adca3771f3dbae8cdc7"
    )


def test_a_new_request_whose_call_is_not_stored_yet_says_it_is_on_its_way(
    user, organization
):
    # Round 3: the approval is listed from the gateway at once, while its
    # call's row arrives seconds later through the log webhook. Until then
    # the card said the arguments "were not recorded" and to turn on full
    # content capture, though they were recorded.
    rec = approval(organization, SHOPIFY, tool=TOOL)
    [row] = listed(user, organization, rec)
    assert row["call"] == {
        "recorded": False,
        "reason": "awaiting_record",
        "approvable": False,
    }

    stored_call(organization, rec, SHOPIFY)
    [row] = listed(user, organization, rec)
    assert row["call"]["recorded"] is True
    assert row["call"]["kind"] == "fields"


def test_an_old_request_with_no_stored_call_says_it_was_not_recorded(
    user, organization
):
    asked = timezone.now() - timedelta(minutes=2)
    rec = approval(
        organization,
        SHOPIFY,
        tool=TOOL,
        requested_at=asked.isoformat(),
        expires_at=(asked + timedelta(minutes=15)).isoformat(),
    )
    [row] = listed(user, organization, rec)
    assert row["call"] == {
        "recorded": False,
        "reason": "not_recorded",
        "approvable": False,
    }


def test_a_stored_call_without_content_is_not_recorded_at_once(user, organization):
    rec = approval(organization, SHOPIFY, tool=TOOL)
    stored_call(organization, rec, None, content_mode="metadata")
    [row] = listed(user, organization, rec)
    assert row["call"] == {
        "recorded": False,
        "reason": "not_recorded",
        "approvable": False,
    }


def test_a_shopify_mutation_shows_its_operation_document_and_variables(
    user, organization
):
    rec = approval(organization, SHOPIFY, tool=TOOL)
    stored_call(organization, rec, SHOPIFY)
    [row] = listed(user, organization, rec)
    call = row["call"]
    assert call["reason"] == "recorded"
    assert call["kind"] == "fields"
    assert call["args_hash"] == rec["args_hash"]
    # The whole document (its line breaks escaped, never collapsed) and every
    # variable as its own line. Markup stays the same characters, as text:
    # never escaped as HTML nor interpreted (the console renders it as text).
    assert [(f["name"], f["value"], f["type"]) for f in call["fields"]] == [
        ("body.query", json.dumps(MUTATION), "string"),
        ("body.variables.id", '"gid://shopify/Product/1001"', "string"),
        ("body.variables.n", "1000", "number"),
        ("body.variables.price", "1.5", "number"),
        ("body.variables.tags[0]", '"walk-r4"', "string"),
        ("body.variables.tags[1]", '"<b>&é</b>"', "string"),
    ]


def test_a_long_document_and_variables_are_truncated_and_text_only():
    # Not truncated: whole, as text, with control characters escaped.
    document = (
        "mutation productCreate($product: ProductCreateInput!) {\n"
        + "  productCreate(product: $product) { product { id } }\n" * 30
        + "}\x00\x07"
    )
    arguments = {
        "body": {
            "query": document,
            "variables": {
                "product": {"title": "Hat " * 100, "tags": ["a"] * 50},
                **{f"v{i}": i for i in range(10)},
            },
        },
        "shop": "walk-shop.example.test",
    }
    summary = summarize_arguments(arguments)
    assert summary["kind"] == "fields"
    assert summary["over_limit"] is False
    lines = {f["name"]: f["value"] for f in summary["fields"]}
    assert lines["body.query"] == json.dumps(document)
    assert "\\u0000\\u0007" in lines["body.query"]
    assert "\x00" not in lines["body.query"]
    assert lines["body.variables.product.title"] == json.dumps("Hat " * 100)
    assert [f"body.variables.product.tags[{i}]" for i in range(50)] == [
        name for name in lines if name.startswith("body.variables.product.tags")
    ]
    assert [lines[f"body.variables.v{i}"] for i in range(10)] == [
        str(i) for i in range(10)
    ]
    assert lines["shop"] == '"walk-shop.example.test"'


def test_an_anonymous_query_and_an_operation_name_are_read():
    # Shown as sent: the document, the operation name and the variables
    # string, each whole (a variables string is not parsed).
    summary = summarize_arguments({"query": "{ shop { name } }"})
    assert summary["fields"] == [
        {"name": "query", "value": '"{ shop { name } }"', "type": "string"}
    ]
    arguments = {
        "body": {
            "query": "# a note\nmutation {\n tagsAdd(id: 1) { node { id } } }",
            "operationName": "AddTags",
            "variables": '{"id": "gid://shopify/Product/1"}',
        }
    }
    summary = summarize_arguments(arguments)
    assert [(f["name"], f["value"]) for f in summary["fields"]] == [
        ("body.operationName", '"AddTags"'),
        ("body.query", json.dumps(arguments["body"]["query"])),
        ("body.variables", json.dumps(arguments["body"]["variables"])),
    ]


def test_a_search_query_is_not_read_as_graphql():
    summary = summarize_arguments({"query": "mutation testing tips", "limit": 3})
    assert summary["kind"] == "fields"
