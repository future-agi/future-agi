"""Langfuse-compatible ingest writes are scoped to the sending project.

Span and score ids in a Langfuse payload are chosen by the client.  An id that
is already stored under another project is refused: the stored row keeps its
trace, project, organization and content, and the rest of the request is still
written.  Resending the same ids to the same project stays an idempotent upsert.
"""

import copy
import uuid
from datetime import timedelta

import pytest
from django.db import IntegrityError
from django.utils import timezone

from integrations.transformers.langfuse_transformer import (
    COST_KIND_KEY,
    OBS_COLUMN_SOURCES,
    SPAN_ATTRIBUTE_FAMILIES,
    LangfuseTransformer,
)
from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.utils.langfuse_upsert import _SPAN_MERGED_FIELDS, upsert_langfuse_trace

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


def _upsert(project, payload, **kwargs):
    return upsert_langfuse_trace(
        assembled_trace=payload,
        transformer=LangfuseTransformer(),
        project_id=str(project.id),
        org=project.organization,
        workspace=project.workspace,
        org_id=project.organization_id,
        **kwargs,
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


# ---------------------------------------------------------------------------
# A later partial payload keeps the stored fields it does not carry
# ---------------------------------------------------------------------------

_START = "2026-12-23T10:00:00Z"
_END = "2026-12-23T10:00:02Z"


def _create_payload():
    return {
        "id": "lf-t1",
        "name": "chat",
        "input": "hi",
        "tags": ["x"],
        "observations": [
            {
                "id": "lf-g1",
                "type": "GENERATION",
                "name": "llm-call",
                "model": "gpt-4o",
                "input": "hi",
                "modelParameters": {"temperature": 0},
                "startTime": _START,
            }
        ],
    }


def _update_payload(**obs):
    return {
        "id": "lf-t1",
        "observations": [{"id": "lf-g1", "type": "GENERATION", **obs}],
    }


def _ingest_update(project):
    _upsert(project, _create_payload(), none_keeps_stored=True)
    _upsert(
        project,
        _update_payload(
            output="hello", endTime=_END, usageDetails={"input": 5, "output": 3}
        ),
        none_keeps_stored=True,
    )


def _trace(project):
    return Trace.no_workspace_objects.get(project=project, external_id="lf-t1")


def test_generation_update_in_later_request_keeps_stored_fields(observe_project):
    _ingest_update(observe_project)

    trace = _trace(observe_project)
    assert trace.name == "chat"
    assert trace.input == "hi"
    assert trace.tags == ["x", "langfuse"]

    span = ObservationSpan.no_workspace_objects.get(id="lf-g1")
    assert span.name == "llm-call"
    assert span.model == "gpt-4o"
    assert span.input == "hi"
    assert span.start_time is not None
    assert span.observation_type == "llm"
    attrs = span.span_attributes
    assert attrs["llm.model_name"] == "gpt-4o"
    assert attrs["input.value"] == "hi"
    assert attrs["llm.invocation_parameters"] == {"temperature": 0}
    assert attrs["tag.tags"] == ["x"]
    # The update itself is applied.
    assert span.output == "hello"
    assert span.end_time is not None
    assert (span.prompt_tokens, span.completion_tokens) == (5, 3)
    assert span.latency_ms == 2000
    assert attrs["output.value"] == "hello"
    assert attrs["llm.token_count.prompt"] == 5
    assert span.eval_attributes == attrs

    root = ObservationSpan.no_workspace_objects.get(id="root-lf-t1")
    assert root.name == "chat"
    assert root.input == "hi"
    assert root.span_attributes["metadata"] == trace.metadata


def test_later_update_without_usage_keeps_token_counts(observe_project):
    _ingest_update(observe_project)
    _upsert(observe_project, _update_payload(level="ERROR"), none_keeps_stored=True)

    span = ObservationSpan.no_workspace_objects.get(id="lf-g1")
    assert span.prompt_tokens == 5
    assert span.span_attributes["llm.token_count.prompt"] == 5
    assert span.latency_ms == 2000
    assert span.output == "hello"


def test_ingestion_null_fields_keep_stored_values(observe_project):
    _ingest_update(observe_project)
    trace_before = _trace(observe_project)
    payload = _update_payload(output=None)
    payload.update(tags=None, metadata=None, input=None)
    _upsert(observe_project, payload, none_keeps_stored=True)

    trace = _trace(observe_project)
    assert (trace.name, trace.input, trace.tags, trace.metadata) == (
        trace_before.name,
        trace_before.input,
        trace_before.tags,
        trace_before.metadata,
    )
    span = ObservationSpan.no_workspace_objects.get(id="lf-g1")
    assert span.output == "hello"
    assert span.span_attributes["output.value"] == "hello"
    assert span.span_attributes["raw.output"] == "hello"
    assert span.span_attributes["tag.tags"] == ["x"]


def test_score_only_request_keeps_trace_fields(observe_project):
    _upsert(observe_project, _create_payload(), none_keeps_stored=True)
    _upsert(
        observe_project,
        {
            "id": "lf-t1",
            "scores": [{"id": "s1", "traceId": "lf-t1", "name": "helpful", "value": 1}],
        },
        none_keeps_stored=True,
    )

    trace = _trace(observe_project)
    assert (trace.name, trace.input, trace.tags) == ("chat", "hi", ["x", "langfuse"])
    assert ObservationSpan.no_workspace_objects.get(id="root-lf-t1").name == "chat"
    span = ObservationSpan.no_workspace_objects.get(id="lf-g1")
    assert span.span_attributes["tag.tags"] == ["x"]


def test_connector_resync_replaces_and_clears_carried_fields(observe_project):
    first = _create_payload()
    first.update(
        tags=["a", "b"], metadata={"k1": 1, "k2": 2}, sessionId="s1", output="out"
    )
    first["observations"][0].update(
        input=[
            {"role": "user", "content": "one"},
            {"role": "user", "content": "two"},
        ],
        output="answer",
    )
    _upsert(observe_project, first)
    span = ObservationSpan.no_workspace_objects.get(id="lf-g1")
    assert "llm.input_messages.1.message.content" in span.span_attributes

    second = _create_payload()
    second.update(tags=[], metadata={"k1": 1}, sessionId=None, output=None)
    second["observations"][0].update(
        input=[{"role": "user", "content": "one"}], output=None
    )
    _upsert(observe_project, second)

    trace = _trace(observe_project)
    assert trace.tags == ["langfuse"]
    assert trace.output is None
    assert {k: v for k, v in trace.metadata.items() if k.startswith("k")} == {"k1": 1}
    span = ObservationSpan.no_workspace_objects.get(id="lf-g1")
    assert span.output is None
    for attrs in (span.span_attributes, span.eval_attributes):
        assert "tag.tags" not in attrs
        assert "session.id" not in attrs
        assert attrs["metadata"] == {"k1": 1}
        assert "llm.input_messages.1.message.content" not in attrs
        assert "output.value" not in attrs
        assert "raw.output" not in attrs


def test_connector_absent_key_keeps_stored_value(observe_project):
    _upsert(observe_project, _create_payload())
    _upsert(observe_project, _update_payload(output="hello"))

    trace = _trace(observe_project)
    assert (trace.name, trace.input) == ("chat", "hi")
    span = ObservationSpan.no_workspace_objects.get(id="lf-g1")
    assert (span.name, span.model, span.output) == ("llm-call", "gpt-4o", "hello")


def test_ingestion_update_drops_connector_attestation(observe_project):
    _upsert(observe_project, _create_payload(), none_keeps_stored=True)
    ObservationSpan.no_workspace_objects.filter(id="lf-g1").update(
        metadata={
            "note": "kept",
            "fi.external.langfuse": {"url": "https://example.invalid"},
            "fi.external.langfuse.status": "ok",
        }
    )
    _upsert(observe_project, _update_payload(output="hello"), none_keeps_stored=True)

    span = ObservationSpan.no_workspace_objects.get(id="lf-g1")
    assert span.output == "hello"
    assert span.metadata == {"note": "kept"}


def test_update_with_both_times_sets_latency(observe_project):
    _ingest_update(observe_project)
    # A payload with both times sets the latency it carries, as on create.
    _upsert(
        observe_project,
        _update_payload(startTime=_START, endTime="2026-12-23T10:00:05Z", latency=7),
        none_keeps_stored=True,
    )

    span = ObservationSpan.no_workspace_objects.get(id="lf-g1")
    assert span.latency_ms == 7000
    assert span.output == "hello"


def test_later_orphan_observation_keeps_stored_trace_name(observe_project):
    _upsert(observe_project, _create_payload(), none_keeps_stored=True)
    _upsert(
        observe_project,
        {
            "id": "lf-t1",
            "observations": [
                {
                    "id": "lf-g2",
                    "type": "SPAN",
                    "name": "child",
                    "parentObservationId": "lf-g1",
                    "startTime": _START,
                }
            ],
        },
        none_keeps_stored=True,
    )

    assert _trace(observe_project).name == "chat"
    assert ObservationSpan.no_workspace_objects.get(id="lf-g2").name == "child"


def test_later_promoted_orphan_keeps_stored_trace_name(observe_project):
    _upsert(observe_project, _create_payload(), none_keeps_stored=True)
    _upsert(
        observe_project,
        {
            "id": "lf-t1",
            "observations": [
                {
                    "id": "lf-o1",
                    "type": "SPAN",
                    "name": "absorbed-child",
                    "parentObservationId": "lf-missing",
                    "startTime": _START,
                }
            ],
        },
        none_keeps_stored=True,
    )

    assert _trace(observe_project).name == "chat"
    assert ObservationSpan.no_workspace_objects.get(id="root-lf-t1").name == "chat"
    orphan = ObservationSpan.no_workspace_objects.get(id="lf-o1")
    assert orphan.parent_span_id == "root-lf-t1"


def test_first_request_names_trace_from_promoted_root(observe_project):
    _upsert(
        observe_project,
        {
            "id": "lf-t1",
            "observations": [
                {
                    "id": "lf-o1",
                    "type": "SPAN",
                    "name": "absorbed-root",
                    "parentObservationId": "lf-missing",
                    "startTime": _START,
                },
                {
                    "id": "lf-o2",
                    "type": "SPAN",
                    "name": "earliest-child",
                    "parentObservationId": "lf-o1",
                    "startTime": "2026-12-23T09:59:00Z",
                },
            ],
        },
        none_keeps_stored=True,
    )

    assert _trace(observe_project).name == "absorbed-root"


def _merged_update_span() -> dict:
    """The span the create and the update of ``_ingest_update`` give in one
    request."""
    merged = {
        **_create_payload()["observations"][0],
        "output": "hello",
        "endTime": _END,
        "usageDetails": {"input": 5, "output": 3},
    }
    return _full_span({"observations": [merged]})


def test_later_usage_update_prices_from_stored_model(observe_project):
    _ingest_update(observe_project)

    expected = _merged_update_span()
    assert expected["cost"] > 0
    span = ObservationSpan.no_workspace_objects.get(id="lf-g1")
    assert span.cost == pytest.approx(expected["cost"])
    for attrs in (span.span_attributes, span.eval_attributes):
        assert attrs[COST_KIND_KEY] == "estimated"


def test_later_usage_update_keeps_stored_explicit_cost(observe_project):
    create = _create_payload()
    create["observations"][0]["calculatedTotalCost"] = 0.5
    _upsert(observe_project, create, none_keeps_stored=True)
    usage = {"input": 5, "output": 3}
    _upsert(
        observe_project,
        _update_payload(usage=usage, usageDetails=usage),
        none_keeps_stored=True,
    )

    span = ObservationSpan.no_workspace_objects.get(id="lf-g1")
    assert span.cost == 0.5
    assert span.prompt_tokens == 5
    for attrs in (span.span_attributes, span.eval_attributes):
        assert COST_KIND_KEY not in attrs


def test_later_explicit_cost_replaces_estimate(observe_project):
    _ingest_update(observe_project)
    _upsert(
        observe_project,
        _update_payload(calculatedTotalCost=0.75),
        none_keeps_stored=True,
    )

    span = ObservationSpan.no_workspace_objects.get(id="lf-g1")
    assert span.cost == 0.75
    assert span.prompt_tokens == 5
    for attrs in (span.span_attributes, span.eval_attributes):
        assert COST_KIND_KEY not in attrs


def test_later_usage_update_reprices_stored_estimate(observe_project):
    create = _create_payload()
    create["observations"][0]["usageDetails"] = {"input": 5, "output": 3}
    _upsert(observe_project, create, none_keeps_stored=True)
    first = ObservationSpan.no_workspace_objects.get(id="lf-g1")
    assert first.cost > 0
    assert first.eval_attributes[COST_KIND_KEY] == "estimated"

    usage = {"input": 50, "output": 30}
    _upsert(
        observe_project, _update_payload(usageDetails=usage), none_keeps_stored=True
    )

    expected = _full_span(
        {"observations": [{**create["observations"][0], "usageDetails": usage}]}
    )
    span = ObservationSpan.no_workspace_objects.get(id="lf-g1")
    assert span.cost == pytest.approx(expected["cost"])
    assert span.cost != pytest.approx(first.cost)
    for attrs in (span.span_attributes, span.eval_attributes):
        assert attrs[COST_KIND_KEY] == "estimated"


def test_connector_resync_with_null_cost_reprices_as_a_fresh_transform(
    observe_project,
):
    first = _create_payload()
    first["observations"][0].update(
        usageDetails={"input": 5, "output": 3}, calculatedTotalCost=0.5
    )
    _upsert(observe_project, first)
    assert ObservationSpan.no_workspace_objects.get(id="lf-g1").cost == 0.5

    second = copy.deepcopy(first)
    second["observations"][0]["calculatedTotalCost"] = None
    _upsert(observe_project, second)

    expected = _full_span(second)
    assert expected["cost"] > 0
    span = ObservationSpan.no_workspace_objects.get(id="lf-g1")
    assert span.cost == pytest.approx(expected["cost"])
    assert span.cost != 0.5
    for attrs in (span.span_attributes, span.eval_attributes):
        assert attrs[COST_KIND_KEY] == "estimated"


def test_connector_resync_without_metadata_rederives_attestation(observe_project):
    _upsert(observe_project, _create_payload())
    _upsert(
        observe_project,
        _update_payload(output="hello"),
        source_origin="http://private.example.test",
        source_project_id="external",
    )

    span = ObservationSpan.no_workspace_objects.get(id="lf-g1")
    assert span.output == "hello"
    assert span.metadata["fi.external.langfuse.status"] == (
        "unsupported_source_identity"
    )


_FULL_TRACE = {
    "id": "lf-full",
    "name": "chat",
    "input": "hi",
    "output": "bye",
    "tags": ["x"],
    "metadata": {"k": 1},
    "sessionId": "s1",
    "userId": "u1",
    "environment": "trace-env",
    "release": "trace-rel",
    "observations": [
        {
            "id": "lf-full-g1",
            "type": "GENERATION",
            "name": "llm-call",
            "parentObservationId": "lf-full-p",
            "startTime": _START,
            "endTime": _END,
            "latency": 2,
            "input": [{"role": "user", "content": "hi"}],
            "output": {"role": "assistant", "content": "hello"},
            "model": "gpt-4o",
            "modelParameters": {"temperature": 0},
            "metadata": {"m": 1},
            "level": "ERROR",
            "usageDetails": {"input": 5, "output": 3, "total": 8},
            "calculatedTotalCost": 0.5,
            "costDetails": {"total": 0.25},
            "environment": "obs-env",
            "release": "obs-rel",
        }
    ],
}
# The same trace with no explicit cost, so the cost is priced from its tokens.
_ESTIMATED_TRACE = {
    **_FULL_TRACE,
    "observations": [
        {
            k: v
            for k, v in _FULL_TRACE["observations"][0].items()
            if k not in ("calculatedTotalCost", "costDetails")
        }
    ],
}
_FIXTURES = {"explicit-cost": _FULL_TRACE, "estimated-cost": _ESTIMATED_TRACE}
# Keys the upsert pops before writing a span.
_SPAN_ROW_KEYS = {"id", "trace_id", "project_id"}


def _full_span(trace: dict) -> dict:
    return LangfuseTransformer().transform_observations(trace, "t", "p")[0]


def _attribute_families(key: str) -> list:
    return [
        family
        for family in SPAN_ATTRIBUTE_FAMILIES
        if key in family[2] or key.startswith(family[3])
    ]


def test_upsert_tables_cover_every_transformer_field():
    spans = [_full_span(trace) for trace in _FIXTURES.values()]
    assert spans[1]["span_attributes"][COST_KIND_KEY] == "estimated"

    for span in spans:
        columns = set(span) - _SPAN_ROW_KEYS
        assert columns - set(OBS_COLUMN_SOURCES) - _SPAN_MERGED_FIELDS == set()
        for attrs in (span["span_attributes"], span["eval_attributes"]):
            assert [key for key in attrs if not _attribute_families(key)] == []
    # The fixtures emit every family key, so no table entry goes unchecked.
    emitted = {key for span in spans for key in span["span_attributes"]}
    for _, _, keys, prefixes in SPAN_ATTRIBUTE_FAMILIES:
        assert set(keys) - emitted == set()
        for prefix in prefixes:
            assert any(key.startswith(prefix) for key in emitted), prefix


@pytest.mark.parametrize(
    "fixture,scope,key",
    # ``type`` also gates every LLM attribute, so it is left out here.
    [
        (name, "obs", k)
        for name, trace in _FIXTURES.items()
        for k in trace["observations"][0]
        if k not in ("id", "type")
    ]
    + [
        (name, "trace", k)
        for name, trace in _FIXTURES.items()
        for k in trace
        if k not in ("id", "observations")
    ],
)
def test_upsert_tables_name_each_field_source(fixture, scope, key):
    full = _full_span(_FIXTURES[fixture])
    trace = copy.deepcopy(_FIXTURES[fixture])
    del (trace["observations"][0] if scope == "obs" else trace)[key]
    span = _full_span(trace)

    for column in set(full) - _SPAN_ROW_KEYS - _SPAN_MERGED_FIELDS:
        if span[column] != full[column]:
            assert scope == "obs" and key in OBS_COLUMN_SOURCES[column], column
    attrs, full_attrs = span["span_attributes"], full["span_attributes"]
    for attr in set(attrs) | set(full_attrs):
        if attrs.get(attr) != full_attrs.get(attr):
            source_index = 0 if scope == "obs" else 1
            families = _attribute_families(attr)
            assert any(key in f[source_index] for f in families), attr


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
