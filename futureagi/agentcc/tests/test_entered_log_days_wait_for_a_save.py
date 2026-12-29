"""Days that were entered for gateway logs before the update delete nothing by themselves.

Up to release 1.68.2 "Request log retention (days)" could be saved and no job deleted by
it. The first night after the update would have deleted everything older than a value
that somebody entered long ago. Now a value counts once somebody saves it after the
update, on the page or through the API.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from agentcc.models import (
    AgentccOrgConfig,
    AgentccRequestLog,
    AgentccSavedLogRetention,
)
from agentcc.services import retention
from agentcc.services.log_ingestion import _retention_cutoff

pytestmark = pytest.mark.django_db

UPDATE = "/agentcc/gateways/default/update-config/"
READ = "/agentcc/gateways/default/config/"
VERSIONS = "/agentcc/org-configs/"
AGES = (5, 50, 500)


@pytest.fixture(autouse=True)
def _no_gateway():
    with (
        patch("agentcc.services.config_push._assemble_providers", return_value={}),
        patch("agentcc.views.gateway.push_org_config", return_value=True),
        patch(
            "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
            return_value=True,
        ),
    ):
        yield


@pytest.fixture
def logs(organization):
    now = timezone.now()
    for age in AGES:
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            request_id=f"req-{age}",
            started_at=now - timedelta(days=age),
        )


@pytest.fixture
def old_value(organization, logs):
    """30 days, as a release up to 1.68.2 left them: in the config, and nowhere else."""
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        privacy={"retention": {"request_log_days": 30}},
    )


def _ages_after_the_night(organization) -> list[int]:
    retention.purge_expired_request_logs()
    left = AgentccRequestLog.no_workspace_objects.filter(
        organization=organization
    ).values_list("request_id", flat=True)
    return sorted(int(request_id.removeprefix("req-")) for request_id in left)


def _save(client, **sections):
    reply = client.post(UPDATE, sections, format="json")
    assert reply.status_code == 200, reply.json()


def _state(client) -> dict:
    reply = client.get(READ)
    assert reply.status_code == 200, reply.json()
    return reply.json()["result"]["log_retention"]


def test_an_old_value_deletes_nothing_until_it_is_saved_again(
    auth_client, organization, old_value
):
    assert _ages_after_the_night(organization) == [5, 50, 500]
    assert _retention_cutoff(organization) is None
    assert not retention.request_log_expired(
        organization, timezone.now() - timedelta(days=500)
    )
    state = _state(auth_client)
    oldest = AgentccRequestLog.no_workspace_objects.get(request_id="req-500")
    assert state == {
        "days": 30,
        "deletes": False,
        "oldest_log_at": oldest.started_at.isoformat(),
    }

    _save(auth_client, privacy={"retention": {"request_log_days": 30}})

    assert _state(auth_client)["deletes"] is True
    assert _retention_cutoff(organization) is not None
    assert _ages_after_the_night(organization) == [5]


@pytest.mark.parametrize(
    "sections",
    [
        {"tool_policy": {"enabled": False}},
        {"privacy": {"trace_content": False}},
        {"privacy": {"retention": {"store_bodies": True}}},
    ],
    ids=["another section", "beside it", "right beside it"],
)
def test_saving_something_else_does_not_count(
    auth_client, organization, old_value, sections
):
    _save(auth_client, **sections)

    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    assert active.version == 2
    assert active.privacy["retention"]["request_log_days"] == 30
    assert _state(auth_client)["deletes"] is False
    assert _ages_after_the_night(organization) == [5, 50, 500]


def test_a_value_that_is_entered_after_the_update_counts_at_once(
    auth_client, organization, logs, user
):
    _save(auth_client, privacy={"retention": {"request_log_days": 100}})

    row = AgentccSavedLogRetention.objects.get(organization=organization)
    assert (row.request_log_days, row.attempt_days, row.saved_by) == (100, None, user)
    assert _ages_after_the_night(organization) == [5, 50]


def _post_whole(client, **sections):
    """As the guardrail pages save: the whole active version, with something changed."""
    active = client.get(f"{VERSIONS}active/").json()["result"]
    names = ("guardrails", "routing", "budgets", "privacy", "tool_policy")
    whole = {name: active[name] for name in names} | sections
    reply = client.post(VERSIONS, whole, format="json")
    assert reply.status_code in (200, 201), reply.json()


def test_a_whole_version_with_the_same_days_is_no_save_of_them(
    auth_client, organization, old_value
):
    _post_whole(auth_client, guardrails={"fail_open": True})

    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    assert (active.version, active.guardrails["fail_open"]) == (2, True)
    assert active.privacy == old_value.privacy
    assert not AgentccSavedLogRetention.objects.exists()
    assert _state(auth_client)["deletes"] is False
    assert _ages_after_the_night(organization) == [5, 50, 500]


def test_a_whole_version_keeps_days_that_somebody_saved(
    auth_client, organization, old_value
):
    _save(auth_client, privacy={"retention": {"request_log_days": 30}})
    _post_whole(auth_client, guardrails={"fail_open": True})

    assert _state(auth_client)["deletes"] is True
    assert _ages_after_the_night(organization) == [5]


@pytest.mark.parametrize(
    ("days", "left"), [(100, [5, 50]), (None, [5, 50, 500])], ids=["other", "no"]
)
def test_a_whole_version_with_other_days_counts(
    auth_client, organization, old_value, days, left
):
    _save(auth_client, privacy={"retention": {"request_log_days": 30}})
    privacy = {"retention": {"request_log_days": days}} if days else {}
    _post_whole(auth_client, privacy=privacy)

    row = AgentccSavedLogRetention.objects.filter(organization=organization).first()
    assert (row.request_log_days if row else None) == days
    assert _ages_after_the_night(organization) == left


@pytest.mark.parametrize("stored", ["request_log_days", "requestLogDays"])
@pytest.mark.parametrize("sent", ["request_log_days", "requestLogDays"])
@pytest.mark.parametrize("saved", [False, True], ids=["waiting", "saved"])
def test_a_null_clears_the_days_under_both_names(
    auth_client, organization, old_value, stored, sent, saved
):
    old_value.privacy = {"retention": {stored: 30, "store_bodies": True}}
    old_value.save(update_fields=["privacy"])
    if saved:
        _save(auth_client, privacy={"retention": {stored: 30}})

    _save(auth_client, privacy={"retention": {sent: None}})

    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    assert active.privacy == {"retention": {"store_bodies": True}}
    assert not AgentccSavedLogRetention.objects.exists()
    assert _state(auth_client)["days"] is None
    assert _ages_after_the_night(organization) == [5, 50, 500]


def test_a_null_beside_a_number_leaves_the_number(auth_client, organization, old_value):
    old_value.privacy = {"retention": {"requestLogDays": 30}}
    old_value.save(update_fields=["privacy"])

    # What the page sends for a number that was stored under the older name.
    retained = {"request_log_days": 100, "requestLogDays": None}
    _save(auth_client, privacy={"retention": retained})

    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    assert active.privacy == {"retention": {"request_log_days": 100}}
    assert _ages_after_the_night(organization) == [5, 50]


@pytest.mark.parametrize("name", ["attempt_days", "attemptDays"])
def test_a_null_for_attempts_is_no_save_either(
    auth_client, organization, old_value, name
):
    old_value.privacy = {"retention": {"request_log_days": 30, "attemptDays": 7}}
    old_value.save(update_fields=["privacy"])

    _save(auth_client, privacy={"retention": {name: None}})

    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    assert active.privacy == {"retention": {"request_log_days": 30}}
    assert not AgentccSavedLogRetention.objects.exists()


def test_an_older_version_that_is_restored_starts_no_deletion(
    auth_client, organization, old_value
):
    _save(auth_client, privacy={"retention": {"request_log_days": 100}})

    # Fewer days than somebody saved since: that would delete more.
    reply = auth_client.post(f"{VERSIONS}{old_value.pk}/activate/")
    assert reply.status_code == 200, reply.json()

    assert _state(auth_client) | {"oldest_log_at": None} == {
        "days": 30,
        "deletes": False,
        "oldest_log_at": None,
    }
    assert _ages_after_the_night(organization) == [5, 50, 500]


def test_a_restored_version_without_days_forgets_them(auth_client, organization, logs):
    without = AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True, privacy={}
    )
    _save(auth_client, privacy={"retention": {"request_log_days": 100}})
    with_days = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )

    auth_client.post(f"{VERSIONS}{without.pk}/activate/")
    assert not AgentccSavedLogRetention.objects.exists()

    auth_client.post(f"{VERSIONS}{with_days.pk}/activate/")
    assert _state(auth_client)["days"] == 100
    assert _state(auth_client)["deletes"] is False
    assert _ages_after_the_night(organization) == [5, 50, 500]


def test_no_days_any_more_is_forgotten(auth_client, organization, old_value):
    _save(auth_client, privacy={"retention": {"request_log_days": 30}})
    _save(auth_client, privacy={"retention": {"request_log_days": None}})
    assert not AgentccSavedLogRetention.objects.exists()

    # Also when the version with the days comes back.
    auth_client.post(f"{VERSIONS}{old_value.pk}/activate/")
    assert _ages_after_the_night(organization) == [5, 50, 500]


def test_days_for_attempts_wait_for_a_save_of_their_own(
    auth_client, organization, old_value
):
    privacy = {"retention": {"request_log_days": 30, "attempt_days": 7}}
    old_value.privacy = privacy
    old_value.save(update_fields=["privacy"])
    none = retention.RetentionPolicy(None, None)
    assert retention.entered_retention(organization.pk, privacy) == none

    _save(auth_client, privacy={"retention": {"request_log_days": 30}})
    assert retention.entered_retention(
        organization.pk, privacy
    ) == retention.RetentionPolicy(30, None)

    _save(auth_client, privacy={"retention": {"attempt_days": 7}})
    assert retention.entered_retention(
        organization.pk, privacy
    ) == retention.RetentionPolicy(30, 7)


def test_a_refused_save_counts_for_nothing(auth_client, organization, old_value):
    reply = auth_client.post(
        UPDATE,
        {
            "privacy": {"retention": {"request_log_days": 30}},
            "tool_policy": {"no_such_key": True},
        },
        format="json",
    )
    assert reply.status_code == 400
    assert not AgentccSavedLogRetention.objects.exists()


def test_a_number_that_is_too_large_says_so(auth_client, organization, old_value):
    reply = auth_client.post(
        UPDATE,
        {"privacy": {"retention": {"request_log_days": 1_000_000_000_000}}},
        format="json",
    )

    assert reply.status_code == 400
    assert "privacy.retention.request_log_days" in str(reply.json())
    assert "36500" in str(reply.json())
    assert not AgentccSavedLogRetention.objects.exists()
