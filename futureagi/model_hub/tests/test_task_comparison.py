"""HTTP contracts for persisted task comparison and review."""

import uuid
from unittest.mock import patch

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services.experiment_run_writes import _digest

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.fixture
def comparison(organization, workspace, user):
    def create(inputs, *, dataset=None, times=None):
        dataset = dataset or Dataset.no_workspace_objects.create(
            name="Examples",
            organization=organization,
            workspace=workspace,
            user=user,
            column_order=[],
            column_config={},
        )
        version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
        examples = [
            DatasetVersionItem.no_workspace_objects.create(
                dataset_version=version,
                example_id=uuid.UUID(int=i + 1),
                input={"prompt": value},
                expected="expected answer",
                external_id=f"task-{i + 1}",
            )
            for i, value in enumerate(inputs)
        ]
        plan = [{"example_id": str(e.example_id), "trial_number": 1} for e in examples]
        run = ExperimentRun.no_workspace_objects.create(
            dataset_version=version,
            task_kind="external",
            status="completed",
            ordinal=1,
            evaluator_versions=[],
            metadata={
                "_futureagi_run_write": {
                    "plan": {
                        "identities": plan,
                        "plan_hash": _digest(plan),
                    }
                }
            },
        )
        for i, example in enumerate(examples):
            ExperimentRunItem.no_workspace_objects.create(
                run=run,
                example_id=example.example_id,
                trial_number=1,
                status="completed",
                output=f"answer-{i + 1}",
                latency_ms=(times or [10] * len(examples))[i],
                token_usage={"total_tokens": 20},
                score_refs=[],
            )
        return dataset, run, examples

    dataset, run, examples = create(["Hello", "World"])
    _, other, _ = create(["Hello", "World"], dataset=dataset, times=[20, 30])
    return create, dataset, run, other, examples


def task_url(dataset, review=False):
    suffix = "review/" if review else ""
    return f"/model-hub/datasets/{dataset.id}/task-compare/{suffix}"


def query(run, other, row):
    return {"row": str(row.example_id), "runs": f"{run.id},{other.id}"}


def body(run, other, row, **changes):
    return {
        "row_id": str(row.example_id),
        "run_ids": [str(run.id), str(other.id)],
        **changes,
    }


def test_task_payload_reads_persisted_answers(auth_client, comparison):
    _, dataset, run, other, examples = comparison
    response = auth_client.get(task_url(dataset), query(run, other, examples[0]))
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["row"] == {
        "id": str(examples[0].example_id),
        "label": "task-1",
        "title": "Hello",
        "category": None,
        "tags": [],
        "expected_summary": "expected answer",
        "input_text": "Hello",
        "checks": [],
    }
    assert [lane["run_id"] for lane in result["lanes"]] == [
        str(run.id),
        str(other.id),
    ]
    lane = result["lanes"][0]
    assert lane["ran_row"] is True
    assert lane["selected_trial"] == 1
    assert lane["sibling_run_ids"] == [str(run.id)]
    assert lane["trials"][0] == {
        "trial": 1,
        "outcome": "unknown",
        "trace_id": None,
        "cost_usd": None,
        "wall_ms": 10.0,
        "tokens": 20,
        "final_answer": "answer-1",
        "output": "answer-1",
        "scores": {},
        "checks": [],
        "steps": [],
        "story": [],
        "tool_calls": 0,
        "tool_errors": 0,
        "no_trace_reason": "No trace was recorded",
        "error": None,
    }


def test_task_unknown_row_and_trials_are_refused(auth_client, comparison):
    _, dataset, run, other, examples = comparison
    params = query(run, other, examples[0])
    assert (
        auth_client.get(
            task_url(dataset),
            {
                **params,
                "row": str(uuid.uuid4()),
            },
        ).status_code
        == 404
    )
    for trials in (f"{run.id}:0", f"{uuid.uuid4()}:1", f"{run.id}:2"):
        response = auth_client.get(task_url(dataset), {**params, "trials": trials})
        assert response.status_code == 400
    assert (
        auth_client.get(
            task_url(dataset),
            {
                **params,
                "extra": "refuse",
            },
        ).status_code
        == 400
    )


def test_review_persists_flags_verdict_reason_and_note(auth_client, comparison, user):
    _, dataset, run, other, examples = comparison
    row = examples[0]
    url = task_url(dataset, True)
    verdict = {
        "left_run_id": str(run.id),
        "right_run_id": str(other.id),
        "choice": "right",
        "blind": True,
    }
    response = auth_client.post(
        url,
        body(
            run,
            other,
            row,
            flagged=True,
            verdict=verdict,
            note={"text": "Inspect this", "run_id": str(run.id), "step_n": 2},
        ),
        format="json",
    )
    assert response.status_code == 200
    saved = response.json()["result"]
    assert saved["viewed"] is True
    assert saved["flagged"] is True
    assert saved["progress"] == {"reviewed": 1, "total": 2}
    assert saved["rows"][str(row.example_id)] == {
        "viewed": True,
        "flagged": True,
        "verdicts": 1,
        "notes": 1,
        "last_choice": "right",
    }
    assert saved["verdicts"] == [
        {
            **verdict,
            "author": user.name,
            "at": saved["verdicts"][0]["at"],
            "mine": True,
            "can_delete": True,
        }
    ]
    note = saved["notes"][0]
    assert note == {
        "id": note["id"],
        "author": user.name,
        "at": note["at"],
        "text": "Inspect this",
        "run_id": str(run.id),
        "step_n": 2,
        "mine": True,
        "can_delete": True,
    }
    read = auth_client.get(url, query(other, run, row))
    assert read.json()["result"] == saved
    response = auth_client.post(
        url,
        body(
            other,
            run,
            row,
            verdict={"reason": "More accurate"},
        ),
        format="json",
    )
    assert response.json()["result"]["verdicts"][0]["reason"] == "More accurate"
    response = auth_client.post(
        url,
        body(
            run,
            other,
            row,
            undo="verdict",
            viewed=False,
        ),
        format="json",
    )
    assert response.json()["result"]["verdicts"] == []
    assert response.json()["result"]["progress"] == {"reviewed": 0, "total": 2}
    response = auth_client.post(
        url,
        body(
            run,
            other,
            row,
            undo=f"note:{note['id']}",
        ),
        format="json",
    )
    assert response.json()["result"]["notes"] == []
    assert (
        auth_client.get(url, query(run, other, row)).json()["result"]
        == (response.json()["result"])
    )


def test_review_viewer_cannot_write(auth_client, comparison, user):
    _, dataset, run, other, examples = comparison
    with patch.object(type(user), "can_write_to_workspace", return_value=False):
        response = auth_client.post(
            task_url(dataset, True),
            body(
                run,
                other,
                examples[0],
                viewed=True,
            ),
            format="json",
        )
    assert response.status_code == 403
    result = auth_client.get(
        task_url(dataset, True),
        query(run, other, examples[0]),
    ).json()["result"]
    assert result == {
        "viewed": False,
        "flagged": False,
        "verdicts": [],
        "notes": [],
        "progress": {"reviewed": 0, "total": 2},
        "rows": {},
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"unexpected": True},
        {"run_ids": []},
        {"note": {"text": ""}},
        {"note": {"text": "a", "step_n": 0}},
        {"verdict": {"choice": "invalid"}},
        {"verdict": {"choice": "left"}},
        {"note": {"text": "a", "run_id": str(uuid.UUID(int=999))}},
        {"undo": "anything"},
        {"note": {"text": "a", "author": "spoof"}},
    ],
)
def test_review_validation_is_atomic(auth_client, comparison, changes):
    _, dataset, run, other, examples = comparison
    response = auth_client.post(
        task_url(dataset, True),
        body(
            run,
            other,
            examples[0],
            viewed=True,
            **changes,
        ),
        format="json",
    )
    assert response.status_code == 400
    result = auth_client.get(
        task_url(dataset, True),
        query(run, other, examples[0]),
    ).json()["result"]
    assert result["viewed"] is False
    assert result["rows"] == {}


@pytest.mark.parametrize("scope", ["organization", "workspace", "deleted"])
def test_comparison_refuses_invisible_datasets(
    auth_client,
    comparison,
    organization,
    user,
    scope,
):
    _, dataset, run, other, examples = comparison
    if scope == "organization":
        dataset.organization = Organization.objects.create(name="Other")
    elif scope == "workspace":
        dataset.workspace = Workspace.objects.create(
            organization=organization,
            name="Other",
            created_by=user,
        )
    else:
        dataset.deleted = True
    dataset.save()
    for review in (False, True):
        assert (
            auth_client.get(
                task_url(dataset, review),
                query(
                    run,
                    other,
                    examples[0],
                ),
            ).status_code
            == 404
        )
    assert (
        auth_client.post(
            task_url(dataset, True),
            body(
                run,
                other,
                examples[0],
                viewed=True,
            ),
            format="json",
        ).status_code
        == 404
    )
    assert (
        auth_client.get(
            "/model-hub/results/match/",
            {
                "runs": str(run.id),
            },
        ).status_code
        == 404
    )


def test_matching_options_and_paired_values(auth_client, comparison):
    create, dataset, run, _, _ = comparison
    other_ds, other, _ = create(
        [" hello ", "world", "WORLD", None, "new"], times=[20, 30, 99, 40, 50]
    )
    url = "/model-hub/results/match/"
    params = {"runs": f"{run.id},{other.id}"}
    options = auth_client.get(url, params)
    assert options.status_code == 200
    assert options.json()["result"]["options"] == {
        "columns": ["expected", "prompt"],
        "input_hash": True,
        "row_id": False,
    }
    assert {t["id"] for t in options.json()["result"]["targets"]} == {
        str(dataset.id),
        str(other_ds.id),
    }
    response = auth_client.get(url, {**params, "match_by": "prompt"})
    assert response.status_code == 200
    result = response.json()["result"]
    assert {
        key: result[key]
        for key in (
            "matched",
            "only_a",
            "only_b",
            "duplicates_a",
            "duplicates_b",
            "no_key_a",
            "no_key_b",
        )
    } == {
        "matched": 2,
        "only_a": 0,
        "only_b": 1,
        "duplicates_a": 0,
        "duplicates_b": 1,
        "no_key_a": 0,
        "no_key_b": 1,
    }
    metric = next(m for m in result["metrics"] if m["key"] == "ops:latency")
    assert metric == {
        "key": "ops:latency",
        "name": "Latency",
        "output_type": "float",
        "higher_is_better": False,
        "a": 10.0,
        "b": 25.0,
        "n": 2,
        "delta": 15.0,
        "ci": pytest.approx(9.8),
        "significant": True,
        "direction": "worse",
        "improved": 0,
        "regressed": 2,
    }
    assert [r["key"] for r in result["rows"]] == ["hello", "world"]
    assert result["rows"][0]["delta"]["ops:latency"] == 10.0
    assert result["rows"][0]["b"]["dataset_id"] == str(other_ds.id)
    hashed = auth_client.get(url, {**params, "match_by": "input_hash"})
    assert hashed.json()["result"]["matched"] == 2
    assert auth_client.get(url, {**params, "match_by": "row_id"}).status_code == 400
    assert auth_client.get(url, {**params, "match_by": "absent"}).status_code == 400
    assert auth_client.get(url, {"runs": f"{run.id},{uuid.uuid4()}"}).status_code == 404
    assert auth_client.get(url, {}).status_code == 400


def test_matching_empty_and_same_dataset(auth_client, comparison):
    _, dataset, run, other, _ = comparison
    response = auth_client.get(
        "/model-hub/results/match/",
        {
            "runs": f"{run.id},{other.id}",
            "match_by": "row_id",
        },
    )
    assert response.status_code == 200
    assert response.json()["result"]["matched"] == 2
    ExperimentRunItem.no_workspace_objects.filter(run=other).delete()
    response = auth_client.get(
        "/model-hub/results/match/",
        {
            "runs": f"{run.id},{other.id}",
            "match_by": "row_id",
        },
    )
    assert response.json()["result"]["matched"] == 0
    assert response.json()["result"]["only_a"] == 2
    assert response.json()["result"]["rows"] == []
    metric = response.json()["result"]["metrics"][0]
    assert (metric["n"], metric["delta"], metric["ci"]) == (0, None, None)


def test_review_actor_identity_and_shared_notes(
    auth_client,
    comparison,
    organization,
    workspace,
    user,
):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level

    _, dataset, run, other, examples = comparison
    url = task_url(dataset, True)
    response = auth_client.post(
        url,
        body(
            run,
            other,
            examples[0],
            viewed=True,
            flagged=True,
            note={"text": "Shared evidence"},
            verdict={
                "left_run_id": str(run.id),
                "right_run_id": str(other.id),
                "choice": "left",
            },
        ),
        format="json",
    )
    assert response.status_code == 200
    note_id = response.json()["result"]["notes"][0]["id"]
    peer = type(user).objects.create_user(
        email="comparison-peer@example.test",
        name=user.name,
        organization=organization,
        organization_role=user.organization_role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=peer,
        organization=organization,
        defaults={
            "role": user.organization_role,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=peer,
        workspace=workspace,
        defaults={
            "role": "workspace_admin",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": membership,
        },
    )
    auth_client.force_authenticate(user=peer)
    result = auth_client.get(url, query(run, other, examples[0])).json()["result"]
    assert result["viewed"] is False
    assert result["flagged"] is False
    assert result["rows"][str(examples[0].example_id)]["verdicts"] == 0
    assert result["notes"][0]["text"] == "Shared evidence"
    assert result["notes"][0]["mine"] is False
    assert result["notes"][0]["can_delete"] is False
    assert result["verdicts"][0]["mine"] is False
    assert result["verdicts"][0]["can_delete"] is False
    assert "actor_id" not in result["notes"][0]
    assert "actor_id" not in result["verdicts"][0]
    response = auth_client.post(
        url,
        body(
            run,
            other,
            examples[0],
            viewed=True,
            undo=f"note:{note_id}",
        ),
        format="json",
    )
    assert response.status_code == 403
    result = auth_client.get(url, query(run, other, examples[0])).json()["result"]
    assert result["viewed"] is False
    assert len(result["notes"]) == 1
    response = auth_client.post(
        url,
        body(
            run,
            other,
            examples[0],
            undo="verdict",
        ),
        format="json",
    )
    assert len(response.json()["result"]["verdicts"]) == 1
    old_name = user.name
    user.name = "Renamed reviewer"
    user.save(update_fields=["name"])
    auth_client.force_authenticate(user=user)
    result = auth_client.get(url, query(run, other, examples[0])).json()["result"]
    assert result["notes"][0]["author"] == old_name
    assert result["notes"][0]["mine"] is True
    assert result["notes"][0]["can_delete"] is True
    assert result["verdicts"][0]["mine"] is True
    with patch.object(type(user), "can_write_to_workspace", return_value=False):
        result = auth_client.get(url, query(run, other, examples[0])).json()["result"]
    assert result["notes"][0]["mine"] is True
    assert result["notes"][0]["can_delete"] is False


def test_task_run_scope_and_review_missing_fields(auth_client, comparison):
    create, dataset, run, _, examples = comparison
    _, foreign, _ = create(["elsewhere"])
    for review in (False, True):
        response = auth_client.get(
            task_url(dataset, review),
            query(
                run,
                foreign,
                examples[0],
            ),
        )
        assert response.status_code == 404
    response = auth_client.post(task_url(dataset, True), {}, format="json")
    assert response.status_code == 400
    assert "row_id and run_ids are required" in str(response.json())


def test_selected_trial_is_read_without_changing_run(auth_client, comparison):
    _, dataset, run, other, examples = comparison
    plan = run.metadata["_futureagi_run_write"]["plan"]["identities"]
    plan.append({"example_id": str(examples[0].example_id), "trial_number": 2})
    plan.sort(key=lambda item: (item["example_id"], item["trial_number"]))
    run.metadata["_futureagi_run_write"]["plan"]["plan_hash"] = _digest(plan)
    run.save(update_fields=["metadata"])
    ExperimentRunItem.no_workspace_objects.create(
        run=run,
        example_id=examples[0].example_id,
        trial_number=2,
        status="completed",
        output="second answer",
        score_refs=[],
    )
    response = auth_client.get(
        task_url(dataset),
        {
            **query(run, other, examples[0]),
            "trials": f"{run.id}:2",
        },
    )
    assert response.status_code == 200
    lane = response.json()["result"]["lanes"][0]
    assert lane["selected_trial"] == 2
    assert [trial["final_answer"] for trial in lane["trials"]] == [
        "answer-1",
        "second answer",
    ]


@pytest.fixture
def trace_store(monkeypatch, organization, workspace, auth_client, comparison):
    _, dataset, run, other, examples = comparison
    response = auth_client.get(task_url(dataset), query(run, other, examples[0]))
    assert response.status_code == 200
    from types import SimpleNamespace

    from model_hub.services import task_trace_steps as service
    from tracer.models.project import Project
    from tracer.services.clickhouse.v2.trace_detail_reads import TraceDetailNotFound

    project = Project.no_workspace_objects.create(
        name="Compare traces",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    store, calls = {}, []

    def read(**kwargs):
        calls.append(kwargs)
        assert kwargs["include_annotations"] is False
        assert 0 < kwargs["deadline_ms"] <= 6000
        spans = store.get(kwargs["trace_id"])
        if not spans or str(project.id) not in kwargs["project_ids"]:
            raise TraceDetailNotFound
        return SimpleNamespace(project_id=str(project.id), spans=spans)

    monkeypatch.setattr(service, "read_trace_detail", read)
    return project, store, calls


def recorded_trace(comparison, trace_store):
    from datetime import UTC, datetime

    _, _, run, _, examples = comparison
    project, store, _ = trace_store
    trace_id = str(uuid.uuid4())
    item = ExperimentRunItem.no_workspace_objects.get(
        run=run,
        example_id=examples[0].example_id,
    )
    item.trace_id, item.root_span_id = trace_id.replace("-", ""), "root"
    item.save(update_fields=["trace_id", "root_span_id"])
    stamp = datetime(2020, 1, 1, tzinfo=UTC)
    attrs = {
        "fi.experiment.run_id": str(run.id),
        "fi.experiment.example_id": str(examples[0].example_id),
    }
    root = {
        "id": "root",
        "parent_span_id": "",
        "trace_id": trace_id,
        "project_id": str(project.id),
        "name": "trial",
        "start_time": stamp,
        "attrs_string": attrs,
        "attrs_number": {"fi.experiment.trial": 1.0},
    }
    store[trace_id] = [
        root,
        {
            **root,
            "id": "tool",
            "parent_span_id": "root",
            "name": "lookup",
            "observation_type": "tool",
            "input": '{"q":"Hello"}',
            "output": '{"ok":false}',
            "status": "ERROR",
            "status_message": "Absent",
            "latency_ms": 3,
        },
        {
            **root,
            "id": "reply",
            "parent_span_id": "root",
            "name": "answer",
            "observation_type": "llm",
            "output": '"answer-1"',
            "latency_ms": 7,
            "start_time": stamp.replace(second=1),
        },
    ]
    return trace_id


def test_task_steps_story_and_answer_share_numbering(
    auth_client,
    comparison,
    trace_store,
):
    trace_id = recorded_trace(comparison, trace_store)
    project, _, calls = trace_store
    _, dataset, run, other, examples = comparison
    response = auth_client.get(task_url(dataset), query(run, other, examples[0]))
    assert response.status_code == 200
    trial = response.json()["result"]["lanes"][0]["trials"][0]
    assert trial["trace_id"] == trace_id
    assert trial["project_id"] == str(project.id)
    assert trial["no_trace_reason"] is None
    assert (trial["tool_calls"], trial["tool_errors"]) == (1, 1)
    assert trial["final_answer_step_n"] == 2
    assert trial["steps"][0] == {
        "n": 1,
        "id": "tool",
        "type": "tool",
        "name": "lookup",
        "ms": 3,
        "input": {"q": "Hello"},
        "output": {"ok": False},
        "status": "error",
        "error": "Absent",
        "model": None,
        "provider": None,
        "tokens": None,
        "cost": None,
        "mode": None,
        "trace_id": trace_id,
    }
    assert trial["story"] == [
        {
            "beat_id": f"{trace_id}:tool",
            "step_n": 1,
            "text": "lookup",
            "trace_id": trace_id,
            "span_id": "tool",
            "tone": "bad",
        },
        {
            "beat_id": f"{trace_id}:reply",
            "step_n": 2,
            "text": "answer",
            "trace_id": trace_id,
            "span_id": "reply",
            "tone": "neutral",
        },
    ]
    assert calls[0]["project_ids"] == [str(project.id)]


@pytest.mark.parametrize("mismatch", ["run", "example", "trial", "root", "missing"])
def test_unjoined_trace_never_exposes_steps(
    auth_client,
    comparison,
    trace_store,
    mismatch,
):
    trace_id = recorded_trace(comparison, trace_store)
    _, store, _ = trace_store
    root = store[trace_id][0]
    if mismatch in ("run", "example"):
        root["attrs_string"][f"fi.experiment.{mismatch}_id"] = str(uuid.uuid4())
    elif mismatch == "trial":
        root["attrs_number"]["fi.experiment.trial"] = 2
    elif mismatch == "root":
        root["id"] = "not-the-recorded-root"
    else:
        store.clear()
    _, dataset, run, other, examples = comparison
    response = auth_client.get(task_url(dataset), query(run, other, examples[0]))
    assert response.status_code == 200
    trial = response.json()["result"]["lanes"][0]["trials"][0]
    assert trial["trace_id"] is None
    assert trial["steps"] == []
    assert trial["story"] == []
    assert trial["no_trace_reason"] == "No authorized run trace"
    assert trial["final_answer"] == "answer-1"


def test_trace_store_failure_is_retryable_not_empty_success(
    auth_client,
    comparison,
    trace_store,
):
    from tracer.services.clickhouse.v2.trace_detail_reads import (
        TraceDetailReadUnavailable,
    )

    recorded_trace(comparison, trace_store)
    _, dataset, run, other, examples = comparison
    with patch(
        "model_hub.services.task_trace_steps.read_trace_detail",
        side_effect=TraceDetailReadUnavailable("deadline_exceeded"),
    ):
        response = auth_client.get(task_url(dataset), query(run, other, examples[0]))
    assert response.status_code == 503
    assert "Traces are temporarily unavailable" in str(response.json())


def second_traced_trial(comparison, trace_store, *, padding=""):
    """Trial 2 of the first row on ``run``, with its own joined trace."""
    from datetime import UTC, datetime

    _, _, run, _, examples = comparison
    project, store, _ = trace_store
    plan = run.metadata["_futureagi_run_write"]["plan"]["identities"]
    plan.append({"example_id": str(examples[0].example_id), "trial_number": 2})
    plan.sort(key=lambda item: (item["example_id"], item["trial_number"]))
    run.metadata["_futureagi_run_write"]["plan"]["plan_hash"] = _digest(plan)
    run.save(update_fields=["metadata"])
    trace_id = str(uuid.uuid4())
    ExperimentRunItem.no_workspace_objects.create(
        run=run,
        example_id=examples[0].example_id,
        trial_number=2,
        status="completed",
        output="second answer",
        score_refs=[],
        trace_id=trace_id.replace("-", ""),
        root_span_id="root2",
    )
    root = {
        "id": "root2",
        "parent_span_id": "",
        "trace_id": trace_id,
        "project_id": str(project.id),
        "name": "trial",
        "start_time": datetime(2020, 1, 1, tzinfo=UTC),
        "attrs_string": {
            "fi.experiment.run_id": str(run.id),
            "fi.experiment.example_id": str(examples[0].example_id),
        },
        "attrs_number": {"fi.experiment.trial": 2.0},
    }
    store[trace_id] = [
        root,
        {
            **root,
            "id": "reply2",
            "parent_span_id": "root2",
            "name": "answer",
            "observation_type": "llm",
            "output": '"second answer' + padding + '"',
        },
    ]
    return trace_id


@pytest.mark.parametrize("picked", [1, 2])
def test_spent_read_budget_costs_other_trials_their_steps_not_the_page(
    auth_client,
    comparison,
    trace_store,
    monkeypatch,
    picked,
):
    from model_hub.services import task_trace_steps as service

    first = recorded_trace(comparison, trace_store)
    second = second_traced_trial(comparison, trace_store)
    monkeypatch.setattr(service, "MAX_TRACE_READS", 1)
    _, dataset, run, other, examples = comparison
    response = auth_client.get(
        task_url(dataset),
        {**query(run, other, examples[0]), "trials": f"{run.id}:{picked}"},
    )
    assert response.status_code == 200
    lane = response.json()["result"]["lanes"][0]
    assert lane["selected_trial"] == picked
    trials = {trial["trial"]: trial for trial in lane["trials"]}
    shown, skipped = trials[picked], trials[3 - picked]
    assert shown["trace_id"] == (first if picked == 1 else second)
    assert shown["steps"]
    assert shown["no_trace_reason"] is None
    assert skipped["steps"] == []
    assert skipped["story"] == []
    assert skipped["no_trace_reason"] == service.TOO_MANY_TRACES
    assert skipped["trace_id"] == (second if picked == 1 else first)


def test_oversized_trace_costs_only_its_trial_its_steps(
    auth_client,
    comparison,
    trace_store,
    monkeypatch,
):
    import json

    from model_hub.services import task_trace_steps as service

    recorded_trace(comparison, trace_store)
    second = second_traced_trial(comparison, trace_store, padding="x" * 4096)
    _, store, _ = trace_store
    first = next(tid for tid in store if tid != second)
    small = len(json.dumps(store[first], default=str).encode())
    large = len(json.dumps(store[second], default=str).encode())
    assert large > small
    monkeypatch.setattr(service, "MAX_TRACE_BYTES", large - 1)
    _, dataset, run, other, examples = comparison
    # The large selected trial is read first and refused, uncounted, so the
    # smaller trial after it still shows its steps.
    response = auth_client.get(
        task_url(dataset),
        {**query(run, other, examples[0]), "trials": f"{run.id}:2"},
    )
    assert response.status_code == 200
    trials = {t["trial"]: t for t in response.json()["result"]["lanes"][0]["trials"]}
    assert trials[2]["steps"] == []
    assert trials[2]["no_trace_reason"] == service.TRACE_TOO_LARGE
    assert trials[1]["steps"]
    assert trials[1]["no_trace_reason"] is None


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("span_limit_exceeded", "TRACE_TOO_LARGE"),
        ("deadline_exceeded", "TOO_MANY_TRACES"),
    ],
)
def test_trace_over_a_request_limit_costs_only_its_trial_its_steps(
    auth_client,
    comparison,
    trace_store,
    monkeypatch,
    code,
    reason,
):
    from model_hub.services import task_trace_steps as service
    from tracer.services.clickhouse.v2.trace_detail_reads import (
        TraceDetailReadUnavailable,
    )

    trace_id = recorded_trace(comparison, trace_store)
    # A read that ran out of time counts against the page's budget only once
    # that shared budget is spent; before that it stays a retryable 503.
    monkeypatch.setattr(service.TaskTraces, "spent", lambda self: True)
    _, dataset, run, other, examples = comparison
    with patch(
        "model_hub.services.task_trace_steps.read_trace_detail",
        side_effect=TraceDetailReadUnavailable(code),
    ):
        response = auth_client.get(task_url(dataset), query(run, other, examples[0]))
    assert response.status_code == 200
    trial = response.json()["result"]["lanes"][0]["trials"][0]
    assert trial["trace_id"] == trace_id
    assert trial["steps"] == []
    assert trial["no_trace_reason"] == getattr(service, reason)


@pytest.mark.parametrize("hidden_by", ["organization", "workspace", "deleted"])
def test_trace_expansion_uses_only_readable_projects(
    auth_client,
    comparison,
    trace_store,
    hidden_by,
    organization,
    user,
):
    recorded_trace(comparison, trace_store)
    project, _, calls = trace_store
    if hidden_by == "organization":
        project.organization = Organization.objects.create(name="Unrelated")
    elif hidden_by == "workspace":
        project.workspace = Workspace.no_workspace_objects.create(
            name="Unrelated",
            organization=organization,
            created_by=user,
        )
    else:
        project.deleted = True
    project.save()
    _, dataset, run, other, examples = comparison
    response = auth_client.get(task_url(dataset), query(run, other, examples[0]))
    assert response.status_code == 200
    assert response.json()["result"]["lanes"][0]["trials"][0]["steps"] == []
    assert all(str(project.id) not in call["project_ids"] for call in calls)


@pytest.fixture
def session_source(comparison, trace_store, monkeypatch, organization, workspace):
    from types import SimpleNamespace

    from model_hub.models.develop_dataset import Row
    from model_hub.models.row_sources import RowSource
    from model_hub.services import task_sessions

    trace_id = recorded_trace(comparison, trace_store)
    project, store, _ = trace_store
    _, dataset, _, _, examples = comparison
    sid = str(uuid.uuid4())
    row = Row.no_workspace_objects.create(
        id=examples[0].example_id,
        dataset=dataset,
        order=0,
    )
    source = RowSource.objects.create(
        row=row,
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        kind="session",
        project_id=project.id,
        session_id=sid,
        trace_id=trace_id,
        span_id="root",
    )
    for span in store[trace_id]:
        span["trace_session_id"] = sid
    fields = {"project_id": str(project.id), "external_session_id": "chat-example"}

    def resolve(ids, *, project_id, deadline):
        assert ids == [sid]
        assert project_id == str(project.id)
        return {sid: fields}

    monkeypatch.setattr(task_sessions, "resolve_session_fields", resolve)

    class Analytics:
        def execute_ch_query(self, sql, params, **kwargs):
            assert 0 < kwargs["timeout_ms"] <= 6000
            if "ids" in params:
                assert params["ids"] == (sid,)
                return SimpleNamespace(data=[])
            if "canonical_id" in params:
                assert params["canonical_id"] == sid
                return SimpleNamespace(data=[])
            assert params["project_id"] == str(project.id)
            assert params["session_group_ids"] == (sid,)
            assert params["limit"] == 33
            return SimpleNamespace(
                data=[
                    {
                        "trace_id": trace_id,
                        "output": '"answer-1"',
                        "total_cost": None,
                        "root_latency_ms": 10,
                        "total_tokens": 20,
                    }
                ]
            )

    monkeypatch.setattr(task_sessions, "V2AnalyticsQueryService", Analytics)
    return source, "session:chat-example"


def test_session_lane_and_review_use_recorded_row_source(
    auth_client,
    comparison,
    session_source,
):
    source, sid = session_source
    _, dataset, run, other, examples = comparison
    params = {"row": str(examples[0].example_id), "runs": f"{run.id},{sid}"}
    response = auth_client.get(task_url(dataset), params)
    assert response.status_code == 200
    lane = response.json()["result"]["lanes"][1]
    assert (lane["run_id"], lane["kind"], lane["label"]) == (
        sid,
        "production",
        "Production",
    )
    assert lane["session"]["id"] == source.session_id
    assert response.json()["result"]["row"]["source"] == {
        "kind": "session",
        "ref": source.session_id,
        "trace_id": source.trace_id,
    }
    trial = lane["trials"][0]
    assert trial["outcome"] == "production"
    assert trial["trace_ids"] == [source.trace_id]
    assert [s["n"] for s in trial["steps"]] == [1, 2]
    assert trial["final_answer"] == "answer-1"
    payload = body(
        run,
        other,
        examples[0],
        viewed=True,
        note={"text": "Production evidence", "run_id": sid, "step_n": 1},
    )
    payload["run_ids"] = [str(run.id), sid]
    response = auth_client.post(task_url(dataset, True), payload, format="json")
    assert response.status_code == 200
    saved = response.json()["result"]
    assert saved["notes"][0]["run_id"] == sid
    assert auth_client.get(task_url(dataset, True), params).json()["result"] == saved
    response = auth_client.get(task_url(dataset), {**params, "trials": f"{sid}:2"})
    assert response.status_code == 400
    source.project_id = uuid.uuid4()
    source.save(update_fields=["project_id"])
    for review in (False, True):
        assert auth_client.get(task_url(dataset, review), params).status_code == 404
    response = auth_client.post(task_url(dataset, True), payload, format="json")
    assert response.status_code == 404


def test_session_lane_never_shows_a_partial_session(
    auth_client,
    comparison,
    session_source,
    monkeypatch,
):
    from model_hub.services import task_trace_steps as service

    _, sid = session_source
    monkeypatch.setattr(service, "MAX_TRACE_READS", 0)
    _, dataset, run, _, examples = comparison
    params = {"row": str(examples[0].example_id), "runs": f"{run.id},{sid}"}
    response = auth_client.get(task_url(dataset), params)
    assert response.status_code == 503
    assert "exceeds the read limit" in str(response.json())


def test_matching_expected_columns_does_not_change_input_hash(auth_client, comparison):
    create, _, run, _, _ = comparison
    _, other, examples = create(["hello", "world"])
    for i, example in enumerate(examples):
        example.expected = {"label": f"label-{i}"}
        example.save(update_fields=["expected"])
    originals = DatasetVersionItem.no_workspace_objects.filter(
        dataset_version=run.dataset_version,
    ).order_by("example_id")
    for i, example in enumerate(originals):
        example.expected = {"label": f" LABEL-{i} "}
        example.save(update_fields=["expected"])
    url = "/model-hub/results/match/"
    params = {"runs": f"{run.id},{other.id}"}
    options = auth_client.get(url, params).json()["result"]["options"]
    assert options["columns"] == ["label", "prompt"]
    result = auth_client.get(url, {**params, "match_by": "label"}).json()["result"]
    assert [row["key"] for row in result["rows"]] == ["label-0", "label-1"]
    result = auth_client.get(url, {**params, "match_by": "input_hash"}).json()["result"]
    assert result["matched"] == 2


def test_task_checks_and_match_use_pinned_evaluator_evidence(
    auth_client,
    organization,
    workspace,
    user,
):
    from model_hub.tests.test_results_launch_reads import (
        pinned_run,
        score_record,
        seed,
    )

    dataset, version, examples = seed(organization, workspace, user, 2)
    run, binding = pinned_run(version, examples, user)
    other, _ = pinned_run(version, examples, user)
    for example in examples:
        score_record(run, example, binding, 0)
        score_record(other, example, binding, 1)
    response = auth_client.get(task_url(dataset), query(run, other, examples[0]))
    assert response.status_code == 200
    result = response.json()["result"]
    key = str(binding.metric.id)
    assert result["row"]["checks"] == [
        {
            "key": key,
            "name": "fixture-pass_fail-True",
            "description": "fixture-pass_fail-True",
            "kind": "check",
        }
    ]
    trials = [lane["trials"][0] for lane in result["lanes"]]
    assert [trial["outcome"] for trial in trials] == ["fail", "pass"]
    assert trials[0]["checks"] == [
        {
            "key": key,
            "name": "fixture-pass_fail-True",
            "passed": False,
            "score": 0,
            "reason": None,
        }
    ]
    response = auth_client.get(
        "/model-hub/results/match/",
        {
            "runs": f"{run.id},{other.id}",
            "match_by": "row_id",
        },
    )
    assert response.status_code == 200
    metric = next(m for m in response.json()["result"]["metrics"] if m["key"] == key)
    assert {
        k: metric[k]
        for k in (
            "a",
            "b",
            "delta",
            "n",
            "ci",
            "improved",
            "regressed",
            "significant",
        )
    } == {
        "a": 0.0,
        "b": 1.0,
        "delta": 1.0,
        "n": 2,
        "ci": 0.0,
        "improved": 2,
        "regressed": 0,
        "significant": True,
    }


@pytest.mark.django_db(transaction=True)
def test_concurrent_first_reviews_preserve_both_notes(
    auth_client,
    comparison,
    user,
    workspace,
    organization,
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections
    from rest_framework.test import APIRequestFactory, force_authenticate

    _, dataset, run, other, examples = comparison
    url = task_url(dataset, True)
    assert auth_client.get(url, query(run, other, examples[0])).status_code == 200
    from model_hub.views.task_comparison import TaskReviewView

    gate = Barrier(2)

    def write(note):
        close_old_connections()
        try:
            request = APIRequestFactory().post(
                url,
                body(
                    run,
                    other,
                    examples[0],
                    note={"text": note},
                ),
                format="json",
            )
            request.workspace, request.organization = workspace, organization
            force_authenticate(request, user=user)
            gate.wait(timeout=10)
            return TaskReviewView.as_view()(request, dataset_id=dataset.id).status_code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = [pool.submit(write, text) for text in ("First", "Second")]
        assert [a.result(timeout=30), b.result(timeout=30)] == [200, 200]
    result = auth_client.get(url, query(run, other, examples[0])).json()["result"]
    assert sorted(note["text"] for note in result["notes"]) == ["First", "Second"]
    assert result["rows"][str(examples[0].example_id)]["notes"] == 2


def test_production_steps_keep_single_call_traces(comparison, trace_store):
    from model_hub.services.task_trace_steps import steps_of

    trace_id = recorded_trace(comparison, trace_store)
    _, store, _ = trace_store
    spans = store[trace_id]
    standalone = {
        **spans[-1],
        "trace_id": "another-trace",
        "id": "standalone",
        "parent_span_id": "",
        "name": "single reply",
        "start_time": spans[-1]["start_time"].replace(second=2),
    }
    assert [(step["id"], step["n"]) for step in steps_of(spans + [standalone])] == [
        ("tool", 1),
        ("reply", 2),
        ("standalone", 3),
    ]
