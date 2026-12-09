"""Endpoint tests for the public monitors API.

``GET /tracer/public/v1/projects/<project_id>/monitors/`` lists a project's
Observe monitors (alerts), ``GET .../<monitor_id>/`` reads one with its latest
alert events, and ``POST .../<monitor_id>/mute/`` and ``.../unmute/`` switch
one off and on again, the same ``is_mute`` switch the app's bulk mute writes.
Delivery channels are named by kind only: no address, URL or key is returned.
"""

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.workspace import Workspace
from tfc.constants.levels import Level
from tracer.models.monitor import UserAlertMonitor, UserAlertMonitorLog
from tracer.tests.test_public_api_viewer_write import _mint, _person
from tracer.tests.test_public_query_api import _client_for, _new_key, _project
from tracer.utils import monitor as monitor_mod

BASE = "/tracer/public/v1/projects"

pytestmark = pytest.mark.django_db

SLACK_URL = "https://hooks.slack.com/services/T0FAKE00/B0FAKE00/SlackSecretToken9z"
WEBHOOK_URL = "https://hooks.example.com/in/webhook-secret-path-4821"
PAGERDUTY_KEY = "pdroutingkeysecret0123456789abcdef"
EMAIL = "oncall-secret@example.com"
DYNATRACE_URL = "https://dt-secret-env.live.dynatrace.example.com"
DYNATRACE_TOKEN = "dt0c01.SECRETDYNATRACETOKEN"
SECRETS = (
    SLACK_URL,
    WEBHOOK_URL,
    PAGERDUTY_KEY,
    EMAIL,
    DYNATRACE_URL,
    DYNATRACE_TOKEN,
    "SlackSecretToken9z",
    "webhook-secret-path-4821",
)

LIST_FIELDS = {
    "id",
    "name",
    "metric_type",
    "metric",
    "threshold",
    "muted",
    "channels",
    "last_triggered_at",
    "created_at",
}
THRESHOLD_FIELDS = {
    "operator",
    "type",
    "critical",
    "warning",
    "alert_frequency_minutes",
    "metric_value",
}
EVENT_FIELDS = {"id", "triggered_at", "resolved_at", "severity", "resolved"}


def _url(project, monitor=None, action=None):
    url = f"{BASE}/{project.id}/monitors/"
    if monitor is not None:
        url += f"{monitor.id}/"
    if action:
        url += f"{action}/"
    return url


def _monitor(owner, name="Error spike", **extra):
    """A monitor in ``owner``'s organization and workspace, on ``owner`` unless
    ``project`` is passed (``project=None`` for an organization-level one)."""
    values = {
        "organization": owner.organization,
        "workspace": owner.workspace,
        "project": owner,
        "name": name,
        "metric_type": "count_of_errors",
        "threshold_operator": "greater_than",
        "threshold_type": "static",
        "critical_threshold_value": 10.0,
        "warning_threshold_value": 5.0,
        "alert_frequency": 15,
        "is_mute": False,
        "notification_emails": [EMAIL],
        "slack_webhook_url": SLACK_URL,
        "webhook_url": WEBHOOK_URL,
        "pagerduty_routing_key": PAGERDUTY_KEY,
        "dynatrace_environment_url": DYNATRACE_URL,
        "dynatrace_api_token": DYNATRACE_TOKEN,
    }
    values.update(extra)
    return UserAlertMonitor.no_workspace_objects.create(**values)


def _event(monitor, kind="critical", **extra):
    return UserAlertMonitorLog.objects.create(
        alert=monitor,
        type=kind,
        message="Errors above the critical level",
        link="https://app.example.com/secret-link",
        **extra,
    )


def _muted(monitor):
    return UserAlertMonitor.no_workspace_objects.get(pk=monitor.pk).is_mute


@pytest.fixture
def project(organization, workspace):
    return _project(organization, workspace, "Monitors")


@pytest.fixture
def full_client(api_client, organization, user):
    key, secret = _new_key(organization, user)
    return _client_for(type(api_client), key, secret)


@pytest.fixture
def read_client(api_client, organization, user):
    key, secret = _new_key(organization, user, name="Read key")
    key.scope = "observe:read"
    key.save(update_fields=["scope"])
    return _client_for(type(api_client), key, secret)


@pytest.fixture
def member(organization, workspace):
    return _person(organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER)


@pytest.fixture
def viewer(organization, workspace):
    return _person(organization, workspace, Level.VIEWER, Level.WORKSPACE_VIEWER)


# ---------------------------------------------------------------------------
# list and read
# ---------------------------------------------------------------------------


class TestRead:
    def test_read_key_lists_with_exact_fields(self, read_client, project):
        monitor = _monitor(project)
        _event(monitor)

        response = read_client.get(_url(project))

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert set(body) == {"data", "next_cursor", "has_more"}
        assert body["has_more"] is False and body["next_cursor"] is None
        [row] = body["data"]
        assert set(row) == LIST_FIELDS
        assert row["id"] == str(monitor.id)
        assert row["name"] == "Error spike"
        assert row["metric_type"] == "count_of_errors"
        assert set(row["threshold"]) == THRESHOLD_FIELDS
        assert row["threshold"] == {
            "operator": "greater_than",
            "type": "static",
            "critical": 10.0,
            "warning": 5.0,
            "alert_frequency_minutes": 15,
            "metric_value": None,
        }
        assert row["muted"] is False
        assert row["channels"] == [
            "email",
            "slack",
            "webhook",
            "pagerduty",
            "dynatrace",
        ]
        assert row["last_triggered_at"] is not None
        assert row["created_at"] is not None

    def test_threshold_shows_the_chosen_eval_value(self, read_client, project):
        monitor = _monitor(
            project,
            metric_type="evaluation_metrics",
            metric=str(uuid.uuid4()),
            threshold_metric_value="Failed",
        )

        [row] = read_client.get(_url(project)).json()["data"]
        detail = read_client.get(_url(project, monitor)).json()["data"]

        assert row["threshold"]["metric_value"] == "Failed"
        assert detail["threshold"]["metric_value"] == "Failed"

    def test_never_triggered_monitor_has_null_last_trigger(self, read_client, project):
        _monitor(project, slack_webhook_url=None, webhook_url=None)

        [row] = read_client.get(_url(project)).json()["data"]

        assert row["last_triggered_at"] is None
        assert row["channels"] == ["email", "pagerduty", "dynatrace"]

    def test_detail_has_latest_events_capped_at_twenty(self, read_client, project):
        monitor = _monitor(project)
        now = timezone.now()
        for index in range(23):
            event = _event(monitor, "warning" if index % 2 else "critical")
            UserAlertMonitorLog.objects.filter(pk=event.pk).update(
                created_at=now - timedelta(minutes=index)
            )

        response = read_client.get(_url(project, monitor))

        assert response.status_code == status.HTTP_200_OK, response.content
        data = response.json()["data"]
        assert set(data) == LIST_FIELDS | {"events"}
        assert len(data["events"]) == 20
        assert set(data["events"][0]) == EVENT_FIELDS
        assert data["events"][0]["severity"] == "critical"
        stamps = [event["triggered_at"] for event in data["events"]]
        assert stamps == sorted(stamps, reverse=True)

    def test_list_pages_with_cursor(self, read_client, project):
        made = [_monitor(project, name=f"m{index}") for index in range(3)]

        first = read_client.get(_url(project), {"limit": 2}).json()
        second = read_client.get(
            _url(project), {"limit": 2, "cursor": first["next_cursor"]}
        ).json()

        assert first["has_more"] is True and len(first["data"]) == 2
        assert second["has_more"] is False and second["next_cursor"] is None
        ids = [row["id"] for row in first["data"] + second["data"]]
        assert sorted(ids) == sorted(str(monitor.id) for monitor in made)

    def test_tampered_cursor_is_400(self, read_client, project):
        for index in range(3):
            _monitor(project, name=f"m{index}")
        cursor = read_client.get(_url(project), {"limit": 2}).json()["next_cursor"]
        tampered = cursor[:-3] + ("xyz" if cursor.endswith("abc") else "abc")

        response = read_client.get(_url(project), {"limit": 2, "cursor": tampered})
        intact = read_client.get(_url(project), {"limit": 2, "cursor": cursor})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json()["code"] == "invalid_cursor"
        assert intact.status_code == status.HTTP_200_OK, intact.content

    def test_cursor_reused_with_another_limit_is_400(self, read_client, project):
        for index in range(3):
            _monitor(project, name=f"m{index}")
        cursor = read_client.get(_url(project), {"limit": 2}).json()["next_cursor"]

        response = read_client.get(_url(project), {"limit": 1, "cursor": cursor})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json()["code"] == "cursor_mismatch"

    def test_unknown_query_field_is_400(self, read_client, project):
        response = read_client.get(_url(project), {"bogus": "1"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_no_channel_secret_in_any_response(self, read_client, full_client, project):
        monitor = _monitor(project)
        _event(monitor)

        responses = [
            read_client.get(_url(project)),
            read_client.get(_url(project, monitor)),
            full_client.post(_url(project, monitor, "mute"), {}, format="json"),
            full_client.post(_url(project, monitor, "unmute"), {}, format="json"),
        ]

        for response in responses:
            # Served answers only: a missing route's 404 holds no secret either.
            assert response.status_code == status.HTTP_200_OK, response.content
            text = response.content.decode()
            for secret in SECRETS:
                assert secret not in text
            assert "secret-link" not in text

    def test_deleted_monitor_is_not_listed_or_read(self, read_client, project):
        monitor = _monitor(project)
        UserAlertMonitor.no_workspace_objects.filter(pk=monitor.pk).update(deleted=True)

        assert read_client.get(_url(project)).json()["data"] == []
        assert (
            read_client.get(_url(project, monitor)).status_code
            == status.HTTP_404_NOT_FOUND
        )


# ---------------------------------------------------------------------------
# mute and unmute
# ---------------------------------------------------------------------------


class TestMute:
    def test_full_key_mutes_and_unmutes(self, full_client, project):
        monitor = _monitor(project)

        muted = full_client.post(_url(project, monitor, "mute"), {}, format="json")

        assert muted.status_code == status.HTTP_200_OK, muted.content
        assert muted.json()["data"]["muted"] is True
        assert "enabled" not in muted.json()["data"]
        assert _muted(monitor) is True

        unmuted = full_client.post(_url(project, monitor, "unmute"), {}, format="json")

        assert unmuted.status_code == status.HTTP_200_OK, unmuted.content
        assert unmuted.json()["data"]["muted"] is False
        assert "enabled" not in unmuted.json()["data"]
        assert _muted(monitor) is False

    def test_member_key_mutes(self, member, organization, workspace, project):
        monitor = _monitor(project)
        key = _mint(member, organization, workspace)

        response = key.client.post(_url(project, monitor, "mute"), {}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert _muted(monitor) is True

    def test_mute_changes_only_the_mute_switch(self, full_client, project):
        monitor = _monitor(project)
        before = UserAlertMonitor.no_workspace_objects.values().get(pk=monitor.pk)

        response = full_client.post(_url(project, monitor, "mute"), {}, format="json")

        after = UserAlertMonitor.no_workspace_objects.values().get(pk=monitor.pk)
        changed = {key for key in before if before[key] != after[key]}
        assert response.status_code == status.HTTP_200_OK, response.content
        assert "is_mute" in changed
        assert changed <= {"is_mute", "updated_at"}
        assert UserAlertMonitorLog.objects.filter(alert=monitor).count() == 0

    def test_muting_twice_is_idempotent(self, full_client, project):
        monitor = _monitor(project)
        url = _url(project, monitor, "mute")

        first = full_client.post(url, {}, format="json")
        second = full_client.post(url, {}, format="json")

        assert first.status_code == second.status_code == status.HTTP_200_OK
        assert first.json()["data"] == second.json()["data"]
        assert _muted(monitor) is True

    def test_unmuting_twice_is_idempotent(self, full_client, project):
        monitor = _monitor(project, is_mute=True)
        url = _url(project, monitor, "unmute")

        first = full_client.post(url, {}, format="json")
        second = full_client.post(url, {}, format="json")

        assert first.status_code == second.status_code == status.HTTP_200_OK
        assert _muted(monitor) is False

    def test_evaluator_skips_a_muted_monitor(self, full_client, project):
        monitor = _monitor(project)
        full_client.post(_url(project, monitor, "mute"), {}, format="json")

        with (
            mock.patch.object(monitor_mod, "AnalyticsQueryService") as analytics,
            mock.patch.object(monitor_mod, "_send_alert_email") as email,
            mock.patch.object(monitor_mod, "_send_slack_notification") as slack,
        ):
            analytics.return_value.execute_ch_query.return_value = SimpleNamespace(
                data=[{"value": 2000.0}]
            )
            result = monitor_mod.process_monitor_task._original_func(
                str(monitor.pk), timezone.now().isoformat()
            )

        assert result is None
        analytics.return_value.execute_ch_query.assert_not_called()
        email.assert_not_called()
        slack.assert_not_called()
        assert not UserAlertMonitor.objects.filter(is_mute=False, pk=monitor.pk)

    def test_unmuted_monitor_is_checked_again(self, full_client, project):
        monitor = _monitor(project, is_mute=True)
        full_client.post(_url(project, monitor, "unmute"), {}, format="json")

        assert UserAlertMonitor.objects.filter(is_mute=False, pk=monitor.pk).exists()

    @pytest.mark.parametrize("action", ["mute", "unmute"])
    def test_unknown_body_field_is_400(self, full_client, project, action):
        monitor = _monitor(project, is_mute=action == "unmute")

        response = full_client.post(
            _url(project, monitor, action), {"until": "2030-01-01"}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert _muted(monitor) is (action == "unmute")


# ---------------------------------------------------------------------------
# who may change a monitor, and whose monitor it is
# ---------------------------------------------------------------------------


class TestAccess:
    @pytest.mark.parametrize("action", ["mute", "unmute"])
    def test_read_scope_key_is_refused(self, read_client, project, action):
        monitor = _monitor(project, is_mute=action == "unmute")

        response = read_client.post(_url(project, monitor, action), {}, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert _muted(monitor) is (action == "unmute")

    @pytest.mark.parametrize("action", ["mute", "unmute"])
    def test_viewer_key_is_refused(
        self, viewer, organization, workspace, project, action
    ):
        monitor = _monitor(project, is_mute=action == "unmute")
        key = _mint(viewer, organization, workspace)

        response = key.client.post(_url(project, monitor, action), {}, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert _muted(monitor) is (action == "unmute")

    def test_viewer_key_can_still_read(self, viewer, organization, workspace, project):
        _monitor(project)
        key = _mint(viewer, organization, workspace)

        assert key.client.get(_url(project)).status_code == status.HTTP_200_OK

    def test_unauthenticated_is_401(self, api_client, project):
        monitor = _monitor(project)

        assert api_client.get(_url(project)).status_code == status.HTTP_401_UNAUTHORIZED
        assert (
            api_client.post(
                _url(project, monitor, "mute"), {}, format="json"
            ).status_code
            == status.HTTP_401_UNAUTHORIZED
        )

    def test_monitor_of_another_project_is_404(
        self, full_client, organization, workspace, project
    ):
        other = _project(organization, workspace, "Other")
        theirs = _monitor(other)
        missing = full_client.get(_url(project, SimpleNamespace(id=uuid.uuid4())))

        read = full_client.get(_url(project, theirs))
        mute = full_client.post(_url(project, theirs, "mute"), {}, format="json")
        unmute = full_client.post(_url(project, theirs, "unmute"), {}, format="json")

        for response in (read, mute, unmute):
            assert response.status_code == status.HTTP_404_NOT_FOUND
            assert response.json() == missing.json()
        assert _muted(theirs) is False
        assert full_client.get(_url(project)).json()["data"] == []

    def test_unknown_field_on_another_projects_monitor_is_still_404(
        self, full_client, organization, workspace, project
    ):
        theirs = _monitor(_project(organization, workspace, "Other"))
        mine = _monitor(project, name="Mine")
        missing = full_client.post(
            _url(project, SimpleNamespace(id=uuid.uuid4()), "mute"),
            {"bogus": 1},
            format="json",
        )

        response = full_client.post(
            _url(project, theirs, "mute"), {"bogus": 1}, format="json"
        )
        own = full_client.get(_url(project, mine))
        own_bogus = full_client.post(
            _url(project, mine, "mute"), {"bogus": 1}, format="json"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["code"] == "not_found"
        assert response.json() == missing.json()
        assert _muted(theirs) is False
        assert own.status_code == status.HTTP_200_OK, own.content
        assert own.json()["data"]["id"] == str(mine.id)
        assert own_bogus.status_code == status.HTTP_400_BAD_REQUEST
        assert _muted(mine) is False

    def test_other_organizations_project_and_monitor_are_404(
        self, full_client, project
    ):
        from accounts.models.organization import Organization
        from accounts.models.user import User

        stranger_org = Organization.objects.create(name=f"Other {uuid.uuid4().hex[:6]}")
        owner = User.objects.create_user(
            email=f"other-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Other Owner",
            organization=stranger_org,
        )
        stranger_ws = Workspace.objects.create(
            name="Other ws", organization=stranger_org, created_by=owner
        )
        foreign = _project(stranger_org, stranger_ws, "Foreign")
        theirs = _monitor(foreign)
        mine = _monitor(project, name="Mine")
        missing = full_client.get(_url(SimpleNamespace(id=uuid.uuid4())))

        for response in (
            full_client.get(_url(foreign)),
            full_client.get(_url(foreign, theirs)),
            full_client.post(_url(foreign, theirs, "mute"), {}, format="json"),
            full_client.post(_url(foreign, theirs, "unmute"), {}, format="json"),
        ):
            assert response.status_code == status.HTTP_404_NOT_FOUND
            assert response.json()["code"] == "not_found"
            assert response.json() == missing.json()
        assert _muted(theirs) is False
        own = full_client.get(_url(project, mine))
        assert own.status_code == status.HTTP_200_OK, own.content
        assert own.json()["data"]["id"] == str(mine.id)

    def test_key_pinned_to_another_workspace_does_not_reach_this_project(
        self, user, organization, project
    ):
        pinned = Workspace.no_workspace_objects.create(
            name=f"Pinned {uuid.uuid4().hex[:6]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        person = _person(organization, pinned, Level.MEMBER, Level.WORKSPACE_MEMBER)
        key = _mint(person, organization, pinned, workspace_id=str(pinned.id))
        assert key.row.workspace_id == pinned.id
        here = _monitor(project)
        pinned_project = _project(organization, pinned, "Pinned")
        reachable = _monitor(pinned_project, name="In the pinned workspace")

        for response in (
            key.client.get(_url(project)),
            key.client.get(_url(project, here)),
            key.client.post(_url(project, here, "mute"), {}, format="json"),
        ):
            assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
            assert response.json()["code"] == "not_found"
        assert _muted(here) is False
        own = key.client.get(_url(pinned_project, reachable))
        assert own.status_code == status.HTTP_200_OK, own.content
        assert own.json()["data"]["id"] == str(reachable.id)

    def test_organization_level_monitor_is_not_reached_through_a_project(
        self, full_client, project
    ):
        mine = _monitor(project, name="Mine")
        org_open = _monitor(project, name="Org open", project=None)
        org_muted = _monitor(project, name="Org muted", project=None, is_mute=True)

        listed = full_client.get(_url(project))

        assert listed.status_code == status.HTTP_200_OK, listed.content
        assert [row["id"] for row in listed.json()["data"]] == [str(mine.id)]
        for response in (
            full_client.get(_url(project, org_open)),
            full_client.post(_url(project, org_open, "mute"), {}, format="json"),
            full_client.post(_url(project, org_muted, "unmute"), {}, format="json"),
        ):
            assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
            assert response.json()["code"] == "not_found"
        assert _muted(org_open) is False
        assert _muted(org_muted) is True
