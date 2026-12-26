"""Mails of the billing that need a sentence for each case."""

from datetime import date

import pytest
from django.template.loader import render_to_string

BASE = {"base_url": "https://app.example.com"}


def test_the_last_day_of_single_sign_on_and_what_helps():
    html = render_to_string(
        "billing/single_sign_on_ends.html", {**BASE, "last_day": date(2027, 1, 8)}
    )

    assert html.count("January 8, 2027") == 2
    assert "January 8, 2027 (UTC)" in html
    assert "mailto:support@futureagi.com" in html
    assert "https://app.example.com/dashboard/settings/pricing" in html


@pytest.mark.parametrize(
    ("is_plan_set", "says", "not_this"),
    [
        (True, "Business is on now", "is a credit on your account"),
        (False, "The amount is a credit on your account", "Business is on now"),
    ],
)
def test_a_bank_payment_that_came_late(is_plan_set, says, not_this):
    html = render_to_string(
        "billing/late_payment.html",
        {
            **BASE,
            "paid_for": "Business",
            "amount": "$90.00",
            "is_plan_set": is_plan_set,
        },
    )

    assert says in html and not_this not in html
    assert "$90.00" in html
