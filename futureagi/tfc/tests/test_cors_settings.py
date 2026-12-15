"""Regression tests for the CORS origin policy (issue #1133)."""

import pytest
from django.core.exceptions import ImproperlyConfigured

from tfc.settings.settings import _cors_policy

LOCAL_UIS = ["http://localhost:3000", "http://localhost:5173", "http://localhost:3031"]


def test_every_origin_only_when_asked_for():
    assert _cors_policy(["*"], LOCAL_UIS) == (True, [])
    # #1133: unset never means every origin, whatever the environment.
    assert _cors_policy([], LOCAL_UIS) == (False, LOCAL_UIS)
    assert _cors_policy([], []) == (False, [])


def test_unset_allows_the_ui_origins_as_browsers_send_them():
    ui = [
        "https://App.example.com:443/",
        "https://app.example.com",
        "http://[::1]:3000/x",
        "",
    ]
    assert _cors_policy([], ui) == (
        False,
        ["https://app.example.com", "http://[::1]:3000"],
    )


def test_configured_origins_are_kept_as_given():
    configured = ["https://app.example.com", "http://localhost:3000", "null"]
    assert _cors_policy(configured, ["https://ui.example.com"]) == (False, configured)


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        (
            "https://app.example.com/",
            "'https://app.example.com/' (use 'https://app.example.com')",
        ),
        ("https://App.example.com:443", "(use 'https://app.example.com')"),
        ("app.example.com", "'app.example.com'"),
        ("*", "'*'"),
    ],
)
def test_an_entry_that_never_matches_stops_startup(entry, message):
    with pytest.raises(ImproperlyConfigured) as raised:
        _cors_policy(["https://ok.example.com", entry], [])
    assert message in str(raised.value)
    assert "https://ok.example.com" not in str(raised.value)
