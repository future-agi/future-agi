"""Regression contracts for native values and shared comparison evidence."""

import json
import uuid
from types import SimpleNamespace

import pytest

from model_hub.models.dataset_versions import DatasetVersionItem
from model_hub.models.experiments import ExperimentRunItem
from model_hub.tests.test_task_comparison import (
    comparison as comparison,
)
from model_hub.tests.test_task_comparison import query, recorded_trace, task_url
from model_hub.tests.test_task_comparison import (
    session_source as session_source,
)
from model_hub.tests.test_task_comparison import (
    trace_store as trace_store,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.mark.parametrize("tag", [1, 1.0, "1", "1.0"])
def test_integral_trial_attributes_keep_authorized_evidence(
    auth_client,
    comparison,
    trace_store,
    tag,
):
    trace_id = recorded_trace(comparison, trace_store)
    _, store, _ = trace_store
    store[trace_id][0]["attrs_number"]["fi.experiment.trial"] = tag
    _, dataset, run, other, examples = comparison
    response = auth_client.get(task_url(dataset), query(run, other, examples[0]))
    assert response.status_code == 200
    trial = response.json()["result"]["lanes"][0]["trials"][0]
    assert trial["trace_id"] == trace_id
    assert [s["n"] for s in trial["steps"]] == [1, 2]
    assert [(s["trace_id"], s["id"]) for s in trial["trace_spans"]] == [
        (trace_id, "root"),
        (trace_id, "tool"),
        (trace_id, "reply"),
    ]


@pytest.mark.parametrize(
    "tag",
    [
        1.5,
        1.0000000000000002,
        2.0,
        0.0,
        -1.0,
        True,
        None,
        "not-a-number",
        float("nan"),
        float("inf"),
        "1.0000000000000001",
    ],
)
def test_invalid_trial_attributes_never_authorize_evidence(
    auth_client,
    comparison,
    trace_store,
    tag,
):
    trace_id = recorded_trace(comparison, trace_store)
    _, store, _ = trace_store
    store[trace_id][0]["attrs_number"]["fi.experiment.trial"] = tag
    _, dataset, run, other, examples = comparison
    response = auth_client.get(task_url(dataset), query(run, other, examples[0]))
    assert response.status_code == 200
    trial = response.json()["result"]["lanes"][0]["trials"][0]
    assert trial["trace_id"] is None
    assert trial["steps"] == []
    assert trial["story"] == []
    assert "trace_spans" not in trial


def test_native_expected_columns_match_distinct_rows_and_paired_statistics(
    auth_client,
    organization,
    workspace,
    user,
    prompt_version,
    monkeypatch,
):
    from model_hub.tests import test_results_blank_expected_cell as native

    monkeypatch.setattr(native, "ROWS", [("First", "yes"), ("Second", "no")])
    worlds = [
        native.native_world(organization, workspace, user, prompt_version)
        for _ in range(2)
    ]
    examples = []
    for side, world in enumerate(worlds):
        rows = list(
            DatasetVersionItem.no_workspace_objects.filter(
                dataset_version=world.run.dataset_version,
                deleted=False,
            )
        )
        examples.append(rows)
        for row in rows:
            answer = row.input["values"][str(world.answer.id)]
            latency = 10 if side == 0 else 20 if answer == "yes" else 30
            ExperimentRunItem.no_workspace_objects.update_or_create(
                run=world.run,
                example_id=row.example_id,
                trial_number=1,
                defaults={
                    "status": "completed",
                    "output": answer,
                    "latency_ms": latency,
                    "score_refs": [],
                },
            )
    a, b = worlds
    url = "/model-hub/results/match/"
    params = {"runs": f"{a.run.id},{b.run.id}"}
    response = auth_client.get(url, params)
    assert response.status_code == 200
    assert response.json()["result"]["options"] == {
        "columns": ["expected_output", "input"],
        "input_hash": True,
        "row_id": False,
    }
    for metadata in ("primary", "value"):
        assert (
            auth_client.get(
                url,
                {
                    **params,
                    "match_by": metadata,
                },
            ).status_code
            == 400
        )
    response = auth_client.get(url, {**params, "match_by": "expected_output"})
    assert response.status_code == 200
    result = response.json()["result"]
    assert (result["matched"], result["duplicates_a"], result["duplicates_b"]) == (
        2,
        0,
        0,
    )
    assert sorted(row["key"] for row in result["rows"]) == ["no", "yes"]
    assert len({row["a"]["example_id"] for row in result["rows"]}) == 2
    assert len({row["b"]["example_id"] for row in result["rows"]}) == 2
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
    first = examples[0][0]
    response = auth_client.get(
        task_url(a.dataset),
        {
            "row": str(first.example_id),
            "runs": str(a.run.id),
        },
    )
    assert response.status_code == 200
    assert json.loads(response.json()["result"]["row"]["expected_summary"]) == {
        "expected_output": first.input["values"][str(a.answer.id)],
    }


@pytest.mark.parametrize("source_kind", ["old", "new", "many-old", "many-new"])
def test_merged_sessions_share_complete_unique_evidence_and_totals(
    auth_client,
    comparison,
    trace_store,
    session_source,
    monkeypatch,
    source_kind,
):
    from model_hub.services import task_sessions
    from tracer.views import trace_session

    source, rid = session_source
    project, store, calls = trace_store
    old, second_old, new = [str(uuid.uuid4()) for _ in range(3)]
    many = source_kind.startswith("many")
    source.session_id = (
        new if source_kind.endswith("new") else (second_old if many else old)
    )
    source.save(update_fields=["session_id"])
    members = {old, new, *([second_old] if many else [])}
    first_trace, later_trace = source.trace_id, str(uuid.uuid4())
    for span in store[first_trace]:
        span["trace_session_id"] = old
    store[later_trace] = [
        {
            **s,
            "trace_id": later_trace,
            "trace_session_id": second_old if many else new,
            "start_time": s["start_time"].replace(second=2 + i),
            "output": '"later answer"' if s["id"] == "reply" else s.get("output"),
        }
        for i, s in enumerate(store[first_trace])
    ]
    store[first_trace].append(
        {
            **store[first_trace][1],
            "id": "nonmember",
            "trace_session_id": str(uuid.uuid4()),
            "output": "not session evidence",
        }
    )
    store[first_trace].append(
        {
            **store[first_trace][1],
            "id": "orphan",
            "parent_span_id": "nonmember",
            "name": "member under excluded parent",
            "observation_type": "retrieval",
            "start_time": store[first_trace][1]["start_time"].replace(
                second=1,
                microsecond=500000,
            ),
        }
    )
    deadlines = []
    canonical = trace_session._resolve_session_ids_to_canonical
    expand = trace_session._expand_session_group

    def resolve(ids, *, project_id, deadline):
        assert ids == [source.session_id]
        assert project_id == str(project.id)
        deadlines.append(deadline)
        return {
            source.session_id: {
                "project_id": str(project.id),
                "external_session_id": rid[8:],
            }
        }

    def resolve_canonical(*args, **kwargs):
        deadlines.append(kwargs["deadline"])
        return canonical(*args, **kwargs)

    def expand_group(*args, **kwargs):
        deadlines.append(kwargs["deadline"])
        return expand(*args, **kwargs)

    class Analytics:
        def execute_ch_query(self, sql, params, **kwargs):
            assert 0 < kwargs["timeout_ms"] <= 6000
            if "ids" in params:
                assert params["ids"] == (source.session_id,)
                return SimpleNamespace(
                    data=[
                        {
                            "any_id": source.session_id,
                            "survivor_id": old,
                        }
                    ]
                )
            if "canonical_id" in params:
                assert params["canonical_id"] == old
                return SimpleNamespace(data=[{"id": sid} for sid in members])
            assert params["project_id"] == str(project.id)
            assert set(params["session_group_ids"]) == members
            assert params["limit"] == 33
            return SimpleNamespace(
                data=[
                    {
                        "trace_id": first_trace,
                        "output": '"answer-1"',
                        "total_cost": 1.0,
                        "root_latency_ms": 10,
                        "total_tokens": 20,
                    },
                    {
                        "trace_id": later_trace,
                        "output": '"later answer"',
                        "total_cost": 2.0,
                        "root_latency_ms": 15,
                        "total_tokens": 30,
                    },
                ]
            )

    monkeypatch.setattr(task_sessions, "resolve_session_fields", resolve)
    monkeypatch.setattr(task_sessions, "V2AnalyticsQueryService", Analytics)
    monkeypatch.setattr(
        trace_session, "_resolve_session_ids_to_canonical", resolve_canonical
    )
    monkeypatch.setattr(trace_session, "_expand_session_group", expand_group)
    _, dataset, _, _, examples = comparison
    response = auth_client.get(
        task_url(dataset),
        {
            "row": str(examples[0].example_id),
            "runs": rid,
        },
    )
    assert response.status_code == 200
    trial = response.json()["result"]["lanes"][0]["trials"][0]
    assert trial["trace_ids"] == [first_trace, later_trace]
    assert trial["final_answer"] == "later answer"
    assert (trial["tokens"], trial["wall_ms"], trial["cost_usd"]) == (50, 25, 3.0)
    assert (trial["tool_calls"], trial["tool_errors"]) == (2, 2)
    assert [(s["trace_id"], s["id"], s["n"]) for s in trial["steps"]] == [
        (first_trace, "tool", 1),
        (first_trace, "reply", 2),
        (first_trace, "orphan", 3),
        (later_trace, "tool", 4),
        (later_trace, "reply", 5),
    ]
    assert trial["final_answer_step_n"] == 5
    assert len(trial["trace_spans"]) == 7
    assert len({(s["trace_id"], s["id"]) for s in trial["trace_spans"]}) == 7
    assert len({s["beat_id"] for s in trial["story"]}) == 5
    assert all(s["id"] != "nonmember" for s in trial["trace_spans"])
    assert len(deadlines) == 3
    assert all(d is deadlines[0] for d in deadlines)
    assert [call["project_ids"] for call in calls] == [[str(project.id)]] * 2
