"""Server-side product events reach PostHog with the names and properties they
had on Mixpanel (TH-11673).

Each event the backend sends must reach the PostHog client exactly once, under
the same event name, with exactly the properties ``get_mixpanel_properties``
built (nothing dropped, nothing rewritten), keyed by the distinct id Mixpanel
used, and must fill in the organization group and the user's org_id as the
Mixpanel set-once writes did, except that the group is written only under a
real user (PostHog records every group write against a person). The PostHog
client is an autospec of the installed ``posthog.Posthog``,
so a call the real SDK would reject fails here instead of being swallowed by
the tracker's best-effort ``except``. No database or network needed.
"""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import create_autospec, patch

import pytest
from posthog import Posthog

USER_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
ORG_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
KB_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")
DATASET_ID = uuid.UUID("44444444-4444-4444-8444-444444444444")
EVAL_ID = uuid.UUID("55555555-5555-4555-8555-555555555555")
TEMPLATE_ID = uuid.UUID("66666666-6666-4666-8666-666666666666")
SPAN_ID = "span-0001"
PROJECT_ID = uuid.UUID("77777777-7777-4777-8777-777777777777")
EXPERIMENT_ID = uuid.UUID("88888888-8888-4888-8888-888888888888")


def _user():
    return SimpleNamespace(id=USER_ID, email="lead@example.com", name="Ada Lovelace")


def _org():
    return SimpleNamespace(id=ORG_ID, name="acme", display_name="Acme")


def _ref(id_, **extra):
    return SimpleNamespace(id=id_, **extra)


@pytest.fixture(autouse=True)
def _organization_lookup(monkeypatch):
    """get_mixpanel_properties looks the user's organization up in the
    database; answer it without one."""
    import accounts.utils

    monkeypatch.setattr(accounts.utils, "get_user_organization", lambda user: _org())


@pytest.fixture
def client():
    """PostHog on, with an autospec of the real client in place of the network."""
    from analytics.posthog_util import posthog_tracker

    fake = create_autospec(Posthog, instance=True)
    with patch.object(posthog_tracker, "client", fake):
        yield fake


@pytest.fixture
def sender(monkeypatch):
    """A private background pool and backlog, drained when the test ends."""
    import analytics.utils as analytics_utils

    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="test-product-events")
    monkeypatch.setattr(analytics_utils, "_background_sender", pool)
    monkeypatch.setattr(
        analytics_utils,
        "_background_slots",
        threading.BoundedSemaphore(analytics_utils.MIXPANEL_BACKGROUND_BACKLOG),
    )
    yield pool
    pool.shutdown(wait=True)


# One entry per kind of call site: the event name and the arguments that call
# site passes to get_mixpanel_properties (with stand-ins for model rows).
EVENTS = [
    pytest.param("SDK_initialization", lambda: {"user": _user()}, id="sdk-init"),
    pytest.param(
        "SSO_signup_clicked",
        lambda: {"user": _user(), "mode": "google"},
        id="sso-signup",
    ),
    pytest.param(
        "SSO_login_clicked",
        lambda: {"user": _user(), "mode": "microsoft"},
        id="sso-login",
    ),
    pytest.param("Signup_details_submitted", lambda: {"user": _user()}, id="signup"),
    pytest.param("Send_password_clicked", lambda: {"user": _user()}, id="reset"),
    pytest.param(
        "Login_clicked", lambda: {"user": _user(), "mode": "email"}, id="login"
    ),
    pytest.param(
        "Set_up_organization_clicked",
        lambda: {"user": _user(), "mode": "email"},
        id="set-up-org",
    ),
    pytest.param(
        "SDK_kb_create",
        lambda: {"user": _user(), "knowledge_base": KB_ID, "file_ids": ["f1", "f2"]},
        id="kb-create-by-id",
    ),
    pytest.param(
        "SDK_kb_create",
        lambda: {
            "user": _user(),
            "knowledge_base": _ref(KB_ID),
            "file_ids": ["f1", "f2"],
        },
        id="kb-create-by-row",
    ),
    pytest.param(
        "SDK_dataset_create",
        lambda: {"user": _user(), "type": "empty", "dataset": _ref(DATASET_ID)},
        id="dataset-create-empty",
    ),
    pytest.param(
        "SDK_dataset_create",
        lambda: {
            "user": _user(),
            "type": "local_file",
            "name": "rows.csv",
            "row_count": 10,
            "col_count": 3,
        },
        id="dataset-create-file",
    ),
    pytest.param(
        "SDK_dataset_eval_stats",
        lambda: {"user": _user(), "dataset_id": str(DATASET_ID)},
        id="dataset-eval-stats",
    ),
    pytest.param(
        "SDK_prompt_create_draft",
        lambda: {"user": _user(), "prompt_template": _ref(TEMPLATE_ID)},
        id="prompt-create-draft",
    ),
    pytest.param(
        "SDK_prompt_create",
        lambda: {"user": _user(), "prompt_template": _ref(TEMPLATE_ID)},
        id="prompt-create",
    ),
    pytest.param(
        "SDK_prompt_run_template",
        lambda: {"user": _user(), "is_run": True, "prompt_template": _ref(TEMPLATE_ID)},
        id="prompt-run",
    ),
    pytest.param(
        "SDK_prompt_commit",
        lambda: {
            "user": _user(),
            "prompt_template": _ref(TEMPLATE_ID),
            "message": "tighten the system prompt",
        },
        id="prompt-commit",
    ),
    pytest.param(
        "SDK_prompt_generate",
        lambda: {"user": _user(), "message": "a support bot", "uid": "uid-1"},
        id="prompt-generate",
    ),
    pytest.param(
        "SDK_prompt_generated",
        lambda: {"user": _user(), "uid": "uid-1", "cost": 0.0123},
        id="prompt-generated",
    ),
    pytest.param(
        "SDK_prompt_improve",
        lambda: {"user": _user(), "uid": "uid-2", "message": "shorter"},
        id="prompt-improve",
    ),
    pytest.param(
        "SDK_prompt_improved",
        lambda: {"user": _user(), "uid": "uid-2", "cost": 0.5},
        id="prompt-improved",
    ),
    pytest.param(
        "SDK_configure_evals",
        lambda: {"user": _user(), "platform": "langchain"},
        id="configure-evals",
    ),
    pytest.param(
        "SDK_observe_create",
        lambda: {"user": _user(), "span": _ref(SPAN_ID)},
        id="observe-create",
    ),
    pytest.param(
        "Eval_run_started",
        lambda: {
            "user": _user(),
            "count": 1,
            "eval_id": 7,
            "source": "sdk",
        },
        id="eval-started-sdk",
    ),
    pytest.param(
        "Eval_run_started",
        lambda: {
            "org": _org(),
            "eval": _ref(EVAL_ID),
            "source": "dataset",
            "dataset": _ref(DATASET_ID),
            "count": 3,
        },
        id="eval-started-dataset",
    ),
    pytest.param(
        "Eval_run_started",
        lambda: {
            "org": _org(),
            "project": _ref(PROJECT_ID, trace_type="observe"),
            "type": "eval_task",
            "count": 2,
            "uid": "task-1",
        },
        id="eval-started-eval-task",
    ),
    pytest.param(
        "Eval_run_finished",
        lambda: {
            "org": _org(),
            "eval": _ref(EVAL_ID),
            "dataset": _ref(DATASET_ID),
            "experiment": _ref(EXPERIMENT_ID),
            "source": "experiment",
            "count": 3,
            "failed": 1,
        },
        id="eval-finished-experiment",
    ),
    pytest.param(
        "Eval_run_finished",
        lambda: {
            "user": _user(),
            "type": "observe",
            "model": "gpt-4o",
            "span_id": SPAN_ID,
            "eval_id": 7,
            "count": 1,
        },
        id="eval-finished-observe",
    ),
]


def _expected_distinct_id(properties):
    # Mixpanel's: the user's id, or the literal "unknown" without a user.
    return str(properties["$user_id"]) if "$user_id" in properties else "unknown"


def test_every_event_name_is_covered():
    """A new MixpanelEvents member needs a case above (or a reason it has none)."""
    from analytics.utils import MixpanelEvents

    covered = {param.values[0] for param in EVENTS}
    assert {event.value for event in MixpanelEvents} <= covered


@pytest.mark.parametrize(("event_name", "arguments"), EVENTS)
def test_each_event_reaches_posthog_with_its_name_and_properties(
    client, event_name, arguments
):
    from analytics.utils import get_mixpanel_properties, track_mixpanel_event

    properties = get_mixpanel_properties(**arguments())
    expected = dict(properties)
    # The builder fell back to {} for the whole event if anything raised.
    assert expected["org_id"] == [str(ORG_ID)]

    track_mixpanel_event(event_name, properties)

    client.capture.assert_called_once_with(
        event_name,
        distinct_id=_expected_distinct_id(expected),
        properties=expected,
        groups={"organization": str(ORG_ID)},
    )
    # The profile writes Mixpanel made with every such event. The group write
    # goes under the user; without one there is no group write at all, since
    # PostHog would record it against a made-up person.
    if "$user_id" in expected:
        client.group_identify.assert_called_once_with(
            group_type="organization",
            group_key=str(ORG_ID),
            properties={"name": "Acme"},
            distinct_id=str(USER_ID),
        )
        client.set_once.assert_called_once_with(
            distinct_id=str(USER_ID), properties={"org_id": [str(ORG_ID)]}
        )
    else:
        client.group_identify.assert_not_called()
        client.set_once.assert_not_called()


@pytest.mark.parametrize(("event_name", "arguments"), EVENTS)
def test_each_event_sent_in_the_background_reaches_posthog_the_same_way(
    client, sender, event_name, arguments
):
    from analytics.utils import (
        get_mixpanel_properties,
        track_mixpanel_event_in_background,
    )

    properties = get_mixpanel_properties(**arguments())
    expected = dict(properties)

    with patch("analytics.utils.time") as clock:
        clock.time.return_value = 1234.5
        future = track_mixpanel_event_in_background(event_name, properties)
    assert future is not None
    future.result(timeout=5)

    # The enqueue time Mixpanel received as "time" is still sent, and is the
    # event time.
    client.capture.assert_called_once_with(
        event_name,
        distinct_id=_expected_distinct_id(expected),
        properties={**expected, "time": 1234.5},
        groups={"organization": str(ORG_ID)},
        timestamp=datetime.fromtimestamp(1234.5, tz=UTC),
    )
    # The caller's dict is not the one sent.
    assert properties == expected


def test_onboarding_completed_keeps_its_extra_properties(client):
    """accounts.views.user sends this literal event name with role and goals."""
    from analytics.utils import get_mixpanel_properties, track_mixpanel_event

    properties = get_mixpanel_properties(user=_user())
    properties["role"] = "engineer"
    properties["goals"] = ["evaluate", "observe"]

    track_mixpanel_event("Onboarding Completed", properties)

    client.capture.assert_called_once_with(
        "Onboarding Completed",
        distinct_id=str(USER_ID),
        properties={
            "$user_id": str(USER_ID),
            "email": "lead@example.com",
            "org_id": [str(ORG_ID)],
            "org_name": "Acme",
            "role": "engineer",
            "goals": ["evaluate", "observe"],
        },
        groups={"organization": str(ORG_ID)},
    )


def test_login_properties_are_exactly_the_mixpanel_ones(client):
    """Pins the key names themselves, not just builder-in equals sent-out."""
    from analytics.utils import (
        MixpanelEvents,
        MixpanelModes,
        get_mixpanel_properties,
        track_mixpanel_event,
    )

    track_mixpanel_event(
        MixpanelEvents.LOGIN_CLICK.value,
        get_mixpanel_properties(user=_user(), mode=MixpanelModes.EMAIL.value),
    )

    assert client.capture.call_args.kwargs["properties"] == {
        "$user_id": str(USER_ID),
        "email": "lead@example.com",
        "org_id": [str(ORG_ID)],
        "org_name": "Acme",
        "mode": "email",
    }


@pytest.mark.parametrize(
    "knowledge_base",
    [KB_ID, str(KB_ID), _ref(KB_ID)],
    ids=["uuid", "str", "row"],
)
def test_kb_id_accepts_the_row_or_its_id(knowledge_base):
    """develop_dataset passes kb.id today; PR #5234 passes the row. Both must
    give the same properties instead of an empty dict."""
    from analytics.utils import get_mixpanel_properties

    properties = get_mixpanel_properties(
        user=_user(), knowledge_base=knowledge_base, file_ids=["f1"]
    )

    assert properties == {
        "$user_id": str(USER_ID),
        "email": "lead@example.com",
        "org_id": [str(ORG_ID)],
        "org_name": "Acme",
        "file_ids": ["f1"],
        "kb_id": str(KB_ID),
    }


class TestTrackEvent:
    def test_an_event_without_a_user_is_sent_as_unknown_with_its_org(self, client):
        from analytics.utils import track_mixpanel_event

        track_mixpanel_event(
            "Eval_run_started",
            {"org_id": [str(ORG_ID)], "org_name": "Acme", "count": 1},
        )

        client.capture.assert_called_once_with(
            "Eval_run_started",
            distinct_id="unknown",
            properties={"org_id": [str(ORG_ID)], "org_name": "Acme", "count": 1},
            groups={"organization": str(ORG_ID)},
        )

    def test_an_event_without_an_org_has_no_group(self, client):
        from analytics.utils import track_mixpanel_event

        track_mixpanel_event("SDK_initialization", {"$user_id": "u-1"})

        client.capture.assert_called_once_with(
            "SDK_initialization",
            distinct_id="u-1",
            properties={"$user_id": "u-1"},
            groups={},
        )

    def test_subscription_leaves_the_event_only_when_an_org_is_named(self, client):
        """As on Mixpanel, where it went to the org profile instead."""
        from analytics.utils import track_mixpanel_event

        track_mixpanel_event(
            "Login_clicked",
            {
                "$user_id": "u-1",
                "org_id": ["o-1"],
                "org_name": "Acme",
                "subscription": "pro",
            },
        )
        track_mixpanel_event(
            "Login_clicked", {"$user_id": "u-1", "subscription": "pro"}
        )

        first, second = client.capture.call_args_list
        assert first.kwargs["properties"] == {
            "$user_id": "u-1",
            "org_id": ["o-1"],
            "org_name": "Acme",
        }
        assert second.kwargs["properties"] == {
            "$user_id": "u-1",
            "subscription": "pro",
        }

    def test_an_org_event_writes_the_group_and_the_users_org_id(self, client):
        """Mixpanel's group_set_once and people_set_once on every event that
        named an org: the group's name (and tier, from "subscription"), and
        the user's org_id."""
        from analytics.utils import track_mixpanel_event

        track_mixpanel_event(
            "Login_clicked",
            {
                "$user_id": "u-1",
                "org_id": ["o-1"],
                "org_name": "Acme",
                "subscription": "pro",
            },
        )

        client.group_identify.assert_called_once_with(
            group_type="organization",
            group_key="o-1",
            properties={"name": "Acme", "subscription_tier": "pro"},
            distinct_id="u-1",
        )
        client.set_once.assert_called_once_with(
            distinct_id="u-1", properties={"org_id": ["o-1"]}
        )
        client.set.assert_not_called()
        assert client.capture.call_count == 1

    def test_profiles_are_written_once_per_process(self, client):
        from analytics.utils import track_mixpanel_event

        for _ in range(3):
            track_mixpanel_event(
                "Login_clicked",
                {"$user_id": "u-1", "org_id": ["o-1"], "org_name": "Acme"},
            )
        track_mixpanel_event(
            "Login_clicked",
            {"$user_id": "u-2", "org_id": ["o-1"], "org_name": "Acme"},
        )

        assert client.capture.call_count == 4
        client.group_identify.assert_called_once()
        assert client.group_identify.call_args.kwargs["distinct_id"] == "u-1"
        people = [c.kwargs["distinct_id"] for c in client.set_once.call_args_list]
        assert people == ["u-1", "u-2"]

    def test_a_renamed_org_is_not_overwritten_by_a_later_event(self, client):
        from analytics.mixpanel_util import mixpanel_tracker
        from analytics.utils import track_mixpanel_event

        mixpanel_tracker.update_org_details(
            org_id="o-1", org_name="Acme Labs", subscription="pro", user_id="u-1"
        )
        track_mixpanel_event(
            "Login_clicked",
            {"$user_id": "u-2", "org_id": ["o-1"], "org_name": "Acme"},
        )

        client.group_identify.assert_called_once_with(
            group_type="organization",
            group_key="o-1",
            properties={"name": "Acme Labs", "subscription_tier": "pro"},
            distinct_id="u-1",
        )

    def test_an_event_without_a_user_writes_no_profile(self, client):
        """PostHog records a group write against a person, so without a user
        there is no one to send it under: the event goes out alone."""
        from analytics.utils import track_mixpanel_event

        track_mixpanel_event(
            "Eval_run_started", {"org_id": ["o-1"], "org_name": "Acme", "count": 1}
        )

        client.group_identify.assert_not_called()
        client.set_once.assert_not_called()
        assert client.capture.call_count == 1

    def test_a_user_less_event_leaves_the_group_for_a_later_users_event(self, client):
        from analytics.utils import track_mixpanel_event

        track_mixpanel_event(
            "Eval_run_started", {"org_id": ["o-1"], "org_name": "Acme", "count": 1}
        )
        client.group_identify.assert_not_called()
        track_mixpanel_event(
            "Login_clicked",
            {"$user_id": "u-1", "org_id": ["o-1"], "org_name": "Acme"},
        )

        client.group_identify.assert_called_once_with(
            group_type="organization",
            group_key="o-1",
            properties={"name": "Acme"},
            distinct_id="u-1",
        )
        assert client.capture.call_count == 2

    def test_an_event_without_an_org_name_writes_no_profile(self, client):
        from analytics.utils import track_mixpanel_event

        track_mixpanel_event("Login_clicked", {"$user_id": "u-1", "org_id": ["o-1"]})

        client.group_identify.assert_not_called()
        client.set_once.assert_not_called()
        assert client.capture.call_count == 1

    def test_a_time_property_is_the_event_time(self, client):
        """Mixpanel read "time" (epoch seconds) as the event time."""
        from analytics.utils import track_mixpanel_event

        track_mixpanel_event("SDK_initialization", {"$user_id": "u-1", "time": 99.5})

        client.capture.assert_called_once_with(
            "SDK_initialization",
            distinct_id="u-1",
            properties={"$user_id": "u-1", "time": 99.5},
            groups={},
            timestamp=datetime.fromtimestamp(99.5, tz=UTC),
        )

    def test_a_time_that_is_not_a_number_is_only_a_property(self, client):
        from analytics.utils import track_mixpanel_event

        track_mixpanel_event("SDK_initialization", {"$user_id": "u-1", "time": "soon"})

        client.capture.assert_called_once_with(
            "SDK_initialization",
            distinct_id="u-1",
            properties={"$user_id": "u-1", "time": "soon"},
            groups={},
        )

    def test_nothing_is_sent_without_a_key(self):
        from analytics.posthog_util import posthog_tracker
        from analytics.utils import track_mixpanel_event

        with (
            patch.object(posthog_tracker, "client", None),
            patch.object(posthog_tracker, "capture") as capture,
        ):
            track_mixpanel_event("Login_clicked", {"$user_id": "u-1"})
        capture.assert_not_called()


@pytest.mark.parametrize(
    ("setting", "value", "enabled"),
    [
        ("DO_NOT_TRACK", "1", False),
        ("FUTURE_AGI_TELEMETRY_DISABLED", "true", False),
        ("FUTURE_AGI_ANALYTICS", "off", False),
        ("FUTURE_AGI_ANALYTICS", "on", True),
    ],
)
def test_self_hosted_opt_out_gates_product_profiles_and_events(
    client, monkeypatch, setting, value, enabled
):
    from analytics import product_events
    from tfc.deployment_telemetry import config

    user, org = _user(), _org()
    monkeypatch.setattr(config, "is_self_hosted_deployment", lambda: True)
    monkeypatch.setenv(setting, value)
    monkeypatch.setattr(product_events, "get_current_organization", lambda: org)
    monkeypatch.setattr(product_events, "OrganizationSubscription", None)
    tracker = product_events.ProductEventTracker()

    tracker.track_event(
        "Login_clicked",
        {"$user_id": str(user.id), "org_id": [str(org.id)], "org_name": org.name},
    )
    tracker.set_details(user)
    tracker.update_org_details(org.id, org.name, "Free", user_id=str(user.id))

    if enabled:
        # The event, signup and rename write profiles; only the event is captured.
        assert client.group_identify.call_count == 3
        assert client.set_once.call_count == 2
        client.capture.assert_called_once()
    else:
        client.group_identify.assert_not_called()
        client.set_once.assert_not_called()
        client.capture.assert_not_called()


class TestProfiles:
    def test_set_details_writes_the_org_group_and_the_user_once(self, client):
        from analytics.mixpanel_util import mixpanel_tracker

        with (
            patch(
                "analytics.product_events.get_current_organization",
                return_value=_org(),
            ),
            patch("analytics.product_events.OrganizationSubscription", None),
        ):
            mixpanel_tracker.set_details(_user())

        client.group_identify.assert_called_once_with(
            group_type="organization",
            group_key=str(ORG_ID),
            properties={"name": "Acme", "subscription_tier": "self-hosted"},
            distinct_id=str(USER_ID),
        )
        client.set_once.assert_called_once_with(
            distinct_id=str(USER_ID),
            properties={
                "id": str(USER_ID),
                "email": "lead@example.com",
                "name": "Ada Lovelace",
                "org_id": [str(ORG_ID)],
                "org_name": "Acme",
            },
        )
        client.capture.assert_not_called()

    @pytest.mark.parametrize(
        ("display_name", "expected"),
        [("Acme Labs", "Acme Labs"), ("", "acme"), (None, "acme")],
        ids=["renamed", "blank-display-name", "no-display-name"],
    )
    def test_the_group_name_is_the_display_name_else_the_name(
        self, client, monkeypatch, display_name, expected
    ):
        """A rename sets only display_name, so it wins over name, on signup and
        on events alike (and in the frontend's posthog.group call)."""
        import accounts.utils
        from analytics.mixpanel_util import mixpanel_tracker
        from analytics.utils import get_mixpanel_properties, track_mixpanel_event

        org = SimpleNamespace(id=ORG_ID, name="acme", display_name=display_name)
        monkeypatch.setattr(accounts.utils, "get_user_organization", lambda user: org)

        with (
            patch(
                "analytics.product_events.get_current_organization",
                return_value=org,
            ),
            patch("analytics.product_events.OrganizationSubscription", None),
        ):
            mixpanel_tracker.set_details(_user())
        mixpanel_tracker.reset_profile_cache()
        properties = get_mixpanel_properties(user=_user())
        track_mixpanel_event("Login_clicked", properties)

        assert properties["org_name"] == expected
        names = [
            c.kwargs["properties"]["name"] for c in client.group_identify.call_args_list
        ]
        assert names == [expected, expected]
        first_profile = client.set_once.call_args_list[0].kwargs["properties"]
        assert first_profile["org_name"] == expected

    def test_update_org_details_without_a_user_writes_nothing(self, client):
        """PostHog records a group write against a person; with no renaming
        user there is no one to send it under."""
        from analytics.mixpanel_util import mixpanel_tracker
        from analytics.utils import track_mixpanel_event

        mixpanel_tracker.update_org_details(
            org_id=str(ORG_ID), org_name="Acme Labs", subscription="pro"
        )

        client.group_identify.assert_not_called()
        # Not remembered as written either: a later event with a user writes it.
        track_mixpanel_event(
            "Login_clicked",
            {"$user_id": "u-1", "org_id": [str(ORG_ID)], "org_name": "Acme"},
        )
        client.group_identify.assert_called_once_with(
            group_type="organization",
            group_key=str(ORG_ID),
            properties={"name": "Acme"},
            distinct_id="u-1",
        )

    def test_update_org_details_goes_under_the_user_who_renamed(self, client):
        from analytics.mixpanel_util import mixpanel_tracker

        mixpanel_tracker.update_org_details(
            org_id=str(ORG_ID),
            org_name="Acme Labs",
            subscription="pro",
            user_id=USER_ID,
        )

        client.group_identify.assert_called_once_with(
            group_type="organization",
            group_key=str(ORG_ID),
            properties={"name": "Acme Labs", "subscription_tier": "pro"},
            distinct_id=str(USER_ID),
        )

    def test_an_unknown_subscription_does_not_blank_the_tier(self, client):
        from analytics.mixpanel_util import mixpanel_tracker

        mixpanel_tracker.update_org_details(
            org_id=str(ORG_ID),
            org_name="Acme Labs",
            subscription=None,
            user_id=USER_ID,
        )

        client.group_identify.assert_called_once_with(
            group_type="organization",
            group_key=str(ORG_ID),
            properties={"name": "Acme Labs"},
            distinct_id=str(USER_ID),
        )

    def test_every_group_write_goes_under_a_real_user(self, client):
        """posthog's group_identify always sends a personful $groupidentify
        event, so a write under anything but a real user's id (a random uuid4,
        or a synthetic per-organization id) makes a fake person. User-less
        paths therefore write no group."""
        from analytics.mixpanel_util import mixpanel_tracker
        from analytics.utils import track_mixpanel_event

        with (
            patch(
                "analytics.product_events.get_current_organization",
                return_value=_org(),
            ),
            patch("analytics.product_events.OrganizationSubscription", None),
        ):
            mixpanel_tracker.set_details(_user())
        mixpanel_tracker.update_org_details("o-2", "Beta", "free")
        mixpanel_tracker.update_org_details("o-3", "Gamma", "free", user_id="u-3")
        track_mixpanel_event(
            "Eval_run_started", {"org_id": ["o-4"], "org_name": "Delta", "count": 1}
        )
        track_mixpanel_event(
            "Login_clicked", {"$user_id": "u-5", "org_id": ["o-5"], "org_name": "Eps"}
        )

        calls = client.group_identify.call_args_list
        writes = [(c.kwargs["group_key"], c.kwargs["distinct_id"]) for c in calls]
        # The user-less rename (o-2) and the user-less event (o-4) wrote nothing.
        assert writes == [
            (str(ORG_ID), str(USER_ID)),
            ("o-3", "u-3"),
            ("o-5", "u-5"),
        ]


class TestCompatibilityNames:
    def test_the_old_names_are_the_posthog_tracker(self):
        import analytics.mixpanel_util as mixpanel_util
        import analytics.utils as analytics_utils
        from analytics.product_events import ProductEventTracker, product_event_tracker

        assert mixpanel_util.mixpanel_tracker is product_event_tracker
        assert analytics_utils.mixpanel_tracker is product_event_tracker
        assert mixpanel_util.MixpanelTracker is ProductEventTracker

    def test_the_mixpanel_client_is_gone(self):
        import importlib.util

        assert importlib.util.find_spec("mixpanel") is None
