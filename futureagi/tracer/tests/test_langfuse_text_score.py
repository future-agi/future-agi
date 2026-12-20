"""A Langfuse score whose value is text is stored with its trace.

Categorical scores carry their category as text in ``value``. Stored as the
numeric output it failed the trace's write, so its spans were dropped too.
"""

import pytest

from integrations.transformers.langfuse_transformer import LangfuseTransformer
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.trace import Trace
from tracer.utils.langfuse_upsert import upsert_langfuse_trace

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def disable_external_mirrors(monkeypatch):
    monkeypatch.setenv("CH25_TRACE_DUAL_WRITE", "false")


def _upsert(project, payload):
    return upsert_langfuse_trace(
        assembled_trace=payload,
        transformer=LangfuseTransformer(),
        project_id=str(project.id),
        org=project.organization,
        workspace=project.workspace,
        org_id=project.organization_id,
    )


def _payload(score):
    return {
        "id": "text-score-trace",
        "name": "support turn",
        "observations": [
            {
                "id": "text-score-span",
                "type": "SPAN",
                "name": "answer",
                "startTime": "2026-01-01T00:00:00+00:00",
                "endTime": "2026-01-01T00:00:01+00:00",
            }
        ],
        "scores": [
            {
                "id": "text-score",
                "name": "outcome",
                "observationId": "text-score-span",
                **score,
            }
        ],
    }


def test_a_text_score_value_is_stored_with_its_trace(observe_project):
    payload = _payload({"value": "resolved", "dataType": "CATEGORICAL"})

    assert _upsert(observe_project, payload) == (True, 1, 1)

    trace = Trace.objects.using("default").get(
        project=observe_project, external_id="text-score-trace"
    )
    assert (
        ObservationSpan.objects.using("default")
        .filter(id="text-score-span", trace=trace)
        .exists()
    )
    eval_log = EvalLogger.objects.using("default").get(eval_id="text-score")
    assert eval_log.trace_id == trace.id
    assert eval_log.output_float is None
    assert eval_log.output_str == "resolved"


def test_a_numeric_score_value_is_still_stored_as_a_number(observe_project):
    payload = _payload({"value": 0.75, "dataType": "NUMERIC"})

    assert _upsert(observe_project, payload) == (True, 1, 1)

    eval_log = EvalLogger.objects.using("default").get(eval_id="text-score")
    assert eval_log.output_float == 0.75
    assert eval_log.output_str == ""
