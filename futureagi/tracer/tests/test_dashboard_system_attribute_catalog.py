"""Dashboard suggestions use their declared, authorization-bound value reader."""

from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import UUID

import pytest

from tracer.services.property_catalog.value_reader import PropertyCatalogValueReader
from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE
from tracer.views import dashboard as dashboard_view


def _uuid(index: int) -> str:
    return str(UUID(int=index))


def _request(params):
    organization = SimpleNamespace(pk=UUID(int=90_001))
    workspace = SimpleNamespace(
        pk=UUID(int=90_002), id=UUID(int=90_002), organization_id=organization.pk
    )
    return SimpleNamespace(
        validated_query_data=params,
        user=SimpleNamespace(pk=UUID(int=90_003), organization=organization),
        organization=organization,
        workspace=workspace,
        auth=None,
    )


def _invoke(params):
    return dashboard_view.DashboardViewSet.filter_values.__wrapped__(
        dashboard_view.DashboardViewSet(), _request(params)
    )


def _params(project_ids, *, page_size):
    return {
        "property_id": "system_attribute:traces:model",
        "_property_kind": "system_attribute",
        "metric_name": "model",
        "metric_type": "system_metric",
        "source": "traces",
        "project_ids": project_ids,
        "search": "",
        "page_size": page_size,
    }


def _install_reader(monkeypatch, project_ids, *pages):
    pages = iter(pages)
    calls = []
    scope_calls = []

    def resolve(workspace, requested, **kwargs):
        scope_calls.append((workspace, tuple(requested), kwargs))
        return list(project_ids)

    def execute(sql, params, **kwargs):
        calls.append((sql, params.copy(), kwargs))
        page = next(pages)
        if isinstance(page, Exception):
            raise page
        return SimpleNamespace(data=page)

    monkeypatch.setattr(
        dashboard_view, "resolve_property_catalog_project_scope", resolve
    )
    monkeypatch.setattr(
        dashboard_view,
        "PropertyCatalogValueReader",
        # No deleted span holds a value listed here.
        lambda **kwargs: PropertyCatalogValueReader(
            SimpleNamespace(execute=execute), trace_execute=lambda *_: [], **kwargs
        ),
    )
    monkeypatch.setattr(
        dashboard_view,
        "read_span_system_filter_value_cursor_page",
        lambda *_args, **_kwargs: pytest.fail("observed read fell back to span scan"),
    )
    return calls, scope_calls


@pytest.mark.unit
@pytest.mark.parametrize(
    "key",
    ["fi.skill.files_read", "fi.skill.files_read.name", "fi.skill", "fi"],
)
def test_catalog_value_route_refuses_skill_file_evidence_keys_before_any_read(
    monkeypatch, key
):
    # The paged route (property_id plus page_size) lists the values the index
    # holds under a key; those of the file-read evidence are never served.
    project_id = _uuid(1)
    calls, _scope_calls = _install_reader(monkeypatch, [project_id])

    response = _invoke(
        {
            "property_id": "custom_attribute:" + key,
            "_property_kind": "custom_attribute",
            "metric_name": key,
            "metric_type": "custom_attribute",
            "source": "traces",
            "project_ids": [project_id],
            "search": "",
            "page_size": 7,
        }
    )

    assert response.status_code == 400
    assert RESERVED_KEY_MESSAGE in json.dumps(response.data)
    assert calls == []


