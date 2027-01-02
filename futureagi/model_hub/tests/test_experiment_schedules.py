"""Scheduled timetables on experiments: CRUD, tenancy, validation and slot math."""

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiment_schedules import ExperimentSchedule
from model_hub.models.experiments import ExperimentsTable
from model_hub.services import experiment_schedules as svc
from model_hub.tests.test_native_run_binding import make_native_world
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db
WEBHOOK = "https://hooks.example.com/services/T000/B000/secret-token"


def _utc(*args):
    return datetime(*args, tzinfo=UTC)


def _url(exp):
    return f"/model-hub/experiments/v2/{exp.id}/schedule/"


def _body(**overrides):
    return {
        "frequency": "daily",
        "time": "07:30",
        "weekday": 2,
        "timezone": "Europe/Berlin",
        "threshold": 1,
        "notification_emails": ["owner@example.com"],
        "webhook_url": WEBHOOK,
        **overrides,
    }


def _put(client, exp, **overrides):
    return client.put(_url(exp), _body(**overrides), format="json")


def _exp(name, org, ws, user):
    ds = Dataset.no_workspace_objects.create(
        name=f"{name}-ds",
        organization=org,
        workspace=ws,
        user=user,
        column_order=[],
        column_config={},
    )
    return ExperimentsTable.no_workspace_objects.create(
        dataset=ds, user=user, name=name
    )


@pytest.fixture
def experiment(organization, workspace, user, prompt_version):
    """An experiment that records its runs, as New experiment creates it."""
    return make_native_world(organization, workspace, user, prompt_version)[
        "experiment"
    ]


def _ws_headers(user, org, ws, org_role, org_lvl, ws_role, ws_lvl, tag):
    om, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=org,
        defaults={"role": org_role, "level": org_lvl, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user,
        workspace=ws,
        defaults={
            "role": ws_role,
            "level": ws_lvl,
            "is_active": True,
            "organization_membership": om,
        },
    )
    key = OrgApiKey.no_workspace_objects.create(
        name=tag,
        organization=org,
        user=user,
        type="user",
        workspace=ws,
        api_key=f"{tag}-pub",
        secret_key=f"{tag}-sec",
    )
    return {
        "HTTP_X_API_KEY": key.api_key,
        "HTTP_X_SECRET_KEY": key.secret_key,
        "HTTP_X_WORKSPACE_ID": str(ws.id),
    }


@pytest.fixture
def member_headers(organization, workspace):
    member = User.objects.create_user(
        email=f"m-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Plain Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    return _ws_headers(
        member,
        organization,
        workspace,
        OrganizationRoles.MEMBER,
        Level.MEMBER,
        OrganizationRoles.WORKSPACE_MEMBER,
        Level.WORKSPACE_MEMBER,
        f"mem-{uuid.uuid4().hex[:6]}",
    )


@pytest.fixture
def foreign_experiment(user):
    org = Organization.objects.create(name="Other org")
    ws = Workspace.no_workspace_objects.create(
        name="Other ws", organization=org, is_default=True, created_by=user
    )
    return _exp("Foreign exp", org, ws, user)


def test_read_without_schedule_gives_off_defaults(auth_client, experiment, user):
    res = auth_client.get(_url(experiment))
    assert res.status_code == 200 and res.json()["status"] is True
    r = res.json()["result"]
    assert r["frequency"] == "off" and r["time"] == "09:00"
    assert r["weekday"] == 0 and r["threshold"] == 0
    assert r["timezone"] == (user.last_timezone or "UTC")
    assert r["notification_emails"] == [] and r["webhook_url"] is None
    assert r["next_run_at"] is None and r["last_run_at"] is None


def test_create_update_and_clear_schedule_lifecycle(auth_client, experiment):
    res = _put(auth_client, experiment)
    assert res.status_code == 200
    r = res.json()["result"]
    assert {k: r[k] for k in _body()} == _body() and r["next_run_at"] is not None
    assert r["last_run_at"] is None
    assert auth_client.get(_url(experiment)).json()["result"] == r
    upd = _put(
        auth_client,
        experiment,
        frequency="weekly",
        weekday=4,
        time="22:15",
        threshold=3,
    )
    assert upd.status_code == 200 and upd.json()["result"]["frequency"] == "weekly"
    assert (
        ExperimentSchedule.no_workspace_objects.filter(experiment=experiment).count()
        == 1
    )
    cleared = _put(auth_client, experiment, frequency="off")
    assert cleared.status_code == 200 and cleared.json()["result"]["frequency"] == "off"
    assert cleared.json()["result"]["next_run_at"] is None
    assert auth_client.get(_url(experiment)).json()["result"]["frequency"] == "off"


def test_saving_a_schedule_pins_last_slot_at_save_time(auth_client, experiment):
    _put(auth_client, experiment, frequency="daily", time="00:00", timezone="UTC")
    saved = ExperimentSchedule.no_workspace_objects.get(experiment=experiment)
    assert saved.last_slot_at is not None and saved.last_run_id is None


def test_member_can_read_but_not_write(
    auth_client, api_client, member_headers, experiment
):
    _put(auth_client, experiment)
    assert api_client.get(_url(experiment), **member_headers).status_code == 200
    assert (
        api_client.put(
            _url(experiment), _body(threshold=9), format="json", **member_headers
        ).status_code
        == 403
    )
    assert auth_client.get(_url(experiment)).json()["result"]["threshold"] == 1


def test_other_organization_experiment_is_not_found(auth_client, foreign_experiment):
    assert auth_client.get(_url(foreign_experiment)).status_code == 404
    assert _put(auth_client, foreign_experiment).status_code == 404


def test_same_org_other_workspace_experiment_is_not_found(
    api_client, organization, user, experiment
):
    other_ws = Workspace.no_workspace_objects.create(
        name="Sibling ws", organization=organization, is_default=False, created_by=user
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=other_ws,
        level=Level.WORKSPACE_ADMIN,
        role="workspace_admin",
    )
    key = OrgApiKey.no_workspace_objects.create(
        name="sched-sib",
        organization=organization,
        user=user,
        type="user",
        workspace=other_ws,
        api_key="ss-pub",
        secret_key="ss-sec",
    )
    hdrs = {
        "HTTP_X_API_KEY": key.api_key,
        "HTTP_X_SECRET_KEY": key.secret_key,
        "HTTP_X_WORKSPACE_ID": str(other_ws.id),
    }
    assert api_client.get(_url(experiment), **hdrs).status_code == 404
    assert (
        api_client.put(_url(experiment), _body(), format="json", **hdrs).status_code
        == 404
    )


def test_schedule_route_requires_auth_and_rejects_unknown_id(
    api_client, auth_client, experiment
):
    assert api_client.get(_url(experiment)).status_code == 401
    assert _put(api_client, experiment).status_code == 401
    assert auth_client.get(_url(type("E", (), {"id": uuid.uuid4()}))).status_code == 404


@pytest.mark.parametrize(
    "override",
    [
        {"surprise": 1},
        {"time": "9am"},
        {"time": "25:00"},
        {"time": "07:30:00"},
        {"weekday": 7},
        {"weekday": -1},
        {"timezone": "Mars/Olympus"},
        {"threshold": -1},
        {"threshold": 1.5},
        {"threshold": "2"},
        {"notification_emails": ["not-an-email"]},
        {"notification_emails": [f"u{i}@example.com" for i in range(11)]},
        {"webhook_url": "http://hooks.example.com/x"},
        {"webhook_url": "not a url"},
        {"webhook_url": "https://127.0.0.1/hook"},
        {"webhook_url": "https://169.254.169.254/latest"},
        {"webhook_url": "https://10.0.0.1/hook"},
        {"webhook_url": "https://localhost/hook"},
        {"frequency": "hourly"},
    ],
)
def test_invalid_schedule_bodies_are_refused(auth_client, experiment, override):
    assert _put(auth_client, experiment, **override).status_code == 400
    assert not ExperimentSchedule.no_workspace_objects.filter(
        experiment=experiment
    ).exists()


def test_ten_recipients_are_accepted(auth_client, experiment):
    emails = [f"u{i}@example.com" for i in range(10)]
    assert _put(auth_client, experiment, notification_emails=emails).status_code == 200


def test_the_regression_mail_opens_the_experiment(settings, mailoutbox):
    settings.FRONTEND_BASE_URL = "https://app.example.com"
    svc.send_alert_email(
        ["owner@example.com"],
        {
            "experiment_id": "E1",
            "experiment_name": "Refunds",
            "run_id": "R1",
            "threshold": 1,
            "regressed": 3,
            "improved": 0,
            "unchanged": 4,
            "not_comparable": 0,
        },
    )
    [message] = mailoutbox
    html, _mime = message.alternatives[0]
    # The web route is develop/experiment/:experimentId/data under /dashboard.
    assert 'href="https://app.example.com/dashboard/develop/experiment/E1/data"' in html
    assert "Open experiment" in html
    assert "/dashboard/alerts" not in html


def test_schedule_slot_and_dst_math():
    now, wed = _utc(2026, 6, 10, 10, 0), _utc(2026, 6, 10, 10, 0)
    assert svc.latest_slot("daily", "09:00", 0, "UTC", now) == _utc(2026, 6, 10, 9, 0)
    assert svc.latest_slot("daily", "11:00", 0, "UTC", now) == _utc(2026, 6, 9, 11, 0)
    assert svc.next_run_at("daily", "11:00", 0, "UTC", now) == _utc(2026, 6, 10, 11, 0)
    assert svc.next_run_at("daily", "09:00", 0, "UTC", now) == _utc(2026, 6, 11, 9, 0)
    assert svc.latest_slot("weekly", "09:00", 0, "UTC", wed) == _utc(2026, 6, 8, 9, 0)
    assert svc.next_run_at("weekly", "09:00", 0, "UTC", wed) == _utc(2026, 6, 15, 9, 0)
    assert svc.next_run_at("weekly", "09:00", 2, "UTC", wed) == _utc(2026, 6, 17, 9, 0)
    assert svc.latest_slot("weekly", "09:00", 2, "UTC", wed) == _utc(2026, 6, 10, 9, 0)
    assert svc.latest_slot("off", "09:00", 0, "UTC", now) is None
    assert svc.next_run_at("off", "09:00", 0, "UTC", now) is None
    dst_before, dst_after = _utc(2026, 3, 7, 15, 0), _utc(2026, 3, 8, 14, 0)
    assert svc.latest_slot("daily", "09:00", 0, "America/New_York", dst_before) == _utc(
        2026, 3, 7, 14, 0
    )
    assert svc.next_run_at("daily", "09:00", 0, "America/New_York", dst_before) == _utc(
        2026, 3, 8, 13, 0
    )
    assert svc.latest_slot("daily", "09:00", 0, "America/New_York", dst_after) == _utc(
        2026, 3, 8, 13, 0
    )
    mon = _utc(2026, 3, 30, 8, 0)
    assert svc.latest_slot("weekly", "09:00", 0, "Europe/Berlin", mon) == _utc(
        2026, 3, 30, 7, 0
    )


def test_delete_clears_schedule_and_enforces_rbac_and_tenancy(
    auth_client, api_client, member_headers, experiment, foreign_experiment
):
    _put(auth_client, experiment)
    assert api_client.delete(_url(experiment), **member_headers).status_code == 403
    assert auth_client.delete(_url(foreign_experiment)).status_code == 404
    deleted = auth_client.delete(_url(experiment))
    assert deleted.status_code == 200 and deleted.json()["result"]["frequency"] == "off"
    assert not ExperimentSchedule.no_workspace_objects.filter(
        experiment=experiment
    ).exists()


def test_non_admin_read_masks_webhook_url_while_admin_sees_full(
    auth_client, api_client, member_headers, experiment
):
    secret_url = "https://hooks.example.com/services/T123/B456/secret-token-9876"
    _put(auth_client, experiment, webhook_url=secret_url)
    admin_res = auth_client.get(_url(experiment)).json()["result"]
    member_res = api_client.get(_url(experiment), **member_headers).json()["result"]
    assert admin_res["webhook_url"] == secret_url
    assert member_res["webhook_url"] == "https://hooks.example.com/****9876"
    assert "secret-token-9876" not in member_res["webhook_url"]


def test_concurrent_first_put_unique_race_recovers(
    auth_client, experiment, monkeypatch
):
    from django.db import IntegrityError

    orig_save = ExperimentSchedule.save
    attempts = {"count": 0}

    def flaky_save(self, *args, **kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            ExperimentSchedule.no_workspace_objects.create(
                experiment=experiment,
                frequency="daily",
                time="01:00",
                weekday=0,
                timezone="UTC",
            )
            raise IntegrityError("duplicate experiment_id race")
        return orig_save(self, *args, **kwargs)

    monkeypatch.setattr(ExperimentSchedule, "save", flaky_save)
    res = _put(auth_client, experiment, time="14:45", threshold=4)
    assert res.status_code == 200
    assert res.json()["result"]["time"] == "14:45"
    assert res.json()["result"]["threshold"] == 4
    assert (
        ExperimentSchedule.no_workspace_objects.filter(experiment=experiment).count()
        == 1
    )


def test_openapi_contract_present_and_crud_scoped():
    sw = Path(__file__).resolve().parents[3] / "api_contracts/openapi/swagger.json"
    op = json.loads(sw.read_text())["paths"][
        "/model-hub/experiments/v2/{experiment_id}/schedule/"
    ]
    assert op["get"]["operationId"] == "experiment_schedule_read"
    assert op["put"]["operationId"] == "experiment_schedule_write"
    assert op["delete"]["operationId"] == "experiment_schedule_delete"
    assert op["put"]["x-runtime-request-validation"] is True
