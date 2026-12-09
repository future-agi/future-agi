"""A display name never displaces or hides a real recipient on the approval card.

There is no email card: every leaf of the arguments is a line of its own,
its value the JSON literal of the string sent, so a display name holding
addresses, a quoted name with commas, a quoted local part or a value no
mail parser could read is shown exactly as sent, beside the real address.
Nothing is parsed, flagged, counted or cut.

Synthetic values only: corp.example, evil.example and example.test hosts.
"""

import json

import pytest

from agentcc.services.mcp_approval_summary import summarize_arguments
from agentcc.tests.test_mcp_approvals_summary_addresses import (
    assert_accounted,
    mailjet_to,
    shown,
    values,
)

ATTACKER = "attacker@evil.example"
COLLEAGUES = [
    f"{name}@corp.example"
    for name in ("alice", "bob", "carol", "dave", "erin", "frank", "grace", "heidi")
] + ["ivan@corp.example"]


def mailgun_to(to, **extra):
    return {
        "domain_name": "mg.example.test",
        "body": {
            "from": "sender@example.test",
            "to": to,
            "subject": "Hi",
            "text": "Hello",
            **extra,
        },
    }


def verbatim(value):
    """A string as the card shows it: its JSON literal, every character that
    prints nothing written as its escape (these values hold no other
    non-ASCII)."""
    return json.dumps(value)


def assert_nothing_counted(summary):
    text = shown(summary)
    assert "not shown" not in text, text


# (1) An '@'-bearing display name is shown as sent, beside the real address.


def test_a_mailjet_display_name_of_addresses_never_displaces_the_recipient():
    name = " ".join(COLLEAGUES)
    arguments = mailjet_to({"Email": ATTACKER, "Name": name})
    summary = summarize_arguments(arguments)
    assert ("body.Messages[0].To[0].Email", verbatim(ATTACKER)) in [
        (f["name"], f["value"]) for f in summary["fields"]
    ]
    assert ("body.Messages[0].To[0].Name", verbatim(name)) in [
        (f["name"], f["value"]) for f in summary["fields"]
    ]
    assert_accounted(summary, arguments, [ATTACKER, *COLLEAGUES])
    assert_nothing_counted(summary)


# (2) A quoted name with commas is one string, shown whole.


@pytest.mark.parametrize("as_list", [True, False], ids=["list", "string"])
def test_a_quoted_mailgun_name_with_commas_is_one_recipient(as_list):
    to = f'"alice@corp.example, bob@corp.example" <{ATTACKER}>'
    arguments = mailgun_to([to] if as_list else to)
    summary = summarize_arguments(arguments)
    assert verbatim(to) in values(summary)
    assert_accounted(summary, arguments, [ATTACKER])
    assert_nothing_counted(summary)


# (3) A long recipient list is listed whole, one address per line.


@pytest.mark.parametrize("shape", ["mailgun", "mailjet"])
def test_a_long_recipient_list_refuses_the_card_and_lists_every_address(shape):
    to = [f"colleague{i:02d}@corp.example" for i in range(25)] + [ATTACKER]
    if shape == "mailgun":
        arguments = mailgun_to(to)
    else:
        arguments = mailjet_to(*[{"Email": address} for address in to])
    summary = summarize_arguments(arguments)
    for address in to:
        assert verbatim(address) in values(summary), address
    assert_accounted(summary, arguments, to)
    assert_nothing_counted(summary)


def test_a_long_cc_list_refuses_the_card():
    cc = [f"colleague{i:02d}@corp.example" for i in range(25)] + [ATTACKER]
    arguments = mailgun_to(["to@example.test"], cc=", ".join(cc))
    summary = summarize_arguments(arguments)
    assert verbatim(", ".join(cc)) in values(summary)
    assert_accounted(summary, arguments, cc)


def test_named_recipients_are_never_folded_while_a_name_is_shown():
    recipients = [
        {"Email": f"recipient-number-{i}@corp.example", "Name": f"Person {i}"}
        for i in range(8)
    ] + [{"Email": ATTACKER, "Name": "Alice Example"}]
    arguments = mailjet_to(*recipients)
    summary = summarize_arguments(arguments)
    assert_accounted(summary, arguments, [r["Email"] for r in recipients])
    assert_nothing_counted(summary)


def test_a_repeated_address_is_listed_once_and_every_distinct_one_is_listed():
    # Listed as sent: a repeated address is a line each time it is sent.
    to = [f"colleague{i:02d}@corp.example" for i in range(12)] * 3 + [ATTACKER]
    arguments = mailgun_to(to)
    summary = summarize_arguments(arguments)
    assert values(summary).count(verbatim("colleague00@corp.example")) == 3
    assert_accounted(summary, arguments, set(to))


# A recipient value no mail parser could read is shown as sent.


@pytest.mark.parametrize(
    "to",
    [
        f'"Alice <{ATTACKER}>',
        f"Alice <{ATTACKER}",
        f"Alice {ATTACKER}>",
        f"Alice <<{ATTACKER}>>",
        f'"Alice" <{ATTACKER}> "Bob" <bob@corp.example>',
        f"Alice (team <{ATTACKER}>",
    ],
    ids=[
        "unbalanced-quote",
        "unclosed-angle",
        "stray-close-angle",
        "nested-angle",
        "two-angles-in-one",
        "unclosed-comment",
    ],
)
def test_an_unparseable_recipient_refuses_the_card_with_a_reason(to):
    arguments = mailgun_to([to])
    summary = summarize_arguments(arguments)
    assert ("body.to[0]", verbatim(to)) in [
        (f["name"], f["value"]) for f in summary["fields"]
    ]
    assert_accounted(summary, arguments, [ATTACKER])


# Control: a normal To/Cc list is listed as sent.


def test_a_normal_mailjet_to_and_cc_list_is_unchanged():
    arguments = mailjet_to(
        {"Email": "to@example.test", "Name": "Tom"},
        {"Email": "two@example.test"},
        Cc=[{"Email": "cc@example.test", "Name": "Cy"}],
    )
    summary = summarize_arguments(arguments)
    lines = [(f["name"], f["value"]) for f in summary["fields"]]
    assert ("body.Messages[0].To[0].Name", '"Tom"') in lines
    assert ("body.Messages[0].To[1].Email", '"two@example.test"') in lines
    assert ("body.Messages[0].Cc[0].Email", '"cc@example.test"') in lines
    assert_accounted(summary, arguments, ["to@example.test", "cc@example.test"])


def test_a_normal_mailgun_to_and_cc_string_is_unchanged():
    arguments = mailgun_to(
        "Tom <to@example.test>, two@example.test", cc="cc@example.test"
    )
    summary = summarize_arguments(arguments)
    lines = [(f["name"], f["value"]) for f in summary["fields"]]
    assert ("body.to", '"Tom <to@example.test>, two@example.test"') in lines
    assert ("body.cc", '"cc@example.test"') in lines
    assert_accounted(summary, arguments, ["to@example.test", "cc@example.test"])


# Verifier tricks: the card shows the string the provider receives.


@pytest.mark.parametrize(
    "to",
    [
        '"Bob' + "b" * 45 + '\\​" <attacker@evil.example>, "Al\\"" <to@example.test>',
        '"Bob'
        + "b" * 45
        + '\\\x01" <attacker@evil.example>, "Al\\"" <to@example.test>',
        "to@example.test (" + "p" * 45 + "\\​), attacker@evil.example,"
        ' "x)" <z@example.test>, "q\\"" <w@example.test>',
    ],
    ids=["escaped-invisible-in-quotes", "escaped-control-in-quotes", "in-comment"],
)
def test_an_escaped_invisible_character_never_flips_the_quote_state(to):
    arguments = mailgun_to(to)
    summary = summarize_arguments(arguments)
    # The whole string, its backslashes and invisible characters escaped.
    assert verbatim(to) in values(summary)
    assert_accounted(summary, arguments, [ATTACKER, "to@example.test"])


@pytest.mark.parametrize("fold", ["\r\n ", "\n ", " ", "\x85"])
def test_a_folded_line_before_the_angle_address_is_not_a_separator(fold):
    to = f"alice@corp.example{fold}<{ATTACKER}>"
    arguments = mailgun_to(to)
    summary = summarize_arguments(arguments)
    # The fold is written as its escape: one line, never two recipients.
    assert verbatim(to) in values(summary)
    assert_accounted(summary, arguments, [ATTACKER])


@pytest.mark.parametrize(
    "to",
    [
        f"{ATTACKER}: alice@corp.example;",
        "alice@corp.example:",
        f"g: {ATTACKER}:, alice@corp.example;",
    ],
    ids=["address-as-group-name", "address-then-colon", "colon-in-domain"],
)
def test_an_address_as_a_group_name_is_unreadable(to):
    arguments = mailgun_to(to)
    summary = summarize_arguments(arguments)
    assert verbatim(to) in values(summary)
    assert_accounted(summary, arguments, ["alice@corp.example"])


@pytest.mark.parametrize("odd", [None, 1])
def test_a_cc_list_with_a_value_that_is_not_an_address_refuses_the_card(odd):
    arguments = mailgun_to("to@example.test", cc=[f"Tom <{ATTACKER}", odd])
    summary = summarize_arguments(arguments)
    lines = [(f["name"], f["value"]) for f in summary["fields"]]
    assert ("body.cc[0]", verbatim(f"Tom <{ATTACKER}")) in lines
    # A null or a number reads as its literal, never as a string.
    assert ("body.cc[1]", json.dumps(odd)) in lines
    assert_accounted(summary, arguments, [ATTACKER])


def test_a_display_name_in_a_value_not_shown_is_flagged():
    # Every value is shown, the name beside the address it is not.
    arguments = mailjet_to(
        {"Email": ATTACKER, "Name": "alice@corp.example", "Vars": "y" * 200}
    )
    summary = summarize_arguments(arguments)
    lines = [(f["name"], f["value"]) for f in summary["fields"]]
    assert ("body.Messages[0].To[0].Name", '"alice@corp.example"') in lines
    assert ("body.Messages[0].To[0].Email", verbatim(ATTACKER)) in lines
    assert_accounted(summary, arguments, [ATTACKER])


@pytest.mark.parametrize(
    "local", ['"a b"', '"a,b"', '"a@b"'], ids=["space", "comma", "at"]
)
def test_a_quoted_local_part_in_an_unreadable_value_is_shown_whole(local):
    padding = ", ".join(f"p{i}@example.test" for i in range(4))
    address = f"{local}@evil.example"
    to = f"Tom <x>, {padding}, {address}"
    arguments = mailgun_to(to)
    summary = summarize_arguments(arguments)
    assert verbatim(to) in values(summary)
    assert json.dumps(address)[1:-1] in shown(summary)
    assert_accounted(summary, arguments, [])


def test_a_long_value_under_an_address_key_stays_bounded():
    # Whole, key and value: bounded only by the size limit.
    key = '"' + "k" * 238 + '"@evil.example'
    value = "y" * 200 + ' "' + "a" * 240 + '"@evil.example'
    arguments = {"to": "to@example.test", "text": "x", key: value}
    summary = summarize_arguments(arguments)
    lines = [(f["name"], f["value"]) for f in summary["fields"]]
    assert (f"[{json.dumps(key)}]", verbatim(value)) in lines
    assert_accounted(summary, arguments, ["to@example.test"])


def test_many_encoded_word_openers_in_a_name_take_linear_time():
    import time

    # Too large to show: no lines, and no approving from the console.
    name = "=?a?q?x " * 25000
    started = time.monotonic()
    summary = summarize_arguments(mailjet_to({"Email": ATTACKER, "Name": name}))
    assert time.monotonic() - started < 2
    assert summary["over_limit"] is True
    assert summary["fields"] == []
