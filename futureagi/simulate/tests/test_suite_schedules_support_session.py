"""Suite schedules keep support sessions read-only."""

import pytest
from rest_framework import status

from accounts.services.sos_service import start_sos_session
from simulate.models import HarnessNamedSuite, HarnessNamedSuiteMember, SuiteSchedule
from simulate.tests.test_harness_scenario_amend import SUITE, _job
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = pytest.mark.django_db


@pytest.fixture
def environment(user, workspace):
    return _job(user, workspace, SUITE)


@pytest.fixture
def suite(environment, user):
    named = HarnessNamedSuite.no_workspace_objects.create(
        organization=environment.organization,
        workspace=environment.workspace,
        environment=environment,
        name="Nightly",
        created_by=user,
    )
    for key in ("one", "two"):
        HarnessNamedSuiteMember.no_workspace_objects.create(
            named_suite=named, scenario_key=key
        )
    return named


def _base(environment):
    return f"/simulate/api/harness-environments/{environment.id}/suite-schedules/"


def _support_client(user, workspace):
    access = start_sos_session(user, source="simulate-suite-schedules")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _schedule(environment, suite, user):
    return SuiteSchedule.no_workspace_objects.create(
        organization=environment.organization,
        workspace=environment.workspace,
        environment=environment,
        named_suite=suite,
        cadence="daily",
        hour_utc=6,
        created_by=user,
    )


def _state(schedule):
    return list(SuiteSchedule.no_workspace_objects.filter(id=schedule.id).values())


def _assert_support_refusal(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "support_session"


def test_support_session_cannot_create_or_change_schedule(
    user, workspace, environment, suite
):
    schedule = _schedule(environment, suite, user)
    detail = f"{_base(environment)}{schedule.id}/"
    client = _support_client(user, workspace)
    before = _state(schedule)

    responses = [
        client.post(
            _base(environment),
            {
                "named_suite_id": str(suite.id),
                "cadence": "daily",
                "hour_utc": 7,
            },
            format="json",
        ),
        client.patch(detail, {"hour_utc": 8}, format="json"),
        client.post(f"{detail}pause/"),
        client.post(f"{detail}resume/"),
        client.delete(detail),
    ]

    for response in responses:
        _assert_support_refusal(response)
    assert _state(schedule) == before
    assert (
        SuiteSchedule.no_workspace_objects.filter(environment=environment).count() == 1
    )


def test_support_session_can_list_retrieve_and_read_history(
    user, workspace, environment, suite
):
    schedule = _schedule(environment, suite, user)
    detail = f"{_base(environment)}{schedule.id}/"
    client = _support_client(user, workspace)

    listed = client.get(_base(environment))
    retrieved = client.get(detail)
    history = client.get(f"{detail}history/")

    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert retrieved.status_code == status.HTTP_200_OK, retrieved.content
    assert history.status_code == status.HTTP_200_OK, history.content
    assert listed.json()["schedules"][0]["id"] == str(schedule.id)
    assert retrieved.json()["id"] == str(schedule.id)
    assert history.json()["schedule"]["id"] == str(schedule.id)


def test_signed_in_member_can_create_and_pause_schedule(
    user, workspace, environment, suite
):
    client = sign_in(user, workspace=workspace)
    created = client.post(
        _base(environment),
        {
            "named_suite_id": str(suite.id),
            "cadence": "daily",
            "hour_utc": 4,
        },
        format="json",
    )
    assert created.status_code == status.HTTP_201_CREATED, created.content
    schedule_id = created.json()["id"]

    paused = client.post(f"{_base(environment)}{schedule_id}/pause/")

    assert paused.status_code == status.HTTP_200_OK, paused.content
    assert paused.json()["paused"] is True
