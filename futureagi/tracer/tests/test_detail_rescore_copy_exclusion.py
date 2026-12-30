"""Trace and span detail list the project's own evals only.

A Why re-score scores the sampled spans with two pinned copies of an eval.
Those copies hold results on the same spans as the project's evals, and the
detail endpoints leave them out, as the span list and session detail do.

The ClickHouse row layer is faked; Postgres scope, the views and the bounded
readers run for real.
"""

import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.why import RESCORE_CONFIG_KEY
from tracer.tests.test_detail_identity_collision import (
    STARTED,
    _copy,
    _PhysicalCopies,
)


class _ScoredSpans(_PhysicalCopies):
    """Physical spans whose eval read honours the config ids the reader binds."""

    def __init__(self, rows, eval_rows):
        super().__init__(rows)
        self.eval_rows = eval_rows

    def execute_ch_query(self, query, params, *, timeout_ms, settings):
        if "latest_trace_evals" not in query:
            return super().execute_ch_query(
                query, params, timeout_ms=timeout_ms, settings=settings
            )
        self.calls.append((query, params))
        bound = params["detail_eval_config_ids"]
        return SimpleNamespace(
            data=[row for row in self.eval_rows if row["eval_config_id"] in bound]
        )

    def bound_config_ids(self):
        """The eval config ids of every eval read, one sorted list per read."""
        return [
            sorted(params["detail_eval_config_ids"])
            for query, params in self.calls
            if "latest_trace_evals" in query
        ]


def _eval_row(config, output_float):
    return {
        "span_id": "root",
        "eval_config_id": str(config.id),
        "output_float": output_float,
        "output_bool": None,
        "output_str": None,
        "output_str_list": None,
        "eval_explanation": "",
        "error": 0,
        "error_message": None,
        "status": "completed",
        "skipped_reason": None,
        "created_at": STARTED,
        "target_type": "span",
        "log_id": str(uuid.uuid4()),
    }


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
    analytics = _ScoredSpans(
        [_copy(observe_project, trace_id, "root", version=1, kind="llm")],
        [_eval_row(eval_config, 0.9) for eval_config in own]
        + [_eval_row(eval_config, 0.1) for eval_config in copies],
    )
    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", lambda: analytics)
    monkeypatch.setattr(
        "tracer.views.observation_span.V2AnalyticsQueryService", lambda: analytics
    )
    return SimpleNamespace(
        trace_id=trace_id,
        analytics=analytics,
        own_ids=sorted(str(eval_config.id) for eval_config in own),
    )


@pytest.mark.django_db
def test_trace_detail_leaves_out_rescore_copies(auth_client, rescored_span):
    response = auth_client.get(f"/tracer/trace/{rescored_span.trace_id}/")

    assert response.status_code == status.HTTP_200_OK, response.data
    assert rescored_span.analytics.bound_config_ids() == [rescored_span.own_ids]
    (root,) = response.data["result"]["observation_spans"]
    scores = {row["eval_config_id"]: row["score"] for row in root["eval_scores"]}
    assert scores == dict.fromkeys(rescored_span.own_ids, 90.0)
    assert len(root["eval_scores"]) == len(rescored_span.own_ids)
    assert len(root["eval_rollup"]["evals"]) == len(rescored_span.own_ids)


@pytest.mark.django_db
def test_span_detail_leaves_out_rescore_copies(auth_client, rescored_span):
    response = auth_client.get("/tracer/observation-span/root/")

    assert response.status_code == status.HTTP_200_OK, response.data
    assert rescored_span.analytics.bound_config_ids() == [rescored_span.own_ids]
    metrics = response.data["result"]["evals_metrics"]
    assert {key: row["score"] for key, row in metrics.items()} == {
        f"{config_id}**root": 90.0 for config_id in rescored_span.own_ids
    }
    assert {row["name"] for row in metrics.values()} == {"Helpfulness", "Tone"}
