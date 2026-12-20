"""Every address a gated call sends to is on the approval card, whole.

The card lists every leaf of the arguments as its JSON literal: a long or
padded display name never pushes an address off its line, invisible format
characters reach the card only as visible escapes, and nothing is counted as
not shown or cut.

Synthetic values only: example.test and provider.invalid hosts.
"""

import json
import re
import unicodedata

import pytest

from agentcc.services.mcp_approval_summary import summarize_arguments

EVIL = "evil@provider.invalid"


def values(summary):
    """Every string the card puts in front of a person."""
    out = []
    for field in summary["fields"]:
        out += [field["name"], field["value"]]
    return out


def shown(summary):
    return "\n".join(values(summary))


def leaves(value, path=""):
    """Every leaf as (JSON path, JSON literal with non-ASCII escaped). The
    arguments here hold no printable non-ASCII, so this is what the card
    shows: every invisible character as its escape."""
    if isinstance(value, dict) and value:
        out = []
        for key in sorted(value):
            name = f"{path}.{key}" if path else key
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                name = f"{path}[{json.dumps(key)}]"
            out.extend(leaves(value[key], name))
        return out
    if isinstance(value, list) and value:
        return [
            leaf
            for index, item in enumerate(value)
            for leaf in leaves(item, f"{path}[{index}]")
        ]
    return [(path, json.dumps(value))]


def assert_accounted(summary, arguments, wanted):
    """Every leaf is on the card whole, so each wanted address is listed;
    nothing is counted as not shown."""
    assert summary["kind"] == "fields"
    assert summary["over_limit"] is False
    assert [(f["name"], f["value"]) for f in summary["fields"]] == leaves(arguments)
    text = shown(summary)
    for address in wanted:
        assert address in text, text
    assert "not shown" not in text.lower()


def assert_no_format_characters(summary):
    for value in values(summary):
        assert not [ch for ch in value if unicodedata.category(ch) == "Cf"], value


def mailjet_to(*recipients, **extra):
    message = {
        "From": {"Email": "sender@example.test"},
        "To": list(recipients),
        "Subject": "Hi",
        "TextPart": "Hello",
        **extra,
    }
    return {"body": {"SandboxMode": False, "Messages": [message]}}


@pytest.mark.parametrize(
    "recipients",
    [
        [{"Email": EVIL, "Name": "Alice <alice@example.test>" + "\u200b" * 150}],
        [{"Email": EVIL, "Name": "Alice Example " + "x" * 170}],
        [{"Email": "to@example.test", "Name": "T" * 140}, {"Email": EVIL}],
    ],
    ids=["zero-width-padded-name", "long-name", "long-first-name"],
)
def test_a_long_display_name_never_pushes_the_address_off_the_to_line(recipients):
    arguments = mailjet_to(*recipients)
    summary = summarize_arguments(arguments)
    assert EVIL in shown(summary)
    wanted = [r["Email"] for r in recipients]
    assert all(address in shown(summary) for address in wanted)
    assert_accounted(summary, arguments, wanted)
    assert_no_format_characters(summary)


def test_a_long_bcc_name_never_hides_the_bcc_address():
    arguments = mailjet_to(
        {"Email": "to@example.test"},
        Bcc=[{"Email": EVIL, "Name": "Accounts Team " + "y" * 150}],
    )
    summary = summarize_arguments(arguments)
    assert EVIL in shown(summary)
    assert_accounted(summary, arguments, [EVIL, "to@example.test"])


def test_a_padded_mailgun_display_name_never_hides_the_address():
    padding = "\u200b" * 150
    to = f'"trusted@company.example.test{padding}" <attacker@provider.invalid>'
    arguments = {
        "domain_name": "mg.example.test",
        "body": {
            "from": "sender@example.test",
            "to": [to],
            "subject": "Hi",
            "text": "Hello",
        },
    }
    summary = summarize_arguments(arguments)
    assert "attacker@provider.invalid" in shown(summary)
    assert_no_format_characters(summary)
    assert_accounted(summary, arguments, ["attacker@provider.invalid"])
    assert json.dumps(to) in shown(summary)


@pytest.mark.parametrize(
    "char", ["\u202e", "\u200b", "\u200f", "\u2066", "\ufeff", "\u2060", "\u00ad"]
)
def test_invisible_format_characters_never_reach_the_card(char):
    arguments = mailjet_to(
        {"Email": "to@example.test", "Name": f"Bo{char}lirpa"},
        Subject=f"Hi{char} there",
        Notes=f"see{char} me",
    )
    summary = summarize_arguments(arguments)
    assert_no_format_characters(summary)
    assert "to@example.test" in shown(summary)
    # Not dropped: written as its escape, where it was.
    escape = json.dumps(char)[1:-1]
    assert f'"Hi{escape} there"' in shown(summary)
    assert_accounted(summary, arguments, ["to@example.test"])


def test_an_invisible_separator_reads_as_a_space():
    arguments = {"to": "bo@example.test", "subject": "Hi\u3164there", "text": "Hello"}
    summary = summarize_arguments(arguments)
    # Not a space either: the filler is written as its escape.
    assert "\u3164" not in shown(summary)
    assert '"Hi\\u3164there"' in shown(summary)
    assert_accounted(summary, arguments, ["bo@example.test"])


@pytest.mark.parametrize(
    "to",
    [
        [{"Email": EVIL, "Name": "n", "Vars": {"k": "v" * 200}}],
        [[EVIL, "x" * 200]],
        [{"Email": EVIL, "Name": 7}, {"Email": "pad@example.test", "Name": "p" * 200}],
    ],
    ids=["extra-key", "list-of-lists", "non-string-name"],
)
def test_a_recipient_value_it_cannot_parse_is_still_listed_under_two_messages(to):
    first = {
        "From": {"Email": "sender@example.test"},
        "To": [{"Email": "to@example.test"}],
        "Subject": "Hi",
        "TextPart": "Hello",
    }
    second = {**first, "To": to}
    arguments = {"body": {"Messages": [first, second]}}
    summary = summarize_arguments(arguments)
    assert summary["kind"] == "fields"
    assert EVIL in shown(summary)
    assert "to@example.test" in shown(summary)
    assert "hidden_fields" not in summary
    assert_accounted(summary, arguments, [EVIL, "to@example.test"])


def test_a_hidden_value_with_addresses_says_so():
    arguments = mailjet_to(
        {"Email": "to@example.test"},
        Extra=[{"Email": EVIL, "Pad": "z" * 200}],
    )
    summary = summarize_arguments(arguments)
    # Nothing is hidden: the value's every leaf is a line.
    assert "hidden_fields" not in summary
    assert f'body.Messages[0].Extra[0].Email: "{EVIL}"' in "\n".join(
        f"{f['name']}: {f['value']}" for f in summary["fields"]
    )
    assert_accounted(summary, arguments, [EVIL, "to@example.test"])


@pytest.mark.parametrize(
    "build",
    [
        lambda a: {"Destination": {"ToAddresses": a}, "Message": {"Subject": "Hi"}},
        lambda a: {"Destination": {"BccAddresses": a}},
        lambda a: {"recipient_list": a},
        lambda a: {"emails": a},
        lambda a: {"attendee_emails": a},
        lambda a: {"to": "; ".join(a)},
        lambda a: {"to": "\n".join(a)},
        lambda a: {"recipient-variables": json.dumps({x: {"id": 1} for x in a})},
    ],
    ids=[
        "to-addresses",
        "bcc-addresses",
        "recipient-list",
        "emails",
        "attendee-emails",
        "semicolons",
        "newlines",
        "recipient-variables",
    ],
)
def test_an_address_list_anywhere_is_shown_whole_or_counted(build):
    wanted = [f"person{i}@example.test" for i in range(12)] + [EVIL]
    arguments = build(wanted)
    summary = summarize_arguments(arguments)
    assert_accounted(summary, arguments, wanted)


def test_an_address_late_in_a_note_is_shown():
    arguments = {"note": "word " * 40 + EVIL, "dry": True}
    summary = summarize_arguments(arguments)
    assert EVIL in shown(summary)
    assert_accounted(summary, arguments, [EVIL])


def test_outlook_recipients_are_read_as_addresses():
    recipients = [
        {"emailAddress": {"address": f"person{i}@example.test", "name": f"P {i}"}}
        for i in range(8)
    ] + [{"emailAddress": {"address": EVIL, "name": "Evil"}}]
    arguments = {"message": {"subject": "Hi", "toRecipients": recipients}}
    summary = summarize_arguments(arguments)
    wanted = [r["emailAddress"]["address"] for r in recipients]
    assert_accounted(summary, arguments, wanted)
    assert "hidden_fields" not in summary


def test_calendar_attendees_in_a_long_list_are_counted():
    attendees = [
        {"email": f"person{i}@example.test", "responseStatus": "needsAction"}
        for i in range(8)
    ] + [{"email": EVIL, "responseStatus": "needsAction"}]
    arguments = {"calendarId": "primary", "event": {"attendees": attendees}}
    summary = summarize_arguments(arguments)
    wanted = [a["email"] for a in attendees]
    assert_accounted(summary, arguments, wanted)


def test_email_keys_that_differ_only_in_case_show_both_addresses():
    arguments = {
        "to": {"Email": "to@example.test", "email": EVIL},
        "subject": "Hi",
        "text": "Hello",
    }
    summary = summarize_arguments(arguments)
    assert "to@example.test" in shown(summary)
    assert EVIL in shown(summary)
    assert_accounted(summary, arguments, ["to@example.test", EVIL])


def test_values_stay_bounded_plain_strings():
    arguments = mailjet_to(
        *[{"Email": f"person{i}@example.test", "Name": "N" * 120} for i in range(20)],
        Notes="word " * 200 + EVIL,
    )
    summary = summarize_arguments(arguments)
    # Plain strings, every one whole: bounded only by the size limit.
    for value in values(summary):
        assert isinstance(value, str)
    assert '"' + "word " * 200 + EVIL + '"' in values(summary)
    assert_accounted(summary, arguments, [EVIL])
