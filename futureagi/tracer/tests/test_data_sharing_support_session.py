"""Support sessions cannot leave a copy of customer data, or a way to it, behind.

Scheduled and one-off exports, shared links and alert destinations all outlive
the session that made them. Reads stay open, and the person's own sign-in keeps
every write.
"""

import uuid
from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.services.sos_service import start_sos_session
from tfc.tests.sign_in import SignedInClient, sign_in
from tracer.models.bulk_export import BulkExportJob
from tracer.models.export_schedule import ExportSchedule
from tracer.models.monitor import UserAlertMonitor
from tracer.models.shared_link import SharedLink, SharedLinkAccess
from tracer.tests._topics import live, switch_on, topic
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)

pytestmark = pytest.mark.django_db

SCHEDULES = "/tracer/export-schedules/"
EXPORTS = "/tracer/bulk-exports/"
LINKS = "/tracer/shared-links/"
MONITORS = "/tracer/user-alerts/"
TOPIC_ALERTS = "/tracer/topics/alerts/"
SLACK = "https://hooks.slack.com/services/T000/B000/support-fixture"


@pytest.fixture
def support(user, workspace):
    access = start_sos_session(user, source="tracer-data-sharing")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


@pytest.fixture
def owner(user, workspace):
    return sign_in(user, workspace=workspace)


@pytest.fixture
def schedule(observe_project, user):
    return ExportSchedule.objects.create(
        project=observe_project,
        created_by=user,
        row_type="traces",
        format="csv",
        filters={"filters": []},
        interval="hourly",
        destination={"bucket": "customer", "prefix": "a", "region": "us-east-1"},
        encrypted_credentials=b"encrypted-fixture",
    )


@pytest.fixture
def failed_export(observe_project, user):
    return BulkExportJob.objects.create(
        project=observe_project,
        created_by=user,
        status="failed",
        row_type="traces",
        filters={"filters": []},
        format="csv",
    )


@pytest.fixture
def link(observe_project, user, workspace):
    return SharedLink.objects.create(
        resource_type="project",
        resource_id=str(observe_project.id),
        access_type="restricted",
        organization=workspace.organization,
        workspace=workspace,
        created_by=user,
    )


@pytest.fixture
def monitor(observe_project, workspace):
    return UserAlertMonitor.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        project=observe_project,
        name="Error rate",
        metric_type="count_of_errors",
        threshold_operator="greater_than",
        threshold_type="static",
        critical_threshold_value=0.1,
        alert_frequency=60,
    )


def _rows(model):
    manager = getattr(model, "no_workspace_objects", model.objects)
    return list(manager.order_by("pk").values())


def _assert_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "support_session"


def _schedule_body(project):
    return {
        "project_id": str(project.id),
        "row_type": "traces",
        "format": "csv",
        "filters": {"filters": []},
        "interval": "hourly",
        "destination": {"bucket": "elsewhere", "prefix": "x", "region": "us-east-1"},
        "credentials": {"access_key_id": "synthetic", "secret_access_key": "synthetic"},
    }


def test_support_session_cannot_write_export_schedules(
    support, observe_project, schedule
):
    before = _rows(ExportSchedule)
    detail = f"{SCHEDULES}{schedule.id}/"

    with patch("tracer.services.export_destination.build_destination") as destination:
        for response in (
            support.post(SCHEDULES, _schedule_body(observe_project), format="json"),
            support.patch(detail, {"enabled": False}, format="json"),
            support.delete(detail),
            support.post(
                f"{SCHEDULES}test-connection/",
                {"project_id": str(observe_project.id)},
                format="json",
            ),
        ):
            _assert_refused(response)

    destination.assert_not_called()
    assert _rows(ExportSchedule) == before


def test_support_session_reads_export_schedules(support, observe_project, schedule):
    listed = support.get(SCHEDULES, {"project_id": str(observe_project.id)})
    detail = support.get(f"{SCHEDULES}{schedule.id}/")

    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert [row["id"] for row in listed.json()["results"]] == [str(schedule.id)]
    assert detail.status_code == status.HTTP_200_OK, detail.content


def test_owner_still_changes_and_removes_an_export_schedule(owner, schedule):
    detail = f"{SCHEDULES}{schedule.id}/"

    changed = owner.patch(detail, {"enabled": False}, format="json")
    assert changed.status_code == status.HTTP_200_OK, changed.content
    schedule.refresh_from_db()
    assert schedule.enabled is False

    assert owner.delete(detail).status_code == status.HTTP_204_NO_CONTENT


def test_support_session_cannot_start_an_export(
    support, observe_project, failed_export
):
    with patch("tracer.views.bulk_export.process_bulk_export.delay") as delay:
        for response in (
            support.post(
                EXPORTS,
                {
                    "project_id": str(observe_project.id),
                    "row_type": "traces",
                    "filters": {"filters": []},
                    "format": "csv",
                },
                format="json",
            ),
            support.post(f"{EXPORTS}{failed_export.id}/retry/", {}, format="json"),
        ):
            _assert_refused(response)

    delay.assert_not_called()
    assert BulkExportJob.objects.count() == 1
    listed = support.get(EXPORTS, {"project_id": str(observe_project.id)})
    assert listed.status_code == status.HTTP_200_OK, listed.content


def test_owner_still_retries_an_export(owner, failed_export):
    with patch("tracer.views.bulk_export.process_bulk_export.delay"):
        response = owner.post(f"{EXPORTS}{failed_export.id}/retry/", {}, format="json")

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content


def test_support_session_cannot_write_shared_links(support, observe_project, link):
    access = SharedLinkAccess.objects.create(
        shared_link=link, email="colleague@example.com"
    )
    before = (_rows(SharedLink), _rows(SharedLinkAccess))
    detail = f"{LINKS}{link.id}/"

    for response in (
        support.post(
            LINKS,
            {
                "resource_type": "project",
                "resource_id": str(observe_project.id),
                "access_type": "public",
            },
            format="json",
        ),
        support.put(detail, {"access_type": "public"}, format="json"),
        support.patch(detail, {"access_type": "public"}, format="json"),
        support.delete(detail),
        support.post(f"{detail}reissue/"),
        support.post(f"{detail}rotate/"),
        support.post(
            f"{detail}access/", {"emails": ["outside@example.com"]}, format="json"
        ),
        support.delete(f"{detail}access/{access.id}/"),
    ):
        _assert_refused(response)

    assert (_rows(SharedLink), _rows(SharedLinkAccess)) == before
    listed = support.get(LINKS)
    assert listed.status_code == status.HTTP_200_OK, listed.content


def test_owner_still_creates_a_shared_link(owner, observe_project):
    response = owner.post(
        LINKS,
        {
            "resource_type": "project",
            "resource_id": str(observe_project.id),
            "access_type": "public",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content


def test_support_session_cannot_write_alerts(support, observe_project, monitor):
    before = _rows(UserAlertMonitor)
    detail = f"{MONITORS}{monitor.id}/"
    body = {
        "project": str(observe_project.id),
        "name": "Sent elsewhere",
        "slack_webhook_url": SLACK,
    }

    for response in (
        support.post(MONITORS, body, format="json"),
        support.put(detail, body, format="json"),
        support.patch(detail, {"slack_webhook_url": SLACK}, format="json"),
        support.delete(MONITORS, {"ids": [str(monitor.id)]}, format="json"),
        support.post(
            f"{MONITORS}bulk-mute/", {"ids": [str(monitor.id)]}, format="json"
        ),
        support.post(f"{MONITORS}duplicate/", {"id": str(monitor.id)}, format="json"),
    ):
        _assert_refused(response)

    assert _rows(UserAlertMonitor) == before
    read = support.get(f"{MONITORS}{monitor.id}/details/")
    assert read.status_code == status.HTTP_200_OK, read.content


def test_owner_still_changes_an_alert(owner, monitor):
    response = owner.patch(
        f"{MONITORS}{monitor.id}/", {"slack_webhook_url": SLACK}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    monitor.refresh_from_db()
    assert monitor.slack_webhook_url == SLACK


@pytest.fixture
def topics_on(_keep_service_state, settings, monkeypatch):
    from tracer.services.topics import alerts

    switch_on(settings, monkeypatch)
    monkeypatch.setattr(alerts, "current_reading", lambda *args, **kwargs: (0.61, 100))
    monkeypatch.setattr(alerts, "unit_count", lambda *args, **kwargs: 100)


def _topic_alert(project, watched):
    return {
        "project_id": str(project.id),
        "topic_id": str(watched.id),
        "lens": "want",
        "kind": "measure_below",
        "measure": "resolution_rate",
        "threshold": 0.85,
        "slack_webhook_url": SLACK,
        "emails": [],
    }


@pytest.mark.usefixtures("topics_on")
def test_only_the_persons_own_sign_in_writes_topic_alerts(
    support, owner, observe_project
):
    live(observe_project)
    body = _topic_alert(observe_project, topic(observe_project, "Refund status"))

    _assert_refused(support.post(TOPIC_ALERTS, body, format="json"))
    assert _rows(UserAlertMonitor) == []

    created = owner.post(TOPIC_ALERTS, body, format="json")
    assert created.status_code == status.HTTP_200_OK, created.content
    detail = f"{TOPIC_ALERTS}{created.json()['result']['alert']['id']}/"
    before = _rows(UserAlertMonitor)

    _assert_refused(
        support.patch(detail, {"emails": ["outside@example.com"]}, format="json")
    )
    _assert_refused(support.delete(detail))
    assert _rows(UserAlertMonitor) == before

    listed = support.get(TOPIC_ALERTS, {"project_id": str(observe_project.id)})
    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert len(listed.json()["result"]["alerts"]) == 1


def test_refusal_does_not_depend_on_the_link_existing(support):
    _assert_refused(support.delete(f"{LINKS}{uuid.uuid4()}/"))
