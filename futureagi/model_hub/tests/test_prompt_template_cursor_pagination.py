"""Unit and API tests for opt-in cursor pagination on PromptTemplateViewSet."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from conftest import WorkspaceAwareAPIClient
from model_hub.models.run_prompt import PromptTemplate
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


def _create_prompt_template(
    organization: Organization,
    workspace: Workspace,
    name: str,
    created_at: datetime,
) -> PromptTemplate:
    template = PromptTemplate.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
    )
    PromptTemplate.no_workspace_objects.filter(pk=template.pk).update(
        created_at=created_at
    )
    template.refresh_from_db()
    return template


def test_stable_cursor_pagination_avoids_duplicates_and_gaps_during_inserts() -> None:
    factory = APIRequestFactory()
    base = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)

    # Include two rows sharing the exact same created_at to verify tie handling.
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
    assert isinstance(next_cursor, str) and next_cursor.startswith("desc.")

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


def test_stable_cursor_pagination_preserves_ascending_direction_in_bare_tokens() -> (
    None
):
    factory = APIRequestFactory()
    base = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    backing_rows = [
        _Row(id=1, created_at=base + timedelta(seconds=1), name="t1"),
        _Row(id=2, created_at=base + timedelta(seconds=2), name="t2"),
        _Row(id=3, created_at=base + timedelta(seconds=3), name="t3"),
        _Row(id=4, created_at=base + timedelta(seconds=4), name="t4"),
        _Row(id=5, created_at=base + timedelta(seconds=5), name="t5"),
    ]

    paginator = StableCursorPagination()
    req1 = Request(
        factory.get(
            "/model-hub/prompt-templates/",
            {"cursor": "", "ordering": "created_at", "limit": "2"},
        )
    )
    page1 = paginator.paginate_queryset(_FakeQuerySet(backing_rows), req1)
    assert page1 is not None
    resp1 = paginator.get_paginated_response([r.name for r in page1])
    assert resp1.data["results"] == ["t1", "t2"]
    cursor = resp1.data["next_cursor"]
    assert isinstance(cursor, str) and cursor.startswith("asc.")

    # Subsequent requests omit ordering=; the bare token preserves ascending direction.
    seen = list(resp1.data["results"])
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

    assert seen == ["t1", "t2", "t3", "t4", "t5"]


def test_stable_cursor_pagination_rejects_mismatched_unsupported_and_malformed_inputs() -> (
    None
):
    factory = APIRequestFactory()
    base = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    rows = [
        _Row(id=1, created_at=base + timedelta(seconds=1), name="t1"),
        _Row(id=2, created_at=base + timedelta(seconds=2), name="t2"),
        _Row(id=3, created_at=base + timedelta(seconds=3), name="t3"),
    ]

    paginator = StableCursorPagination()
    req_asc = Request(
        factory.get(
            "/model-hub/prompt-templates/",
            {"cursor": "", "ordering": "created_at", "limit": "1"},
        )
    )
    page1 = paginator.paginate_queryset(_FakeQuerySet(rows), req_asc)
    assert page1 is not None
    asc_token = paginator.get_paginated_response([r.name for r in page1]).data[
        "next_cursor"
    ]
    assert isinstance(asc_token, str) and asc_token.startswith("asc.")

    with pytest.raises(ValidationError):
        StableCursorPagination().paginate_queryset(
            _FakeQuerySet(rows),
            Request(
                factory.get(
                    "/model-hub/prompt-templates/",
                    {"cursor": asc_token, "ordering": "-created_at", "limit": "1"},
                )
            ),
        )

    with pytest.raises(ValidationError):
        StableCursorPagination().paginate_queryset(
            _FakeQuerySet(rows),
            Request(
                factory.get(
                    "/model-hub/prompt-templates/",
                    {"cursor": "", "ordering": "name", "limit": "2"},
                )
            ),
        )

    for bad_cursor in ("not-a-cursor", "asc.!!!not-base64!!!", "sideways.cD0x"):
        with pytest.raises(ValidationError):
            StableCursorPagination().paginate_queryset(
                _FakeQuerySet(rows),
                Request(
                    factory.get(
                        "/model-hub/prompt-templates/",
                        {"cursor": bad_cursor, "limit": "2"},
                    )
                ),
            )


def test_prompt_template_viewset_uses_cursor_paginator_only_when_cursor_param_present() -> (
    None
):
    factory = APIRequestFactory()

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


@pytest.mark.django_db
def test_prompt_template_list_endpoint_cursor_round_trip_and_tenant_isolation(
    organization, workspace, user
) -> None:
    base = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)

    # Tenant 1 templates (includes equal created_at tie on t2/t3).
    created_templates = [
        _create_prompt_template(organization, workspace, name, ts)
        for name, ts in (
            ("t1", base + timedelta(seconds=1)),
            ("t2", base + timedelta(seconds=2)),
            ("t3", base + timedelta(seconds=2)),
            ("t4", base + timedelta(seconds=3)),
            ("t5", base + timedelta(seconds=4)),
        )
    ]
    tied_asc = sorted(created_templates[1:3], key=lambda t: t.id)
    expected_asc = ["t1", tied_asc[0].name, tied_asc[1].name, "t4", "t5"]

    # Second org + second workspace in same org: none of these rows may appear.
    other_org = Organization.objects.create(name="Cursor Isolation Other Org")
    other_org_workspace = Workspace.objects.create(
        name="Cursor Isolation Other Org WS",
        organization=other_org,
        is_default=True,
        is_active=True,
    )
    same_org_other_workspace = Workspace.objects.create(
        name="Cursor Isolation Same Org Other WS",
        organization=organization,
        is_default=False,
        is_active=True,
    )
    _create_prompt_template(
        other_org, other_org_workspace, "other-org-secret", base + timedelta(seconds=6)
    )
    _create_prompt_template(
        organization,
        same_org_other_workspace,
        "other-ws-secret",
        base + timedelta(seconds=7),
    )

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    try:
        # 1. Ascending bare-token round-trip (subsequent pages omit ordering=).
        asc_resp = client.get(
            "/model-hub/prompt-templates/",
            {"cursor": "", "ordering": "created_at", "limit": "2"},
        )
        assert asc_resp.status_code == status.HTTP_200_OK
        asc_seen = [row["name"] for row in asc_resp.data["results"]]
        asc_first_cursor = asc_resp.data["next_cursor"]
        assert isinstance(asc_first_cursor, str) and asc_first_cursor.startswith("asc.")

        cursor = asc_first_cursor
        while cursor:
            page_resp = client.get(
                "/model-hub/prompt-templates/", {"cursor": cursor, "limit": "2"}
            )
            assert page_resp.status_code == status.HTTP_200_OK
            asc_seen.extend(row["name"] for row in page_resp.data["results"])
            cursor = page_resp.data["next_cursor"]

        assert asc_seen == expected_asc
        assert "other-org-secret" not in asc_seen
        assert "other-ws-secret" not in asc_seen

        # 2. Descending bare-token round-trip (default ordering, zero duplicates or gaps).
        desc_resp = client.get(
            "/model-hub/prompt-templates/", {"cursor": "", "limit": "2"}
        )
        assert desc_resp.status_code == status.HTTP_200_OK
        desc_seen = [row["name"] for row in desc_resp.data["results"]]
        cursor = desc_resp.data["next_cursor"]
        assert isinstance(cursor, str) and cursor.startswith("desc.")
        while cursor:
            page_resp = client.get(
                "/model-hub/prompt-templates/", {"cursor": cursor, "limit": "2"}
            )
            assert page_resp.status_code == status.HTTP_200_OK
            desc_seen.extend(row["name"] for row in page_resp.data["results"])
            cursor = page_resp.data["next_cursor"]

        assert desc_seen == list(reversed(expected_asc))
        assert len(desc_seen) == len(set(desc_seen))

        # 3. 400 on ordering mismatch, unsupported ordering, and malformed cursor.
        mismatch_resp = client.get(
            "/model-hub/prompt-templates/",
            {"cursor": asc_first_cursor, "ordering": "-created_at", "limit": "2"},
        )
        assert mismatch_resp.status_code == status.HTTP_400_BAD_REQUEST

        unsupported_resp = client.get(
            "/model-hub/prompt-templates/",
            {"cursor": "", "ordering": "name", "limit": "2"},
        )
        assert unsupported_resp.status_code == status.HTTP_400_BAD_REQUEST

        malformed_resp = client.get(
            "/model-hub/prompt-templates/",
            {"cursor": "not-a-valid-cursor", "limit": "2"},
        )
        assert malformed_resp.status_code == status.HTTP_400_BAD_REQUEST
    finally:
        client.stop_workspace_injection()
