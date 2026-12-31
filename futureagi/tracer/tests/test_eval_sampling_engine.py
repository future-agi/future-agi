"""Database contracts. ClickHouse membership/row streams are controlled here;
real SQL/identity/filter coverage lives in test_eval_sampling_clickhouse.py.
"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from tracer.models.eval_task import EvalTask, RunType
from tracer.models.observation_span import EvalEntryStatus, EvalLogger
from tracer.models.trace import Trace
from tracer.services.trajectdb.errors import TrajectDbConnectionError

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def controlled_sampling_clock(monkeypatch):
    # These engine/ORM tests control CH streams; real CH integration tests use
    # the actual server clock and have no such replacement.
    monkeypatch.setattr(
        "tracer.services.eval_tasks.sampling.service.sampling_clock",
        lambda: timezone.now(),
    )


@pytest.fixture(autouse=True)
def immediate_closed_freeze(settings):
    # These DB-contract tests seed and freeze at one controlled instant. The
    # ingestion/replication settle margin has dedicated tests below.
    settings.EVAL_SAMPLING_CLOSED_SETTLE_SECONDS = 0


@pytest.fixture(autouse=True)
def controlled_pending_source(monkeypatch):
    # Most engine tests model an unchanged source independently of delta pages.
    # The pending revalidation control flow/locks are real; CH integration tests
    # exercise this reader without any replacement.
    from tracer.services.eval_tasks.sampling.pending import read_current_rows

    def read(task, policy, version, ids, now):
        from tracer.services.eval_tasks.sampling.pending import IDENTITY_FIELDS

        field = IDENTITY_FIELDS[task.row_type]
        return {
            str(getattr(entry, field)): entry.output_metadata["_task_selection"][
                "sampling"
            ]["sampling_unit_id"]
            for entry in EvalLogger.objects.filter(
                eval_task_id=str(task.id),
                status=EvalEntryStatus.PENDING,
                **{f"{field}__in": ids},
            )
        }

    monkeypatch.setattr(
        "tracer.services.eval_tasks.sampling.pending.read_current_rows", read
    )
    # Lock-scope tests restore the real reader and stub only its CH stream.
    return read_current_rows


def make_task(project, config, *, mode="closed"):
    now = timezone.now()
    task = EvalTask.objects.create(
        project=project,
        name="cohort",
        row_type="spans",
        run_type=RunType.CONTINUOUS,
        sampling_rate=1,
        sampling_policy={
            "version": 1,
            "sampling_unit": "session",
            "mode": mode,
            "window": {
                "start": (now - timedelta(days=1)).isoformat(),
                "end": (now - timedelta(seconds=1)).isoformat()
                if mode == "closed"
                else None,
            },
            "default": {"target_n": 1} if mode == "closed" else {"rate": 50},
        },
    )
    task.evals.add(config)
    return task


def live_stream(rows, params):
    if "sp_new_units" in params:
        current = {
            row[1]: (row[1], row[2], row[3], row[4]) for block in rows for row in block
        }
        return iter([[current[unit] for unit in params["sp_new_units"]]])
    return iter(rows)


def stub_materialization(monkeypatch, task):
    trace = Trace.objects.create(project=task.project, name="sampled")
    cfg = task.evals.first()

    def materialize(_task, identities, *, sampling_metadata):
        EvalLogger.objects.bulk_create(
            [
                EvalLogger(
                    observation_span_id=identity,
                    trace=trace,
                    custom_eval_config=cfg,
                    eval_task_id=str(task.id),
                    target_type="span",
                    status=EvalEntryStatus.PENDING,
                    output_metadata={
                        "_task_selection": {"sampling": sampling_metadata[identity]}
                    },
                )
                for identity in identities
            ],
            ignore_conflicts=True,
        )

    monkeypatch.setattr(
        "tracer.services.eval_tasks.entries.materialize_pending", materialize
    )


def test_sampling_metadata_survives_real_result_write(project, custom_eval_config):
    from tracer.services.eval_tasks.entries import (
        persist_eval_result,
        writing_onto_entry,
    )

    task = make_task(project, custom_eval_config)
    trace = Trace.objects.create(project=project, name="result")
    metadata = {
        "_task_selection": {
            "sampling": {
                "policy_version": "v1",
                "inclusion_probability": 0.25,
                "sampling_unit_id": "session:x",
                "stratum": "rare",
            }
        }
    }
    entry = EvalLogger.objects.create(
        trace=trace,
        observation_span_id="result-span",
        custom_eval_config=custom_eval_config,
        eval_task_id=str(task.id),
        target_type="span",
        status=EvalEntryStatus.RUNNING,
        output_metadata=metadata,
    )
    with writing_onto_entry(str(entry.id), output_metadata=entry.output_metadata):
        persist_eval_result({"output_metadata": {"usage": {"total_tokens": 14}}})
    entry.refresh_from_db()
    assert entry.output_metadata["_task_selection"] == metadata["_task_selection"]
    assert entry.output_metadata["usage"]["total_tokens"] == 14


SKILL_FILE_TEXT = "contents of /Users/a/.ssh/config"
SKILL_EVIDENCE_KEYS = ("fi.skill.files_read.0.content", "fi.skill", "fi")


def _viewer_preview(project, custom_eval_config, policy, label):
    """A read-only member's preview, with one cell labelled ``label``."""
    from accounts.tests.test_rbac_regressions import _viewer_client

    project.trace_type = "observe"
    project.save(update_fields=["trace_type"])
    client = _viewer_client(project.organization, project.workspace)
    with (
        patch("tracer.views.eval_sampling.preview_slot"),
        patch(
            "tracer.services.eval_tasks.sampling.service.stream_query",
            return_value=[[(label, 1, 1, 1.0, 1.0, 1, 1)]],
        ) as stream,
    ):
        response = client.post(
            "/tracer/eval-task/sampling_preview/",
            {
                "project": str(project.pk),
                "sampling_policy": policy,
                "evals": [str(custom_eval_config.pk)],
            },
            format="json",
        )
    return response, stream


def test_preview_rejects_other_workspace_before_clickhouse(
    auth_client, project, user, custom_eval_config, monkeypatch
):
    from tracer.tests.test_eval_task import make_other_workspace_eval_task

    foreign = make_other_workspace_eval_task(project, user, custom_eval_config)
    policy = make_task(project, custom_eval_config).sampling_policy
    with patch("tracer.views.eval_sampling.preview_policy") as preview:
        response = auth_client.post(
            "/tracer/eval-task/sampling_preview/",
            {"project": str(foreign.project_id), "sampling_policy": policy},
            format="json",
        )
    assert response.status_code == 400
    preview.assert_not_called()


def test_preview_rejects_other_organization_before_clickhouse(
    auth_client, project, custom_eval_config
):
    from accounts.models import Organization
    from tracer.models.project import Project

    other = Organization.objects.create(name="other")
    foreign = Project.objects.create(
        organization=other,
        name="other-project",
        trace_type="observe",
        model_type=project.model_type,
    )
    with patch("tracer.views.eval_sampling.preview_policy") as preview:
        response = auth_client.post(
            "/tracer/eval-task/sampling_preview/",
            {
                "project": str(foreign.id),
                "sampling_policy": make_task(
                    project, custom_eval_config
                ).sampling_policy,
            },
            format="json",
        )
    assert response.status_code == 400
    preview.assert_not_called()


def test_create_edit_round_trips_policy_and_project_default(
    auth_client, project, custom_eval_config
):
    project.sampling_contact_attribute = "contact_id"
    project.save(update_fields=["sampling_contact_attribute"])
    value = make_task(project, custom_eval_config).sampling_policy
    value["sampling_unit"] = "attribute"
    response = auth_client.post(
        "/tracer/eval-task/",
        {
            "project": str(project.id),
            "name": "policy task",
            "run_type": "historical",
            "sampling_rate": 100,
            "sampling_policy": value,
            "evals": [str(custom_eval_config.id)],
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    task = EvalTask.objects.get(pk=response.data["result"]["id"])
    assert task.sampling_policy["unit_attribute"]["key"] == "contact_id"
    updated = auth_client.patch(
        "/tracer/eval-task/update_eval_task/",
        {
            "eval_task_id": str(task.id),
            "sampling_policy": None,
            "edit_type": "fresh_run",
            "spans_limit": 100,
        },
        format="json",
    )
    assert updated.status_code == 200, updated.data
    task.refresh_from_db()
    assert task.sampling_policy is None


def test_anonymous_preview_denied(api_client, project, custom_eval_config):
    response = api_client.post(
        "/tracer/eval-task/sampling_preview/",
        {
            "project": str(project.id),
            "sampling_policy": make_task(project, custom_eval_config).sampling_policy,
        },
        format="json",
    )
    assert response.status_code in (401, 403)


@pytest.mark.parametrize(
    "failure,status,text",
    [
        # A refused/reset connection is a genuine outage: retryable 503.
        (TrajectDbConnectionError, 503, "Narrow the window"),
        # A generic runtime failure is a defect, not an outage: sanitized 500.
        (RuntimeError, 500, "failed unexpectedly"),
    ],
)
def test_preview_dependency_failure_is_sanitized(
    auth_client, project, custom_eval_config, failure, status, text
):
    with patch(
        "tracer.views.eval_sampling.preview_policy",
        side_effect=failure("private SQL password"),
    ):
        response = auth_client.post(
            "/tracer/eval-task/sampling_preview/",
            {
                "project": str(project.id),
                "sampling_policy": make_task(
                    project, custom_eval_config
                ).sampling_policy,
            },
            format="json",
        )
    assert response.status_code == status
    assert "private SQL password" not in response.content.decode()
    assert text in response.content.decode()


def test_generic_patch_policy_scope_resets_arrival_cursor(
    auth_client, project, custom_eval_config
):
    task = make_task(project, custom_eval_config)
    task.continuous_cursor = timezone.now()
    task.save(update_fields=["continuous_cursor"])
    changed = {**task.sampling_policy, "default": {"target_n": 2}}
    response = auth_client.patch(
        f"/tracer/eval-task/{task.id}/", {"sampling_policy": changed}, format="json"
    )
    assert response.status_code == 200, response.data
    task.refresh_from_db()
    assert task.continuous_cursor is None
    assert task.sampling_policy["default"]["target_n"] == 2


def test_preview_rejects_evaluator_from_other_project(
    auth_client, project, custom_eval_config
):
    from tracer.models.project import Project
    from tracer.tests.test_eval_task import make_custom_eval_config_for_project

    other = Project.objects.create(
        organization=project.organization,
        workspace=project.workspace,
        name="different-project",
        trace_type="observe",
        model_type=project.model_type,
    )
    foreign = make_custom_eval_config_for_project(
        other, custom_eval_config, "different evaluator"
    )
    with patch("tracer.views.eval_sampling.preview_policy") as preview:
        response = auth_client.post(
            "/tracer/eval-task/sampling_preview/",
            {
                "project": str(project.id),
                "evals": [str(foreign.id)],
                "sampling_policy": make_task(
                    project, custom_eval_config
                ).sampling_policy,
            },
            format="json",
        )
    assert response.status_code == 400
    preview.assert_not_called()


def test_policy_task_switches_to_historical_without_legacy_row_limit(
    auth_client, project, custom_eval_config
):
    task = make_task(project, custom_eval_config)
    task.spans_limit = None
    task.save(update_fields=["spans_limit"])
    response = auth_client.patch(
        "/tracer/eval-task/update_eval_task/",
        {
            "eval_task_id": str(task.id),
            "run_type": "historical",
            "edit_type": "edit_rerun",
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    task.refresh_from_db()
    assert task.run_type == "historical"
    assert task.spans_limit is None
    disabled = auth_client.patch(
        f"/tracer/eval-task/{task.id}/", {"sampling_policy": None}, format="json"
    )
    assert disabled.status_code == 400


def test_generic_row_type_change_revalidates_existing_policy(
    auth_client, project, custom_eval_config
):
    task = make_task(project, custom_eval_config)
    task.sampling_policy["sampling_unit"] = "span"
    task.save(update_fields=["sampling_policy"])
    response = auth_client.patch(
        f"/tracer/eval-task/{task.id}/", {"row_type": "sessions"}, format="json"
    )
    assert response.status_code == 400
    task.refresh_from_db()
    assert task.row_type == "spans"


def test_generic_policy_task_edit_rejects_cross_project_evaluator(
    auth_client, project, custom_eval_config
):
    from tracer.models.project import Project
    from tracer.tests.test_eval_task import make_custom_eval_config_for_project

    task = make_task(project, custom_eval_config)
    other = Project.objects.create(
        organization=project.organization,
        workspace=project.workspace,
        name="foreign-policy-project",
        trace_type="observe",
        model_type=project.model_type,
    )
    foreign = make_custom_eval_config_for_project(
        other, custom_eval_config, "foreign-policy-eval"
    )
    response = auth_client.patch(
        f"/tracer/eval-task/{task.id}/", {"evals": [str(foreign.id)]}, format="json"
    )
    assert response.status_code == 400
    assert list(task.evals.values_list("id", flat=True)) == [custom_eval_config.id]


def closed_stream(*, members=None, rows=None, hook=None):
    members = members or [("session:one", "cell", 1, 1)]
    rows = rows or [("span-1", "session:one", "", 0, False)]

    def stream(sql, params):
        if hook is not None:
            hook("members" if "WHERE selected" in sql else "rows", "start")
        yield members if "WHERE selected" in sql else rows
        if hook is not None:
            hook("members" if "WHERE selected" in sql else "rows", "end")

    return stream


def _other_connection(work):
    """Run ``work`` on a separate PostgreSQL connection and return its error."""
    from threading import Thread

    from django.db import close_old_connections

    errors = []

    def run():
        close_old_connections()
        try:
            work()
        except Exception as exc:
            errors.append(exc)
        finally:
            close_old_connections()

    worker = Thread(target=run, daemon=True)
    worker.start()
    worker.join(10)
    assert not worker.is_alive(), "probe connection hung on a lock"
    return errors


@pytest.mark.parametrize("value", [-1, 3601, "15"])
def test_settle_margin_setting_is_validated(settings, value):
    from tracer.services.eval_tasks.sampling.service import closed_settle_margin

    settings.EVAL_SAMPLING_CLOSED_SETTLE_SECONDS = value
    with pytest.raises(ValueError, match="EVAL_SAMPLING_CLOSED_SETTLE_SECONDS"):
        closed_settle_margin()


def _preview(auth_client, project, policy, **extra):
    return auth_client.post(
        "/tracer/eval-task/sampling_preview/",
        {"project": str(project.id), "sampling_policy": policy, **extra},
        format="json",
    )


def test_preview_principal_and_time_filter_errors_are_client_errors(
    auth_client, project, custom_eval_config
):
    from django.core.cache import cache

    from tracer.services.filter_principal_context import FilterPrincipalContextError

    cache.clear()
    policy = make_task(project, custom_eval_config).sampling_policy
    with patch("tracer.views.eval_sampling.preview_policy") as preview:
        timed = _preview(
            auth_client,
            project,
            policy,
            filters={
                "filters": [
                    {
                        "column_id": "start_time",
                        "filter_config": {
                            "filter_type": "datetime",
                            "filter_op": "between",
                            "filter_value": [
                                "2026-10-01T00:00:00Z",
                                "2026-10-02T00:00:00Z",
                            ],
                        },
                    }
                ]
            },
        )
        with patch(
            "tracer.views.eval_sampling.bind_request_my_annotations_principal",
            side_effect=FilterPrincipalContextError("principal mismatch"),
        ):
            principal = _preview(auth_client, project, policy)
    assert timed.status_code == 400 and "policy window" in timed.content.decode()
    assert principal.status_code == 400
    preview.assert_not_called()


def test_preview_strips_hidden_task_window_before_reading(
    auth_client, project, custom_eval_config
):
    from django.core.cache import cache

    cache.clear()
    policy = make_task(project, custom_eval_config).sampling_policy
    seen = []

    def preview(task, **_):
        seen.append(task.filters)
        return {"strata": []}

    with patch("tracer.views.eval_sampling.preview_policy", side_effect=preview):
        response = _preview(
            auth_client,
            project,
            policy,
            filters={
                "date_range": ["2026-10-01T00:00:00Z", "2026-10-01T01:00:00Z"],
                "date_preset": "custom",
                "observation_type": ["llm"],
            },
        )
    assert response.status_code == 200, response.content
    assert seen == [{"observation_type": ["llm"], "project_id": str(project.id)}]


def test_preview_guard_limits_concurrency_and_rate_per_actor(
    auth_client, user, project, custom_eval_config, settings, monkeypatch
):
    from django.core.cache import cache

    from tracer.services.eval_tasks.sampling.preview_guard import (
        PreviewThrottled,
        preview_slot,
    )

    cache.clear()
    settings.EVAL_SAMPLING_PREVIEW_PER_MINUTE = 3
    # One fixed minute bucket: the assertions never straddle a boundary.
    monkeypatch.setattr(
        "tracer.services.eval_tasks.sampling.preview_guard._clock",
        lambda: 1_800_000_000.0,
    )
    policy = make_task(project, custom_eval_config).sampling_policy
    actor = f"{project.organization_id}:{user.pk}"
    with patch(
        "tracer.views.eval_sampling.preview_policy", return_value={"strata": []}
    ) as preview:
        with preview_slot(actor):  # this actor already has a read in flight
            busy = _preview(auth_client, project, policy)
            with preview_slot(f"{project.organization_id}:someone-else"):
                pass  # other actors are not blocked
        first = _preview(auth_client, project, policy)
        second = _preview(auth_client, project, policy)
        third = _preview(auth_client, project, policy)
    assert busy.status_code == 429 and "already running" in busy.content.decode()
    assert int(busy["Retry-After"]) >= 1
    assert first.status_code == 200 and second.status_code == 200
    assert third.status_code == 429 and "per minute" in third.content.decode()
    assert int(third["Retry-After"]) >= 1
    assert preview.call_count == 2
    with pytest.raises(PreviewThrottled, match="per minute"):
        with preview_slot(actor):
            pass


def test_preview_guard_fails_closed_when_its_cache_is_unavailable(
    auth_client, project, custom_eval_config
):
    policy = make_task(project, custom_eval_config).sampling_policy
    with (
        patch(
            "tracer.services.eval_tasks.sampling.preview_guard.cache.add",
            side_effect=ConnectionError("cache down"),
        ),
        patch("tracer.views.eval_sampling.preview_policy") as preview,
    ):
        response = _preview(auth_client, project, policy)
    assert response.status_code == 503
    preview.assert_not_called()


def test_policy_task_saves_without_hidden_task_window(
    auth_client, project, custom_eval_config
):
    policy = make_task(project, custom_eval_config).sampling_policy
    created = auth_client.post(
        "/tracer/eval-task/",
        {
            "project": str(project.id),
            "name": "historical policy",
            "run_type": "historical",
            "sampling_rate": 100,
            "sampling_policy": policy,
            "evals": [str(custom_eval_config.id)],
            "filters": {
                "project_id": str(project.id),
                "date_range": ["2026-10-01T00:00:00Z", "2026-10-01T01:00:00Z"],
                "date_preset": "custom",
            },
        },
        format="json",
    )
    assert created.status_code == 200, created.data
    task = EvalTask.objects.get(pk=created.data["result"]["id"])
    assert task.filters == {"project_id": str(project.id)}
    # Older edit drawers always send a date range; it is neither stored nor
    # treated as a population change for a policy task.
    edited = auth_client.patch(
        "/tracer/eval-task/update_eval_task/",
        {
            "eval_task_id": str(task.id),
            "edit_type": "edit_rerun",
            "name": "renamed",
            "filters": {
                "project_id": str(project.id),
                "date_range": ["2026-10-05T00:00:00Z", "2026-10-06T00:00:00Z"],
            },
        },
        format="json",
    )
    assert edited.status_code == 200, edited.data
    task.refresh_from_db()
    assert task.name == "renamed"
    assert task.filters == {"project_id": str(project.id)}
    timed = auth_client.patch(
        f"/tracer/eval-task/{task.id}/",
        {
            "filters": {
                "filters": [
                    {
                        "column_id": "created_at",
                        "filter_config": {
                            "filter_type": "datetime",
                            "filter_op": "greater_than",
                            "filter_value": "2026-10-01T00:00:00Z",
                        },
                    }
                ]
            }
        },
        format="json",
    )
    assert timed.status_code == 400
    assert "policy window" in timed.content.decode()


def test_stored_policy_task_with_hidden_window_fails_closed(
    project, custom_eval_config
):
    from tracer.services.eval_tasks.sampling.policy import InvalidSamplingPolicy
    from tracer.services.eval_tasks.sampling.service import task_policy

    task = make_task(project, custom_eval_config)
    EvalTask.objects.filter(pk=task.pk).update(
        filters={"date_range": ["2026-10-01T00:00:00Z", "2026-10-02T00:00:00Z"]}
    )
    task.refresh_from_db()
    with pytest.raises(InvalidSamplingPolicy, match="task date range"):
        task_policy(task, now=timezone.now())


