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


def test_a_whole_version_through_the_api_counts(auth_client, organization, old_value):
    reply = auth_client.post(
        VERSIONS, {"privacy": {"retention": {"request_log_days": 30}}}, format="json"
    )
    assert reply.status_code in (200, 201), reply.json()

    assert _ages_after_the_night(organization) == [5]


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
