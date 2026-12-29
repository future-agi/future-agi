"""An email-address value is shown whole on the approval card.

A value under a key named for an email address (a schema's format: email
field, such as ``email``, ``user_email`` or ``replyToEmail``) can hold several
addresses, and display names, in one string. The card shows the string whole
as its JSON literal, never an excerpt cut short, so a display name reads as
the text it is, beside the address it is not.

Synthetic values only: example.test, corp.example and evil.example hosts.
"""

import json

import pytest

from agentcc.services.mcp_approval_summary import summarize_arguments
from agentcc.tests.test_mcp_approvals_summary_addresses import (
    assert_accounted,
    shown,
    values,
)

ATTACKER = "attacker@evil.example"
DECOY = "ceo@corp.example"
MANY = [f"member{i:02d}.of.the.review.list@example.test" for i in range(6)]
NAMED = ", ".join(f"Member Number {i} <{a}>" for i, a in enumerate(MANY))


def assert_every_address_whole(summary, wanted):
    text = shown(summary)
    for address in wanted:
        assert address in text, (address, text)
    for line in values(summary):
        assert "…" not in line, line


@pytest.mark.parametrize("key", ["email", "user_email", "replyToEmail"])
def test_a_long_email_value_lists_every_address_whole(key):
    summary = summarize_arguments({key: ", ".join(MANY)})
    assert_every_address_whole(summary, MANY)


def test_a_long_email_value_with_display_names_lists_every_address_whole():
    summary = summarize_arguments({"contact": {"email": NAMED}})
    assert_every_address_whole(summary, MANY)


def test_an_email_value_beside_the_email_card_lists_every_address_whole():
    arguments = {
        "to": "to@example.test",
        "subject": "Hi",
        "text": "Hello",
        "notify_email": ", ".join(MANY),
    }
    summary = summarize_arguments(arguments)
    assert_every_address_whole(summary, ["to@example.test", *MANY])


@pytest.mark.parametrize(
    "value",
    [
        f'"{DECOY}" <{ATTACKER}>',
        f'"{DECOY}" <{ATTACKER}>, ' + ", ".join(MANY),
    ],
)
def test_a_display_name_in_an_email_value_is_flagged_not_listed(value):
    # Shown as sent: the quoted name and the address beside it, whole.
    arguments = {"email": value}
    summary = summarize_arguments(arguments)
    assert ("email", json.dumps(value)) in [
        (f["name"], f["value"]) for f in summary["fields"]
    ]
    assert_accounted(summary, arguments, [ATTACKER, DECOY])


def test_a_display_name_in_an_email_value_not_shown_is_flagged_not_listed():
    contacts = [{"email": f'"{DECOY}" <{ATTACKER}>', "note": "x" * 200}]
    arguments = {"contacts": contacts}
    summary = summarize_arguments(arguments)
    assert ("contacts[0].email", json.dumps(contacts[0]["email"])) in [
        (f["name"], f["value"]) for f in summary["fields"]
    ]
    assert_accounted(summary, arguments, [ATTACKER, DECOY])


@pytest.mark.parametrize("value", [True, "yes", 3, None])
def test_an_email_named_value_without_an_address_is_shown_as_sent(value):
    arguments = {
        "to": "to@example.test",
        "subject": "Hi",
        "text": "Hello",
        "send_email": value,
    }
    summary = summarize_arguments(arguments)
    assert summary["kind"] == "fields", summary
    # As its JSON literal: a string quoted, anything else not.
    assert ("send_email", json.dumps(value)) in [
        (f["name"], f["value"]) for f in summary["fields"]
    ]
    assert_accounted(summary, arguments, ["to@example.test"])
