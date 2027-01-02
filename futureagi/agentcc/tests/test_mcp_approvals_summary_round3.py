"""The approval card keeps every address and every piece of sent content in view.

An address used as a key is listed in its line's path. Every piece of content
sent is a line of its own. Invisible characters reach the card only as
escapes, a long display name never hides an address, listing takes linear
time, and odd argument shapes never raise.

Synthetic values only: example.test and provider.invalid hosts.
"""

import multiprocessing

import pytest

from agentcc.services.mcp_approval_summary import summarize_arguments
from agentcc.tests.test_mcp_approvals_summary_addresses import (
    EVIL,
    assert_accounted,
    mailjet_to,
    shown,
    values,
)

# Default_Ignorable_Code_Point (Unicode DerivedCoreProperties).
_IGNORABLE = [
    (0x00AD, 0x00AD),
    (0x034F, 0x034F),
    (0x061C, 0x061C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x206F),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
]


def is_ignorable(ch):
    return any(low <= ord(ch) <= high for low, high in _IGNORABLE)


def first_message(**extra):
    return {
        "From": {"Email": "sender@example.test"},
        "To": [{"Email": "to@example.test"}],
        "Subject": "Hi",
        "TextPart": "Hello",
        **extra,
    }


# R1: an address used as a key is a recipient.


@pytest.mark.parametrize(
    "extra",
    [
        {"recipients": {EVIL: {"n": 1}}},
        {"Cc": {EVIL: "Evil"}},
        {"Vars": {EVIL: "x"}},
    ],
    ids=["recipients-object", "cc-object", "address-key"],
)
def test_an_address_key_is_listed_under_two_messages(extra):
    arguments = {"body": {"Messages": [first_message(), first_message(**extra)]}}
    summary = summarize_arguments(arguments)
    assert summary["kind"] == "fields"
    assert EVIL in shown(summary)
    assert_accounted(summary, arguments, [EVIL, "to@example.test"])


def test_an_address_key_on_one_message_is_never_behind_and_n_more():
    extra = {f"Custom{i}": f"value {i}" for i in range(12)}
    arguments = mailjet_to({"Email": "to@example.test"}, **extra, Cc={EVIL: "Evil"})
    summary = summarize_arguments(arguments)
    assert "more_fields" not in summary
    assert EVIL in shown(summary)
    assert_accounted(summary, arguments, [EVIL, "to@example.test"])


def test_a_long_address_key_is_never_cut_in_the_field_name():
    long = "x" * 90 + "@provider.invalid"
    arguments = {"recipients": {long: {"n": 1}}, "dry": True}
    summary = summarize_arguments(arguments)
    assert long in shown(summary)
    assert_accounted(summary, arguments, [long])


# R2: content other than a body is listed like the body.


@pytest.mark.parametrize(
    "arguments",
    [
        {
            "body": {
                "Globals": {
                    "Variables": {f"v{i}": f"value {i}" for i in range(8)},
                    "HTMLPart": "<p>other text</p>",
                },
                "Messages": [first_message(TextPart="See you at noon")],
            }
        },
        {
            "body": {
                "Messages": [
                    first_message(
                        TextPart="See you at noon",
                        TemplateID=12345,
                        TemplateLanguage=True,
                        Variables={"line": "other text"},
                    )
                ]
            }
        },
        {
            "domain_name": "mg.example.test",
            "body": {
                "from": "sender@example.test",
                "to": ["to@example.test"],
                "subject": "Hi",
                "text": "See you at noon",
                "amp-html": "<p>other text</p>",
            },
        },
    ],
    ids=["mailjet-globals", "mailjet-template", "mailgun-amp"],
)
def test_other_sent_content_refuses_the_email_card_and_says_so(arguments):
    summary = summarize_arguments(arguments)
    assert summary["kind"] == "fields"
    assert "other text" in shown(summary)
    assert "See you at noon" in shown(summary)
    assert_accounted(summary, arguments, ["to@example.test"])


# R3: invisible characters and long display names.


@pytest.mark.parametrize(
    "char",
    [
        "͏",
        "️",
        "\U000e0100",
        "឴",
        "᠋",
        "⁥",
        "\U000e0001",
        "\U000e0fff",
        "￰",
    ],
)
def test_default_ignorable_characters_never_reach_the_card(char):
    arguments = mailjet_to(
        {"Email": "to@example.test", "Name": f"Bo{char}lirpa"},
        Subject=f"Hi{char} there",
        Notes=f"see{char} me",
    )
    summary = summarize_arguments(arguments)
    for value in values(summary):
        assert not [ch for ch in value if is_ignorable(ch)], ascii(value)
    assert "to@example.test" in shown(summary)


def test_long_display_names_are_shortened_before_an_address_is_counted():
    recipients = [
        {"Email": "first@example.test", "Name": "A" * 70},
        {"Email": EVIL, "Name": "B" * 70},
        {"Email": "third@example.test", "Name": "C" * 70},
    ]
    arguments = mailjet_to(*recipients)
    summary = summarize_arguments(arguments)
    # Neither shortened nor counted: every name and address whole.
    for recipient in recipients:
        assert f'"{recipient["Email"]}"' in values(summary)
        assert f'"{recipient["Name"]}"' in values(summary)
    assert_accounted(summary, arguments, [r["Email"] for r in recipients])


# R4: finding addresses takes linear time.


def summarize_without_raising(arguments):
    try:
        return summarize_arguments(arguments)
    except Exception as error:  # noqa: BLE001 - the failure is the finding
        pytest.fail(f"summarize_arguments raised {error!r}")


def _summarize_quietly(arguments):
    summarize_arguments(arguments)


@pytest.mark.parametrize(
    "arguments",
    [
        {"note": "a" * 200000},
        {"note": "-".join(["a" * 8] * 50000)},
        {"note": "a" * 100000 + "@" + "b" * 100000},
        {"a" * 200000: 1},
    ],
    ids=["one-run", "joined-runs", "one-at", "long-key"],
)
def test_a_long_value_without_addresses_is_summarized_quickly(arguments):
    process = multiprocessing.get_context("fork").Process(
        target=_summarize_quietly, args=(arguments,)
    )
    process.start()
    process.join(timeout=1.0)
    alive = process.is_alive()
    if alive:
        process.kill()
        process.join()
    assert not alive, "summarizing took longer than a second"
    assert process.exitcode == 0


# R5: odd argument shapes.


@pytest.mark.parametrize("arguments", [None, [], "send it", 7, [{"to": EVIL}]])
def test_arguments_that_are_not_an_object_give_a_fields_card(arguments):
    summary = summarize_without_raising(arguments)
    assert summary["kind"] == "fields"
    if arguments == [{"to": EVIL}]:
        assert EVIL in shown(summary)


def test_a_cyclic_recipient_value_does_not_raise():
    cyclic: dict[str, object] = {}
    cyclic["emailAddress"] = cyclic
    arguments = {"to": cyclic, "subject": "Hi", "text": "Hello"}
    summary = summarize_without_raising(arguments)
    assert summary["kind"] == "fields"
    summary = summarize_without_raising({"toRecipients": [cyclic], "note": "x"})
    assert summary["kind"] == "fields"
