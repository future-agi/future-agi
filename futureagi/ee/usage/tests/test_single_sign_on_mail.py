"""The mail that names the last day of single sign-on after the Security Pack."""

from datetime import date

from django.template.loader import render_to_string


def test_it_names_the_last_day_and_what_helps():
    html = render_to_string(
        "billing/single_sign_on_ends.html",
        {"last_day": date(2027, 1, 8), "base_url": "https://app.example.com"},
    )

    assert html.count("January 8, 2027") == 2
    assert "mailto:support@futureagi.com" in html
    assert "https://app.example.com/dashboard/settings/pricing" in html
