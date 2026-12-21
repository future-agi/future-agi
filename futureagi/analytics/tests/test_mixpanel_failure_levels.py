"""Product-event failures never reach the caller, and are logged as errors.

Server-side product events go to PostHog (TH-11673). The PostHog client only
queues events and sends them from its own thread, so a PostHog outage does
not surface here; what can still fail in the caller's thread is a call the
client rejects, which is a fault and is logged at error. The tracker runs
inline on signup and login, so it must never raise. No database or network
needed.
"""

from types import SimpleNamespace
from unittest.mock import create_autospec, patch

import pytest
import structlog
from posthog import Posthog
from structlog.testing import capture_logs

from analytics import product_events


@pytest.fixture
def client(monkeypatch):
    import analytics.posthog_util as posthog_util
    from analytics.posthog_util import posthog_tracker

    # Fresh structlog proxies, so capture_logs() sees what these modules log.
    for module in (product_events, posthog_util):
        monkeypatch.setattr(module, "logger", structlog.get_logger(module.__name__))
    fake = create_autospec(Posthog, instance=True)
    with patch.object(posthog_tracker, "client", fake):
        yield fake


def _user_and_org():
    user = SimpleNamespace(id="user-1", email="lead@example.com", name="Ada")
    org = SimpleNamespace(id="org-1", name="acme", display_name="Acme")
    return user, org


@pytest.mark.parametrize(
    "error", [ValueError("bad input"), TypeError("unexpected keyword")]
)
def test_a_rejected_capture_is_an_error_and_never_raises(client, error):
    client.capture.side_effect = error

    with capture_logs() as records:
        product_events.product_event_tracker.track_event(
            "Login_clicked", {"$user_id": "user-1"}
        )

    assert [r["event"] for r in records if r["log_level"] == "error"] == [
        "PostHog capture error"
    ]


def test_a_rejected_profile_write_fails_set_details_quietly(client):
    client.set_once.side_effect = TypeError("unexpected keyword")
    user, org = _user_and_org()

    with (
        patch.object(product_events, "get_current_organization", return_value=org),
        patch.object(product_events, "OrganizationSubscription", None),
        capture_logs() as records,
    ):
        product_events.product_event_tracker.set_details(user)

    assert [r["event"] for r in records if r["log_level"] == "error"] == [
        "product_analytics_set_details_failed"
    ]


def test_a_rejected_group_write_fails_update_org_details_quietly(client):
    client.group_identify.side_effect = TypeError("unexpected keyword")

    with capture_logs() as records:
        product_events.product_event_tracker.update_org_details(
            "org-1", "Acme", "free", user_id="user-1"
        )

    assert [r["event"] for r in records if r["log_level"] == "error"] == [
        "product_analytics_update_org_details_failed"
    ]


def test_rejected_event_profile_writes_still_send_the_event(client):
    client.group_identify.side_effect = TypeError("unexpected keyword")
    client.set_once.side_effect = TypeError("unexpected keyword")

    with capture_logs() as records:
        product_events.product_event_tracker.track_event(
            "Login_clicked",
            {"$user_id": "user-1", "org_id": ["org-1"], "org_name": "Acme"},
        )

    client.capture.assert_called_once()
    assert [r["event"] for r in records if r["log_level"] == "error"] == [
        "product_analytics_event_group_write_failed",
        "product_analytics_event_person_write_failed",
    ]


def test_set_details_without_an_organization_writes_nothing(client):
    user, _ = _user_and_org()

    with (
        patch.object(product_events, "get_current_organization", return_value=None),
        patch("accounts.utils.get_user_organization", return_value=None),
        capture_logs() as records,
    ):
        product_events.product_event_tracker.set_details(user)

    client.group_identify.assert_not_called()
    client.set_once.assert_not_called()
    assert [r["log_level"] for r in records] == ["warning"]
