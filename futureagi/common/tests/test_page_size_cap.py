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

ROWS = list(range(1_000))


def _page(paginator, **query):
    request = Request(APIRequestFactory().get("/rows/", query))
    page = paginator.paginate_queryset(ROWS, request)
    return page, paginator.get_paginated_response(page).data


def test_default_cap_is_200():
    assert DEFAULT_API_MAX_PAGE_SIZE == 200
    assert API_MAX_PAGE_SIZE == 200
    assert ExtendedPageNumberPagination.max_page_size == API_MAX_PAGE_SIZE


def test_oversized_limit_is_clamped_not_refused():
    page, data = _page(ExtendedPageNumberPagination(), limit=100_000)
    assert len(page) == 200
    assert data["count"] == 1_000
    assert data["total_pages"] == 5
    assert data["next"] is not None


@pytest.mark.parametrize(
    ("limit", "served"), [("50", 50), ("200", 200), ("0", 10), ("abc", 10)]
)
def test_limits_within_the_cap_are_unchanged(limit, served):
    page, _ = _page(ExtendedPageNumberPagination(), limit=limit)
    assert len(page) == served


def test_a_paginator_may_raise_its_own_cap():
    class BigPages(ExtendedPageNumberPagination):
        max_page_size = 500

    page, data = _page(BigPages(), limit=100_000)
    assert len(page) == 500
    assert data["total_pages"] == 2


def test_run_summaries_keep_their_explicit_cap():
    from simulate.views.run_test import EXECUTION_SUMMARY_MAX_PAGE_SIZE

    assert EXECUTION_SUMMARY_MAX_PAGE_SIZE == 500


def test_annotation_queue_page_size_is_clamped():
    from model_hub.views.annotation_queues import AnnotationQueuePagination

    paginator = AnnotationQueuePagination()
    request = SimpleNamespace(
        query_params={}, validated_query_data={"page_size": 5_000}
    )
    assert paginator.get_page_size(request) == 200
    request.validated_query_data = {"page_size": 25}
    assert paginator.get_page_size(request) == 25


def test_common_paginate_helper_keeps_its_lower_cap():
    assert MAX_PAGE_SIZE == 100


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, 10), ("x", 10), (0, 10), (-3, 10), (25, 25), (10_000, 200)],
)
def test_clamp_page_size(value, expected):
    assert clamp_page_size(value, default=10) == expected


def test_clamp_page_size_with_an_explicit_cap():
    assert clamp_page_size(10_000, default=10, max_page_size=500) == 500
    assert clamp_page_size(None, default=1_000, max_page_size=300) == 300


@pytest.mark.parametrize(("raw", "cap"), [("50", 50), ("0", 200), ("junk", 200)])
def test_cap_can_be_set_by_environment(monkeypatch, raw, cap):
    monkeypatch.setenv("API_MAX_PAGE_SIZE", raw)
    try:
        assert importlib.reload(page_limits).API_MAX_PAGE_SIZE == cap
    finally:
        monkeypatch.delenv("API_MAX_PAGE_SIZE")
        importlib.reload(page_limits)
