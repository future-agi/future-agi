"""A saved experiment schedule from the form to its runs and its alerts."""

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models.organization_membership import OrganizationMembership
from model_hub.models.choices import SourceChoices, StatusType
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.experiment_schedules import ExperimentSchedule
from model_hub.models.experiments import (
    DatasetBaseline,
    ExperimentDatasetTable,
    ExperimentPromptConfig,
    ExperimentRun,
    ExperimentsTable,
)
from model_hub.models.native_experiment_runs import NativeRunBinding
from model_hub.services import experiment_schedules as svc
from model_hub.services.experiment_submit import state_of
from model_hub.services.native_run_recording import finish_native_run
from model_hub.tests import test_native_run_recording as recording
from model_hub.tests.test_experiment_ci_summary import ci_runs  # noqa: F401
from model_hub.tests.test_experiment_run_sources import (  # noqa: F401
    _column,
    _create,
    _reply,
    _run,
    dataset,
    evaluator,
)
from model_hub.tests.test_native_run_binding import (
    add_native_eval,
    created_by_departed_member,
    legacy_native_world,  # noqa: F401
    make_native_world,
    stop_with_nothing_running,
)
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

START = "tfc.temporal.experiments.start_experiment_v2_workflow"
RERUN = "/model-hub/experiments/v2/re-run/"


def _url(experiment):
    return f"/model-hub/experiments/v2/{experiment.id}/schedule/"


def _save(client, experiment, **changes):
    """Save the form; the instant of the next run that the answer names."""
    response = client.put(
        _url(experiment),
        {"frequency": "daily", "time": "09:00", "timezone": "UTC", **changes},
        format="json",
    )
    assert response.status_code == 200, response.data
    return datetime.fromisoformat(response.json()["result"]["next_run_at"])


def _read(client, experiment):
    return client.get(_url(experiment)).json()["result"]


def _tick(now, *, start="wf"):
    """One tick as the worker runs it: no request, so no workspace is bound."""
    clear_workspace_context()
    options = (
        {"return_value": start} if isinstance(start, str) else {"side_effect": start}
    )
    with patch(START, **options) as starter:
        return svc.run_schedule_tick(now=now)["started"], starter


def _finish(experiment):
    """End every run as the worker does when the workflow is done."""
    ExperimentRun.no_workspace_objects.filter(experiment=experiment).update(
        status="completed", completed_at=timezone.now()
    )
    ExperimentsTable.no_workspace_objects.filter(pk=experiment.pk).update(
        status=StatusType.COMPLETED.value
    )


def _stored(experiment):
    return ExperimentSchedule.no_workspace_objects.get(experiment=experiment)


def _runs(experiment):
    return NativeRunBinding.objects.filter(snapshot__experiment=experiment)


@pytest.fixture
def world(organization, workspace, user, prompt_version):
    return make_native_world(organization, workspace, user, prompt_version)


@pytest.fixture
def experiment(world):
    return world["experiment"]


def _add_variant(world, name):
    variant = ExperimentDatasetTable.objects.create(
        name=name, experiment=world["experiment"]
    )
    ExperimentPromptConfig.objects.create(
        experiment_dataset=variant,
        prompt_version=world["config"].prompt_version,
        prompt_template=world["config"].prompt_template,
        name=name,
        model=f"model-{name}",
    )
    output = Column.objects.create(
        dataset=world["snapshot"],
        name=f"output-{name}",
        data_type="text",
        source=SourceChoices.EXPERIMENT.value,
        source_id=str(variant.id),
    )
    variant.columns.add(output)


def test_nothing_starts_while_no_experiment_has_a_schedule(experiment):
    started, start = _tick(timezone.now() + timedelta(days=30))

    assert started == []
    start.assert_not_called()


def test_a_schedule_starts_one_run_for_each_of_its_times(
    auth_client, experiment, world, user
):
    # The dataset has no version that a person saved, as most datasets.
    assert not DatasetVersion.no_workspace_objects.filter(
        dataset=world["dataset"], metadata__snapshot_format="dataset-rows-v1"
    ).exists()
    due = _save(auth_client, experiment)

    assert _tick(due - timedelta(minutes=1))[0] == []
    started, start = _tick(due)
    assert started == [str(experiment.id)]
    assert start.call_args.kwargs["max_concurrent_rows"] == 10
    creation = _runs(experiment).get().run.metadata["_futureagi_run_write"]["creation"]
    assert creation["created_by_id"] == str(user.id)
    assert _read(auth_client, experiment)["last_run_at"] is not None

    # The same time again, while the run is going and after it ended.
    assert _tick(due + timedelta(minutes=1))[0] == []
    _finish(experiment)
    assert _tick(due + timedelta(hours=2))[0] == []

    assert _tick(due + timedelta(days=1))[0] == [str(experiment.id)]
    assert _runs(experiment).count() == 2


def test_the_runs_keep_the_row_limit_saved_with_the_experiment(auth_client, experiment):
    experiment.run_policy = {"max_concurrency": 3}
    experiment.save(update_fields=["run_policy"])

    _, start = _tick(_save(auth_client, experiment))

    assert start.call_args.kwargs["max_concurrent_rows"] == 3


def test_a_failed_start_is_tried_again_and_starts_one_run(auth_client, experiment):
    due = _save(auth_client, experiment)
    before = _stored(experiment).last_slot_at

    assert _tick(due, start=ConnectionError("no temporal"))[0] == []
    assert _stored(experiment).last_slot_at == before
    assert _stored(experiment).last_run_id is None

    assert _tick(due + timedelta(minutes=1))[0] == [str(experiment.id)]
    binding = _runs(experiment).get()
    # The alert needs the run, on a second attempt too.
    assert _stored(experiment).last_run_id == binding.run_id


def test_a_start_that_failed_all_day_is_finished_at_the_next_time(
    auth_client, experiment
):
    due = _save(auth_client, experiment)
    assert _tick(due, start=ConnectionError("no temporal"))[0] == []

    assert _tick(due + timedelta(days=1))[0] == [str(experiment.id)]
    assert _runs(experiment).count() == 1


def test_a_run_stopped_before_it_started_stays_stopped(auth_client, experiment):
    due = _save(auth_client, experiment)
    _tick(due, start=ConnectionError("no temporal"))
    assert stop_with_nothing_running(auth_client, experiment).status_code == 200

    for minute in (1, 2):
        started, start = _tick(due + timedelta(minutes=minute))
        assert started == []
        start.assert_not_called()
    assert _stored(experiment).last_slot_at == due


def test_a_run_started_by_hand_is_not_cut_short(auth_client, experiment):
    due = _save(auth_client, experiment)
    with patch(START, return_value="wf"):
        by_hand = auth_client.post(
            RERUN, {"experiment_ids": [str(experiment.id)]}, format="json"
        )
    assert by_hand.status_code == 200, by_hand.data

    started, start = _tick(due)
    assert started == []
    start.assert_not_called()

    _finish(experiment)
    assert _tick(due + timedelta(minutes=5))[0] == [str(experiment.id)]


def test_switching_off_or_moving_the_schedule_starts_nothing(auth_client, experiment):
    due = _save(auth_client, experiment)
    off = auth_client.put(_url(experiment), {"frequency": "off"}, format="json")
    assert off.json()["result"]["frequency"] == "off"
    assert _tick(due + timedelta(days=2))[0] == []

    # A failed start is not tried again either once the schedule is off.
    due = _save(auth_client, experiment)
    _tick(due, start=ConnectionError("no temporal"))
    auth_client.delete(_url(experiment))
    started, start = _tick(due + timedelta(minutes=1))
    assert started == []
    start.assert_not_called()


def test_a_moved_schedule_does_not_repeat_a_time_already_past(auth_client, experiment):
    _save(auth_client, experiment, time="09:00")
    _save(auth_client, experiment, time="00:00")

    assert _tick(timezone.now())[0] == []


def test_the_creator_answers_for_the_runs(
    auth_client, experiment, world, organization, user
):
    due = _save(auth_client, experiment)
    created_by_departed_member(world, organization)

    # The form promises no run, and saving it again says why.
    assert _read(auth_client, experiment)["next_run_at"] is None
    refused = auth_client.put(_url(experiment), {"frequency": "daily"}, format="json")
    assert refused.status_code == 400
    assert refused.json()["message"] == svc.CREATOR_WITHOUT_ACCESS
    started, start = _tick(due)
    assert started == []
    start.assert_not_called()

    # Back with access: the next time runs, the skipped one does not.
    OrganizationMembership.no_workspace_objects.filter(
        user_id=ExperimentsTable.no_workspace_objects.get(pk=experiment.pk).user_id
    ).update(is_active=True, level=15, role="Owner")
    assert _read(auth_client, experiment)["next_run_at"] is not None
    assert _tick(due + timedelta(minutes=1))[0] == []
    assert _tick(due + timedelta(days=1))[0] == [str(experiment.id)]


@pytest.mark.parametrize("gone", ["experiment", "dataset", "workspace"])
def test_a_deleted_place_starts_nothing(
    auth_client, experiment, world, workspace, gone
):
    due = _save(auth_client, experiment)
    if gone == "workspace":
        # Deleting a workspace only switches it off (accounts/views/workspace.py).
        workspace.is_active = False
        workspace.save(update_fields=["is_active"])
    else:
        {"experiment": experiment, "dataset": world["dataset"]}[gone].delete()

    started, start = _tick(due)
    assert started == []
    start.assert_not_called()


def test_an_old_dataset_without_a_workspace_runs_in_the_default_one(
    legacy_native_world,  # noqa: F811
    organization,
    user,
):
    experiment = legacy_native_world["experiment"]
    now = timezone.now()
    ExperimentSchedule.objects.create(experiment=experiment, frequency="daily")
    assert _tick(now)[0] == [str(experiment.id)]
    assert _runs(experiment).count() == 1

    # Its creator is checked as in every other workspace.
    _finish(experiment)
    created_by_departed_member(legacy_native_world, organization)
    assert _tick(now + timedelta(days=1))[0] == []
    assert _runs(experiment).count() == 1


def test_an_experiment_that_keeps_no_runs_is_not_scheduled(
    auth_client, organization, workspace, user
):
    """An experiment of v1.68: each run replaces the results of the last one."""
    source, snapshot = (
        Dataset.no_workspace_objects.create(
            name=name, organization=organization, workspace=workspace, user=user
        )
        for name in ("source", "snapshot")
    )
    old = ExperimentsTable.no_workspace_objects.create(
        name="v1.68", dataset=source, snapshot_dataset=snapshot, user=user
    )

    refused = auth_client.put(_url(old), {"frequency": "daily"}, format="json")
    assert refused.status_code == 400
    assert refused.json()["message"] == svc.ONLY_NEWEST_RESULTS
    assert _read(auth_client, old)["frequency"] == "off"
    off = auth_client.put(_url(old), {"frequency": "off"}, format="json")
    assert off.status_code == 200

    ExperimentSchedule.objects.create(experiment=old, frequency="daily")
    started, start = _tick(timezone.now())
    assert started == []
    start.assert_not_called()


def test_alerts_are_refused_when_an_evaluator_gives_no_score(
    auth_client, experiment, world, organization, workspace, user
):
    # As the built-in Tone: it picks labels, which have no scores.
    template = EvalTemplate.no_workspace_objects.create(
        name="tone-like",
        owner="user",
        organization=organization,
        workspace=workspace,
        config={
            "eval_type_id": "AgentEvaluator",
            "required_keys": ["text"],
            "output": "choices",
        },
        output_type_normalized="deterministic",
        choices=["joy", "neutral"],
        multi_choice=True,
    )
    metric = UserEvalMetric.no_workspace_objects.create(
        name="tone",
        template=template,
        dataset=world["snapshot"],
        organization=organization,
        workspace=workspace,
        user=user,
        config={"mapping": {"text": "output"}},
    )
    experiment.user_eval_template_ids.add(metric)

    refused = auth_client.put(
        _url(experiment),
        {"frequency": "daily", "notification_emails": ["a@example.com"]},
        format="json",
    )
    assert refused.status_code == 400
    assert refused.json()["message"] == svc.NO_SCORES_TO_COMPARE
    assert _tick(_save(auth_client, experiment))[0] == [str(experiment.id)]


def test_an_endpoint_is_called_again_as_by_re_run(auth_client, dataset, evaluator):  # noqa: F811
    created = _create(
        auth_client,
        dataset,
        evaluator,
        {
            "target_type": "http",
            "http": {
                "url": "https://example.com/reply",
                "method": "POST",
                "headers": [],
                "body_template": '{"message": "{{customer}}"}',
                "output_path": "$.reply",
                "streaming": False,
                "audio": "text",
            },
            "variable_mapping": {"customer": _column(dataset, "question")},
        },
    )
    experiment, _, _ = _run(created, lambda call: _reply({"reply": "hello"}))
    _finish(experiment)
    first = state_of(experiment)["admission_id"]

    assert _tick(_save(auth_client, experiment))[0] == [str(experiment.id)]

    admission = state_of(experiment)["admission_id"]
    assert admission != first
    source = ExperimentDatasetTable.objects.get(experiment=experiment)
    execution = source.legacy_prompt_config["_http_execution"]
    assert (execution["admission_id"], execution["retry"]) == (admission, True)
    assert _stored(experiment).last_run_id is not None


def test_one_broken_schedule_does_not_stop_the_others(
    auth_client, experiment, organization, workspace, user, prompt_version, monkeypatch
):
    broken = make_native_world(organization, workspace, user, prompt_version)
    due = max(_save(auth_client, broken["experiment"]), _save(auth_client, experiment))
    slot_of = svc.schedule_slot

    def slot(schedule, now):
        if schedule.experiment_id == broken["experiment"].id:
            raise ValueError("no such time zone any more")
        return slot_of(schedule, now)

    monkeypatch.setattr(svc, "schedule_slot", slot)
    assert _tick(due)[0] == [str(experiment.id)]


# --- alerts -----------------------------------------------------------------


@pytest.fixture
def webhook(monkeypatch):
    sent = []
    monkeypatch.setattr(
        "tfc.utils.webhook_delivery.validate_webhook_url", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "tfc.utils.webhook_delivery.post_webhook",
        lambda url, **kwargs: sent.append((url, kwargs["json"])),
    )
    return sent


def _finished_slot(experiment, run, **changes):
    """A daily schedule whose newest run is ``run``; no later time is due."""
    return ExperimentSchedule.objects.create(
        experiment=experiment,
        **{
            "frequency": "daily",
            "last_slot_at": timezone.now(),
            "last_run_id": run.id,
            "notification_emails": ["one@example.com", "two@example.com"],
            "webhook_url": "https://hooks.example.com/h",
            **changes,
        },
    )


def test_a_regression_is_told_once_to_the_saved_addresses(
    ci_runs,  # noqa: F811
    mailoutbox,
    webhook,
):
    experiment, baseline, candidate, _, _ = ci_runs
    _finished_slot(experiment, candidate, threshold=1)

    for _ in range(2):
        clear_workspace_context()
        svc.run_schedule_tick()

    [message] = mailoutbox
    assert message.to == ["one@example.com", "two@example.com"]
    [(url, payload)] = webhook
    assert url == "https://hooks.example.com/h"
    assert payload == {
        "experiment_id": str(experiment.id),
        "experiment_name": "Candidate experiment",
        "run_id": str(candidate.id),
        "baseline_run_id": str(baseline.id),
        "threshold": 1,
        "regressed": 2,
        "improved": 2,
        "unchanged": 2,
        "not_comparable": 2,
    }


@pytest.mark.parametrize("why", ["at the threshold", "still running", "switched off"])
def test_no_regression_is_told(ci_runs, mailoutbox, webhook, why):  # noqa: F811
    experiment, _, candidate, _, _ = ci_runs
    schedule = _finished_slot(experiment, candidate)
    if why == "at the threshold":
        ExperimentSchedule.objects.filter(pk=schedule.pk).update(threshold=2)
    elif why == "still running":
        ExperimentRun.objects.filter(pk=candidate.pk).update(status="running")
    else:
        ExperimentSchedule.objects.filter(pk=schedule.pk).delete()

    clear_workspace_context()
    svc.run_schedule_tick()

    assert (mailoutbox, webhook) == ([], [])


def _record(world, run, scores):
    """Record each row of a started run as the worker does; None: the row failed."""
    [pin] = run.evaluator_versions
    for link, value in zip(recording.rows(world), scores, strict=True):
        recording.start(world, run, link)
        if value is None:
            evidence = {
                "status": "failed",
                "error": {"kind": "infra", "message": "worker unavailable"},
            }
        else:
            score = {
                "metric_id": pin["metric_id"],
                "evaluator_version_id": pin["evaluator_version_id"],
                "status": "assessed",
                "value": value,
            }
            evidence = {"output": "ok", "score_refs": [score]}
        recording.record(world, run, link, **evidence)
    ExperimentsTable.no_workspace_objects.filter(pk=world["experiment"].pk).update(
        status=StatusType.COMPLETED.value
    )
    return finish_native_run(dataset=world["dataset"], run_id=run.id)


@pytest.mark.parametrize(
    ("output", "regressed"),
    [
        ("Pass/Fail", [1]),
        # The form says it: these compare only when the evaluator names a direction.
        ("choices", []),
        ("score", []),
    ],
)
def test_a_run_with_a_failed_row_and_an_old_evaluator_is_compared(
    auth_client, world, experiment, user, webhook, output, regressed
):
    metric, version = add_native_eval(world)
    # As a version saved before its type was recorded.
    assert version.output_type_normalized is None
    EvalTemplate.no_workspace_objects.filter(pk=metric.template_id).update(
        config={"output": output},
        choice_scores={"A": 1, "B": 0} if output == "choices" else None,
    )
    due = _save(auth_client, experiment, webhook_url="https://hooks.example.com/h")
    _tick(due)
    first = _runs(experiment).get().run
    assert _record(world, first, [1, 1]).status == "completed"
    DatasetBaseline.no_workspace_objects.create(
        dataset=world["dataset"], run=first, pinned_by=user
    )

    _tick(due + timedelta(days=1))
    second = _runs(experiment).exclude(run=first).get().run
    assert _record(world, second, [0, None]).status == "partial"
    for minute in (1, 2):
        _tick(due + timedelta(days=1, minutes=minute))

    assert [payload["regressed"] for _, payload in webhook] == regressed
    assert {payload["run_id"] for _, payload in webhook} <= {str(second.id)}
    # The slot is done either way: it is not compared again.
    assert _stored(experiment).alerted_run_id == second.id


def _counts(regressed):
    return {
        "baseline_run_id": "baseline",
        "regressed": regressed,
        "improved": 0,
        "unchanged": 0,
        "not_comparable": 0,
    }


def test_every_variant_of_a_scheduled_run_is_compared(
    auth_client, world, experiment, webhook, monkeypatch
):
    _add_variant(world, "B")
    due = _save(auth_client, experiment, webhook_url="https://hooks.example.com/h")
    assert _tick(due)[0] == [str(experiment.id)]
    runs = [binding.run for binding in _runs(experiment)]
    assert len(runs) == 2
    [other] = [run for run in runs if run.id != _stored(experiment).last_run_id]
    monkeypatch.setattr(
        svc, "regression_counts", lambda _, run_id: _counts(4 * (run_id == other.id))
    )

    # The slot is compared when all of its runs have ended.
    _finish(experiment)
    ExperimentRun.objects.filter(pk=other.pk).update(status="running")
    _tick(due + timedelta(minutes=1))
    assert webhook == []
    _finish(experiment)
    for minute in (2, 3):
        _tick(due + timedelta(minutes=minute))

    [(_, payload)] = webhook
    assert (payload["run_id"], payload["regressed"]) == (str(other.id), 4)


def test_a_run_that_ends_after_the_next_time_still_raises_its_alert(
    auth_client, experiment, webhook, monkeypatch
):
    due = _save(auth_client, experiment, webhook_url="https://hooks.example.com/h")
    _tick(due)
    first = _stored(experiment).last_run_id
    monkeypatch.setattr(svc, "regression_counts", lambda *_: _counts(1))
    assert _tick(due + timedelta(days=1))[0] == []  # still going
    _finish(experiment)

    assert _tick(due + timedelta(days=1, minutes=1))[0] == [str(experiment.id)]

    [(_, payload)] = webhook
    assert payload["run_id"] == str(first)
