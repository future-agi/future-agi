"""The mail about an invoice: what the plan covers is not left to pay."""

import re

from django.template.loader import render_to_string


def _text(**amounts):
    html = render_to_string(
        "billing/invoice_generated.html",
        {"period": "2027-01", "total": "$40.00", **amounts},
    )
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


def test_names_the_covered_part_and_what_is_left():
    text = _text(covered="$30.00", left_to_pay="$10.00")

    assert "invoice for 2027-01 — $10.00." in text
    assert "Total amount $40.00" in text
    assert "Covered by your plan −$30.00" in text
    assert "Left to pay $10.00" in text
    assert "$10.00 will be charged to your card on file automatically." in text


def test_without_a_covered_part_it_reads_as_before():
    for amounts in ({}, {"covered": "", "left_to_pay": "$40.00"}):
        text = _text(**amounts)

        assert "invoice for 2027-01 — $40.00." in text
        assert "Covered by your plan" not in text
        assert "Your card on file will be charged automatically." in text


def test_without_a_card_subscription_no_card_is_named():
    text = _text(covered="", left_to_pay="$40.00", by_card=False)

    assert "card on file" not in text
    assert "Full line-item breakdown is in your billing dashboard." in text
