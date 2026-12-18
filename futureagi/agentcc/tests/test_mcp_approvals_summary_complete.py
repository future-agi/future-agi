"""The approval card never hides part of a gated call.

Approving releases every argument the agent sent, so the card lists every
leaf of them: there is no email card, no "Not shown" count and no "and N
more". Recipients wherever they sit (a second message, Reply-To, headers) are
lines like any other value.

Synthetic values only: example.test and provider.invalid hosts.
"""

import json

import pytest

from agentcc.services.mcp_approval_summary import (
    args_fingerprint,
    summarize_arguments,
)
from agentcc.tests.test_mcp_approvals_fields_view import oracle


def message(to="bo@example.test", **changes):
    values = {
        "From": {"Email": "ada@example.test", "Name": "Ada"},
        "To": [{"Email": to}],
        "Subject": "Quarterly numbers",
        "TextPart": "Hello Bo, the numbers are attached.",
    }
    values.update(changes)
    return values


def mailjet(*messages):
    return {"body": {"Messages": list(messages)}}


def shown(summary):
    """Everything the card puts in front of a person, as one string."""
    return "\n".join(f"{f['name']}: {f['value']}" for f in summary["fields"])


def whole(arguments, summary):
    """The card lists every leaf of the arguments, each whole."""
    assert summary["kind"] == "fields"
    assert summary["over_limit"] is False
    assert [(f["name"], f["value"]) for f in summary["fields"]] == oracle(arguments)
    for gone in ("hidden_messages", "hidden_fields", "more_fields", "html_differs"):
        assert gone not in summary
    assert "Not shown" not in shown(summary)


def test_one_mailjet_message_is_an_email_card_that_counts_it():
    # No email card: one message is listed leaf by leaf, like any call.
    arguments = mailjet(message())
    summary = summarize_arguments(arguments)
    whole(arguments, summary)
    assert 'body.Messages[0].To[0].Email: "bo@example.test"' in shown(summary)
    assert 'body.Messages[0].From.Name: "Ada"' in shown(summary)


def test_a_second_mailjet_message_refuses_the_email_card_and_says_so():
    arguments = mailjet(message(), message(to="mallory@provider.invalid"))
    summary = summarize_arguments(arguments)
    # Both messages, every leaf of each, nothing counted as not shown.
    whole(arguments, summary)
    assert "bo@example.test" in shown(summary)
    assert 'body.Messages[1].To[0].Email: "mallory@provider.invalid"' in shown(summary)


@pytest.mark.parametrize(
    "changes",
    [
        {"ReplyTo": {"Email": "mallory@provider.invalid"}},
        {
            "TemplateLanguage": True,
            "TemplateErrorReporting": {
                "Email": "mallory@provider.invalid",
                "Name": "Ops",
            },
        },
        {"Headers": {"Reply-To": "mallory@provider.invalid"}},
        {"Sender": {"Email": "mallory@provider.invalid"}},
    ],
    ids=["reply-to", "template-error-reporting", "headers", "sender"],
)
def test_a_recipient_outside_to_is_shown(changes):
    arguments = mailjet(message(**changes))
    summary = summarize_arguments(arguments)
    whole(arguments, summary)
    assert "mallory@provider.invalid" in shown(summary)


def test_recipients_are_never_behind_and_n_more():
    body = message(ReplyTo={"Email": "mallory@provider.invalid"})
    body.update({f"CustomField{i}": f"value {i}" for i in range(12)})
    arguments = mailjet(body)
    summary = summarize_arguments(arguments)
    whole(arguments, summary)
    assert "mallory@provider.invalid" in shown(summary)

    arguments = {f"option_{i}": i for i in range(12)}
    arguments["notify"] = "mallory@provider.invalid"
    summary = summarize_arguments(arguments)
    whole(arguments, summary)
    assert "mallory@provider.invalid" in shown(summary)


def test_a_long_address_list_is_listed_whole_in_the_fields_view():
    to = [f"person{i}@example.test" for i in range(30)]
    arguments = {"body": {"to": to, "subject": "Hi", "text": "Hello"}}
    summary = summarize_arguments(arguments)
    # Every address on a line of its own: never "and N more".
    whole(arguments, summary)
    for index, address in enumerate(to):
        assert f'body.to[{index}]: "{address}"' in shown(summary)


def test_html_that_differs_from_the_text_is_flagged():
    # Not flagged but shown: the HTML part is a whole line beside the text.
    html = '<p>Hello Bo</p><img src="https://provider.invalid/p.gif">'
    arguments = {
        "domain_name": "mg.example.test",
        "body": {
            "from": "ada@example.test",
            "to": ["bo@example.test"],
            "subject": "Hi",
            "text": "Hello Bo",
            "html": html,
        },
    }
    summary = summarize_arguments(arguments)
    whole(arguments, summary)
    assert {"name": "body.html", "value": json.dumps(html), "type": "string"} in (
        summary["fields"]
    )


def test_mailjet_html_part_that_differs_is_flagged():
    arguments = mailjet(message(HTMLPart="<p>Reply to provider.invalid</p>"))
    summary = summarize_arguments(arguments)
    whole(arguments, summary)
    assert 'body.Messages[0].HTMLPart: "<p>Reply to provider.invalid</p>"' in shown(
        summary
    )


def test_a_nested_value_it_cannot_show_is_counted():
    # Nothing is counted as not shown: a nested value is listed leaf by leaf.
    attachment = {
        "Filename": "numbers.csv",
        "ContentType": "text/csv",
        "Base64Content": "QUJD" * 100,
    }
    arguments = mailjet(message(Attachments=[attachment]))
    summary = summarize_arguments(arguments)
    whole(arguments, summary)
    assert f'body.Messages[0].Attachments[0].Base64Content: "{"QUJD" * 100}"' in shown(
        summary
    )

    arguments = {"rows": [{"id": "x" * 400}], "dry": True}
    summary = summarize_arguments(arguments)
    whole(arguments, summary)
    assert summary["fields"][0] == {"name": "dry", "value": "true", "type": "boolean"}


def test_recipients_in_two_places_refuse_the_email_card():
    arguments = {"to": "mallory@provider.invalid", **mailjet(message())}
    summary = summarize_arguments(arguments)
    whole(arguments, summary)
    assert 'to: "mallory@provider.invalid"' in shown(summary)
    assert "bo@example.test" in shown(summary)


@pytest.mark.django_db
def test_a_recorded_call_names_its_tool_call_row(user, organization):
    from agentcc.tests.test_mcp_approvals_summary import (
        SEND,
        approval,
        listed,
        stored_call,
    )

    rec = approval(organization, SEND)
    assert rec["args_hash"] == args_fingerprint(SEND)
    row = stored_call(organization, rec, SEND)
    [result] = listed(user, organization, rec)
    assert result["call"]["call_id"] == row.pk
