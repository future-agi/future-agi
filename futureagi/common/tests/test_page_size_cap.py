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
from tfc.utils.pagination import ExtendedPageNumberPagination

ROWS = list(range(2_500))


def _page(paginator, **query):
    request = Request(APIRequestFactory().get("/rows/", query))
    page = paginator.paginate_queryset(ROWS, request)
    return page, paginator.get_paginated_response(page).data


def test_default_cap_is_1000():
    assert DEFAULT_API_MAX_PAGE_SIZE == 1_000
    assert API_MAX_PAGE_SIZE == 1_000
    assert ExtendedPageNumberPagination.max_page_size == API_MAX_PAGE_SIZE


def test_oversized_limit_is_clamped_not_refused():
    page, data = _page(ExtendedPageNumberPagination(), limit=100_000)
    assert len(page) == 1_000
    assert data["count"] == 2_500
    assert data["total_pages"] == 3
    assert data["next"] is not None


@pytest.mark.parametrize(
    ("limit", "served"),
    [("50", 50), ("500", 500), ("1000", 1_000), ("0", 10), ("abc", 10)],
)
def test_limits_within_the_cap_are_unchanged(limit, served):
    page, _ = _page(ExtendedPageNumberPagination(), limit=limit)
    assert len(page) == served


def test_a_paginator_may_raise_its_own_cap():
    class BigPages(ExtendedPageNumberPagination):
        max_page_size = 2_000

    page, data = _page(BigPages(), limit=100_000)
    assert len(page) == 2_000
    assert data["total_pages"] == 2


def test_run_summaries_are_not_capped_below_the_default():
    from simulate.views.run_test import EXECUTION_SUMMARY_MAX_PAGE_SIZE

    assert EXECUTION_SUMMARY_MAX_PAGE_SIZE == DEFAULT_API_MAX_PAGE_SIZE


def test_annotation_queue_page_size_is_clamped():
    from model_hub.views.annotation_queues import AnnotationQueuePagination

    paginator = AnnotationQueuePagination()
    request = SimpleNamespace(
        query_params={}, validated_query_data={"page_size": 5_000}
    )
    assert paginator.get_page_size(request) == 1_000
    request.validated_query_data = {"page_size": 25}
    assert paginator.get_page_size(request) == 25


def test_common_paginate_helper_keeps_its_lower_cap():
    assert MAX_PAGE_SIZE == 100


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, 10), ("x", 10), (0, 10), (-3, 10), (25, 25), (10_000, 1_000)],
)
def test_clamp_page_size(value, expected):
    assert clamp_page_size(value, default=10) == expected


def test_clamp_page_size_with_an_explicit_cap():
    assert clamp_page_size(10_000, default=10, max_page_size=500) == 500
    assert clamp_page_size(None, default=1_000, max_page_size=300) == 300


@pytest.mark.parametrize(("raw", "cap"), [("50", 50), ("0", 1_000), ("junk", 1_000)])
def test_cap_can_be_set_by_environment(monkeypatch, raw, cap):
    monkeypatch.setenv("API_MAX_PAGE_SIZE", raw)
    try:
        assert importlib.reload(page_limits).API_MAX_PAGE_SIZE == cap
    finally:
        monkeypatch.delenv("API_MAX_PAGE_SIZE")
        importlib.reload(page_limits)


def test_monitor_parse_page_params_clamps_oversized_page_size():
    from django.http import QueryDict

    from tracer.views.monitor import _parse_page_params

    assert _parse_page_params(QueryDict("page_number=-2&page_size=5000")) == (
        0,
        API_MAX_PAGE_SIZE,
    )
    assert _parse_page_params(QueryDict("page_number=1&page_size=0")) == (1, 1)


@pytest.mark.django_db
def test_observability_provider_and_prompt_base_template_clamp_oversized_page_size():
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
    assert obs_resp.data["result"]["metadata"]["page_size"] == API_MAX_PAGE_SIZE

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
            for i in range(API_MAX_PAGE_SIZE + 5)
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
    assert len(pbt_data["data"]) == API_MAX_PAGE_SIZE
