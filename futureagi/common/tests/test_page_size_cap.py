"""The global page-size cap clamps oversized list requests."""

import importlib
from types import SimpleNamespace

import pytest
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from common.utils import page_limits
from common.utils.page_limits import (
    API_MAX_PAGE_SIZE,
    DEFAULT_API_MAX_PAGE_SIZE,
    clamp_page_size,
)
from common.utils.pagination import MAX_PAGE_SIZE
from tfc.utils.pagination import (
    ExtendedPageNumberPagination,
    HeavyListPagination,
    StableCursorPagination,
)

ROWS = list(range(1_000))
SMALL_CAP = 200


@pytest.fixture
def small_cap(monkeypatch):
    """A cap small enough to test with a few rows.

    ``clamp_page_size`` reads the module's value at call time; a paginator holds
    the value it was defined with.
    """
    monkeypatch.setattr(page_limits, "API_MAX_PAGE_SIZE", SMALL_CAP)
    monkeypatch.setattr(ExtendedPageNumberPagination, "max_page_size", SMALL_CAP)
    return SMALL_CAP


def _page(paginator, **query):
    request = Request(APIRequestFactory().get("/rows/", query))
    page = paginator.paginate_queryset(ROWS, request)
    return page, paginator.get_paginated_response(page).data


def test_default_cap_is_50000():
    assert DEFAULT_API_MAX_PAGE_SIZE == 50_000
    assert API_MAX_PAGE_SIZE == 50_000
    assert ExtendedPageNumberPagination.max_page_size == API_MAX_PAGE_SIZE


def test_a_page_of_a_thousand_rows_is_served_whole():
    page, data = _page(ExtendedPageNumberPagination(), limit=1_000)
    assert len(page) == 1_000
    assert data["count"] == 1_000
    assert data["next"] is None


def test_oversized_limit_is_clamped_not_refused(small_cap):
    page, data = _page(ExtendedPageNumberPagination(), limit=100_000)
    assert len(page) == small_cap
    assert data["count"] == 1_000
    assert data["total_pages"] == 5
    assert data["next"] is not None


@pytest.mark.parametrize(
    ("limit", "served"), [("50", 50), ("200", 200), ("0", 10), ("abc", 10)]
)
def test_limits_within_the_cap_are_unchanged(small_cap, limit, served):
    page, _ = _page(ExtendedPageNumberPagination(), limit=limit)
    assert len(page) == served


def test_a_paginator_may_set_its_own_cap():
    class BigPages(ExtendedPageNumberPagination):
        max_page_size = 500

    page, data = _page(BigPages(), limit=100_000)
    assert len(page) == 500
    assert data["total_pages"] == 2


@pytest.mark.parametrize(
    "view_path",
    [
        "tracer.views.observation_span.ObservationSpanView",
        "tracer.views.trace.TraceView",
        "tracer.views.trace_session.TraceSessionView",
        "model_hub.views.prompt_template.PromptHistoryExecutionViewSet",
        "agentcc.views.request_log.AgentccRequestLogViewSet",
    ],
)
def test_heavy_collection_views_clamp_oversized_limits(view_path):
    module_name, class_name = view_path.rsplit(".", 1)
    view_class = getattr(importlib.import_module(module_name), class_name)
    assert view_class.pagination_class is HeavyListPagination

    request = Request(APIRequestFactory().get("/rows/", {"limit": 1_000_000}))
    page = view_class.pagination_class().paginate_queryset(list(range(2_000)), request)

    assert len(page) == 1_000


def test_cursor_pages_keep_their_own_cap():
    assert StableCursorPagination.max_page_size == 200


def test_run_summaries_allow_at_least_the_pages_the_ui_reads():
    from simulate.views.run_test import EXECUTION_SUMMARY_MAX_PAGE_SIZE

    assert EXECUTION_SUMMARY_MAX_PAGE_SIZE >= 500
    assert EXECUTION_SUMMARY_MAX_PAGE_SIZE >= API_MAX_PAGE_SIZE


def test_annotation_queue_page_size_is_clamped(small_cap):
    from model_hub.views.annotation_queues import AnnotationQueuePagination

    paginator = AnnotationQueuePagination()
    request = SimpleNamespace(
        query_params={}, validated_query_data={"page_size": 5_000}
    )
    assert paginator.get_page_size(request) == small_cap
    request.validated_query_data = {"page_size": 25}
    assert paginator.get_page_size(request) == 25


def test_common_paginate_helper_keeps_its_lower_cap():
    assert MAX_PAGE_SIZE == 100


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, 10), ("x", 10), (0, 10), (-3, 10), (25, 25), (10_000, SMALL_CAP)],
)
def test_clamp_page_size(small_cap, value, expected):
    assert clamp_page_size(value, default=10) == expected


def test_clamp_page_size_with_an_explicit_cap():
    assert clamp_page_size(10_000, default=10, max_page_size=500) == 500
    assert clamp_page_size(None, default=1_000, max_page_size=300) == 300


@pytest.mark.parametrize(
    ("raw", "cap"),
    [
        ("50", 50),
        ("0", DEFAULT_API_MAX_PAGE_SIZE),
        ("junk", DEFAULT_API_MAX_PAGE_SIZE),
    ],
)
def test_cap_can_be_set_by_environment(monkeypatch, raw, cap):
    monkeypatch.setenv("API_MAX_PAGE_SIZE", raw)
    try:
        assert importlib.reload(page_limits).API_MAX_PAGE_SIZE == cap
    finally:
        monkeypatch.delenv("API_MAX_PAGE_SIZE")
        importlib.reload(page_limits)


def test_monitor_parse_page_params_clamps_oversized_page_size(small_cap):
    from django.http import QueryDict

    from tracer.views.monitor import _parse_page_params

    assert _parse_page_params(QueryDict("page_number=-2&page_size=5000")) == (
        0,
        small_cap,
    )
    assert _parse_page_params(QueryDict("page_number=1&page_size=0")) == (1, 1)


@pytest.mark.django_db
def test_observability_provider_and_prompt_base_template_clamp_oversized_page_size(
    small_cap,
):
    from accounts.models import Organization, User
    from model_hub.views.prompt_base_template import PromptBaseTemplateViewSet
    from tracer.views.observability_provider import ObservabilityProviderViewSet

    org = Organization.objects.create(name="Cap Org")
    user = User.objects.create_user(
        email="cap@example.com", password="pw", organization=org
    )

    req_factory = APIRequestFactory()

    obs_req = Request(req_factory.get("/tracer/observability-provider/?page_size=5000"))
    obs_req.user = user
    obs_req.organization = org
    obs_view = ObservabilityProviderViewSet()
    obs_view.request = obs_req
    obs_view.format_kwarg = None
    obs_resp = obs_view.list(obs_req)
    assert obs_resp.status_code == 200
    assert obs_resp.data["result"]["metadata"]["page_size"] == small_cap

    pbt_req = Request(
        req_factory.get("/model_hub/prompt-base-templates/?page_size=5000")
    )
    pbt_req.user = user
    pbt_req.organization = org
    pbt_view = PromptBaseTemplateViewSet()
    pbt_view.request = pbt_req
    pbt_view.format_kwarg = None
    with pytest.MonkeyPatch.context() as mp:
        from model_hub.models.prompt_base_template import PromptBaseTemplate

        rows = [
            PromptBaseTemplate(
                name=f"tpl-{i:03d}",
                category="general",
                organization=org,
                created_by=user,
            )
            for i in range(small_cap + 5)
        ]
        PromptBaseTemplate.objects.bulk_create(rows)
        mp.setattr(
            pbt_view,
            "get_queryset",
            lambda: PromptBaseTemplate.objects.filter(organization=org),
        )
        pbt_resp = pbt_view.list(pbt_req)
    assert pbt_resp.status_code == 200
    pbt_data = pbt_resp.data.get("result", pbt_resp.data)
    assert len(pbt_data["data"]) == small_cap


@pytest.mark.django_db
@pytest.mark.parametrize("param", ["limit", "page_size"])
def test_annotation_queue_items_are_served_in_one_page_of_a_thousand(
    auth_client, organization, workspace, user, param
):
    from model_hub.tests.test_annotation_export_batch_cap import _build_dataset_queue

    seed = _build_dataset_queue(
        organization=organization,
        workspace=workspace,
        user=user,
        n_rows=205,
        cells_per_row=1,
    )

    response = auth_client.get(
        f"/model-hub/annotation-queues/{seed['queue'].id}/items/", {param: 1_000}
    )

    assert response.status_code == 200, response.data
    assert response.data["count"] == 205
    assert len(response.data["results"]) == 205


@pytest.mark.django_db
def test_simulation_lists_answer_a_limit_above_5000(
    auth_client, organization, workspace
):
    from simulate.models import TestExecution
    from simulate.models.run_test import RunTest

    run = RunTest.objects.create(
        name="Large page run", organization=organization, workspace=workspace
    )
    execution = TestExecution.objects.create(
        run_test=run, status=TestExecution.ExecutionStatus.COMPLETED
    )
    for url in (
        "/simulate/agent-definitions/",
        "/simulate/scenarios/",
        "/simulate/api/test-executions/",
        "/simulate/api/call-executions/",
        f"/simulate/test-executions/{execution.id}/",
    ):
        response = auth_client.get(url, {"limit": 6_000})
        assert response.status_code == 200, (url, response.content[:300])
