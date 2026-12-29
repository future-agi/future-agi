"""The run condition, the result webhook and the weekly spend limit of a task:
saved by the task page's own requests, shown again, and applied by the run."""

from __future__ import annotations

import hashlib
import hmac
import json
import socket
import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.utils import timezone

# Breaks the tracer.utils.eval <-> model_hub.tasks import cycle, as in test_eval_task_runtime.py.
import model_hub.tasks  # noqa: F401
from tfc.temporal.eval_tasks import activities
from tfc.temporal.eval_tasks.types import ClaimBatchInput
from tracer.models.eval_task import EvalTask, EvalTaskCost, EvalTaskStatus, RunType
from tracer.models.observation_span import (
    EvalEntryStatus,
    EvalLogger,
    EvalRecalculation,
)
from tracer.selectors.eval_tasks.row_resolver import ResolvedRowSet
from tracer.services.eval_tasks.entries import claim_pending_batch
from tracer.services.eval_tasks.gates import (
    CONDITION_NOT_MET,
    CONDITION_SKIP_REASONS,
    SPEND_REASON,
    SPEND_SKIP_REASONS,
    UPSTREAM_BACKOFF_CAP,
    UPSTREAM_MAX_WAIT,
    UPSTREAM_MISSING,
    upstream_backoff,
)
from tracer.services.eval_tasks.reconciler import (
    reconcile,
    requeue_skipped_ids,
    skip_reasons_to_ask_again,
)
from tracer.services.eval_tasks.run_entry import run_entry
from tracer.tests._topics import viewer
from tracer.tests.eval_task_factories import make_config, make_fresh_span, make_row

CREATE = "/tracer/eval-task/"
UPDATE = "/tracer/eval-task/update_eval_task/"
RESUME = "/tracer/eval-task/unpause_eval_task/"
DETAILS = "/tracer/eval-task/get_eval_details/"
HOOK = "https://hooks.example.com/events?token=planted-token"


@pytest.fixture(autouse=True)
def no_workflow(monkeypatch):
    """Creates and edits save the task without starting its workflow."""
    monkeypatch.setattr(
        "tracer.views.eval_task.start_eval_task_workflow_sync",
        lambda task, **_kwargs: f"eval-task-{task.id}",
    )


@pytest.fixture
def upstream(project, eval_template):
    """A running continuous task whose evaluation decides for other tasks."""
    task = EvalTask.objects.create(
        project=project,
        name="Gatekeeper",
        filters={},
        sampling_rate=100,
        run_type=RunType.CONTINUOUS,
        status=EvalTaskStatus.RUNNING,
    )
    config = make_config(project=project, template=eval_template, name="Decider")
    task.evals.add(config)
    return SimpleNamespace(task=task, config=config)


def _condition(upstream, operator="eq", value=True, **extra):
    return {
        "task_id": str(upstream.task.id),
        "eval_config_id": str(upstream.config.id),
        "operator": operator,
        "value": value,
        **extra,
    }


def _create(client, project, config, **extra):
    return client.post(
        CREATE,
        {
            "project": str(project.id),
            "name": "Task with settings",
            "run_type": "continuous",
            "row_type": "spans",
            "sampling_rate": 100,
            "evals": [str(config.id)],
            "filters": {"project_id": str(project.id)},
            **extra,
        },
        format="json",
    )


def _update(client, task, **extra):
    return client.patch(
        UPDATE,
        {"eval_task_id": str(task.id), "edit_type": "edit_rerun", **extra},
        format="json",
    )


def _details(client, task_id):
    response = client.get(DETAILS, {"eval_id": str(task_id)})
    assert response.status_code == 200, response.content
    return response.json()["result"]


@pytest.mark.integration
@pytest.mark.django_db
class TestSettingsAreSaved:
    def test_create_saves_and_shows_every_setting(
        self, auth_client, project, custom_eval_config, upstream
    ):
        condition = _condition(upstream, "gt", 0.8)
        webhook = {
            "eval_config_id": str(custom_eval_config.id),
            "operator": "fail",
            "value": None,
        }
        created = _create(
            auth_client,
            project,
            custom_eval_config,
            weekly_spend_limit_usd=12.5,
            run_condition=condition,
            webhook_url=HOOK,
            webhook_condition=webhook,
        )
        assert created.status_code == 200, created.content
        task = EvalTask.objects.get(id=created.json()["result"]["id"])
        assert task.weekly_spend_limit_usd == Decimal("12.5")
        assert task.run_condition == condition
        assert task.webhook_url == HOOK
        assert task.webhook_condition == webhook

        shown = _details(auth_client, task.id)
        assert shown["weekly_spend_limit_usd"] == "12.5"
        assert shown["spend_limit_reached"] is False
        assert shown["spend_limit_reason"] is None
        assert shown["spend_limit_holds_rows"] is False
        assert shown["run_condition"] == condition
        assert shown["webhook_configured"] is True
        assert shown["webhook_condition"] == webhook
        # The address can hold a token: no read of the task gives it back.
        assert "planted-token" not in json.dumps(shown)
        root = auth_client.get(f"{CREATE}{task.id}/")
        assert root.status_code == 200, root.content
        assert "planted-token" not in root.content.decode()

    def test_a_task_without_settings_shows_none(self, auth_client, eval_task):
        shown = _details(auth_client, eval_task.id)
        assert shown["weekly_spend_limit_usd"] is None
        assert shown["run_condition"] is None
        assert shown["webhook_configured"] is False
        assert shown["webhook_condition"] is None

    def test_an_edit_keeps_what_it_leaves_out_and_clears_what_it_empties(
        self, auth_client, eval_task, custom_eval_config, upstream
    ):
        webhook = {
            "eval_config_id": str(custom_eval_config.id),
            "operator": "lt",
            "value": 0.5,
        }
        saved = _update(
            auth_client,
            eval_task,
            run_condition=_condition(upstream),
            webhook_url=HOOK,
            webhook_condition=webhook,
        )
        assert saved.status_code == 200, saved.content

        # The page sends the rule without the URL it was never given back.
        changed = {**webhook, "value": 0.25}
        kept = _update(auth_client, eval_task, webhook_condition=changed)
        assert kept.status_code == 200, kept.content
        eval_task.refresh_from_db()
        assert eval_task.webhook_url == HOOK
        assert eval_task.webhook_condition == changed
        assert eval_task.run_condition == _condition(upstream)

        cleared = _update(
            auth_client,
            eval_task,
            run_condition=None,
            webhook_url="",
            webhook_condition=None,
        )
        assert cleared.status_code == 200, cleared.content
        eval_task.refresh_from_db()
        assert eval_task.run_condition is None
        assert eval_task.webhook_url == ""
        assert eval_task.webhook_condition is None

    @pytest.mark.parametrize(
        "url",
        [
            "http://hooks.example.com/events",
            "https://127.0.0.1/hook",
            "https://localhost/hook",
            "https://10.1.2.3/hook",
            "https://[::1]/hook",
            "https://169.254.169.254/latest/meta-data/",
            "https://user:pass@hooks.example.com/events",
        ],
    )
    def test_an_address_that_is_not_public_https_is_refused(
        self, auth_client, eval_task, custom_eval_config, url
    ):
        response = _update(
            auth_client,
            eval_task,
            webhook_url=url,
            webhook_condition={
                "eval_config_id": str(custom_eval_config.id),
                "operator": "fail",
            },
        )
        assert response.status_code == 400
        assert "webhook_url" in response.content.decode()
        eval_task.refresh_from_db()
        assert eval_task.webhook_url == ""

    def test_a_webhook_needs_a_rule_on_an_evaluation_of_this_task(
        self, auth_client, eval_task, custom_eval_config, upstream
    ):
        no_rule = _update(auth_client, eval_task, webhook_url=HOOK)
        assert no_rule.status_code == 400
        foreign = _update(
            auth_client,
            eval_task,
            webhook_url=HOOK,
            webhook_condition={
                "eval_config_id": str(upstream.config.id),
                "operator": "fail",
            },
        )
        assert foreign.status_code == 400
        eval_task.refresh_from_db()
        assert eval_task.webhook_url == ""

    def test_a_condition_reads_another_task_of_the_same_project_and_rows(
        self, auth_client, project, observe_project, custom_eval_config, upstream
    ):
        elsewhere = EvalTask.objects.create(
            project=observe_project, name="Elsewhere", run_type=RunType.CONTINUOUS
        )
        by_trace = EvalTask.objects.create(
            project=project,
            name="By trace",
            run_type=RunType.CONTINUOUS,
            row_type="traces",
        )
        by_trace.evals.add(upstream.config)
        for condition in (
            _condition(upstream, task_id=str(elsewhere.id)),
            _condition(upstream, task_id=str(uuid.uuid4())),
            _condition(upstream, task_id=str(by_trace.id)),
            _condition(upstream, eval_config_id=str(custom_eval_config.id)),
            _condition(upstream, "gt", "high"),
        ):
            response = _create(
                auth_client, project, custom_eval_config, run_condition=condition
            )
            assert response.status_code == 400, response.content
            assert "run_condition" in response.content.decode()
        assert not EvalTask.objects.filter(name="Task with settings").exists()

    def test_tasks_cannot_wait_for_each_other(
        self, auth_client, eval_task, custom_eval_config, upstream
    ):
        assert (
            _update(
                auth_client, eval_task, run_condition=_condition(upstream)
            ).status_code
            == 200
        )
        EvalTask.objects.filter(id=upstream.task.id).update(
            status=EvalTaskStatus.PAUSED
        )
        back = _update(
            auth_client,
            upstream.task,
            run_condition={
                "task_id": str(eval_task.id),
                "eval_config_id": str(custom_eval_config.id),
                "operator": "fail",
            },
        )
        assert back.status_code == 400
        assert "wait for each other" in back.content.decode()

    def test_an_evaluation_another_condition_reads_stays_on_its_task(
        self, auth_client, eval_task, custom_eval_config, upstream
    ):
        _update(auth_client, eval_task, run_condition=_condition(upstream))
        EvalTask.objects.filter(id=upstream.task.id).update(
            status=EvalTaskStatus.PAUSED
        )
        refused = _update(
            auth_client, upstream.task, evals=[str(custom_eval_config.id)]
        )
        assert refused.status_code == 400
        assert eval_task.name in refused.content.decode()

    def test_a_rename_works_after_the_task_it_reads_was_deleted(
        self, auth_client, eval_task, upstream
    ):
        _update(auth_client, eval_task, run_condition=_condition(upstream))
        upstream.task.delete()
        renamed = auth_client.patch(
            f"{CREATE}{eval_task.id}/", {"name": "Renamed"}, format="json"
        )
        assert renamed.status_code == 200, renamed.content
        eval_task.refresh_from_db()
        assert eval_task.name == "Renamed"

    def test_session_tasks_take_neither(
        self, auth_client, project, custom_eval_config, upstream
    ):
        for field, extra in (
            ("run_condition", {"run_condition": _condition(upstream)}),
            (
                "webhook_url",
                {
                    "webhook_url": HOOK,
                    "webhook_condition": {
                        "eval_config_id": str(custom_eval_config.id),
                        "operator": "fail",
                    },
                },
            ),
        ):
            response = _create(
                auth_client,
                project,
                custom_eval_config,
                row_type="sessions",
                **extra,
            )
            assert response.status_code == 400, response.content
            assert field in response.content.decode()


@pytest.fixture
def evaluated(monkeypatch):
    """The entries evaluated; the evaluation itself records a Pass at no cost."""
    ran = []

    def _run(entry, *_args, **_kwargs):
        ran.append(entry.id)
        EvalLogger.objects.filter(id=entry.id).update(output_bool=True)

    monkeypatch.setattr("tracer.services.eval_tasks.run_entry._run_for_target", _run)
    monkeypatch.setattr(
        "tracer.services.eval_tasks.run_entry._usage_refusal", lambda *_: None
    )
    monkeypatch.setattr(
        "tracer.services.eval_tasks.run_entry._reseed_eval_clustering",
        lambda *_: None,
    )
    return ran


@pytest.fixture
def gated(eval_task, custom_eval_config, upstream, observation_span):
    """A task that runs only where the upstream evaluation passed, with one
    pending row; ``decide`` writes the upstream result for that row."""
    EvalTask.objects.filter(id=eval_task.id).update(
        run_condition=_condition(upstream), status=EvalTaskStatus.RUNNING
    )
    eval_task.refresh_from_db()
    entry = make_row(
        span=observation_span,
        cfg=custom_eval_config,
        task=eval_task,
        status=EvalEntryStatus.PENDING,
    )

    def decide(status=EvalEntryStatus.COMPLETED, **result):
        return make_row(
            span=observation_span,
            cfg=upstream.config,
            task=upstream.task,
            status=status,
            **result,
        )

    return SimpleNamespace(task=eval_task, entry=entry, decide=decide)


def _run_next(task):
    [entry] = claim_pending_batch(task, 5)
    outcome = run_entry(entry)
    entry.refresh_from_db()
    return outcome, entry


def _make_due(entry):
    EvalLogger.objects.filter(id=entry.id).update(
        next_attempt_at=timezone.now() - timedelta(seconds=1)
    )


@pytest.mark.integration
@pytest.mark.django_db
class TestRunCondition:
    def test_a_row_that_meets_the_condition_is_evaluated(self, gated, evaluated):
        gated.decide(output_bool=True)
        outcome, entry = _run_next(gated.task)
        assert outcome == EvalEntryStatus.COMPLETED
        assert evaluated == [entry.id]

    @pytest.mark.parametrize(
        "result",
        [
            {"output_bool": False},
            {"output_float": 1.0},
            {"output_bool": True, "error": True},
            {"output_bool": True, "status": EvalEntryStatus.ERRORED},
            {"status": EvalEntryStatus.SKIPPED},
        ],
    )
    def test_a_row_that_does_not_is_left_out_and_costs_nothing(
        self, gated, evaluated, result
    ):
        gated.decide(**result)
        outcome, entry = _run_next(gated.task)
        assert outcome == EvalEntryStatus.SKIPPED
        assert entry.skipped_reason == CONDITION_NOT_MET
        assert evaluated == []
        assert not EvalTaskCost.objects.filter(task_id=gated.task.id).exists()

    def test_a_choice_is_compared_by_its_label(self, gated, upstream, evaluated):
        EvalTask.objects.filter(id=gated.task.id).update(
            run_condition=_condition(upstream, "eq", "Escalate")
        )
        gated.decide(output_str='{"choice": "Escalate"}', output_str_list=["Escalate"])
        outcome, _ = _run_next(gated.task)
        assert outcome == EvalEntryStatus.COMPLETED

    def test_a_row_waits_until_the_other_task_has_decided_it(self, gated, evaluated):
        decision = gated.decide(EvalEntryStatus.PENDING)

        outcome, entry = _run_next(gated.task)
        assert outcome == "waiting"
        assert entry.status == EvalEntryStatus.PENDING
        assert entry.next_attempt_at > timezone.now()
        assert evaluated == []
        # Not claimed before it is due, and still open work of the task.
        assert claim_pending_batch(gated.task, 5) == []

        _make_due(entry)
        outcome, entry = _run_next(gated.task)
        assert outcome == "waiting"
        assert entry.upstream_wait["waits"] == 2

        EvalLogger.objects.filter(id=decision.id).update(
            status=EvalEntryStatus.COMPLETED, output_bool=True
        )
        _make_due(entry)
        outcome, entry = _run_next(gated.task)
        assert outcome == EvalEntryStatus.COMPLETED
        assert evaluated == [entry.id]
        # A later rerun of the row starts its own wait.
        assert entry.upstream_wait is None

    def test_a_row_a_running_task_holds_is_waited_for_however_long(
        self, gated, evaluated
    ):
        gated.decide(EvalEntryStatus.RUNNING)
        since = (timezone.now() - 10 * UPSTREAM_MAX_WAIT).isoformat()
        EvalLogger.objects.filter(id=gated.entry.id).update(
            upstream_wait={"since": since, "waits": 40}
        )
        outcome, _ = _run_next(gated.task)
        assert outcome == "waiting"

    def test_a_row_the_other_task_has_read_past_is_left_out(
        self, gated, upstream, evaluated
    ):
        # Its cursor is still behind this row: the result may come.
        EvalTask.objects.filter(id=upstream.task.id).update(
            continuous_cursor=gated.entry.created_at - timedelta(minutes=1)
        )
        outcome, entry = _run_next(gated.task)
        assert outcome == "waiting"

        # Past it, with no entry: the other task did not select the row.
        EvalTask.objects.filter(id=upstream.task.id).update(
            continuous_cursor=gated.entry.created_at + timedelta(minutes=1)
        )
        _make_due(entry)
        outcome, entry = _run_next(gated.task)
        assert outcome == EvalEntryStatus.SKIPPED
        assert entry.skipped_reason == UPSTREAM_MISSING
        assert evaluated == []

    @pytest.mark.parametrize("held", [True, False])
    def test_a_stopped_task_is_waited_for_only_so_long(
        self, gated, upstream, evaluated, held
    ):
        EvalTask.objects.filter(id=upstream.task.id).update(
            status=EvalTaskStatus.PAUSED
        )
        if held:
            gated.decide(EvalEntryStatus.PENDING)
        outcome, entry = _run_next(gated.task)
        assert outcome == "waiting"

        since = (timezone.now() - UPSTREAM_MAX_WAIT).isoformat()
        EvalLogger.objects.filter(id=entry.id).update(
            upstream_wait={"since": since, "waits": 9}
        )
        _make_due(entry)
        outcome, entry = _run_next(gated.task)
        assert outcome == EvalEntryStatus.SKIPPED
        assert entry.skipped_reason == UPSTREAM_MISSING

    def test_a_deleted_or_finished_task_without_the_row_leaves_it_out(
        self, gated, upstream, evaluated
    ):
        EvalTask.objects.filter(id=upstream.task.id).update(
            status=EvalTaskStatus.COMPLETED
        )
        outcome, entry = _run_next(gated.task)
        assert outcome == EvalEntryStatus.SKIPPED
        assert entry.skipped_reason == UPSTREAM_MISSING

    def test_a_task_without_a_condition_reads_no_other_task(
        self, eval_task, custom_eval_config, observation_span, evaluated
    ):
        make_row(
            span=observation_span,
            cfg=custom_eval_config,
            task=eval_task,
            status=EvalEntryStatus.PENDING,
        )
        outcome, _ = _run_next(eval_task)
        assert outcome == EvalEntryStatus.COMPLETED

    def test_a_recalculated_result_is_not_asked_again(self, gated, evaluated):
        gated.decide(output_bool=False)
        previous = make_row(
            span=make_fresh_span(gated.entry.observation_span),
            cfg=gated.entry.custom_eval_config,
            task=gated.task,
        )
        EvalRecalculation.objects.create(
            replacement=gated.entry,
            previous=previous,
            eval_task_id=str(gated.task.id),
            started_at=timezone.now(),
        )
        outcome, _ = _run_next(gated.task)
        assert outcome == EvalEntryStatus.COMPLETED

    @pytest.fixture
    def left_out(self, gated, evaluated):
        """The task after its condition left its one row out; ``pause`` stops it."""
        decision = gated.decide(output_bool=False)
        _, entry = _run_next(gated.task)
        assert entry.skipped_reason == CONDITION_NOT_MET

        def pause(run_type):
            EvalTask.objects.filter(id=gated.task.id).update(
                status=EvalTaskStatus.PAUSED, run_type=run_type
            )

        return SimpleNamespace(entry=entry, decision=decision, pause=pause)

    @pytest.fixture
    def start(self, gated, monkeypatch):
        """The reconcile a new run begins with, when ``spans`` are the task's
        rows. Gives how many entries it put back to pending."""

        def _start(*spans, full=True):
            rows = tuple(span.id for span in spans)
            monkeypatch.setattr(
                "tracer.services.eval_tasks.reconciler.resolve_desired_rows",
                lambda _task, *, ceiling: ResolvedRowSet(rows, rows, full),
            )
            monkeypatch.setattr(
                "tracer.services.eval_tasks.reconciler.materialize_pending",
                lambda *_args, **_kwargs: 0,
            )
            gated.task.refresh_from_db()
            return reconcile(gated.task).requeued

        return _start

    def test_a_changed_condition_asks_the_left_out_rows_again(
        self, auth_client, gated, upstream, evaluated, left_out, start
    ):
        spans = [gated.entry.observation_span]
        for reason in ("missing_required_attribute: input", CONDITION_NOT_MET):
            span = make_fresh_span(gated.entry.observation_span)
            make_row(
                span=span,
                cfg=gated.entry.custom_eval_config,
                task=gated.task,
                status=EvalEntryStatus.SKIPPED,
                skipped_reason=reason,
            )
            spans.append(span)
        left_out.pause(RunType.HISTORICAL)

        saved = _update(
            auth_client, gated.task, run_condition=_condition(upstream, "fail", None)
        )
        assert saved.status_code == 200, saved.content
        # One row was skipped for another reason, one is no longer the task's.
        assert start(*spans[:2]) == 1
        outcome, entry = _run_next(gated.task)
        assert outcome == EvalEntryStatus.COMPLETED
        assert evaluated == [entry.id] == [left_out.entry.id]

    @pytest.mark.parametrize("action", ["rerun", "resume"])
    def test_a_new_run_asks_the_same_condition_again(
        self, auth_client, gated, evaluated, left_out, start, action
    ):
        """The other task may have decided the row since: it was resumed, or its
        evaluator was corrected and run again."""
        left_out.pause(RunType.HISTORICAL)
        EvalLogger.objects.filter(id=left_out.decision.id).update(output_bool=True)
        done = (
            _update(auth_client, gated.task)
            if action == "rerun"
            else auth_client.post(f"{RESUME}?eval_task_id={gated.task.id}")
        )
        assert done.status_code == 200, done.content
        assert start(gated.entry.observation_span) == 1
        outcome, _ = _run_next(gated.task)
        assert outcome == EvalEntryStatus.COMPLETED

        # Its result is there now: the next run evaluates nothing again.
        assert start(gated.entry.observation_span) == 0

    def test_a_row_that_still_does_not_match_stays_left_out(
        self, auth_client, gated, evaluated, left_out, start
    ):
        left_out.pause(RunType.HISTORICAL)
        assert _update(auth_client, gated.task).status_code == 200
        start(gated.entry.observation_span)
        outcome, entry = _run_next(gated.task)
        assert outcome == EvalEntryStatus.SKIPPED
        assert entry.skipped_reason == CONDITION_NOT_MET
        assert evaluated == []

    def test_a_continuous_task_applies_a_changed_condition_to_new_rows_only(
        self, auth_client, gated, evaluated, left_out, start
    ):
        """Its left-out rows go back to the day it started: a cleared condition
        would evaluate, and bill, all of them."""
        left_out.pause(RunType.CONTINUOUS)
        saved = _update(auth_client, gated.task, run_condition=None)
        assert saved.status_code == 200, saved.content
        for full in (False, True):
            assert start(gated.entry.observation_span, full=full) == 0
        assert claim_pending_batch(gated.task, 5) == []
        left_out.entry.refresh_from_db()
        assert left_out.entry.status == EvalEntryStatus.SKIPPED

    def test_the_pause_between_two_looks_grows_and_is_capped(self):
        waits = [upstream_backoff(n) for n in range(8)]
        assert waits[0] == timedelta(seconds=5)
        assert waits == sorted(waits)
        assert waits[-1] == upstream_backoff(10_000) == UPSTREAM_BACKOFF_CAP


@pytest.fixture
def receiver(monkeypatch):
    """The receiving end of a delivery: what was sent, and where it went."""
    state = SimpleNamespace(sent=[], bodies=[], address="93.184.216.34", statuses=[])

    def _resolve(host, *_args, **_kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (state.address, 0))]

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", _resolve)

    def _open(_scheme, address, host, _port, _timeout):
        pool = MagicMock()

        def _request(_method, path, *, body, headers, **_kwargs):
            state.bodies.append(body)
            state.sent.append((str(address), host, path, json.loads(body), headers))
            return MagicMock(status=state.statuses.pop(0) if state.statuses else 200)

        pool.request = _request
        return pool

    monkeypatch.setattr("tfc.utils.webhook_delivery._open_pinned_pool", _open)
    return state


@pytest.mark.integration
@pytest.mark.django_db
class TestResultWebhook:
    @pytest.fixture
    def notifying(self, auth_client, eval_task, custom_eval_config, observation_span):
        """The task saved with a webhook through its own request, and a row."""
        saved = _update(
            auth_client,
            eval_task,
            webhook_url=HOOK,
            webhook_condition={
                "eval_config_id": str(custom_eval_config.id),
                "operator": "eq",
                "value": True,
            },
        )
        assert saved.status_code == 200, saved.content
        make_row(
            span=observation_span,
            cfg=custom_eval_config,
            task=eval_task,
            status=EvalEntryStatus.PENDING,
        )
        eval_task.refresh_from_db()
        return eval_task

    def test_a_matching_result_is_sent_once(self, notifying, evaluated, receiver):
        outcome, entry = _run_next(notifying)
        assert outcome == EvalEntryStatus.COMPLETED
        [(address, host, path, payload, headers)] = receiver.sent
        assert (address, host) == ("93.184.216.34", "hooks.example.com")
        assert path == "/events?token=planted-token"
        assert headers["Content-Type"] == "application/json"
        assert payload["eval_task"] == str(notifying.id)
        assert payload["source_id"] == entry.observation_span_id
        assert payload["value"] is True

        # The activity of the same row again (a worker lost after the send).
        assert run_entry(entry) == "reclaimed"
        assert len(receiver.sent) == 1

    def test_the_receiver_can_check_a_delivery_with_the_shown_secret(
        self, auth_client, notifying, evaluated, receiver
    ):
        secret = _details(auth_client, notifying.id)["webhook_signing_secret"]
        assert secret.startswith("whsec_")
        receiver.statuses = [503, 200]
        _run_next(notifying)
        assert len(receiver.sent) == 2
        for body, (*_, headers) in zip(receiver.bodies, receiver.sent, strict=True):
            signed = headers["X-FutureAGI-Timestamp"].encode() + b"." + body
            digest = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
            assert headers["X-FutureAGI-Signature"] == f"v1={digest}"
        # The second attempt can be recognised as the same delivery.
        assert len({sent[-1]["X-FutureAGI-Delivery"] for sent in receiver.sent}) == 1

        other = EvalTask.objects.create(
            project=notifying.project, name="Other", webhook_url=HOOK
        )
        assert _details(auth_client, other.id)["webhook_signing_secret"] != secret

    def test_the_result_of_a_rerun_is_a_delivery_of_its_own(
        self, notifying, evaluated, receiver
    ):
        """A changed evaluator evaluates the same row entry again: a receiver
        that drops the IDs it knows must still get the new result."""
        _, entry = _run_next(notifying)
        EvalLogger.objects.filter(id=entry.id).update(status=EvalEntryStatus.PENDING)
        _, again = _run_next(notifying)
        assert again.id == entry.id
        first, second = (sent[-1]["X-FutureAGI-Delivery"] for sent in receiver.sent)
        assert first != second

    def test_the_secret_is_shown_to_people_who_can_edit_the_task(
        self, auth_client, organization, workspace, notifying, eval_task
    ):
        shown = _details(viewer(organization, workspace), notifying.id)
        assert shown["webhook_configured"] is True
        assert shown["webhook_signing_secret"] is None
        _update(auth_client, eval_task, webhook_url="", webhook_condition=None)
        assert _details(auth_client, eval_task.id)["webhook_signing_secret"] is None

    def test_a_historical_task_sends_its_results_too(
        self, notifying, evaluated, receiver
    ):
        EvalTask.objects.filter(id=notifying.id).update(run_type=RunType.HISTORICAL)
        outcome, entry = _run_next(notifying)
        assert outcome == EvalEntryStatus.COMPLETED
        [(*_, payload, _headers)] = receiver.sent
        assert payload["source_id"] == entry.observation_span_id

    def test_other_results_are_not_sent(self, notifying, evaluated, receiver):
        EvalTask.objects.filter(id=notifying.id).update(
            webhook_condition={**notifying.webhook_condition, "value": False}
        )
        outcome, _ = _run_next(notifying)
        assert outcome == EvalEntryStatus.COMPLETED
        assert receiver.sent == []

    @pytest.mark.parametrize("address", ["10.0.0.5", "127.0.0.1", "169.254.169.254"])
    def test_a_name_that_leads_to_a_private_address_gets_nothing(
        self, notifying, evaluated, receiver, address
    ):
        receiver.address = address
        outcome, _ = _run_next(notifying)
        assert outcome == EvalEntryStatus.COMPLETED
        assert receiver.sent == []

    def test_a_refusing_receiver_is_tried_twice_and_keeps_the_result(
        self, notifying, evaluated, receiver
    ):
        receiver.statuses = [500, 500, 500]
        outcome, entry = _run_next(notifying)
        assert outcome == EvalEntryStatus.COMPLETED
        assert entry.output_bool is True
        assert len(receiver.sent) == 2


def _spend(task, amount):
    EvalTaskCost.objects.create(
        task_id=task.id,
        entry_id=uuid.uuid4(),
        billable_run_id=uuid.uuid4(),
        cost=None if amount is None else Decimal(amount),
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestSpendLimitPausesTheTask:
    @pytest.fixture
    def over_limit(self, eval_task, custom_eval_config, observation_span):
        """A historical task whose last row the limit held back."""
        EvalTask.objects.filter(id=eval_task.id).update(
            run_type=RunType.HISTORICAL,
            status=EvalTaskStatus.RUNNING,
            weekly_spend_limit_usd=Decimal("1.00"),
            start_time=timezone.now() - timedelta(minutes=1),
        )
        eval_task.refresh_from_db()
        _spend(eval_task, "1.00")
        make_row(
            span=observation_span,
            cfg=custom_eval_config,
            task=eval_task,
            status=EvalEntryStatus.PENDING,
        )
        return eval_task

    def test_a_task_with_held_rows_is_paused_and_says_why(
        self, auth_client, over_limit, evaluated
    ):
        outcome, entry = _run_next(over_limit)
        assert outcome == EvalEntryStatus.SKIPPED
        assert entry.skipped_reason == SPEND_REASON
        assert evaluated == []

        done = activities._finalize_task_sync(str(over_limit.id))
        assert done["finalized"] is True
        over_limit.refresh_from_db()
        assert over_limit.status == EvalTaskStatus.PAUSED

        shown = _details(auth_client, over_limit.id)
        assert shown["status"] == "paused"
        assert shown["spend_limit_reached"] is True
        assert shown["spend_limit_reason"] == "limit_reached"
        assert shown["spend_limit_holds_rows"] is True

        # A resumed task is still over its limit: paused again, not completed.
        EvalTask.objects.filter(id=over_limit.id).update(
            status=EvalTaskStatus.RUNNING, start_time=timezone.now()
        )
        activities._finalize_task_sync(str(over_limit.id))
        over_limit.refresh_from_db()
        assert over_limit.status == EvalTaskStatus.PAUSED

    def test_a_task_that_held_nothing_back_completes(self, over_limit, evaluated):
        EvalTask.objects.filter(id=over_limit.id).update(weekly_spend_limit_usd=5)
        over_limit.refresh_from_db()
        outcome, _ = _run_next(over_limit)
        assert outcome == EvalEntryStatus.COMPLETED
        activities._finalize_task_sync(str(over_limit.id))
        over_limit.refresh_from_db()
        assert over_limit.status == EvalTaskStatus.COMPLETED

    def test_rows_left_from_an_earlier_scope_do_not_pause_it_for_ever(
        self, over_limit, evaluated
    ):
        _run_next(over_limit)
        # The limit is gone, and this run's reconcile left the row out.
        EvalTask.objects.filter(id=over_limit.id).update(
            weekly_spend_limit_usd=None, start_time=timezone.now()
        )
        activities._finalize_task_sync(str(over_limit.id))
        over_limit.refresh_from_db()
        assert over_limit.status == EvalTaskStatus.COMPLETED

    def test_a_week_that_turns_while_it_runs_still_pauses(self, over_limit, evaluated):
        _run_next(over_limit)
        EvalTaskCost.objects.filter(task_id=over_limit.id).update(
            incurred_at=timezone.now() - timedelta(days=8)
        )
        activities._finalize_task_sync(str(over_limit.id))
        over_limit.refresh_from_db()
        assert over_limit.status == EvalTaskStatus.PAUSED

    def test_an_unknown_charge_is_named(self, auth_client, over_limit):
        _spend(over_limit, None)
        shown = _details(auth_client, over_limit.id)
        assert shown["spend_limit_reached"] is True
        assert shown["spend_limit_reason"] == "spend_unknown"

    def test_held_rows_come_back_once_the_limit_allows(self, over_limit, evaluated):
        """The rule a task with a sampling policy shares with every other."""
        _, entry = _run_next(over_limit)
        reasons = skip_reasons_to_ask_again(over_limit)
        assert reasons == CONDITION_SKIP_REASONS
        assert requeue_skipped_ids([entry.id], reasons) == 0
        over_limit.weekly_spend_limit_usd = Decimal("5.00")
        reasons = skip_reasons_to_ask_again(over_limit)
        assert set(reasons) == {*SPEND_SKIP_REASONS, *CONDITION_SKIP_REASONS}
        assert requeue_skipped_ids([entry.id], reasons) == 1
        entry.refresh_from_db()
        assert entry.status == EvalEntryStatus.PENDING
        assert entry.skipped_reason is None

    @pytest.mark.parametrize(
        ("run_type", "asked"), [(RunType.HISTORICAL, 1), (RunType.CONTINUOUS, 0)]
    )
    def test_left_out_rows_are_asked_again_by_run_type(
        self, over_limit, run_type, asked
    ):
        rows = EvalLogger.objects.filter(eval_task_id=str(over_limit.id))
        rows.update(status=EvalEntryStatus.SKIPPED, skipped_reason=CONDITION_NOT_MET)
        over_limit.run_type = run_type
        # The closed limit does not keep the condition from being asked.
        reasons = skip_reasons_to_ask_again(over_limit)
        ids = list(rows.values_list("id", flat=True))
        assert requeue_skipped_ids(ids, reasons) == asked


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestClaimWaits:
    def test_a_historical_claim_says_when_a_waiting_row_is_due(self, gated, evaluated):
        EvalTask.objects.filter(id=gated.task.id).update(run_type=RunType.HISTORICAL)
        gated.decide(EvalEntryStatus.PENDING)
        _run_next(gated.task)
        claimed = activities._claim_batch_sync(str(gated.task.id), 5)
        assert claimed["entry_ids"] == []
        assert 0 < claimed["retry_in"] <= 5

        # A pause ends the wait; a continuous task polls and never waits here.
        for change in (
            {"status": EvalTaskStatus.PAUSED},
            {"status": EvalTaskStatus.RUNNING, "run_type": RunType.CONTINUOUS},
        ):
            EvalTask.objects.filter(id=gated.task.id).update(**change)
            assert activities._claim_batch_sync(str(gated.task.id), 5) == {
                "entry_ids": []
            }


@pytest.mark.asyncio
async def test_the_claim_waits_for_the_first_due_row(monkeypatch):
    answers = [
        {"entry_ids": [], "retry_in": 40.0},
        {"entry_ids": [], "retry_in": 0.2},
        {"entry_ids": ["due"]},
    ]
    slept = []

    async def _wait(seconds):
        slept.append(seconds)

    class _NoHeartbeat:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(activities, "Heartbeater", _NoHeartbeat)
    monkeypatch.setattr(activities, "_claim_batch_sync", lambda *_: answers.pop(0))
    monkeypatch.setattr(activities, "_busy_wait", _wait)
    monkeypatch.setattr(
        activities, "otel_sync_to_async", lambda fn, **_: _as_coroutine(fn)
    )

    claimed = await activities.claim_eval_batch_activity(
        ClaimBatchInput(task_id="task-1", n=5)
    )

    assert claimed.entry_ids == ["due"]
    # Ten seconds at most, so a pause is seen; never a busy loop.
    assert slept == [10, 1.0]


def _as_coroutine(fn):
    async def _call(*args, **kwargs):
        return fn(*args, **kwargs)

    return _call
