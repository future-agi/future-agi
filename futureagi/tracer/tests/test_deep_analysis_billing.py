"""The analysis of one trace is billed when its result is stored."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tracer.tasks import error_analysis

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]

TRACE = "5b5b3f0e-6d5b-4bb7-9b57-5a3f4d9f2f10"


@pytest.fixture
def analyze(project, monkeypatch):
    """Runs the analysis; gives its answer, the usage events and the refund."""

    def run(analysis_id):
        events: list = []
        agent = MagicMock(cost={"total_cost": 0.02})
        agent.summarize.return_value = {"errors": [], "analysis_id": analysis_id}
        reader = MagicMock()
        reader.root_ids_by_trace_ids.return_value = {TRACE: "root"}
        opened = MagicMock()
        opened.__enter__.return_value = reader
        monkeypatch.setattr("ee.usage.services.emitter.emit", events.append)
        monkeypatch.setattr(
            "ee.usage.services.metering.check_usage",
            lambda *args, **kwargs: SimpleNamespace(allowed=True),
        )
        with (
            patch(
                "ee.agenthub.traceerroragent.traceerror.TraceErrorAnalysisAgent",
                return_value=agent,
            ),
            patch("tracer.services.trajectdb.span_reader.get_reader", return_value=opened),
            patch.object(error_analysis, "close_old_connections"),
            patch(
                "ee.usage.utils.usage_entries.log_and_deduct_cost_for_api_request",
                return_value=MagicMock(),
            ),
            patch("ee.usage.utils.usage_entries.refund_cost_for_api_call") as refund,
        ):
            answer = error_analysis.analyze_single_trace(
                TRACE, "task", ingest_embeddings=False, project_id=str(project.id)
            )
        return answer, events, refund

    return run


def test_a_stored_analysis_is_one_event(analyze):
    answer, events, refund = analyze("stored")

    assert answer["success"] is True
    assert [event.event_type for event in events] == ["trace_error_analysis"]
    refund.assert_not_called()


def test_an_analysis_that_could_not_be_stored_is_refunded_and_not_billed(analyze):
    answer, events, refund = analyze(None)

    assert answer["success"] is False
    assert events == []
    refund.assert_called_once()
