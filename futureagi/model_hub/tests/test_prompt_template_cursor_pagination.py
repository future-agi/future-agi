"""Unit tests for opt-in stable cursor pagination on PromptTemplateViewSet."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from model_hub.serializers.prompt_requests import PromptTemplateListQuerySerializer
from model_hub.views.prompt_template import PromptTemplateViewSet
from tfc.utils.pagination import ExtendedPageNumberPagination, StableCursorPagination


@dataclass(frozen=True)
class _Row:
    id: int
    created_at: datetime
    name: str


class _FakeQuerySet:
    """Minimal queryset supporting order_by(), filter() on gt/lt/exact, and slicing."""

    def __init__(self, rows: list[_Row]) -> None:
        self._rows = list(rows)

    def order_by(self, *fields: str) -> _FakeQuerySet:
        rows = list(self._rows)
        for field in reversed(fields):
            reverse = field.startswith("-")
            attr = field.lstrip("-")
            rows.sort(key=lambda r: getattr(r, attr), reverse=reverse)
        return _FakeQuerySet(rows)

    def filter(self, *args, **kwargs) -> _FakeQuerySet:
        rows = list(self._rows)
        for arg in args:
            rows = [r for r in rows if self._match_q(r, arg)]
        for key, val in kwargs.items():
            rows = [r for r in rows if self._match_kw(r, key, val)]
        return _FakeQuerySet(rows)

    @classmethod
    def _match_q(cls, row: _Row, q_obj) -> bool:
        connector = getattr(q_obj, "connector", "AND")
        results = []
        for child in getattr(q_obj, "children", []):
            if isinstance(child, tuple):
                results.append(cls._match_kw(row, child[0], child[1]))
            else:
                results.append(cls._match_q(row, child))
        matched = all(results) if connector == "AND" else any(results)
        return not matched if getattr(q_obj, "negated", False) else matched

    @staticmethod
    def _match_kw(row: _Row, key: str, val) -> bool:
        if key.endswith("__gt"):
            attr = key[:-4]
            return str(getattr(row, attr)) > str(val)
        if key.endswith("__lt"):
            attr = key[:-4]
            return str(getattr(row, attr)) < str(val)
        return str(getattr(row, key)) == str(val)

    def __getitem__(self, item):
        return self._rows[item]

    def __iter__(self):
        return iter(self._rows)

    def __len__(self) -> int:
        return len(self._rows)


def test_stable_cursor_pagination_avoids_duplicates_and_gaps_during_inserts() -> None:
    factory = APIRequestFactory()
    base = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)

    # Include two rows sharing the exact same created_at to verify (created_at, id) tie-breaking.
    backing_rows = [
        _Row(id=1, created_at=base + timedelta(seconds=1), name="t1"),
        _Row(id=2, created_at=base + timedelta(seconds=2), name="t2"),
        _Row(id=3, created_at=base + timedelta(seconds=2), name="t3"),
        _Row(id=4, created_at=base + timedelta(seconds=3), name="t4"),
        _Row(id=5, created_at=base + timedelta(seconds=4), name="t5"),
    ]

    paginator = StableCursorPagination()
    req1 = Request(
        factory.get("/model-hub/prompt-templates/", {"cursor": "", "limit": "2"})
    )
    page1 = paginator.paginate_queryset(_FakeQuerySet(backing_rows), req1)
    assert page1 is not None
    resp1 = paginator.get_paginated_response([r.name for r in page1])
    assert resp1.data["results"] == ["t5", "t4"]
    next_cursor = resp1.data["next_cursor"]
    assert isinstance(next_cursor, str) and next_cursor

    # Insert a brand-new template while the caller is paging; cursor pagination must not repeat t4.
    backing_rows.append(
        _Row(id=6, created_at=base + timedelta(seconds=5), name="t6-new")
    )

    seen = list(resp1.data["results"])
    cursor = next_cursor
    while cursor:
        pag = StableCursorPagination()
        req = Request(
            factory.get(
                "/model-hub/prompt-templates/", {"cursor": cursor, "limit": "2"}
            )
        )
        page = pag.paginate_queryset(_FakeQuerySet(backing_rows), req)
        assert page is not None
        resp = pag.get_paginated_response([r.name for r in page])
        seen.extend(resp.data["results"])
        cursor = resp.data["next_cursor"]

    assert seen == ["t5", "t4", "t3", "t2", "t1"]


def test_stable_cursor_pagination_supports_ascending_ordering_with_id_tiebreak() -> (
    None
):
    factory = APIRequestFactory()
    paginator = StableCursorPagination()

    req_default = Request(factory.get("/model-hub/prompt-templates/", {"cursor": ""}))
    assert paginator.get_ordering(req_default, None, None) == ("-created_at", "-id")

    req_asc = Request(
        factory.get(
            "/model-hub/prompt-templates/", {"cursor": "", "ordering": "created_at"}
        )
    )
    assert paginator.get_ordering(req_asc, None, None) == ("created_at", "id")


def test_prompt_template_viewset_uses_cursor_paginator_only_when_cursor_param_present() -> (
    None
):
    factory = APIRequestFactory()

    # Query serializer used by @validated_request on PromptTemplateViewSet.list() accepts cursor queries.
    query_serializer = PromptTemplateListQuerySerializer(
        data={"cursor": "", "ordering": "created_at", "limit": "2"}
    )
    assert query_serializer.is_valid(), query_serializer.errors

    default_view = PromptTemplateViewSet()
    default_view.action = "list"
    default_view.request = Request(factory.get("/model-hub/prompt-templates/"))
    assert isinstance(default_view.paginator, ExtendedPageNumberPagination)

    cursor_view = PromptTemplateViewSet()
    cursor_view.action = "list"
    cursor_view.request = Request(
        factory.get("/model-hub/prompt-templates/", {"cursor": ""})
    )
    assert isinstance(cursor_view.paginator, StableCursorPagination)
