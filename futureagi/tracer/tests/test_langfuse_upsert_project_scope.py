"""Langfuse-compatible ingest writes are scoped to the sending project.

Span and score ids in a Langfuse payload are chosen by the client.  An id that
is already stored under another project is refused: the stored row keeps its
trace, project, organization and content, and the rest of the request is still
written.  Resending the same ids to the same project stays an idempotent upsert.
"""

import uuid
from datetime import timedelta

import pytest
from django.db import IntegrityError
from django.utils import timezone

from integrations.transformers.langfuse_transformer import LangfuseTransformer
from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.utils.langfuse_upsert import upsert_langfuse_trace

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def disable_external_mirrors(monkeypatch):
    monkeypatch.setenv("CH25_TRACE_DUAL_WRITE", "false")


@pytest.fixture
def foreign_project(db, observe_project):
    """An observe project in a different organization and workspace."""
    from accounts.models.organization import Organization
    from accounts.models.user import User
    from accounts.models.workspace import Workspace

    org = Organization.objects.create(name="Other organization")
    owner = User.objects.create_user(
        email=f"other-{uuid.uuid4().hex}@example.invalid", organization=org
    )
    workspace = Workspace.objects.create(
        name="Other workspace", organization=org, created_by=owner
    )
    return Project.no_workspace_objects.create(
        name="Other Observe Project",
        organization=org,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.fixture
def sibling_project(db, observe_project):
    """Another observe project in the same organization and workspace."""
    return Project.no_workspace_objects.create(
        name="Sibling Observe Project",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _upsert(project, payload):
    return upsert_langfuse_trace(
        assembled_trace=payload,
        transformer=LangfuseTransformer(),
        project_id=str(project.id),
        org=project.organization,
        workspace=project.workspace,
        org_id=project.organization_id,
    )


def _obs(obs_id, *, name, text, parent=None):
    return {
        "id": obs_id,
        "type": "SPAN",
        "name": name,
        "startTime": "2026-05-01T00:00:00.000Z",
        "endTime": "2026-05-01T00:00:01.000Z",
        "input": f"{text} input",
        "output": f"{text} output",
        "parentObservationId": parent,
    }


def _span_row(span_id):
    return ObservationSpan.all_objects.filter(pk=span_id).values().get()


def _assert_owned_by(row, project, trace_external_id):
    trace = Trace.no_workspace_objects.get(id=row["trace_id"])
    assert row["project_id"] == project.id
    assert trace.project_id == project.id
    assert trace.external_id == trace_external_id
    assert str(row["org_id"]) == str(project.organization_id)


def _project_span_ids(project, trace_external_id):
    return set(
        ObservationSpan.no_workspace_objects.filter(
            project=project, trace__external_id=trace_external_id
        ).values_list("id", flat=True)
    )


def test_observation_id_of_other_project_is_not_rewritten(
    observe_project, foreign_project
):
    _upsert(
        foreign_project,
        {
            "id": "foreign-trace",
            "name": "foreign",
            "observations": [_obs("shared-obs", name="foreign-name", text="foreign")],
        },
    )
    before = _span_row("shared-obs")
    _assert_owned_by(before, foreign_project, "foreign-trace")

    result = _upsert(
        observe_project,
        {
            "id": "own-trace",
            "name": "own",
            "observations": [
                _obs("shared-obs", name="own-name", text="own"),
                _obs("own-obs", name="own-other", text="own"),
            ],
        },
    )

    assert result == (True, 1, 0)
    after = _span_row("shared-obs")
    assert after == before
    _assert_owned_by(after, foreign_project, "foreign-trace")
    assert after["name"] == "foreign-name"
    assert after["input"] == "foreign input"
    assert after["output"] == "foreign output"
    assert _project_span_ids(observe_project, "own-trace") == {
        "own-obs",
        "root-own-trace",
    }


def test_child_of_refused_observation_is_attached_to_own_root(
    observe_project, foreign_project
):
    _upsert(
        foreign_project,
        {
            "id": "foreign-trace",
            "observations": [_obs("parent-obs", name="foreign", text="foreign")],
        },
    )
    before = _span_row("parent-obs")

    _upsert(
        observe_project,
        {
            "id": "own-trace",
            "observations": [
                _obs("parent-obs", name="own-parent", text="own"),
                _obs("child-obs", name="own-child", text="own", parent="parent-obs"),
            ],
        },
    )

    assert _span_row("parent-obs") == before
    child = _span_row("child-obs")
    _assert_owned_by(child, observe_project, "own-trace")
    assert child["parent_span_id"] == "root-own-trace"


def test_root_span_id_of_other_project_is_not_rewritten(
    observe_project, foreign_project
):
    _upsert(
        foreign_project,
        {
            "id": "same-trace",
            "name": "foreign",
            "input": "foreign trace input",
            "observations": [_obs("foreign-obs", name="foreign", text="foreign")],
        },
    )
    before = _span_row("root-same-trace")
    _assert_owned_by(before, foreign_project, "same-trace")

    result = _upsert(
        observe_project,
        {
            "id": "same-trace",
            "name": "own",
            "input": "own trace input",
            "observations": [_obs("own-obs", name="own", text="own")],
        },
    )

    assert result == (True, 1, 0)
    after = _span_row("root-same-trace")
    assert after == before
    _assert_owned_by(after, foreign_project, "same-trace")
    assert after["name"] == "foreign"
    assert after["input"] == "foreign trace input"
    own = _span_row("own-obs")
    _assert_owned_by(own, observe_project, "same-trace")
    assert own["parent_span_id"] is None
    assert _project_span_ids(observe_project, "same-trace") == {"own-obs"}


def test_score_cannot_attach_to_span_of_other_project(observe_project, foreign_project):
    # Both projects use the same Langfuse trace id, so only the project
    # filter keeps the foreign span from resolving.
    _upsert(
        foreign_project,
        {
            "id": "same-trace",
            "observations": [_obs("foreign-span", name="foreign", text="foreign")],
        },
    )
    before = _span_row("foreign-span")

    result = _upsert(
        observe_project,
        {
            "id": "same-trace",
            "observations": [_obs("own-span", name="own", text="own")],
            "scores": [
                {
                    "id": "own-score",
                    "observationId": "foreign-span",
                    "name": "quality",
                    "value": 0.5,
                }
            ],
        },
    )

    assert result == (True, 1, 0)
    assert _span_row("foreign-span") == before
    _assert_owned_by(before, foreign_project, "same-trace")
    assert not EvalLogger.all_objects.filter(
        observation_span_id="foreign-span"
    ).exists()
    assert not EvalLogger.all_objects.filter(eval_id="own-score").exists()


def test_score_cannot_attach_to_span_of_other_trace(observe_project):
    _upsert(
        observe_project,
        {
            "id": "trace-one",
            "observations": [_obs("span-one", name="one", text="one")],
        },
    )

    result = _upsert(
        observe_project,
        {
            "id": "trace-two",
            "scores": [
                {
                    "id": "cross-trace-score",
                    "observationId": "span-one",
                    "name": "quality",
                    "value": 0.5,
                }
            ],
        },
    )

    assert result == (True, 0, 0)
    assert not EvalLogger.all_objects.filter(eval_id="cross-trace-score").exists()


def test_fully_refused_trace_leaves_no_empty_trace(observe_project, foreign_project):
    _upsert(
        foreign_project,
        {
            "id": "same-trace",
            "name": "foreign",
            "observations": [_obs("shared-obs", name="foreign", text="foreign")],
        },
    )
    before_root = _span_row("root-same-trace")
    before_obs = _span_row("shared-obs")

    result = _upsert(
        observe_project,
        {
            "id": "same-trace",
            "name": "own",
            "observations": [_obs("shared-obs", name="own", text="own")],
        },
    )

    assert result == (None, 0, 0)
    assert not Trace.all_objects.filter(
        project=observe_project, external_id="same-trace"
    ).exists()
    assert _span_row("root-same-trace") == before_root
    assert _span_row("shared-obs") == before_obs


def test_soft_deleted_span_id_of_other_project_is_not_rewritten(
    observe_project, foreign_project
):
    # A soft-deleted row still holds the primary key, so its id stays taken.
    _upsert(
        foreign_project,
        {
            "id": "foreign-trace",
            "observations": [_obs("deleted-obs", name="foreign", text="foreign")],
        },
    )
    ObservationSpan.all_objects.filter(pk="deleted-obs").update(
        deleted=True, deleted_at=timezone.now()
    )
    before = _span_row("deleted-obs")
    assert before["deleted"] is True
    _assert_owned_by(before, foreign_project, "foreign-trace")

    result = _upsert(
        observe_project,
        {
            "id": "own-trace",
            "observations": [
                _obs("deleted-obs", name="own", text="own"),
                _obs("own-obs", name="own", text="own"),
            ],
        },
    )

    assert result == (True, 1, 0)
    after = _span_row("deleted-obs")
    assert after == before
    assert after["deleted"] is True
    assert not ObservationSpan.all_objects.filter(
        pk="deleted-obs", project=observe_project
    ).exists()
    assert _project_span_ids(observe_project, "own-trace") == {
        "own-obs",
        "root-own-trace",
    }


def test_span_id_taken_after_check_rolls_back_trace(
    observe_project, foreign_project, monkeypatch
):
    # Another project stores the id between the ownership check and the
    # write: the project-scoped upsert tries an insert, the primary key
    # rejects it and the whole trace rolls back.
    _upsert(
        foreign_project,
        {
            "id": "foreign-trace",
            "observations": [_obs("raced-obs", name="foreign", text="foreign")],
        },
    )
    before = _span_row("raced-obs")
    monkeypatch.setattr(
        "tracer.utils.langfuse_upsert._span_ids_in_other_projects",
        lambda span_ids, project_id: set(),
    )

    with pytest.raises(IntegrityError):
        _upsert(
            observe_project,
            {
                "id": "raced-trace",
                "observations": [
                    _obs("own-obs", name="own", text="own"),
                    _obs("raced-obs", name="own", text="own"),
                ],
            },
        )

    assert _span_row("raced-obs") == before
    _assert_owned_by(before, foreign_project, "foreign-trace")
    assert not Trace.all_objects.filter(
        project=observe_project, external_id="raced-trace"
    ).exists()
    assert not ObservationSpan.all_objects.filter(
        pk__in=["own-obs", "root-raced-trace"]
    ).exists()


def test_other_traces_of_request_are_stored_when_a_trace_rolls_back(
    observe_project, foreign_project, user, workspace, monkeypatch
):
    from tracer.views.langfuse_ingestion import _process_traces

    _upsert(
        foreign_project,
        {
            "id": "foreign-trace",
            "observations": [_obs("raced-obs", name="foreign", text="foreign")],
        },
    )
    before = _span_row("raced-obs")
    monkeypatch.setattr(
        "tracer.utils.langfuse_upsert._span_ids_in_other_projects",
        lambda span_ids, project_id: set(),
    )

    def body(obs_id, trace_id):
        return {**_obs(obs_id, name=obs_id, text="own"), "traceId": trace_id}

    # The trace that fails comes first, so the next one is written after the
    # rollback.
    _process_traces(
        trace_bodies={
            "raced-trace": {"id": "raced-trace", "name": "raced"},
            "clean-trace": {"id": "clean-trace", "name": "clean"},
        },
        observation_bodies={
            "raced-trace": [
                body("raced-own-obs", "raced-trace"),
                body("raced-obs", "raced-trace"),
            ],
            "clean-trace": [body("clean-obs", "clean-trace")],
        },
        score_bodies={},
        org=observe_project.organization,
        workspace=workspace,
        workspace_id=str(workspace.id),
        user=user,
    )

    assert _span_row("raced-obs") == before
    assert not Trace.all_objects.filter(
        project=observe_project, external_id="raced-trace"
    ).exists()
    assert not ObservationSpan.all_objects.filter(
        pk__in=["raced-own-obs", "root-raced-trace"]
    ).exists()
    assert _project_span_ids(observe_project, "clean-trace") == {
        "clean-obs",
        "root-clean-trace",
    }


def test_score_id_of_other_project_eval_log_is_not_rewritten(
    observe_project, foreign_project
):
    _upsert(
        foreign_project,
        {
            "id": "foreign-trace",
            "observations": [_obs("foreign-span", name="foreign", text="foreign")],
            "scores": [
                {
                    "id": "shared-score",
                    "observationId": "foreign-span",
                    "name": "quality",
                    "value": 0.1,
                    "comment": "foreign comment",
                }
            ],
        },
    )
    foreign_logs = EvalLogger.all_objects.filter(
        eval_id="shared-score", trace__project_id=foreign_project.id
    )
    before = foreign_logs.values().get()
    assert before["observation_span_id"] == "foreign-span"

    result = _upsert(
        observe_project,
        {
            "id": "own-trace",
            "observations": [_obs("own-span", name="own", text="own")],
            "scores": [
                {
                    "id": "shared-score",
                    "observationId": "own-span",
                    "name": "quality",
                    "value": 0.9,
                    "comment": "own comment",
                }
            ],
        },
    )

    assert result == (True, 1, 1)
    assert foreign_logs.values().get() == before
    assert before["output_float"] == 0.1
    assert before["eval_explanation"] == "foreign comment"
    own = EvalLogger.no_workspace_objects.get(
        eval_id="shared-score", trace__project_id=observe_project.id
    )
    assert own.observation_span_id == "own-span"
    assert own.output_float == 0.9


def test_rows_of_other_project_in_same_organization_are_not_rewritten(
    observe_project, sibling_project
):
    _upsert(
        sibling_project,
        {
            "id": "sibling-trace",
            "observations": [_obs("shared-obs", name="sibling", text="sibling")],
            "scores": [
                {
                    "id": "shared-score",
                    "observationId": "shared-obs",
                    "name": "quality",
                    "value": 0.1,
                }
            ],
        },
    )
    before_span = _span_row("shared-obs")
    _assert_owned_by(before_span, sibling_project, "sibling-trace")
    sibling_logs = EvalLogger.all_objects.filter(
        eval_id="shared-score", trace__project_id=sibling_project.id
    )
    before_log = sibling_logs.values().get()

    result = _upsert(
        observe_project,
        {
            "id": "own-trace",
            "observations": [
                _obs("shared-obs", name="own", text="own"),
                _obs("own-span", name="own", text="own"),
            ],
            "scores": [
                {
                    "id": "shared-score",
                    "observationId": "own-span",
                    "name": "quality",
                    "value": 0.9,
                }
            ],
        },
    )

    assert result == (True, 1, 1)
    assert _span_row("shared-obs") == before_span
    assert sibling_logs.values().get() == before_log
    own = EvalLogger.no_workspace_objects.get(
        eval_id="shared-score", trace__project_id=observe_project.id
    )
    assert own.observation_span_id == "own-span"


@pytest.fixture
def scored_trace_with_earlier_duplicate(observe_project):
    _upsert(
        observe_project,
        {
            "id": "replayed",
            "observations": [_obs("rated", name="answer", text="first")],
            "scores": [
                {
                    "id": "rating",
                    "name": "quality",
                    "value": 0.2,
                    "observationId": "rated",
                }
            ],
        },
    )
    original = EvalLogger.no_workspace_objects.get(eval_id="rating")
    # Force the next batch to select a different physical row for this trace.
    earlier = Trace.no_workspace_objects.create(
        project=observe_project, external_id="replayed"
    )
    Trace.no_workspace_objects.filter(pk=earlier.pk).update(
        created_at=original.trace.created_at - timedelta(seconds=1)
    )
    return original


@pytest.mark.parametrize("resend_observation_id", [True, False])
def test_score_replay_keeps_original_trace_and_span_on_duplicate_traces(
    observe_project, scored_trace_with_earlier_duplicate, resend_observation_id
):
    original = scored_trace_with_earlier_duplicate
    replay = {"id": "rating", "name": "quality", "value": 0.9}
    if resend_observation_id:
        replay["observationId"] = "rated"
    result = _upsert(observe_project, {"id": "replayed", "scores": [replay]})

    assert result == (False, 0, 1)
    updated = EvalLogger.no_workspace_objects.get(eval_id="rating")
    assert updated.pk == original.pk
    assert updated.trace_id == original.trace_id
    assert updated.observation_span_id == "rated"
    assert updated.output_float == 0.9


def test_new_score_uses_its_spans_trace_among_duplicates(
    observe_project, scored_trace_with_earlier_duplicate
):
    score = {"id": "new", "name": "quality", "value": 1, "observationId": "rated"}
    _upsert(observe_project, {"id": "replayed", "scores": [score]})

    log = EvalLogger.no_workspace_objects.get(eval_id="new")
    assert log.trace_id == scored_trace_with_earlier_duplicate.trace_id
    assert log.observation_span_id == "rated"


def test_score_id_is_independent_across_trace_ids_in_one_project(observe_project):
    for external_id, value in (("first", 0.2), ("second", 0.8), ("first", 0.5)):
        _upsert(
            observe_project,
            {
                "id": external_id,
                "scores": [{"id": "rating", "name": "quality", "value": value}],
            },
        )

    logs = EvalLogger.no_workspace_objects.filter(eval_id="rating")
    assert sorted(logs.values_list("trace__external_id", "output_float")) == [
        ("first", 0.5),
        ("second", 0.8),
    ]


def test_same_project_resend_updates_in_place(observe_project):
    def payload(name, value):
        return {
            "id": "resent-trace",
            "name": name,
            "observations": [_obs("resent-obs", name=name, text=name)],
            "scores": [
                {
                    "id": "resent-score",
                    "observationId": "resent-obs",
                    "name": "quality",
                    "value": value,
                }
            ],
        }

    assert _upsert(observe_project, payload("first", 0.2)) == (True, 1, 1)
    assert _upsert(observe_project, payload("second", 0.8)) == (False, 1, 1)

    span = _span_row("resent-obs")
    _assert_owned_by(span, observe_project, "resent-trace")
    assert span["name"] == "second"
    assert span["input"] == "second input"
    assert span["parent_span_id"] == "root-resent-trace"
    root = _span_row("root-resent-trace")
    _assert_owned_by(root, observe_project, "resent-trace")
    assert root["name"] == "second"
    assert _project_span_ids(observe_project, "resent-trace") == {
        "resent-obs",
        "root-resent-trace",
    }
    scores = EvalLogger.no_workspace_objects.filter(eval_id="resent-score")
    assert scores.count() == 1
    assert scores.get().output_float == 0.8
    assert scores.get().observation_span_id == "resent-obs"


def test_other_traces_of_request_are_stored_when_an_id_is_refused(
    observe_project, foreign_project, user, workspace
):
    from tracer.views.langfuse_ingestion import _process_traces

    _upsert(
        foreign_project,
        {
            "id": "foreign-trace",
            "observations": [_obs("shared-obs", name="foreign", text="foreign")],
        },
    )
    before = _span_row("shared-obs")

    def body(obs_id, trace_id):
        return {**_obs(obs_id, name=obs_id, text="own"), "traceId": trace_id}

    _process_traces(
        trace_bodies={
            "mixed-trace": {"id": "mixed-trace", "name": "mixed"},
            "clean-trace": {"id": "clean-trace", "name": "clean"},
        },
        observation_bodies={
            "mixed-trace": [
                body("shared-obs", "mixed-trace"),
                body("mixed-obs", "mixed-trace"),
            ],
            "clean-trace": [body("clean-obs", "clean-trace")],
        },
        score_bodies={},
        org=observe_project.organization,
        workspace=workspace,
        workspace_id=str(workspace.id),
        user=user,
    )

    assert _span_row("shared-obs") == before
    assert _project_span_ids(observe_project, "mixed-trace") == {
        "mixed-obs",
        "root-mixed-trace",
    }
    assert _project_span_ids(observe_project, "clean-trace") == {
        "clean-obs",
        "root-clean-trace",
    }


def test_child_in_later_request_nests_under_stored_parent(observe_project):
    _upsert(
        observe_project,
        {
            "id": "nest-trace",
            "observations": [_obs("parent-step", name="agent-step", text="p")],
        },
    )
    _upsert(
        observe_project,
        {
            "id": "nest-trace",
            "observations": [
                _obs("child-call", name="llm-call", text="c", parent="parent-step")
            ],
        },
    )

    parent = _span_row("parent-step")
    child = _span_row("child-call")
    assert parent["parent_span_id"] == "root-nest-trace"
    assert child["parent_span_id"] == "parent-step"


def test_child_of_parent_in_other_trace_is_attached_to_root(observe_project):
    _upsert(
        observe_project,
        {
            "id": "trace-one",
            "observations": [_obs("parent-only-in-one", name="step-one", text="p")],
        },
    )
    _upsert(
        observe_project,
        {
            "id": "trace-two",
            "observations": [
                _obs(
                    "child-in-two",
                    name="step-two",
                    text="c",
                    parent="parent-only-in-one",
                )
            ],
        },
    )

    child = _span_row("child-in-two")
    assert child["parent_span_id"] == "root-trace-two"


def test_event_for_deleted_trace_is_skipped(observe_project):
    from tracer.views.trace import _soft_delete_trace_tree

    _upsert(
        observe_project,
        {
            "id": "del-trace",
            "name": "initial",
            "observations": [_obs("del-obs", name="initial", text="hello")],
        },
    )
    trace = Trace.no_workspace_objects.get(
        project=observe_project, external_id="del-trace"
    )
    _soft_delete_trace_tree([trace])

    before_obs = _span_row("del-obs")
    before_root = _span_row("root-del-trace")

    result = _upsert(
        observe_project,
        {
            "id": "del-trace",
            "name": "late-update",
            "observations": [_obs("del-obs", name="late", text="late")],
        },
    )

    assert result == (None, 0, 0)
    traces = list(
        Trace.all_objects.filter(project=observe_project, external_id="del-trace")
    )
    assert len(traces) == 1 and traces[0].deleted is True
    assert _span_row("del-obs") == before_obs
    assert _span_row("root-del-trace") == before_root
    assert (
        ObservationSpan.all_objects.values_list("deleted", flat=True).get(id="del-obs")
        is True
    )
    assert (
        ObservationSpan.all_objects.values_list("deleted", flat=True).get(
            id="root-del-trace"
        )
        is True
    )


def test_score_only_event_for_deleted_trace_is_skipped(observe_project):
    from tracer.views.trace import _soft_delete_trace_tree

    _upsert(
        observe_project,
        {
            "id": "del-score-trace",
            "observations": [_obs("del-score-obs", name="initial", text="hello")],
        },
    )
    trace = Trace.no_workspace_objects.get(
        project=observe_project, external_id="del-score-trace"
    )
    _soft_delete_trace_tree([trace])

    result = _upsert(
        observe_project,
        {
            "id": "del-score-trace",
            "scores": [
                {
                    "id": "late-score",
                    "name": "quality",
                    "value": 0.9,
                }
            ],
        },
    )

    assert result == (None, 0, 0)
    assert not EvalLogger.all_objects.filter(eval_id="late-score").exists()
