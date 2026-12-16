"""Persisted call facts for the Results and Matrix voice lenses."""

from copy import deepcopy
from uuid import uuid4

import pytest
from django.urls import reverse

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.tests import test_results_launch_reads as reads

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


def read(client, dataset, **query):
    return client.get(
        reverse("dataset-voice-summary", kwargs={"dataset_id": dataset.id}), query
    )


def call_output(**overrides):
    return {
        "kind": "call",
        "call_id": "call-one",
        "depth": "full",
        "provider": "livekit",
        "persona": "quiet",
        "scenario": "booking",
        "duration_ms": 5000,
        "ended_reason": "completed",
        "recording_status": "ok",
        "latency_source": "recording",
        "metrics": {
            "cost_usd": {"total": 0.25, "llm": 0.125},
            "talk_ratio": {"agent": 0.6},
        },
        "turns": [
            {
                "role": "caller",
                "scripted_text": "Please book room!",
                "text": "please book",
            },
            {
                "i": 1,
                "role": "agent",
                "gap_ms": 100,
                "stage_ms": {"stt": 20, "llm": 50, "tts": 30},
            },
            {
                "i": 3,
                "role": "agent",
                "gap_ms": 300,
                "stage_ms": {"stt": 40, "llm": 180, "tts": 80},
                "tool": {"status": "error"},
                "interrupted_by": "caller",
                "agent_stop_ms": 1200,
            },
        ],
        **overrides,
    }


def store_call(run, example, binding=None, value=1, output=None, **kwargs):
    item = (
        reads.score_record(run, example, binding, value, **kwargs)
        if binding
        else reads.record(run, example, **kwargs)
    )
    item.output = call_output() if output is None else output
    item.metadata = {"code_sha": "abc123"}
    item.save(update_fields=["output", "metadata"])
    return item


def test_summary_returns_exact_persisted_facts_and_run_aggregates(
    auth_client, organization, workspace, user
):
    dataset, version, examples = reads.seed(organization, workspace, user, 2)
    run, binding = reads.pinned_run(version, examples, user)
    run.metadata["name"] = "Voice run"
    run.save(update_fields=["metadata"])
    first = store_call(run, examples[0], binding)
    second_output = call_output(
        call_id="call-two",
        latency_source="provider",
        duration_ms=9000,
        metrics={"cost_usd": {"total": 0.75}},
        turns=[{"i": 1, "role": "agent", "gap_ms": 1000}],
    )
    second = store_call(run, examples[1], binding, value=0, output=second_output)
    saved = (deepcopy(first.output), first.updated_at, second.updated_at)
    data = reads.result(read(auth_client, dataset, runs=str(run.id)))
    assert set(data) == {
        "dataset_id",
        "voice",
        "thresholds",
        "personas",
        "runs",
        "sources",
    }
    assert data["dataset_id"] == str(dataset.id)
    assert data["voice"] is True
    assert data["thresholds"] == {
        "latency_p90_ms": 2000,
        "kept_talking_ms": 1000,
        "wer": 0.1,
        "talk_ratio": [0.35, 0.65],
    }
    assert data["personas"] == [
        {"key": "quiet", "p": 1, "label": "quiet", "short": "quiet"}
    ]
    assert data["sources"] == {"recording": 1, "provider": 1}
    wire = data["runs"][0]
    assert set(wire) == {
        "run_id",
        "label",
        "name",
        "tries",
        "voice",
        "depth",
        "provider",
        "provider_source",
        "task_completion",
        "latency_ms",
        "latency_source",
        "latency_sources",
        "stage_p50_ms",
        "interruptions",
        "wer",
        "cost_per_call",
        "duration_p50_ms",
        "calls",
    }
    assert wire["run_id"] == str(run.id)
    assert wire["label"] == f"#{run.ordinal}"
    assert wire["name"] == "Voice run"
    assert wire["voice"] is True
    assert wire["depth"] == "full"
    assert wire["provider"] == "livekit"
    assert wire["provider_source"] == {"text": "From LiveKit metrics", "preview": False}
    assert wire["tries"] == {"total": 2, "by_sha": [{"sha": "abc123", "n": 2}]}
    assert wire["task_completion"] == {"k": 1, "n": 2}
    assert wire["latency_ms"] == {"p50": 300, "p90": 1000, "p99": 1000, "n": 3}
    assert wire["latency_source"] == "recording"
    assert wire["latency_sources"] == {"recording": 1, "provider": 1}
    assert wire["stage_p50_ms"] == {"stt": 20, "llm": 50, "tts": 30}
    assert wire["interruptions"] == {
        "caller_barge_ins": 1,
        "agent_kept_talking": 1,
        "avg_stop_ms": 1200,
    }
    assert wire["wer"] == 1 / 3
    assert wire["cost_per_call"] == 0.5
    assert wire["duration_p50_ms"] == 5000
    assert wire["calls"][0] == {
        "row_id": str(examples[0].example_id),
        "row_no": 1,
        "trial": 1,
        "scenario": "booking",
        "persona": "quiet",
        "call_id": "call-one",
        "depth": "full",
        "acoustic_available": True,
        "trials": [1],
        "gaps": [
            {"ms": 100, "stt": 20, "llm": 50, "tts": 30, "tool": False, "turn": 1},
            {"ms": 300, "stt": 40, "llm": 180, "tts": 80, "tool": True, "turn": 3},
        ],
        "barge_in_stops_ms": [1200],
        "wer_words": 3,
        "wer_edits": 1,
        "cost_usd": {
            "total": 0.25,
            "stt": None,
            "llm": 0.125,
            "tts": None,
            "telephony": None,
        },
        "duration_ms": 5000,
        "talk_agent": 0.6,
        "ended_reason": "completed",
        "recording_status": "ok",
        "latency_source": "recording",
        "failed_tool": True,
    }
    assert wire["calls"][1]["trials"] == [0]
    assert type(wire["calls"][0]["trials"][0]) is int
    first.refresh_from_db()
    second.refresh_from_db()
    assert (first.output, first.updated_at, second.updated_at) == saved
    second.output["turns"][0]["gap_ms"] = 2000
    second.save(update_fields=["output"])
    again = reads.result(read(auth_client, dataset, runs=str(run.id)))
    assert again["runs"][0]["latency_ms"]["p90"] == 2000
    from model_hub.serializers.dataset_voice_summary import (
        DatasetVoiceSummaryResponseSerializer,
    )

    serializer = DatasetVoiceSummaryResponseSerializer(
        data={"status": True, "result": again}
    )
    assert serializer.is_valid(), serializer.errors


def test_text_only_calls_never_report_acoustic_measurements(
    auth_client, organization, workspace, user
):
    dataset, version, examples = reads.seed(organization, workspace, user, 1)
    run, binding = reads.pinned_run(version, examples, user)
    store_call(run, examples[0], binding, output=call_output(depth="text_only"))
    data = reads.result(read(auth_client, dataset))
    wire = data["runs"][0]
    assert wire["depth"] == "text_only"
    assert wire["task_completion"] == {"k": 1, "n": 1}
    for key in (
        "latency_ms",
        "stage_p50_ms",
        "interruptions",
        "wer",
        "duration_p50_ms",
        "latency_source",
    ):
        assert wire[key] is None
    assert data["sources"] == wire["latency_sources"] == {"recording": 0, "provider": 0}
    call = wire["calls"][0]
    assert call["acoustic_available"] is False
    assert call["gaps"] == call["barge_in_stops_ms"] == []
    for key in (
        "wer_words",
        "wer_edits",
        "duration_ms",
        "talk_agent",
        "recording_status",
        "latency_source",
    ):
        assert call[key] is None


def test_pending_unscored_and_deleted_trials_are_not_successes(
    auth_client, organization, workspace, user
):
    dataset, version, examples = reads.seed(organization, workspace, user, 1)
    run = reads.run_for(version, examples, trials=5)
    store_call(run, examples[0], trial=1, status="running")
    store_call(run, examples[0], trial=2)
    store_call(run, examples[0], trial=3, status="failed", error={"kind": "task_error"})
    reads.record(run, examples[0], trial=4, status="pending")
    deleted = store_call(run, examples[0], trial=5)
    ExperimentRunItem.no_workspace_objects.filter(pk=deleted.pk).update(deleted=True)
    wire = reads.result(read(auth_client, dataset))["runs"][0]
    assert wire["tries"] == {"total": 2, "by_sha": [{"sha": "abc123", "n": 2}]}
    assert [c["trial"] for c in wire["calls"]] == [2, 3]
    assert [c["trials"] for c in wire["calls"]] == [[None], ["error"]]
    assert wire["task_completion"] == {"k": 0, "n": 1}


def test_empty_non_voice_and_requested_run_order(
    auth_client, organization, workspace, user
):
    dataset, version, examples = reads.seed(organization, workspace, user, 1)
    empty = reads.result(read(auth_client, dataset, runs=""))
    assert empty["voice"] is False
    assert empty["runs"] == empty["personas"] == []
    assert empty["sources"] == {"recording": 0, "provider": 0}
    first = reads.run_for(version, examples)
    second = reads.run_for(version, examples, ordinal=2)
    second.metadata["kind"] = "quick_test"
    second.save(update_fields=["metadata"])
    reads.record(first, examples[0])
    wire = reads.result(read(auth_client, dataset))["runs"]
    assert wire == [
        {
            "run_id": str(first.id),
            "label": "#1",
            "name": "run 1",
            "tries": {"total": 1, "by_sha": []},
            "voice": False,
        }
    ]
    selected = reads.result(
        read(
            auth_client,
            dataset,
            runs=f" {second.id}, {first.id} ",
            baseline=str(first.id),
        )
    )
    assert [r["run_id"] for r in selected["runs"]] == [str(second.id), str(first.id)]
    assert selected["voice"] is False


@pytest.mark.parametrize("other_org", [False, True])
def test_other_tenant_dataset_is_not_found(
    auth_client, organization, workspace, user, other_org
):
    org = (
        Organization.objects.create(name="Other tenant") if other_org else organization
    )
    ws = Workspace.objects.create(
        name="Other workspace",
        organization=org,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    dataset, version, examples = reads.seed(org, ws, user, 1)
    run = reads.run_for(version, examples)
    response = read(auth_client, dataset, runs=str(run.id))
    assert response.status_code == 404
    assert response.json()["detail"] == "Dataset not found"
    assert str(run.id) not in response.content.decode()


@pytest.mark.parametrize("field", ["runs", "baseline"])
def test_foreign_and_deleted_run_ids_are_not_found(
    auth_client, organization, workspace, user, field
):
    dataset, version, examples = reads.seed(organization, workspace, user, 1)
    own = reads.run_for(version, examples)
    _, foreign_version, foreign_examples = reads.seed(organization, workspace, user, 1)
    foreign = reads.run_for(foreign_version, foreign_examples)
    for identifier in (foreign.id, uuid4()):
        response = read(auth_client, dataset, **{field: str(identifier)})
        assert response.status_code == 404
        assert response.json()["detail"] == "Run not found on this dataset"
    ExperimentRun.no_workspace_objects.filter(pk=own.id).update(deleted=True)
    assert read(auth_client, dataset, **{field: str(own.id)}).status_code == 404


@pytest.mark.parametrize(
    "query,field,message",
    [
        ({"runs": "bad"}, "runs", "Enter valid run UUIDs."),
        (
            {"runs": "00000000-0000-0000-0000-000000000001," * 501},
            "runs",
            "Select at most 500 distinct runs.",
        ),
        (
            {"runs": "00000000-0000-0000-0000-000000000001," * 2},
            "runs",
            "Select at most 500 distinct runs.",
        ),
        ({"baseline": "bad"}, "baseline", "Enter a valid baseline UUID or none."),
        ({"organization_id": "arbitrary"}, "organization_id", "Unknown field."),
    ],
)
def test_invalid_query_is_refused(
    auth_client, organization, workspace, user, query, field, message
):
    dataset, _, _ = reads.seed(organization, workspace, user, 1)
    response = read(auth_client, dataset, **query)
    assert response.status_code == 400
    assert response.json()["status"] is False
    assert response.json()["details"] == {field: [message]}
    from model_hub.serializers.contracts import ModelHubErrorResponseSerializer

    serializer = ModelHubErrorResponseSerializer(data=response.json())
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["details"] == {field: [message]}


def test_unauthenticated_reader_is_refused(api_client, organization, workspace, user):
    dataset, _, _ = reads.seed(organization, workspace, user, 1)
    assert read(api_client, dataset).status_code in (401, 403)


@pytest.mark.parametrize("method", ["post", "put", "delete"])
def test_mutations_are_not_supported(
    auth_client, organization, workspace, user, method
):
    dataset, _, _ = reads.seed(organization, workspace, user, 1)
    url = reverse("dataset-voice-summary", kwargs={"dataset_id": dataset.id})
    assert getattr(auth_client, method)(url, {}, format="json").status_code == 405


def test_evidence_limits_refuse_partial_summaries(
    auth_client, organization, workspace, user, monkeypatch
):
    dataset, version, examples = reads.seed(organization, workspace, user, 1)
    run = reads.run_for(version, examples)
    store_call(run, examples[0])
    monkeypatch.setattr("model_hub.services.results_catalog.MAX_BYTES", 1)
    response = read(auth_client, dataset)
    assert response.status_code == 503
    assert response.json()["detail"] == (
        "Selected evidence exceeds the read byte limit; narrow the run set."
    )


def test_normalization_and_missing_measurements(
    auth_client, organization, workspace, user
):
    dataset, version, examples = reads.seed(organization, workspace, user, 1)
    run = reads.run_for(version, examples)
    output = call_output(
        metrics={},
        duration_ms=None,
        recording_status="missing",
        turns=[
            {"role": "caller", "scripted_text": "Café 2!", "text": "cafe two"},
            {"role": "agent", "gap_ms": None, "interrupted_by": "caller"},
            {"role": "agent", "gap_ms": -1},
        ],
    )
    store_call(run, examples[0], output=output, cost=0)
    wire = reads.result(read(auth_client, dataset))["runs"][0]
    call = wire["calls"][0]
    assert call["wer_words"] == 2
    assert call["wer_edits"] == 0
    assert call["gaps"] == []
    assert call["barge_in_stops_ms"] == [None]
    assert call["cost_usd"]["total"] == 0
    assert wire["latency_ms"] == {"p50": None, "p90": None, "p99": None, "n": 0}
    assert wire["interruptions"] == {
        "caller_barge_ins": 1,
        "agent_kept_talking": 0,
        "avg_stop_ms": None,
    }


def test_caller_without_workspace_read_access_has_no_dataset(
    auth_client, organization, workspace, user, monkeypatch
):
    dataset, _, _ = reads.seed(organization, workspace, user, 1)
    # The dataset scope's read gate (an empty or unreadable workspace scope).
    monkeypatch.setattr(
        "model_hub.utils.workspace_scope.workspace_read_allowed", lambda *a: False
    )
    response = read(auth_client, dataset)
    assert response.status_code == 404
    assert response.json()["detail"] == "Dataset not found"


def test_incomplete_plan_is_refused_without_fabricated_metrics(
    auth_client, organization, workspace, user
):
    dataset, version, examples = reads.seed(organization, workspace, user, 1)
    run = reads.run_for(version, examples)
    ExperimentRun.no_workspace_objects.filter(pk=run.pk).update(metadata={})
    response = read(auth_client, dataset)
    assert response.status_code == 409
    assert response.json()["detail"] == (
        "Immutable provenance unavailable; use classic results."
    )


def test_distinct_versions_keep_their_own_rows_and_provider_source(
    auth_client, organization, workspace, user
):
    from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem

    dataset, version, examples = reads.seed(organization, workspace, user, 1)
    first = reads.run_for(version, examples)
    store_call(first, examples[0])
    next_version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    example = DatasetVersionItem.no_workspace_objects.create(
        dataset_version=next_version, input={"question": "next"}, expected={}
    )
    second = reads.run_for(next_version, [example], ordinal=2)
    store_call(
        second,
        example,
        output=call_output(
            provider="other", latency_source="provider", persona="second"
        ),
    )
    data = reads.result(read(auth_client, dataset, runs=f"{second.id},{first.id}"))
    assert [r["calls"][0]["row_id"] for r in data["runs"]] == [
        str(example.example_id),
        str(examples[0].example_id),
    ]
    assert data["runs"][0]["provider_source"] is None
    assert data["runs"][0]["latency_source"] == "provider"
    assert [p["key"] for p in data["personas"]] == ["second", "quiet"]


def test_transcript_work_limit_refuses_partial_metrics(
    auth_client, organization, workspace, user
):
    dataset, version, examples = reads.seed(organization, workspace, user, 1)
    run = reads.run_for(version, examples)
    store_call(
        run,
        examples[0],
        output=call_output(
            turns=[
                {
                    "role": "caller",
                    "scripted_text": "word " * 1500,
                    "text": "word " * 1500,
                }
            ]
        ),
    )
    response = read(auth_client, dataset)
    assert response.status_code == 503
    assert response.json()["detail"] == "Voice transcript exceeds the read work limit."


def store_failure(run, example, kind="task_error"):
    error = (
        {"type": "RuntimeError", "message": "Task failed"}
        if kind == "task_error"
        else {"kind": kind}
    )
    item = reads.record(run, example, status="failed", error=error)
    item.output = None
    item.save(update_fields=["output"])
    return item


@pytest.mark.parametrize("failure_first", [False, True])
@pytest.mark.parametrize("kind,outcome", [("task_error", "error"), ("infra", "infra")])
def test_null_output_failure_remains_in_voice_completion(
    auth_client, organization, workspace, user, failure_first, kind, outcome
):
    dataset, version, examples = reads.seed(organization, workspace, user, 2)
    run, binding = reads.pinned_run(version, examples, user)
    failed_index = 0 if failure_first else 1
    examples[failed_index].metadata.update(persona="quiet", scenario="booking")
    examples[failed_index].save(update_fields=["metadata"])
    failed = store_failure(run, examples[failed_index], kind)
    store_call(run, examples[1 - failed_index], binding)
    saved_at = failed.updated_at
    data = reads.result(read(auth_client, dataset, runs=str(run.id)))
    wire = data["runs"][0]
    assert data["voice"] is wire["voice"] is True
    assert wire["depth"] == "full"
    assert wire["tries"] == {"total": 2, "by_sha": [{"sha": "abc123", "n": 1}]}
    assert wire["task_completion"] == {"k": 1, "n": 1 if outcome == "infra" else 2}
    assert [c["trials"] for c in wire["calls"]] == (
        [[outcome], [1]] if failure_first else [[1], [outcome]]
    )
    assert wire["calls"][failed_index] == {
        "row_id": str(examples[failed_index].example_id),
        "row_no": failed_index + 1,
        "trial": 1,
        "scenario": "booking",
        "persona": "quiet",
        "call_id": None,
        "depth": "full",
        "acoustic_available": False,
        "trials": [outcome],
        "gaps": [],
        "barge_in_stops_ms": [],
        "wer_words": None,
        "wer_edits": None,
        "cost_usd": {
            "total": 0,
            "stt": None,
            "llm": None,
            "tts": None,
            "telephony": None,
        },
        "duration_ms": None,
        "talk_agent": None,
        "ended_reason": None,
        "recording_status": None,
        "latency_source": None,
        "failed_tool": False,
    }
    assert wire["latency_ms"] == {"p50": 100, "p90": 300, "p99": 300, "n": 2}
    assert wire["wer"] == 1 / 3
    assert data["sources"] == {"recording": 1, "provider": 0}
    failed.refresh_from_db()
    assert failed.output is None
    assert failed.updated_at == saved_at


@pytest.mark.parametrize("depth", ["full", "text_only"])
@pytest.mark.parametrize(
    "kind,outcome,n",
    [
        ("task_error", "error", 2),
        ("infra", "infra", 0),
    ],
)
def test_all_failed_voice_config_keeps_outcomes_without_acoustic_facts(
    auth_client, organization, workspace, user, depth, kind, outcome, n
):
    dataset, version, examples = reads.seed(organization, workspace, user, 2)
    run = reads.run_for(version, examples, status="failed")
    run.model_config = {"voice": {"provider": "livekit", "depth": depth}}
    run.save(update_fields=["model_config"])
    for example in examples:
        store_failure(run, example, kind)
    data = reads.result(read(auth_client, dataset))
    wire = data["runs"][0]
    assert data["voice"] is wire["voice"] is True
    assert wire["depth"] == depth
    assert wire["provider"] == "livekit"
    assert wire["tries"] == {"total": 2, "by_sha": []}
    assert wire["task_completion"] == {"k": 0, "n": n}
    assert [c["row_id"] for c in wire["calls"]] == [
        str(example.example_id) for example in examples
    ]
    assert [c["trials"] for c in wire["calls"]] == [[outcome], [outcome]]
    for call in wire["calls"]:
        assert call["acoustic_available"] is False
        assert call["gaps"] == call["barge_in_stops_ms"] == []
        for key in (
            "call_id",
            "wer_words",
            "wer_edits",
            "duration_ms",
            "talk_agent",
            "ended_reason",
            "recording_status",
            "latency_source",
        ):
            assert call[key] is None
    for key in (
        "latency_ms",
        "stage_p50_ms",
        "interruptions",
        "wer",
        "duration_p50_ms",
        "latency_source",
    ):
        assert wire[key] is None
    assert data["sources"] == wire["latency_sources"] == {"recording": 0, "provider": 0}


@pytest.mark.parametrize("config", [{}, {"voice": "alloy"}, {"voice": {}}])
def test_unidentified_failed_population_is_refused(
    auth_client, organization, workspace, user, config
):
    dataset, version, examples = reads.seed(organization, workspace, user, 1)
    run = reads.run_for(version, examples, status="failed")
    run.model_config = config
    run.save(update_fields=["model_config"])
    store_failure(run, examples[0])
    response = read(auth_client, dataset)
    assert response.status_code == 409
    assert response.json()["detail"] == (
        "Voice evidence incomplete; cannot establish the terminal call population."
    )
    assert response.json()["status"] is False


@pytest.mark.parametrize("output", [None, {"text": "not a call"}])
def test_completed_non_call_in_voice_population_is_refused(
    auth_client, organization, workspace, user, output
):
    dataset, version, examples = reads.seed(organization, workspace, user, 2)
    run = reads.run_for(version, examples)
    store_call(run, examples[0])
    other = reads.record(run, examples[1])
    other.output = output
    other.save(update_fields=["output"])
    response = read(auth_client, dataset)
    assert response.status_code == 409
    assert response.json()["detail"] == (
        "Voice evidence incomplete; cannot establish the terminal call population."
    )
    assert response.json()["status"] is False


def test_voice_config_without_terminal_attempts_has_empty_completion(
    auth_client, organization, workspace, user
):
    dataset, version, examples = reads.seed(organization, workspace, user, 1)
    run = reads.run_for(version, examples, status="running")
    run.model_config = {"voice": {"depth": "text_only"}}
    run.save(update_fields=["model_config"])
    store_call(run, examples[0], status="running")
    wire = reads.result(read(auth_client, dataset))["runs"][0]
    assert wire["voice"] is True
    assert wire["depth"] == "text_only"
    assert wire["tries"] == {"total": 0, "by_sha": []}
    assert wire["task_completion"] == {"k": 0, "n": 0}
    assert wire["calls"] == []
    assert wire["cost_per_call"] is None


@pytest.mark.parametrize("query", [{}, {"runs": ""}])
def test_quick_tests_are_hidden_by_default_but_explicitly_selectable(
    auth_client, organization, workspace, user, query
):
    dataset, version, examples = reads.seed(organization, workspace, user, 1)
    visible = reads.run_for(version, examples)
    visible.metadata["listed"] = False  # Not the persisted catalog marker.
    visible.save(update_fields=["metadata"])
    hidden = reads.run_for(version, examples, ordinal=2)
    hidden.metadata["kind"] = "quick_test"
    hidden.save(update_fields=["metadata"])
    store_call(visible, examples[0])
    store_call(
        hidden,
        examples[0],
        output=call_output(persona="hidden", latency_source="provider"),
    )
    data = reads.result(read(auth_client, dataset, **query))
    assert [r["run_id"] for r in data["runs"]] == [str(visible.id)]
    assert data["sources"] == {"recording": 1, "provider": 0}
    assert [p["key"] for p in data["personas"]] == ["quiet"]
    selected = reads.result(read(auth_client, dataset, runs=str(hidden.id)))
    assert [r["run_id"] for r in selected["runs"]] == [str(hidden.id)]
    assert selected["sources"] == {"recording": 0, "provider": 1}
    assert [p["key"] for p in selected["personas"]] == ["hidden"]


def test_hidden_runs_do_not_exhaust_default_selection_bounds(
    auth_client, organization, workspace, user
):
    dataset, version, examples = reads.seed(organization, workspace, user, 1)
    visible = reads.run_for(version, examples)
    hidden = [
        ExperimentRun(
            dataset_version=version,
            task_kind="external",
            status="completed",
            metadata={"kind": "quick_test"},
            evaluator_versions=[],
        )
        for _ in range(501)
    ]
    ExperimentRun.no_workspace_objects.bulk_create(hidden)
    data = reads.result(read(auth_client, dataset))
    assert [r["run_id"] for r in data["runs"]] == [str(visible.id)]
    assert data["runs"][0]["tries"] == {"total": 0, "by_sha": []}


def test_unjudged_completed_call_is_retained_but_not_scored(
    auth_client, organization, workspace, user
):
    dataset, version, examples = reads.seed(organization, workspace, user, 2)
    run, binding = reads.pinned_run(version, examples, user)
    store_call(run, examples[0], binding)
    store_call(run, examples[1])
    wire = reads.result(read(auth_client, dataset, runs=str(run.id)))["runs"][0]
    assert wire["task_completion"] == {"k": 1, "n": 1}
    assert wire["tries"] == {"total": 2, "by_sha": [{"sha": "abc123", "n": 2}]}
    assert [c["trials"] for c in wire["calls"]] == [[1], [None]]
    assert [c["acoustic_available"] for c in wire["calls"]] == [True, True]
    assert wire["interruptions"] == {
        "caller_barge_ins": 2,
        "agent_kept_talking": 2,
        "avg_stop_ms": 1200,
    }
