"""Trace and span detail list the project's own evals only.

A Why re-score scores the sampled spans with two pinned copies of an eval.
Those copies hold results on the same spans as the project's evals, and the
detail endpoints leave them out, as the span list and session detail do.

The spans and eval results are stored in TrajectDB; Postgres scope, the views
and the readers run for real.
"""

import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger
from tracer.models.why import RESCORE_CONFIG_KEY
from tracer.services.trajectdb.query_builders.evals import EVAL_TABLE
from tracer.tests._stored_copies import StoredCopies
from tracer.tests._tdb_seed import seed_eval_loggers
from tracer.tests.test_detail_identity_collision import STARTED, _copy


def _bound_config_ids(stored):
    """The eval config ids of every eval read, one sorted list per read."""
    return [
        sorted(params["config_ids"])
        for sql, params in stored.calls
        if f"FROM {EVAL_TABLE} " in sql
    ]


def _eval_row(config, trace_id, output_float):
    return EvalLogger(
        trace_id=trace_id,
        observation_span_id="root",
        custom_eval_config=config,
        output_float=output_float,
        eval_explanation="",
        status="completed",
        target_type="span",
        created_at=STARTED,
    )


@pytest.fixture
def rescored_span(observe_project, eval_template, monkeypatch):
    """A span scored by two project evals and by both copies of a re-score."""
    eval_template.config = {"output": "score"}
    eval_template.save(update_fields=["config"])

    def config(name, value):
        return CustomEvalConfig.objects.create(
            name=name,
            project=observe_project,
            eval_template=eval_template,
            config=value,
        )

    own = [
        config("Helpfulness", {"threshold": 0.8}),
        # An eval with no stored config is still one of the project's evals.
        config("Tone", None),
    ]
    copies = [
        config(
            f"Helpfulness · {side} v{version} · re-score 1a2b3c4d",
            {"threshold": 0.8, RESCORE_CONFIG_KEY: {"side": side}},
        )
        for side, version in (("old", 1), ("new", 2))
    ]
    trace_id = str(uuid.uuid4())
    seed_eval_loggers(
        [_eval_row(eval_config, trace_id, 0.9) for eval_config in own]
        + [_eval_row(eval_config, trace_id, 0.1) for eval_config in copies]
    )
    return SimpleNamespace(
        trace_id=trace_id,
        stored=StoredCopies(
            monkeypatch,
            [_copy(observe_project, trace_id, "root", version=1, kind="llm")],
        ),
        own_ids=sorted(str(eval_config.id) for eval_config in own),
    )


@pytest.mark.django_db
def test_trace_detail_leaves_out_rescore_copies(auth_client, rescored_span):
    response = auth_client.get(f"/tracer/trace/{rescored_span.trace_id}/")

    assert response.status_code == status.HTTP_200_OK, response.data
    assert _bound_config_ids(rescored_span.stored) == [rescored_span.own_ids]
    (root,) = response.data["result"]["observation_spans"]
    scores = {row["eval_config_id"]: row["score"] for row in root["eval_scores"]}
    assert scores == dict.fromkeys(rescored_span.own_ids, 90.0)
    assert len(root["eval_scores"]) == len(rescored_span.own_ids)
    assert len(root["eval_rollup"]["evals"]) == len(rescored_span.own_ids)


@pytest.mark.django_db
def test_span_detail_leaves_out_rescore_copies(auth_client, rescored_span):
    response = auth_client.get("/tracer/observation-span/root/")

    assert response.status_code == status.HTTP_200_OK, response.data
    assert _bound_config_ids(rescored_span.stored) == [rescored_span.own_ids]
    metrics = response.data["result"]["evals_metrics"]
    assert {key: row["score"] for key, row in metrics.items()} == {
        f"{config_id}**root": 90.0 for config_id in rescored_span.own_ids
    }
    assert {row["name"] for row in metrics.values()} == {"Helpfulness", "Tone"}
