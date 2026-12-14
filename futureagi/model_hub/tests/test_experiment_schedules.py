"""A schedule on an experiment re-runs it on a timetable and alerts on regression."""

import uuid
from datetime import UTC, datetime

import pytest

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import (
    DatasetBaseline,
    ExperimentRun,
    ExperimentRunItem,
    ExperimentsTable,
)
from model_hub.services.experiment_run_creation import create_experiment_run
from model_hub.services.external_metrics import (
    ExternalMetricDefinition,
    create_or_reuse_external_metric,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

SECRET_ROW_TEXT = "ROW-CONTENT-MUST-NOT-LEAK"
WEBHOOK = "https://hooks.example.com/services/T000/B000/secret-token"
SERVICE = "model_hub.services.experiment_schedules"


def _utc(*args):
    return datetime(*args, tzinfo=UTC)


def _service():
    import importlib

    return importlib.import_module(SERVICE)


def _url(experiment):
    return f"/model-hub/experiments/v2/{experiment.id}/schedule/"


def _body(**overrides):
    body = {
        "frequency": "daily",
        "time": "07:30",
        "weekday": 2,
        "timezone": "Europe/Berlin",
        "threshold": 1,
        "notification_emails": ["owner@example.com"],
        "webhook_url": WEBHOOK,
    }
    body.update(overrides)
    return body


def _saved_version(dataset, *, saved=True):
    return DatasetVersion.no_workspace_objects.create(
        dataset=dataset,
        organization=dataset.organization,
        workspace=dataset.workspace,
        metadata={"snapshot_format": "dataset-rows-v1"} if saved else {},
    )


@pytest.fixture
def experiment(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Scheduled data",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    return ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, user=user, name="Nightly experiment"
    )


@pytest.fixture
def member_client(organization, workspace):
    member = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Plain Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=member,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "level": Level.WORKSPACE_MEMBER,
            "is_active": True,
            "organization_membership": org_membership,
        },
    )
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=member)
    client.set_workspace(workspace)
    yield client
    client.stop_workspace_injection()


@pytest.fixture
def foreign_experiment(user):
    other_org = Organization.objects.create(name="Other organization")
    other_ws = Workspace.no_workspace_objects.create(
        name="Other workspace",
        organization=other_org,
        is_default=True,
        created_by=user,
    )
    dataset = Dataset.no_workspace_objects.create(
        name="Foreign data",
        organization=other_org,
        workspace=other_ws,
        user=user,
        column_order=[],
        column_config={},
    )
    return ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, user=user, name="Foreign experiment"
    )


def _make_schedule(experiment, **fields):
    from model_hub.models.experiment_schedules import ExperimentSchedule

    values = {
        "frequency": "daily",
        "time": "09:00",
        "weekday": 0,
        "timezone": "UTC",
        "threshold": 0,
        "notification_emails": ["ops@example.com"],
        "webhook_url": WEBHOOK,
    }
    values.update(fields)
    return ExperimentSchedule.no_workspace_objects.create(
        experiment=experiment, **values
    )


# --------------------------------------------------------------------------
# HTTP: create, update, clear
# --------------------------------------------------------------------------


def test_read_without_schedule_gives_off_defaults(auth_client, experiment, user):
    response = auth_client.get(_url(experiment))
    assert response.status_code == 200
    result = response.json()["result"]
    assert response.json()["status"] is True
    assert result["frequency"] == "off"
    assert result["time"] == "09:00"
    assert result["weekday"] == 0
    assert result["threshold"] == 0
    assert result["timezone"] == (user.last_timezone or "UTC")
    assert result["notification_emails"] == []
    assert result["webhook_url"] is None
    assert result["next_run_at"] is None
    assert result["last_run_at"] is None


def test_create_schedule_returns_the_saved_shape(auth_client, experiment):
    response = auth_client.put(_url(experiment), _body(), format="json")
    assert response.status_code == 200
    result = response.json()["result"]
    assert {k: result[k] for k in _body()} == _body()
    assert result["next_run_at"] is not None
    assert result["last_run_at"] is None
    assert auth_client.get(_url(experiment)).json()["result"] == result


def test_update_schedule_changes_the_timetable(auth_client, experiment):
    auth_client.put(_url(experiment), _body(), format="json")
    changed = _body(frequency="weekly", weekday=4, time="22:15", threshold=3)
    response = auth_client.put(_url(experiment), changed, format="json")
    assert response.status_code == 200
    result = response.json()["result"]
    assert (result["frequency"], result["weekday"], result["time"]) == (
        "weekly",
        4,
        "22:15",
    )
    assert result["threshold"] == 3
    from model_hub.models.experiment_schedules import ExperimentSchedule

    assert (
        ExperimentSchedule.no_workspace_objects.filter(experiment=experiment).count()
        == 1
    )


def test_frequency_off_clears_the_schedule(auth_client, experiment):
    auth_client.put(_url(experiment), _body(), format="json")
    response = auth_client.put(_url(experiment), _body(frequency="off"), format="json")
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["frequency"] == "off"
    assert result["next_run_at"] is None
    assert auth_client.get(_url(experiment)).json()["result"]["frequency"] == "off"


def test_saving_a_schedule_does_not_fire_slots_already_past(
    auth_client, experiment, run_start
):
    from django.utils import timezone

    _saved_version(experiment.dataset)
    auth_client.put(
        _url(experiment),
        _body(frequency="daily", time="00:00", timezone="UTC"),
        format="json",
    )
    assert _service().dispatch_due_schedules(now=timezone.now()) == []
    assert run_start == []


# --------------------------------------------------------------------------
# HTTP: permissions and tenancy
# --------------------------------------------------------------------------


def test_member_can_read_but_not_write(auth_client, member_client, experiment):
    auth_client.put(_url(experiment), _body(), format="json")
    assert member_client.get(_url(experiment)).status_code == 200
    denied = member_client.put(_url(experiment), _body(threshold=9), format="json")
    assert denied.status_code == 403
    assert auth_client.get(_url(experiment)).json()["result"]["threshold"] == 1


def test_other_workspace_experiment_is_not_found(auth_client, foreign_experiment):
    assert auth_client.get(_url(foreign_experiment)).status_code == 404
    assert (
        auth_client.put(_url(foreign_experiment), _body(), format="json").status_code
        == 404
    )


def test_unknown_experiment_is_not_found(auth_client):
    missing = type("E", (), {"id": uuid.uuid4()})
    assert auth_client.get(_url(missing)).status_code == 404


# --------------------------------------------------------------------------
# HTTP: strict validation
# --------------------------------------------------------------------------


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
        {"frequency": "hourly"},
    ],
)
def test_invalid_schedule_bodies_are_refused(auth_client, experiment, override):
    response = auth_client.put(_url(experiment), _body(**override), format="json")
    assert response.status_code == 400
    from model_hub.models.experiment_schedules import ExperimentSchedule

    assert not ExperimentSchedule.no_workspace_objects.filter(
        experiment=experiment
    ).exists()


def test_ten_recipients_are_accepted(auth_client, experiment):
    emails = [f"u{i}@example.com" for i in range(10)]
    response = auth_client.put(
        _url(experiment), _body(notification_emails=emails), format="json"
    )
    assert response.status_code == 200


# --------------------------------------------------------------------------
# Due-time computation (pure)
# --------------------------------------------------------------------------


def test_daily_slot_is_the_latest_time_not_after_now():
    svc = _service()
    now = _utc(2026, 6, 10, 10, 0)
    assert svc.latest_slot("daily", "09:00", 0, "UTC", now) == _utc(2026, 6, 10, 9, 0)
    assert svc.latest_slot("daily", "11:00", 0, "UTC", now) == _utc(2026, 6, 9, 11, 0)
    assert svc.next_run_at("daily", "11:00", 0, "UTC", now) == _utc(2026, 6, 10, 11, 0)
    assert svc.next_run_at("daily", "09:00", 0, "UTC", now) == _utc(2026, 6, 11, 9, 0)


def test_weekly_slot_falls_on_the_chosen_weekday():
    svc = _service()
    wednesday = _utc(2026, 6, 10, 10, 0)
    assert svc.latest_slot("weekly", "09:00", 0, "UTC", wednesday) == _utc(
        2026, 6, 8, 9, 0
    )
    assert svc.next_run_at("weekly", "09:00", 0, "UTC", wednesday) == _utc(
        2026, 6, 15, 9, 0
    )
    assert svc.next_run_at("weekly", "09:00", 2, "UTC", wednesday) == _utc(
        2026, 6, 17, 9, 0
    )
    assert svc.latest_slot("weekly", "09:00", 2, "UTC", wednesday) == _utc(
        2026, 6, 10, 9, 0
    )


def test_off_has_no_slot():
    svc = _service()
    now = _utc(2026, 6, 10, 10, 0)
    assert svc.latest_slot("off", "09:00", 0, "UTC", now) is None
    assert svc.next_run_at("off", "09:00", 0, "UTC", now) is None


def test_slots_follow_the_schedule_timezone_across_daylight_saving():
    svc = _service()
    # New York moved clocks forward on 2026-03-08: 09:00 is 14:00 UTC before, 13:00 after.
    before = _utc(2026, 3, 7, 15, 0)
    assert svc.latest_slot("daily", "09:00", 0, "America/New_York", before) == _utc(
        2026, 3, 7, 14, 0
    )
    assert svc.next_run_at("daily", "09:00", 0, "America/New_York", before) == _utc(
        2026, 3, 8, 13, 0
    )
    after = _utc(2026, 3, 8, 14, 0)
    assert svc.latest_slot("daily", "09:00", 0, "America/New_York", after) == _utc(
        2026, 3, 8, 13, 0
    )
    # Berlin moved on 2026-03-29; Monday 09:00 CEST is 07:00 UTC.
    monday = _utc(2026, 3, 30, 8, 0)
    assert svc.latest_slot("weekly", "09:00", 0, "Europe/Berlin", monday) == _utc(
        2026, 3, 30, 7, 0
    )


# --------------------------------------------------------------------------
# Dispatch
# --------------------------------------------------------------------------


@pytest.fixture
def run_start(monkeypatch):
    calls = []

    def fake(experiment, version, execution_key):
        calls.append((str(experiment.id), str(version.id), execution_key))
        return str(uuid.uuid4())

    monkeypatch.setattr(f"{SERVICE}.start_scheduled_run", fake)
    return calls


def test_due_schedule_starts_exactly_one_run_per_slot(experiment, run_start):
    svc = _service()
    version = _saved_version(experiment.dataset)
    schedule = _make_schedule(experiment, frequency="daily", time="09:00")
    now = _utc(2026, 6, 10, 9, 5)
    started = svc.dispatch_due_schedules(now=now)
    again = svc.dispatch_due_schedules(now=_utc(2026, 6, 10, 9, 6))
    assert len(run_start) == 1
    assert run_start[0][:2] == (str(experiment.id), str(version.id))
    assert len(started) == 1 and again == []
    schedule.refresh_from_db()
    assert schedule.last_run_at is not None
    # The next day is a new slot.
    svc.dispatch_due_schedules(now=_utc(2026, 6, 11, 9, 1))
    assert len(run_start) == 2
    assert run_start[0][2] != run_start[1][2]


def test_the_slot_key_names_experiment_and_slot_start(experiment, run_start):
    svc = _service()
    _saved_version(experiment.dataset)
    _make_schedule(experiment, frequency="daily", time="09:00")
    svc.dispatch_due_schedules(now=_utc(2026, 6, 10, 9, 5))
    key = run_start[0][2]
    assert str(experiment.id) in key
    assert len(key) <= 128 and key.isascii() and " " not in key


def test_dispatch_uses_the_newest_saved_version(experiment, run_start):
    svc = _service()
    _saved_version(experiment.dataset)
    newest = _saved_version(experiment.dataset)
    _saved_version(experiment.dataset, saved=False)
    _make_schedule(experiment)
    svc.dispatch_due_schedules(now=_utc(2026, 6, 10, 9, 5))
    assert run_start[0][1] == str(newest.id)


def test_no_run_when_dataset_has_no_saved_version(experiment, run_start):
    svc = _service()
    _saved_version(experiment.dataset, saved=False)
    _make_schedule(experiment)
    assert svc.dispatch_due_schedules(now=_utc(2026, 6, 10, 9, 5)) == []
    assert run_start == []


def test_off_and_not_yet_due_schedules_start_nothing(experiment, run_start):
    svc = _service()
    _saved_version(experiment.dataset)
    schedule = _make_schedule(experiment, frequency="off")
    assert svc.dispatch_due_schedules(now=_utc(2026, 6, 10, 9, 5)) == []
    schedule.frequency, schedule.weekday = "weekly", 4
    schedule.save()
    # Wednesday 2026-06-10: Friday has not come, and the past Friday is not replayed
    # for a schedule whose slot was already claimed.
    schedule.last_slot_at = _utc(2026, 6, 5, 9, 0)
    schedule.save()
    assert svc.dispatch_due_schedules(now=_utc(2026, 6, 10, 9, 5)) == []
    assert run_start == []


def test_a_failed_start_is_retried_on_the_next_tick(experiment, monkeypatch):
    svc = _service()
    _saved_version(experiment.dataset)
    _make_schedule(experiment)
    outcomes = iter([RuntimeError("boom"), "run-ok"])
    seen = []

    def flaky(experiment, version, execution_key):
        seen.append(execution_key)
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return str(uuid.uuid4())

    monkeypatch.setattr(f"{SERVICE}.start_scheduled_run", flaky)
    svc.dispatch_due_schedules(now=_utc(2026, 6, 10, 9, 5))
    svc.dispatch_due_schedules(now=_utc(2026, 6, 10, 9, 6))
    assert len(seen) == 2 and seen[0] == seen[1]


def test_deleted_experiment_schedule_is_skipped(experiment, run_start):
    svc = _service()
    _saved_version(experiment.dataset)
    _make_schedule(experiment)
    ExperimentsTable.no_workspace_objects.filter(pk=experiment.pk).update(deleted=True)
    assert svc.dispatch_due_schedules(now=_utc(2026, 6, 10, 9, 5)) == []
    assert run_start == []


def test_dispatcher_is_registered_every_minute():
    from tfc.temporal.schedules.model_hub import MODEL_HUB_SCHEDULES

    found = [
        s
        for s in MODEL_HUB_SCHEDULES
        if s.activity_name == "dispatch_experiment_schedules"
    ]
    assert len(found) == 1 and found[0].interval_seconds == 60


# --------------------------------------------------------------------------
# Post-run check and alert
# --------------------------------------------------------------------------


@pytest.fixture
def regression_world(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Regression data",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    experiment = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, user=user, name="Watched experiment"
    )
    version = DatasetVersion.no_workspace_objects.create(
        dataset=dataset, metadata={"snapshot_format": "dataset-rows-v1"}
    )
    examples = [
        DatasetVersionItem.no_workspace_objects.create(
            dataset_version=version, input={"case": SECRET_ROW_TEXT, "n": index}
        )
        for index in range(4)
    ]
    metrics = [
        create_or_reuse_external_metric(
            dataset=dataset,
            user=user,
            definition=ExternalMetricDefinition(
                name=name,
                output_type="numeric",
                source_hash=letter * 64,
                higher_is_better=True,
                pass_threshold=0.5,
            ),
        ).metric
        for name, letter in (("quality", "a"), ("accuracy", "b"))
    ]
    runs = []
    for values in ([0.0, 1.0, 0.5, None], [1.0, 0.0, 0.5, 1.0]):
        run = create_experiment_run(
            run_id=uuid.uuid4(),
            dataset_version=version,
            created_by=user,
            task_kind="external",
            experiment=experiment,
            evaluator_metrics=metrics,
            expected_items=[(example.example_id, 1) for example in examples],
        )
        ExperimentRun.no_workspace_objects.filter(pk=run.pk).update(status="completed")
        run.refresh_from_db()
        for example, value in zip(examples, values, strict=False):
            ExperimentRunItem.no_workspace_objects.create(
                run=run,
                example_id=example.example_id,
                trial_number=1,
                status="completed",
                input={"case": SECRET_ROW_TEXT},
                output={"text": SECRET_ROW_TEXT},
                score_refs=[
                    {
                        "metric_id": pin["metric_id"],
                        "evaluator_version_id": pin["evaluator_version_id"],
                        "status": "not_assessed" if value is None else "assessed",
                        "value": value,
                    }
                    for pin in run.evaluator_versions
                ],
            )
        runs.append(run)
    baseline, candidate = runs
    DatasetBaseline.no_workspace_objects.create(
        dataset=dataset, run=baseline, pinned_by=user
    )
    return experiment, baseline, candidate


@pytest.fixture
def deliveries(monkeypatch):
    sent = {"email": [], "webhook": []}
    monkeypatch.setattr(
        f"{SERVICE}.send_alert_email",
        lambda emails, payload: sent["email"].append((list(emails), payload)),
    )
    monkeypatch.setattr(
        f"{SERVICE}.send_alert_webhook",
        lambda url, payload: sent["webhook"].append((url, payload)),
    )
    return sent


def _watch(regression_world, threshold):
    experiment, _, candidate = regression_world
    return _make_schedule(
        experiment,
        threshold=threshold,
        last_run_id=candidate.id,
        last_slot_at=_utc(2026, 6, 10, 9, 0),
    )


def test_alert_fires_when_regressed_exceeds_threshold(regression_world, deliveries):
    svc = _service()
    experiment, baseline, candidate = regression_world
    _watch(regression_world, threshold=1)
    svc.check_finished_runs()
    assert len(deliveries["email"]) == 1 and len(deliveries["webhook"]) == 1
    emails, payload = deliveries["email"][0]
    assert emails == ["ops@example.com"]
    assert deliveries["webhook"][0][0] == WEBHOOK
    assert payload["experiment_id"] == str(experiment.id)
    assert payload["experiment_name"] == "Watched experiment"
    assert payload["run_id"] == str(candidate.id)
    assert payload["regressed"] == 2
    assert payload["improved"] == 2
    assert deliveries["webhook"][0][1] == payload


def test_alert_stays_quiet_at_or_below_threshold(regression_world, deliveries):
    svc = _service()
    _watch(regression_world, threshold=2)
    svc.check_finished_runs()
    assert deliveries == {"email": [], "webhook": []}


def test_alert_is_sent_once_per_run(regression_world, deliveries):
    svc = _service()
    _watch(regression_world, threshold=0)
    svc.check_finished_runs()
    svc.check_finished_runs()
    assert len(deliveries["email"]) == 1 and len(deliveries["webhook"]) == 1


def test_alert_payload_has_counts_only(regression_world, deliveries):
    svc = _service()
    _watch(regression_world, threshold=0)
    svc.check_finished_runs()
    _, email_payload = deliveries["email"][0]
    _, hook_payload = deliveries["webhook"][0]
    for payload in (email_payload, hook_payload):
        text = repr(payload)
        assert SECRET_ROW_TEXT not in text
        assert WEBHOOK not in text and "secret-token" not in text
        assert set(payload) == {
            "experiment_id",
            "experiment_name",
            "run_id",
            "baseline_run_id",
            "threshold",
            "regressed",
            "improved",
            "unchanged",
            "not_comparable",
        }


def test_unfinished_run_is_not_checked_yet(regression_world, deliveries):
    svc = _service()
    _, _, candidate = regression_world
    _watch(regression_world, threshold=0)
    ExperimentRun.no_workspace_objects.filter(pk=candidate.pk).update(status="running")
    svc.check_finished_runs()
    assert deliveries == {"email": [], "webhook": []}
    ExperimentRun.no_workspace_objects.filter(pk=candidate.pk).update(
        status="completed"
    )
    svc.check_finished_runs()
    assert len(deliveries["email"]) == 1


def test_failed_email_delivery_does_not_block_the_webhook(
    regression_world, deliveries, monkeypatch
):
    svc = _service()

    def broken(emails, payload):
        raise RuntimeError("smtp down")

    monkeypatch.setattr(f"{SERVICE}.send_alert_email", broken)
    _watch(regression_world, threshold=0)
    svc.check_finished_runs()
    assert len(deliveries["webhook"]) == 1
