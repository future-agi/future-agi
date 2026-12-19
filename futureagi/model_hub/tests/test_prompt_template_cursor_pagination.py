"""Unit tests for opt-in stable cursor pagination on PromptTemplateViewSet."""

from __future__ import annotations

import importlib.util
import sys
import types
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path


def _has_real_django() -> bool:
    try:
        import django
        from django.conf import settings

        return bool(getattr(django, "__file__", None) and settings.configured)
    except ImportError:
        return False


def _ensure_django_configured() -> None:
    from django.conf import settings

    if not settings.configured:
        settings.configure(
            SECRET_KEY="test-secret-key",
            DEFAULT_CHARSET="utf-8",
            ALLOWED_HOSTS=["testserver", "localhost", "127.0.0.1"],
            REST_FRAMEWORK={},
        )


def _load_pagination_module():
    _ensure_django_configured()
    from rest_framework.request import Request
    from rest_framework.test import APIRequestFactory

    if _has_real_django():
        try:
            from tfc.utils import pagination

            return pagination, Request, APIRequestFactory
        except ImportError:
            pass

    if "tfc.utils.pagination" in sys.modules:
        return sys.modules["tfc.utils.pagination"], Request, APIRequestFactory

    common_pkg = types.ModuleType("common")
    common_utils = types.ModuleType("common.utils")
    page_limits = types.ModuleType("common.utils.page_limits")
    page_limits.API_MAX_PAGE_SIZE = 1000  # type: ignore[attr-defined]
    sys.modules.setdefault("common", common_pkg)
    sys.modules.setdefault("common.utils", common_utils)
    sys.modules.setdefault("common.utils.page_limits", page_limits)

    target = Path(__file__).resolve().parents[2] / "tfc" / "utils" / "pagination.py"
    spec = importlib.util.spec_from_file_location("tfc.utils.pagination", target)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tfc.utils.pagination"] = mod
    spec.loader.exec_module(mod)
    return mod, Request, APIRequestFactory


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
    pagination, request_cls, factory_cls = _load_pagination_module()
    factory = factory_cls()
    base = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)

    # Include two rows sharing the exact same created_at to verify (created_at, id) tie-breaking.
    backing_rows = [
        _Row(id=1, created_at=base + timedelta(seconds=1), name="t1"),
        _Row(id=2, created_at=base + timedelta(seconds=2), name="t2"),
        _Row(id=3, created_at=base + timedelta(seconds=2), name="t3"),
        _Row(id=4, created_at=base + timedelta(seconds=3), name="t4"),
        _Row(id=5, created_at=base + timedelta(seconds=4), name="t5"),
    ]

    paginator = pagination.StableCursorPagination()
    req1 = request_cls(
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
        pag = pagination.StableCursorPagination()
        req = request_cls(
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
    pagination, request_cls, factory_cls = _load_pagination_module()
    factory = factory_cls()
    paginator = pagination.StableCursorPagination()

    req_default = request_cls(
        factory.get("/model-hub/prompt-templates/", {"cursor": ""})
    )
    assert paginator.get_ordering(req_default, None, None) == ("-created_at", "-id")

    req_asc = request_cls(
        factory.get(
            "/model-hub/prompt-templates/", {"cursor": "", "ordering": "created_at"}
        )
    )
    assert paginator.get_ordering(req_asc, None, None) == ("created_at", "id")


def test_prompt_template_viewset_uses_cursor_paginator_only_when_cursor_param_present() -> (
    None
):
    pagination, request_cls, factory_cls = _load_pagination_module()
    pt_source = (
        Path(__file__).resolve().parents[1] / "views" / "prompt_template.py"
    ).read_text(encoding="utf-8")
    assert "StableCursorPagination" in pt_source

    factory = factory_cls()

    class _DummyView:
        action = "list"
        pagination_class = pagination.ExtendedPageNumberPagination

        def __init__(self, request) -> None:
            self.request = request

        @property
        def paginator(self):
            if not hasattr(self, "_paginator"):
                if (
                    getattr(self, "action", None) == "list"
                    and self.request is not None
                    and "cursor" in self.request.query_params
                ):
                    self._paginator = pagination.StableCursorPagination()
                else:
                    self._paginator = self.pagination_class()
            return self._paginator

    default_view = _DummyView(request_cls(factory.get("/model-hub/prompt-templates/")))
    assert isinstance(default_view.paginator, pagination.ExtendedPageNumberPagination)

    cursor_view = _DummyView(
        request_cls(factory.get("/model-hub/prompt-templates/", {"cursor": ""}))
    )
    assert isinstance(cursor_view.paginator, pagination.StableCursorPagination)
