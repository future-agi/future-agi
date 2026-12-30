"""Request contracts of the eval list, and what eval usage and the eval list charts
answer when TrajectDB cannot be read. What they read is in
``test_usage_and_filter_values_live``."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from model_hub.selectors import eval_list_charts, eval_usage
from model_hub.serializers.contracts import (
    EvalTemplateListChartsRequestSerializer,
    EvalTemplateListChartsResponseResultSerializer,
    LegacyEvalTemplatesRequestSerializer,
)
from model_hub.views.separate_evals import EvalTemplateListChartsView
from tracer.services.read_deadlines import ReadDeadlineExceeded
from tracer.services.trajectdb import TrajectDbConnectionError, TrajectDbError

pytestmark = pytest.mark.unit

OUT_OF_TIME = ReadDeadlineExceeded("private statement")
OUT_OF_MEMORY = TrajectDbError("private statement", code=241)
UNREACHABLE = TrajectDbConnectionError("private host")
REFUSED = TrajectDbError("private statement", code=47)


@pytest.fixture
def reads(monkeypatch):
    """Makes every statement of both readers raise ``reads.error``."""
    state = SimpleNamespace(error=None, count=0)

    class Service:
        def execute(self, *_args, **_kwargs):
            state.count += 1
            raise state.error

    for module in (eval_usage, eval_list_charts):
        monkeypatch.setattr(module, "TrajectDbQueryService", Service)
    return state


@pytest.fixture
def cached(monkeypatch):
    """The entries of the chart cache, by the end of their key."""
    entries = {}
    monkeypatch.setattr(
        eval_list_charts,
        "_cache_get",
        lambda _cache, key: next(
            (value for name, value in entries.items() if f":{name}:" in key), None
        ),
    )
    return entries


def _usage():
    now = datetime(2026, 8, 2, tzinfo=UTC)
    return eval_usage.read_eval_usage(
        organization_id=str(uuid4()),
        workspace_id=str(uuid4()),
        project_ids=[str(uuid4())],
        configured_project_ids=(),
        template_id=str(uuid4()),
        start_date=now - timedelta(days=1),
        end_date=now,
        bucket_minutes=60,
        page=0,
        page_size=25,
    )


def _charts(template_id):
    return eval_list_charts.read_eval_list_charts(
        SimpleNamespace(id=uuid4()),
        SimpleNamespace(id=uuid4(), is_default=True),
        [template_id],
    )


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (OUT_OF_TIME, "deadline_exceeded"),
        (OUT_OF_MEMORY, "deadline_exceeded"),
        (UNREACHABLE, "query_failed"),
    ],
)
def test_a_failed_usage_read_is_typed_and_not_retried(reads, error, code):
    reads.error = error

    with pytest.raises(eval_usage.EvalUsageReadError) as raised:
        _usage()

    assert raised.value.code == code
    assert raised.value.operations == ("total",)
    assert "private" not in str(raised.value)
    assert reads.count == 1


@pytest.mark.parametrize("error", [REFUSED, KeyError("application bug")])
def test_a_defect_in_a_read_is_raised_as_it_is(reads, cached, error):
    reads.error = error
    cached["stale"] = {"any": {"chart": [], "error_rate": [], "run_count": 9}}

    with pytest.raises(type(error)):
        _usage()
    with pytest.raises(type(error)):
        _charts(uuid4())


@pytest.mark.parametrize("error", [OUT_OF_TIME, OUT_OF_MEMORY])
def test_charts_out_of_budget_answer_the_last_result(reads, cached, error):
    template_id = uuid4()
    reads.error = error
    cached["stale"] = {
        str(template_id): {"chart": [], "error_rate": [], "run_count": 9}
    }

    assert _charts(template_id) == {
        "charts": cached["stale"],
        "query_complete": False,
        "query_status": "stale",
        "query_sampled": False,
        "data_stale": True,
        "query_error_code": "read_budget_exceeded",
    }


@pytest.mark.parametrize(
    ("error", "code"),
    [(OUT_OF_TIME, "read_budget_exceeded"), (UNREACHABLE, "query_failed")],
)
def test_charts_without_a_last_result_are_empty_and_degraded(
    reads, cached, error, code
):
    template_id = uuid4()
    reads.error = error

    result = _charts(template_id)

    assert result["charts"][str(template_id)]["run_count"] == 0
    assert (result["query_status"], result["query_complete"]) == ("degraded", False)
    assert result["query_error_code"] == code


def test_charts_of_too_many_templates_are_not_read(reads):
    request = SimpleNamespace(
        validated_data={"template_ids": [uuid4() for _ in range(101)]},
        organization=SimpleNamespace(id=uuid4()),
        workspace=SimpleNamespace(id=uuid4(), is_default=False),
    )

    response = EvalTemplateListChartsView.post.__wrapped__(
        EvalTemplateListChartsView(), request
    )

    assert response.status_code == 200
    assert response.data["result"] == {
        "charts": {},
        "query_complete": False,
        "query_status": "degraded",
        "query_sampled": False,
        "query_error_code": "template_limit_exceeded",
        "data_stale": False,
    }
    assert reads.count == 0


def test_list_charts_request_keeps_preexisting_list_contract():
    serializer = EvalTemplateListChartsRequestSerializer(
        data={"template_ids": [str(uuid4()) for _ in range(101)]}
    )

    assert serializer.is_valid(), serializer.errors
    assert len(serializer.validated_data["template_ids"]) == 101


def test_list_charts_response_accepts_a_sanitized_query_failure():
    serializer = EvalTemplateListChartsResponseResultSerializer(
        data={
            "charts": {},
            "query_complete": False,
            "query_status": "degraded",
            "query_sampled": False,
            "query_error_code": "query_failed",
            "data_stale": False,
        }
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["query_error_code"] == "query_failed"


@pytest.mark.parametrize(
    ("page_size", "current_page_index"), [(0, 0), (101, 0), (10, -1)]
)
def test_legacy_list_request_keeps_preexisting_integer_contract(
    page_size, current_page_index
):
    page = {"page_size": page_size, "current_page_index": current_page_index}
    serializer = LegacyEvalTemplatesRequestSerializer(data=page)

    assert serializer.is_valid(), serializer.errors
    assert page.items() <= serializer.validated_data.items()
